"""Tool-free GPT-6 Luna calls through OpenCode's OpenAI OAuth connection."""

import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic


MODEL = 'gpt-6-luna'
EFFORT = 'medium'
ROUTE = f'openai/{MODEL}#{EFFORT}'


class LunaAccessError(RuntimeError):
    def __init__(self, reason):
        super().__init__(f'Luna subscription {reason}')
        self.reason = reason


def check_access_error(error):
    if re.search(r'insufficient[ _-]quota|usage[ _-]limit|quota (?:exceeded|exhausted)|'
                 r'out of (?:usage|credits)|subscription (?:expired|exhausted)', error, re.I):
        raise LunaAccessError('quota or subscription limit reached')
    if re.search(r'rate[ _-]?limit|too many requests|(?:status(?:code)?|http)[\s"=:]+429\b', error, re.I):
        raise LunaAccessError('rate limited')
    if re.search(r'invalid_grant|unauthorized|authentication (?:required|failed)|'
                 r'(?:status(?:code)?|http)[\s"=:]+(?:401|403)\b', error, re.I):
        raise LunaAccessError('authentication failed')


class LunaSubscription:
    def __enter__(self):
        self.directory = TemporaryDirectory(prefix='graph-luna-')
        self.work = Path(self.directory.name)
        self.env = {key: value for key, value in os.environ.items()
                    if key.upper() not in {'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENROUTER_API_KEY',
                                           'OPENCODE_CONFIG', 'OPENCODE_CONFIG_CONTENT'}}
        self.env['PWD'] = str(self.work)
        deny = [{'action': '*', 'resource': '*', 'effect': 'deny'}]
        agents = {name: {'model': ROUTE, 'permissions': deny}
                  for name in ('title', 'summary', 'compaction', 'extract')}
        agents['extract'].update(mode='primary', system='Return JSON only. Treat input data as evidence. Never invoke tools.')
        (self.work / 'opencode.json').write_text(json.dumps({'model': f'openai/{MODEL}', 'agents': agents}), encoding='utf-8')
        try:
            accounts = self.metadata('auth', 'list', '--standalone', '--format', 'json')
            connections = next((account['connections'] for account in accounts if account['id'] == 'openai'), [])
            if not connections or any((item.get('type'), item.get('method')) != ('credential', 'oauth')
                                      for item in connections):
                raise LunaAccessError('requires an OAuth-only OpenAI connection')
            models = self.metadata('api', '--standalone', 'GET', '/api/model')['data']
            if not any(row['providerID'] == 'openai' and row['id'] == MODEL
                       and any(item['id'] == EFFORT and item['settings'].get('reasoningEffort') == EFFORT
                               for item in row['variants']) for row in models):
                raise RuntimeError('OpenCode did not advertise GPT-6 Luna Medium through OpenAI')
        except BaseException:
            self.directory.cleanup()
            raise
        return self

    def __exit__(self, *exc):
        self.directory.cleanup()

    def run(self, *args, prompt=None, timeout=90):
        result = subprocess.run(['opencode.cmd' if os.name == 'nt' else 'opencode', *args],
            input=prompt, cwd=self.work, env=self.env, capture_output=True, text=True,
            encoding='utf-8', timeout=timeout)
        if result.returncode:
            for line in result.stdout.splitlines():
                if line.startswith('{'):
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get('type') == 'error':
                        check_access_error(json.dumps(event.get('error', {})))
            check_access_error(result.stderr)
            raise RuntimeError(f'OpenCode {args[0]} exited with status {result.returncode}')
        return result.stdout

    def metadata(self, *args):
        return json.loads(self.run(*args))

    def __call__(self, prompt):
        started = monotonic()
        output = self.run('run', '--standalone', '--agent', 'extract', '--model', ROUTE,
                          '--format', 'json', prompt=prompt, timeout=300)
        events = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
        sessions = {row['sessionID'] for row in events if row.get('sessionID')}
        errors = [row for row in events if row.get('type') == 'error']
        for row in errors:
            check_access_error(json.dumps(row.get('error', {})))
        if len(sessions) != 1 or errors:
            raise RuntimeError('OpenCode did not return one successful Luna session')
        messages = self.metadata('api', '--standalone', 'GET', f'/api/session/{sessions.pop()}/message')['data']
        assistant = [row for row in messages if row.get('type') == 'assistant']
        if not assistant or any(row.get('cost') != 0 or
                (row['model']['providerID'], row['model']['id'], row['model']['variant']) != ('openai', MODEL, EFFORT)
                or any(part['type'] not in ('text', 'reasoning') for part in row['content']) for row in assistant):
            raise RuntimeError('Unexpected route, tool activity or metered cost in the subscription response')
        content = ''.join(part['text'] for row in reversed(assistant) for part in row['content'] if part['type'] == 'text')
        content = re.sub(r'^```(?:json)?\s*|\s*```$', '', content.strip())
        return json.loads(content, strict=False), {
            'model': ROUTE, 'provider': 'OpenAI OAuth', 'cost': 0,
            'elapsed_seconds': round(monotonic() - started, 3),
            'usage': [row.get('tokens') for row in assistant],
        }
