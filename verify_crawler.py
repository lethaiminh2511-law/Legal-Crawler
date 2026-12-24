"""Kiểm tra mã nguồn ngoại tuyến. --server kiểm tra thêm dịch vụ cục bộ, không gửi tin."""
import argparse
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
GUARD = """
import sys

def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise RuntimeError("Network disabled during crawler tests")

sys.addaudithook(offline)
"""


def isolated_copy(target):
    paths = [*ROOT.glob("*.py"), *ROOT.glob("crawlers/**/*.py"), *ROOT.glob("tests/**/*.py"),
             ROOT / "crontab_cmd.sh"]
    for path in paths:
        dest = target / path.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
    (target / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
    packages = [path for path in sys.path if Path(path).name in ("site-packages", "dist-packages")]
    return dict(PATH=os.environ.get("PATH", os.defpath),
                HOME=str(target), PYTHONPATH=os.pathsep.join([str(target), *packages]), PYTHON_DOTENV_DISABLED="1",
                PYTHONNOUSERSITE="1", PYTHONUTF8="1", TZ="Asia/Ho_Chi_Minh")


def offline_tests():
    with tempfile.TemporaryDirectory(prefix="legal-check-") as folder:
        root = Path(folder)
        env = isolated_copy(root)
        runner = """
from sitecustomize import offline
import unittest
suite = unittest.defaultTestLoader.discover("tests")
result = unittest.TextTestRunner().run(suite)
if not result.testsRun or result.skipped or not result.wasSuccessful():
    raise SystemExit(1)
"""
        result = subprocess.run([sys.executable, "-c", runner], cwd=root, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print(result.stdout if result.returncode else "\n".join(result.stdout.splitlines()[-4:]))
        return result.returncode


def check_server():
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    commands = [["document_watch.py", "--check"], ["whatsapp_sender.py", "--check"]]
    if os.getenv("LEGAL_AI_ENABLED") == "1":
        commands.append(["main.py", "--check-ai"])
    failed = False
    for args in commands:
        print(" ".join(args), flush=True)
        try:
            result = subprocess.run([sys.executable, *args], cwd=ROOT, timeout=60)
            failed |= result.returncode != 0
        except subprocess.TimeoutExpired:
            print("Quá thời gian kiểm tra.")
            failed = True
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", action="store_true", help="Kiểm tra thêm công cụ đọc tệp, WAHA và cấu hình AI")
    options = parser.parse_args()
    result = offline_tests()
    if options.server:
        result |= check_server()
    raise SystemExit(result)
