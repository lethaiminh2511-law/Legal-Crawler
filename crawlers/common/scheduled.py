"""Run a crawler CLI and propagate partial fetches to the scheduled sender."""
import logging
import runpy
import sys


def run(module):
    # The source CLIs catch per-page errors so they can save other pages.
    # Observe their failure records without suppressing or reformatting logs.
    incomplete = False

    def observe(record):
        nonlocal incomplete
        if record.levelno >= logging.ERROR or (
                record.levelno == logging.WARNING and str(record.msg).startswith("Failed ")):
            incomplete = True
        return True

    root = logging.getLogger()
    root.addFilter(observe)
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    finally:
        root.removeFilter(observe)
    return 4 if incomplete else 0


if __name__ == "__main__":
    raise SystemExit(run(sys.argv.pop(1)))
