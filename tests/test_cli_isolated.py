"""Exercise main.py, its crawler subprocesses and the real sender CLI on synthetic feeds."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from verify_crawler import isolated_copy

# Fakes live in the disposable copy only. The audit hook is still active.
OFFLINE_HTTP = '''
import json
from pathlib import Path
import requests

def stub(session, method, url, **kwargs):
    response = requests.Response()
    response.status_code = 200
    if method.lower() == "get" and "/sessions/" in url:
        payload = {"status": "WORKING"}
    elif method.lower() == "post" and url.endswith("/sendText"):
        if Path("starting").exists():
            Path("starting").unlink()
            response.status_code = 422
            payload = {"status": "STARTING"}
        else:
            with Path("posts").open("a") as stream:
                stream.write(json.dumps(kwargs["json"]) + chr(10))
            payload = {"id": "offline"}
    else:
        raise AssertionError("Unexpected HTTP request")
    response._content = json.dumps(payload).encode()
    return response

requests.Session.request = stub
'''

MOJ_FIXTURE = '''
if __name__ == "__main__":
    from pathlib import Path
    import sys
    if "--output" in sys.argv:
        Path("moj_appraisals.json").write_text("[]")
    elif Path("fail").exists():
        raise SystemExit(1)
    elif Path("unavailable").exists():
        # Run the actual listing parser with a failed HTTP fetch. The crawler
        # catches the error, logs a warning and still writes an empty file.
        def fetch_html(*args):
            raise requests.ConnectionError("offline")
        main()
    else:
        Path("moj_articles.json").write_text(Path("sample").read_text())
'''


class OfflineCommand(unittest.TestCase):
    def test_subprocess_failure_recovery_and_restart(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = isolated_copy(root)
        for file in (root / "crawlers").glob("*.py"):
            if file.name != "__init__.py":
                file.unlink()
        # Reuse MOJ constants and parsers but replace the entry point.
        fixture = root / "crawlers/moj.py"
        source = Path(__file__).resolve().parents[1] / "crawlers/moj.py"
        prefix, marker, _ = source.read_text().partition('if __name__ == "__main__":')
        self.assertTrue(marker)
        fixture.write_text(prefix + MOJ_FIXTURE)
        with (root / "sitecustomize.py").open("a") as guard:
            guard.write(OFFLINE_HTTP)
        sender = root / "whatsapp_sender.py"
        source = sender.read_text()
        prefix, marker, tail = source.partition('if __name__ == "__main__":')
        self.assertTrue(marker)
        sender.write_text(prefix + 'CHANNELS = {"main": "fake-a", "test": "fake-b"}\nIDLE_BETWEEN_MESSAGES = 0\n'
                          + marker + tail)

        def launch(code):
            proc = subprocess.run([sys.executable, "main.py"], cwd=root, env=env,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
            return proc.stdout + proc.stderr

        (root / "fail").touch()
        launch(4)
        self.assertFalse((root / "posts").exists())
        (root / "fail").unlink()
        (root / "unavailable").touch()
        self.assertIn("Failed prefix=", launch(4))
        self.assertFalse((root / "posts").exists())
        (root / "unavailable").unlink()
        (root / "sample").write_text(json.dumps([{"title": "Dự thảo về trí tuệ nhân tạo",
                                                   "url": "https://example.org/demo"}]))
        (root / "starting").touch()
        self.assertIn("422 session=STARTING", launch(0))
        launch(0)
        posts = [json.loads(line) for line in (root / "posts").read_text().splitlines()]
        self.assertEqual([post["chatId"] for post in posts], ["fake-a", "fake-b"])
        self.assertTrue(all("https://example.org/demo" in post["text"] for post in posts))
