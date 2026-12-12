"""Deprecated launcher for the old external bridges.

All three providers are now native (GLM, Qwen, DeepSeek). There is nothing to
start on ports 3001/3264/9655. This wrapper is kept for compatibility and simply
starts the single FastAPI service.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog="run_upstreams.py",
        description=(
            "Deprecated alias: the GLM/Qwen/DeepSeek bridges are now native. It accepts "
            "only --help and otherwise starts the single FreeProxyAPI process; any "
            "other argument is rejected with exit code 2."
        ),
    )


def main(argv: Sequence[str] | None = None) -> None:
    # Unknown arguments (and anything else argparse rejects) exit with code 2;
    # --help exits 0 before any subprocess is started.
    build_parser().parse_args(argv)
    print(
        "All providers are native; starting the single FreeProxyAPI process.\n"
        "Pinned bridge commands are no longer required."
    )
    try:
        completed = subprocess.run([sys.executable, "-m", "freeproxy"], check=False)
    except KeyboardInterrupt:
        return
    # A crashed child (bad config, busy port) must not look like a good start.
    raise SystemExit(completed.returncode)


if __name__ == "__main__":
    main()
