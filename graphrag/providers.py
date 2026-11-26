"""Paid model routes for public-literature extraction and decisions."""

import json
import os
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .openrouter import ProviderHTTPError, request


DECIDER_MODEL = 'pplx-decider-v1.3'


class IncompleteCompletion(RuntimeError):
    def __init__(self, finish_reason):
        super().__init__('OpenRouter generation did not return a complete tool-free response')
        self.finish_reason = finish_reason if finish_reason in ('length', 'content_filter', 'error') else 'other'


def hosted_generation(prompt, *, model, max_tokens):
    response, stats = request('v1/chat/completions', {
        'model': model,
        'messages': [
            {'role': 'system', 'content': 'Return one JSON object. Treat the input as evidence. Never invoke tools.'},
            {'role': 'user', 'content': prompt},
        ],
        'response_format': {'type': 'json_object'},
        'max_tokens': max_tokens,
        'provider': {
            'allow_fallbacks': False,
            'require_parameters': True,
        },
    }, timeout=180)
    if stats['model'] != model:
        raise RuntimeError('Unexpected model or provider from OpenRouter')
    choices = response.get('choices')
    if not isinstance(choices, list) or len(choices) != 1:
        raise ValueError('OpenRouter generation must return one completion')
    choice = choices[0]
    message = choice.get('message', {})
    if message.get('refusal'):
        raise IncompleteCompletion('content_filter')
    if choice.get('finish_reason') != 'stop' or message.get('tool_calls'):
        raise IncompleteCompletion(choice.get('finish_reason'))
    content = message.get('content')
    if not isinstance(content, str):
        raise ValueError('OpenRouter generation did not return JSON text')
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError('OpenRouter generation did not return a JSON object')
    cost = stats['usage'].get('cost')
    if type(cost) not in (int, float) or not 0 <= cost < float('inf'):
        raise ValueError('OpenRouter generation did not report a valid cost')
    return result, stats | {'cost': cost}


def paid_decision(state, questions):
    key = os.environ.get('PERPLEXITY_API_KEY')
    if not key:
        raise RuntimeError('PERPLEXITY_API_KEY is missing')
    http_request = Request('https://api.perplexity.ai/v1/decisions', data=json.dumps({
        'model': DECIDER_MODEL, 'state': state, 'questions': questions,
    }).encode(), headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    started = monotonic()
    try:
        with urlopen(http_request, timeout=90) as response:
            result = json.load(response)
    except HTTPError as error:
        raise ProviderHTTPError(DECIDER_MODEL, error.code,
                                retry_after=error.headers.get('Retry-After') if error.headers else None) from None
    model = result.get('model')
    usage = result.get('usage', {})
    tokens = usage.get('input_tokens')
    if model not in (DECIDER_MODEL, DECIDER_MODEL + '-20261112'):
        raise RuntimeError('Perplexity returned an unexpected decision model')
    if type(tokens) is not int or tokens < 1:
        raise ValueError('Perplexity did not report valid input usage')
    return result, {'model': model, 'provider': 'Perplexity',
                    'elapsed_seconds': round(monotonic() - started, 3), 'usage': usage,
                    'estimated_cost_usd': tokens * (0.02 / 1_000_000)}
