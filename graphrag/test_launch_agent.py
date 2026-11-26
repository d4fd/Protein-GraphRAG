import json
import os
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

from graphrag import launch_agent


def claude_status(method="claude.ai"):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps({
        "loggedIn": True, "authMethod": method, "apiProvider": "firstParty",
        "subscriptionType": "pro" if method == "claude.ai" else None,
    }), stderr="")


def codex_status(message="Logged in using ChatGPT"):
    return subprocess.CompletedProcess([], 0, stdout="", stderr=message)


class LaunchAgentTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.object(launch_agent.shutil, "which", side_effect=lambda client: client))
        self.status = self.enterContext(patch.object(launch_agent.subprocess, "run"))
        self.interactive = self.enterContext(patch.object(launch_agent.subprocess, "call", return_value=0))

    def test_prefers_claude_and_excludes_api_overrides(self):
        self.status.return_value = claude_status()
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fake", "OPENROUTER_API_KEY": "graph-key"}):
            self.assertEqual(launch_agent.main(["organizer"]), 0)
        self.status.assert_called_once()
        command = self.interactive.call_args.args[0]
        self.assertEqual(command[:5], ["claude", "--model", "claude-opus-5-5", "--effort", "high"])
        env = self.interactive.call_args.kwargs["env"]
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["OPENROUTER_API_KEY"], "graph-key")
        self.assertEqual(env, self.status.call_args.kwargs["env"])

    def test_selects_codex_when_claude_auth_uses_api(self):
        self.status.side_effect = [claude_status("api_key"), codex_status()]
        self.assertEqual(launch_agent.main(["researcher"]), 0)
        command = self.interactive.call_args.args[0]
        self.assertEqual(command[:3], ["codex", "--model", "gpt-6.2-sol"])
        self.assertIn('forced_login_method="chatgpt"', command)
        self.assertIn('model_reasoning_effort="high"', command)

    def test_stops_when_no_eligible_sign_in(self):
        self.status.side_effect = [claude_status("api_key"), codex_status("Logged in using an API key")]
        self.assertEqual(launch_agent.main(["lead"]), 1)
        self.interactive.assert_not_called()

    def test_check_verifies_both_without_launching(self):
        self.status.side_effect = [codex_status(), claude_status()]
        self.assertEqual(launch_agent.main(["lead", "--prefer", "codex", "--check"]), 0)
        self.assertEqual(self.status.call_count, 2)
        self.assertEqual(self.status.call_args_list[0].args[0][:3], ["codex", "login", "status"])
        self.interactive.assert_not_called()

    def test_session_exit_is_returned_without_relaunch(self):
        self.status.return_value = claude_status()
        self.interactive.return_value = 7
        self.assertEqual(launch_agent.main(["lead"]), 7)
        self.status.assert_called_once()
        self.interactive.assert_called_once()

    def test_standby_starts_only_the_selected_client_with_no_prompt(self):
        self.status.return_value = codex_status()
        with patch.object(launch_agent, 'Thread') as monitor:
            self.assertEqual(launch_agent.main(['researcher', '--prefer', 'codex', '--standby']), 0)
        monitor.assert_not_called()
        self.status.assert_called_once()
        command = self.interactive.call_args.args[0]
        self.assertEqual(command[-1], 'model_reasoning_effort="high"')


class QuotaStandbyTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.object(launch_agent, 'time', return_value=1000))
        self.stop = Mock()
        self.stop.wait.side_effect = [False, True]
        self.stop.is_set.return_value = False
        self.accounts = {
            'rateLimits': {
                'claudeTarget': {'runtime': 'host'}, 'codexTarget': {'runtime': 'host'},
                'claude': {'updatedAt': 999_000, 'status': 'ok',
                           'session': {'usedPercent': 100, 'resetsAt': 1_001_000}},
                'codex': {'updatedAt': 999_000, 'status': 'ok',
                          'session': {'usedPercent': 10, 'resetsAt': 1_001_000}},
            },
        }

    def monitor(self):
        replies = [Mock(stdout=json.dumps({'result': self.accounts})), Mock(returncode=0, stdout='{"ok": true}')]
        with patch.object(launch_agent.subprocess, 'run', side_effect=replies) as run:
            launch_agent.open_standby('orca', {}, 'researcher', 'claude', self.stop)
        return [call.args[0] for call in run.call_args_list]

    def test_exhausted_quota_opens_one_empty_alternate_tab(self):
        query, create = self.monitor()
        self.assertEqual(query, ['orca', 'account', 'list', '--json'])
        self.assertEqual(create[:3], ['orca', 'terminal', 'create'])
        self.assertIn('python -m graphrag.launch_agent researcher --prefer codex --standby', create)

    def test_unknown_quota_does_not_open_standby(self):
        self.accounts['rateLimits']['claude']['updatedAt'] = 0
        self.assertEqual(len(self.monitor()), 1)

    def test_managed_account_is_not_used_as_evidence_for_system_account(self):
        self.accounts['claude'] = {'activeAccountIdsByRuntime': {'host': 'other-account'}}
        self.assertEqual(len(self.monitor()), 1)

    def test_exhausted_alternate_does_not_open_standby(self):
        self.accounts['rateLimits']['codex']['session']['usedPercent'] = 100
        self.assertEqual(len(self.monitor()), 1)
