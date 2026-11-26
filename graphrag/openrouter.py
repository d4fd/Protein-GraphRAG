"""Bounded OpenRouter requests for the graph pipeline."""

import json
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen


HOSTED_EMBEDDING = 'openai/text-embedding-3-small'
QWEN_EMBEDDING = 'qwen/qwen3-embedding-4b'
EMBEDDING_PRICES = {HOSTED_EMBEDDING: 0.02, QWEN_EMBEDDING: 0.02,
                    'google/gemini-embedding-001': 0.15, 'google/gemini-embedding-2': 0.20,
                    'mongodb/voyage-4-large': 0.12, 'openai/text-embedding-3-large': 0.13}


class ProviderHTTPError(RuntimeError):
    def __init__(self, model, status, detail='', *, retry_after=None):
        super().__init__(f'{model} returned HTTP {status}{detail}')
        self.status = status
        self.retry_after = retry_after


def request(path, payload, *, timeout=90):
    key = os.environ.get('OPENROUTER_API_KEY')
    if not key:
        raise RuntimeError('OPENROUTER_API_KEY is missing')
    request = Request('https://openrouter.ai/api/' + path, data=json.dumps(payload).encode(),
                      headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    started = monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as error:
        detail = ''
        if error.code == 402:
            try:
                message = json.load(error).get('error', {}).get('message', '')
            except ValueError:
                message = ''
            limit = re.search(r'can only afford (\d+)', message)
            detail = f' (available output tokens: {limit[1]})' if limit else ' (payment required)'
        raise ProviderHTTPError(payload['model'], error.code, detail,
                                retry_after=error.headers.get('Retry-After') if error.headers else None) from None
    if error := result.get('error'):
        code = error.get('code') if isinstance(error, dict) else None
        if type(code) is int and 400 <= code <= 599:
            raise ProviderHTTPError(payload['model'], code)
        raise RuntimeError(f'{payload["model"]} returned a provider error')
    stats = {'model': result.get('model'), 'provider': result.get('provider'),
             'elapsed_seconds': round(monotonic() - started, 3), 'usage': result.get('usage', {})}
    return result, stats


def embeddings(texts, model):
    result, stats = request('v1/embeddings', {
        'model': model,
        'input': texts,
        'provider': {'max_price': {'prompt': EMBEDDING_PRICES[model]}},
    })
    entries = sorted(result['data'], key=lambda row: row['index'])
    if [row['index'] for row in entries] != list(range(len(texts))):
        raise ValueError('Embeddings do not match input ideas')
    vectors = [row['embedding'] for row in entries]
    dimensions = len(vectors[0])
    if not dimensions or any(len(vector) != dimensions for vector in vectors):
        raise ValueError('Inconsistent embedding dimensions')
    normalized = []
    for vector in vectors:
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm == 0:
            raise ValueError('Invalid embedding values')
        normalized.append([value / norm for value in vector])
    return normalized, stats | {'vectors': len(vectors), 'dimensions': dimensions}


def embed_batches(texts, model, *, batch_size=64, workers=4, embed=None):
    start = monotonic()
    embed = embed or embeddings
    batches = [texts[index:index + batch_size] for index in range(0, len(texts), batch_size)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        responses = list(pool.map(lambda batch: embed(batch, model), batches))
    stats = [row for _, row in responses]
    if len({row['dimensions'] for row in stats}) > 1:
        raise ValueError('Inconsistent embedding dimensions across batches')
    return [vector for batch, _ in responses for vector in batch], {
        'device': 'api', 'encode_seconds': round(monotonic() - start, 3), 'batches': stats,
    }
