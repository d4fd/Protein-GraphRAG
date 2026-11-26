"""Launch an interactive research role using an existing subscription sign-in."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Event, Thread
from time import time


ROOT = Path(__file__).resolve().parent.parent
MODELS = {"claude": "claude-opus-5-5", "codex": "gpt-6.2-sol"}
ROLE_PROMPTS = {
    "organizer": "Act as the GraphRAG Organizer. Read docs/workflow.md and AGENTS.md.",
    "researcher": "Act as the GraphRAG Researcher. Read AGENTS.md and docs/workflow.md.",
    "lead": "Act as a lead Researcher. Read AGENTS.md and await a bounded assignment.",
}
AUTH_OVERRIDES = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_EFFORT_LEVEL", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL",
}
CODEX_PROVIDER = ["-c", 'model_provider="openai"']
QUOTA_POLL_SECONDS = 60
QUOTA_MAX_AGE_MS = 5 * 60 * 1000


def auth_status(client, executable, env):
    """Return a reason for rejecting a client, or None for accepted auth."""
    if client == "claude":
        args = ["auth", "status", "--json"]
    else:
        args = ["login", "status", *CODEX_PROVIDER]
    try:
        result = subprocess.run(
            [executable, *args], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "could not check sign-in"
    if client == "claude":
        try:
            status = json.loads(result.stdout)
        except ValueError:
            return "could not verify Claude subscription sign-in"
        if (
            result.returncode == 0 and isinstance(status, dict)
            and status.get("loggedIn") is True and status.get("authMethod") == "claude.ai"
            and status.get("apiProvider") == "firstParty" and status.get("subscriptionType")
        ):
            return None
    elif result.returncode == 0 and "Logged in using ChatGPT" in {
        line.strip() for line in (result.stdout + "\n" + result.stderr).splitlines()
    }:
        return None
    return "subscription sign-in unavailable"


def launch_command(client, executable, role, standby=False):
    model = MODELS[client]
    prompt = [] if standby else [ROLE_PROMPTS[role]]
    if client == "claude":
        return [executable, "--model", model, "--effort", "high", *prompt]
    return [
        executable, "--model", model, *CODEX_PROVIDER,
        "-c", 'forced_login_method="chatgpt"', "-c", 'model_reasoning_effort="high"', *prompt,
    ]


def included_quota(accounts, client, now):
    """True for exhausted, False for available, None for unknown."""
    limits = accounts.get('rateLimits') or {}
    profile = accounts.get(client) or {}
    runtime = (limits.get(client + 'Target') or {}).get('runtime')
    account = (profile.get('activeAccountIdsByRuntime') or {}).get('host') or profile.get('activeAccountId')
    status = limits.get(client) or {}
    if runtime != 'host' or account not in (None, 'system') or status.get('status') != 'ok':
        return None
    updated = status.get('updatedAt')
    if type(updated) is not int or not 0 <= now - updated <= QUOTA_MAX_AGE_MS:
        return None
    levels = []
    for name in ('session', 'weekly'):
        window = status.get(name)
        if window is None:
            continue
        used, reset = window.get('usedPercent'), window.get('resetsAt')
        if type(used) not in (int, float) or type(reset) is not int or reset <= now:
            return None
        levels.append(used >= 100)
    return any(levels) if levels else None


def open_standby(orca, env, role, client, stop):
    alternate = next(other for other in MODELS if other != client)
    while not stop.wait(QUOTA_POLL_SECONDS):
        try:
            result = subprocess.run([orca, 'account', 'list', '--json'], cwd=ROOT, env=env,
                                    capture_output=True, encoding='utf-8', timeout=15, check=True)
            accounts = json.loads(result.stdout)['result']
            now = int(time() * 1000)
            exhausted = included_quota(accounts, client, now)
            alternate_quota = included_quota(accounts, alternate, now)
        except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
            continue
        if exhausted is not True:
            continue
        if stop.is_set():
            return
        if alternate_quota is not False:
            print(f'\n{client}: included quota exhausted. Alternate quota unavailable.', file=sys.stderr, flush=True)
            return
        command = f'python -m graphrag.launch_agent {role} --prefer {alternate} --standby'
        try:
            result = subprocess.run(
                [orca, 'terminal', 'create', '--environment', 'local', '--worktree', 'path:' + ROOT.as_posix(),
                 '--title', f'{role.title()} standby ({alternate})', '--command', command, '--json'],
                cwd=ROOT, env=env, capture_output=True, encoding='utf-8', timeout=15,
            )
            if result.returncode == 0 and json.loads(result.stdout).get('ok') is True:
                print(f'\n{client}: included quota exhausted. Opened an idle {alternate} tab.', file=sys.stderr, flush=True)
            else:
                print(f'\n{client}: included quota exhausted. Could not open the standby tab.', file=sys.stderr, flush=True)
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            # A failed terminal-create reply has unknown outcome. Never start a duplicate.
            print('\nStandby launch could not be confirmed. Check the Orca tabs.', file=sys.stderr, flush=True)
        return


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ROLE_PROMPTS)
    parser.add_argument("--prefer", choices=MODELS, default="claude")
    parser.add_argument("--check", action="store_true", help="Verify sign-ins without starting an agent")
    parser.add_argument("--standby", action="store_true", help="Open the selected client without an initial prompt")
    args = parser.parse_args(argv)

    env = {key: value for key, value in os.environ.items() if key.upper() not in AUTH_OVERRIDES}
    order = (args.prefer,) if args.standby else (args.prefer, *(client for client in MODELS if client != args.prefer))
    available = []
    for client in order:
        executable = shutil.which(client)
        issue = auth_status(client, executable, env) if executable else "CLI unavailable"
        if issue:
            print(f"{client}: {issue}", file=sys.stderr, flush=True)
            continue
        available.append((client, executable))
        print(f"{client}: subscription sign-in verified ({MODELS[client]}, high)", flush=True)
        if not args.check:
            break

    if not available:
        print("Sign into Claude Code or Codex with a subscription account.", file=sys.stderr)
        return 1
    if args.check:
        return 0

    client, executable = available[0]
    stop = Event()
    if (orca := env.get('ORCA_CLI_COMMAND')) and not args.standby:
        Thread(target=open_standby, args=(orca, env, args.role, client, stop), daemon=True).start()
    try:
        return subprocess.call(launch_command(client, executable, args.role, args.standby), cwd=ROOT, env=env)
    except OSError:
        print(f"{client}: could not launch the interactive session", file=sys.stderr)
        return 1
    finally:
        stop.set()


if __name__ == "__main__":
    sys.exit(main())
