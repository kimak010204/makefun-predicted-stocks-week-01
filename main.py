#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-stocks-week-01.

Copies the bind receipt PREDICTED.json byte-for-byte to the output
directory ($MAKEFUN_OUTPUT_DIR, else /output) so the grader can read
it. The source is /bot/PREDICTED.json when present, otherwise the
PREDICTED.json shipped alongside this file. Deterministic, offline,
no network, and it writes nowhere else: the copy lands via a
temporary file in the output directory that is renamed over the
target, so a repeated run produces identical bytes and leaves no
extra files behind.
"""

import os
import sys
from pathlib import Path


def find_source() -> Path:
    candidates = [
        Path("/bot/PREDICTED.json"),
        Path(__file__).resolve().parent / "PREDICTED.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "PREDICTED.json not found in /bot or alongside main.py")


def main() -> int:
    source = find_source()
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "PREDICTED.json"
    if source.resolve() == target.resolve():
        return 0
    data = source.read_bytes()
    tmp = out_dir / ".PREDICTED.json.tmp"
    tmp.write_bytes(data)
    tmp.replace(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
