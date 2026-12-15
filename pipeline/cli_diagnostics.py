"""Keep exception chains and external status messages out of saved CLI logs."""
import argparse
import sys

from .redaction import redact_text


class RedactingArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        # A Windows zipapp running with -I cannot rely on PYTHONUTF8. Its
        # captured output contains Chinese and non-ASCII filesystem paths.
        if sys.platform == "win32":
            for stream in (sys.stdout, sys.stderr):
                if hasattr(stream, "reconfigure") and not stream.isatty():
                    stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        super().__init__(*args, **kwargs)

    def error(self, message):
        super().error(redact_text(message))


def run_cli(main):
    try:
        return main()
    except Exception as exc:
        print(f"{type(exc).__name__}: {redact_text(str(exc))}", file=sys.stderr)
        return 1
