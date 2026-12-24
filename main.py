import argparse
import os
import sys
import subprocess
from pathlib import Path
import traceback

import legal_ai
import whatsapp_sender
from crawlers.moj import APPRAISAL_DAYS, APPRAISAL_OUTPUT, APPRAISAL_URL, DEFAULT_PREFIXES as MOJ_PREFIXES
from whatsapp_sender import resolve_window


def get_crawler_args(crawler_file: Path, window: str) -> list[str]:
    try:
        supports_days = "--days" in crawler_file.read_text(encoding="utf-8")
    except OSError:
        supports_days = False

    if not supports_days:
        return []

    days = "2" if window == "morning" else "1"
    return ["--days", days]


def run_crawlers(*, appraisals_only: bool = False):
    crawler_dir = Path("crawlers")

    if not crawler_dir.exists():
        print(f"❌ Folder not found: {crawler_dir}")
        return False

    crawler_files = sorted(
        crawler_file
        for crawler_file in crawler_dir.glob("*.py")
        if crawler_file.name != "__init__.py" and (not appraisals_only or crawler_file.name == "moj.py")
    )

    if not crawler_files:
        print("⚠️ No crawler files found.")
        return False

    print(f"🚀 Found {len(crawler_files)} crawler(s)\n")

    failed = []
    selected_window = resolve_window("auto")

    for crawler_file in crawler_files:
        print(f"▶ Running: {crawler_file.name}", flush=True)
        module_name = f"crawlers.{crawler_file.stem}"
        if appraisals_only:
            crawler_args = [
                "--prefixes", APPRAISAL_URL, "--days", str(APPRAISAL_DAYS),
                "--max-pages-per-prefix", "20", "--max-articles", "250",
                "--output", APPRAISAL_OUTPUT,
            ]
        else:
            crawler_args = get_crawler_args(crawler_file, selected_window)
            if crawler_file.name == "moj.py":
                # The appraisal feed has its own seven-day window and output.
                regular = [url for url in MOJ_PREFIXES if url != APPRAISAL_URL]
                if not regular:
                    continue
                crawler_args.extend(["--prefixes", ",".join(regular)])

        try:
            subprocess.run(
                [sys.executable, "-m", "crawlers.common.scheduled", module_name, *crawler_args],
                check=True
            )
            print(f"✅ Success: {crawler_file.name}\n")

        except subprocess.CalledProcessError as e:
            if e.returncode == whatsapp_sender.FEED_ERROR_EXIT:
                print(f"⚠️ Partial crawl: {crawler_file.name}. See source warnings.")
            else:
                print(f"❌ Failed: {crawler_file.name} (exit code {e.returncode})")
                traceback.print_exc()
            failed.append(crawler_file.name)

    print("=" * 50)

    if failed:
        print(f"⚠️ {len(failed)} crawler(s) failed:")
        for f in failed:
            print(f"   - {f}")
        return False

    print("✅ All crawlers completed successfully.")
    return True


def run_whatsapp_sender(*, incomplete=False) -> int:
    whatsapp_file = Path("whatsapp_sender.py")

    if not whatsapp_file.exists():
        print("❌ whatsapp_sender.py not found")
        return 1

    print("\n📱 Running WhatsApp sender...", flush=True)

    try:
        subprocess.run(
            [sys.executable, str(whatsapp_file)] + (["--incomplete"] if incomplete else []),
            check=True
        )
        print("✅ WhatsApp sender completed.")
        return 0

    except subprocess.CalledProcessError as e:
        if e.returncode == whatsapp_sender.AI_FALLBACK_EXIT:
            print("⚠️ WhatsApp delivery completed with AI errors. Check AI reviews.")
        elif e.returncode == whatsapp_sender.FEED_ERROR_EXIT:
            print("⚠️ Incomplete crawl. Check source errors before treating this window as empty.")
        else:
            print(f"❌ WhatsApp sender failed (exit code {e.returncode})")
        return e.returncode


def main(*, check_ai=False, retry_pending=False) -> int:
    if check_ai:
        return legal_ai.run_pending(check_only=True)
    if retry_pending:
        return whatsapp_sender.send_crawled_info_to_whatsapp([], retry_only=True).exit_code()
    regular_ok = run_crawlers()
    if not regular_ok:
        print("⚠️ Some sources failed. Continuing with the available feeds.")
    appraisal_ok = run_crawlers(appraisals_only=True)
    if not appraisal_ok:
        print("⚠️ MOJ appraisal refresh failed. Sending available feeds.")
    incomplete = not (regular_ok and appraisal_ok)
    sender_code = run_whatsapp_sender(incomplete=True) if incomplete else run_whatsapp_sender()
    # Public reviews were prepared before each alert. Only private reports
    # need a separate queue drain after delivery.
    ai_code = 0 if legal_ai.publishing() else legal_ai.run_pending()
    return sender_code or (whatsapp_sender.FEED_ERROR_EXIT if incomplete else ai_code)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Crawl and send alerts with optional inline AI reviews.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-ai", action="store_true",
                      help="Validate local AI settings without crawling, API calls or messages")
    mode.add_argument("--retry-pending", action="store_true",
                      help="Send due WhatsApp alerts with cached reviews without crawling or calling OpenAI")
    args = parser.parse_args()
    # Record mixed feeds even if today's undated-time posts fail the topic filter.
    os.environ["LEGAL_CALENDAR_DISCOVERY"] = ".state/calendar_sources"
    raise SystemExit(main(check_ai=args.check_ai, retry_pending=args.retry_pending))
