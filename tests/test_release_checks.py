"""The preflight must not send a WhatsApp message or run an AI job."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import verify_crawler as verify


class Preflight(unittest.TestCase):
    def test_sandbox_excludes_env_and_history_and_denies_http(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, LEGAL_AI_ENABLED="1", WAHA_API_KEY="fake-key"):
            env = verify.isolated_copy(target)
        self.assertNotIn("LEGAL_AI_ENABLED", env)
        self.assertNotIn("WAHA_API_KEY", env)
        self.assertFalse((target / ".env").exists())
        self.assertFalse((target / ".state").exists())
        self.assertFalse(list(target.glob("*.json")))
        # Exercise the audit hook without attempting any network operation.
        proc = subprocess.run([verify.sys.executable, "-c", 'import sys; sys.audit("socket.connect", None, None)'],
                              cwd=target, env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Network disabled during crawler tests", proc.stderr)

    def test_server_preflight_only_runs_read_only_commands(self):
        with patch("dotenv.load_dotenv"), patch.object(verify.subprocess, "run") as run, \
                patch.dict(os.environ, LEGAL_AI_ENABLED="1"):
            run.return_value.returncode = 0
            self.assertEqual(verify.check_server(), 0)
            self.assertEqual([c.args[0][1:] for c in run.call_args_list],
                             [["document_watch.py", "--check"], ["whatsapp_sender.py", "--check"],
                              ["main.py", "--check-ai"]])

    def test_service_failure_is_nonzero_and_other_checks_continue(self):
        with patch("dotenv.load_dotenv"), patch.object(verify.subprocess, "run") as run, \
                patch.dict(os.environ, LEGAL_AI_ENABLED="0"):
            run.side_effect = [subprocess.TimeoutExpired("offline", 60), subprocess.CompletedProcess([], 0)]
            self.assertEqual(verify.check_server(), 1)
            self.assertEqual(run.call_count, 2)
