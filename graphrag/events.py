"""Live progress and actionable alerts for a single graph run."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Lock


class RunEvents:
    def __init__(self, path, *, orca_alerts=False):
        self.path = path
        self.orca_alerts = orca_alerts
        self.orca = (os.environ.get('ORCA_CLI_COMMAND') or shutil.which('orca')) if orca_alerts else None
        self.lock = Lock()
        self.alerts = set()
        self.notification_unavailable = False

    def emit(self, level, stage, message, *, attention=False, **details):
        event = {'time': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                 'level': level, 'stage': stage, 'message': message, **details}
        label = f'Graph {level} [{stage}] {message}'
        alert = (stage, message)
        with self.lock:
            print(label, file=sys.stderr, flush=True)
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(event) + '\n')
            notify = self.orca_alerts and (level == 'error' or attention) and alert not in self.alerts
            if notify:
                self.alerts.add(alert)
        if notify:
            self.notify_orca(label)

    def notify_orca(self, label):
        if self.orca:
            try:
                result = subprocess.run(
                    [self.orca, 'worktree', 'set', '--worktree', 'path:' + Path(__file__).resolve().parents[1].as_posix(), '--unread', '--comment', label, '--json'],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=8, check=False)
                if result.returncode == 0 and json.loads(result.stdout).get('ok') is True:
                    return
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
        with self.lock:
            if not self.notification_unavailable:
                self.notification_unavailable = True
                print('Graph warning [notifications] Orca alert unavailable. See the terminal and events.jsonl.',
                      file=sys.stderr, flush=True)
