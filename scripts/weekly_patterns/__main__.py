"""Render to stdout only. No publication or changes to the source profile."""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from .history import read
from .report import render


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--garmin-source", required=True)
    args = parser.parse_args()
    end, history = read(args.profile.resolve(strict=True), args.garmin_source, datetime.now(UTC))
    sys.stdout.buffer.write(render(history, end))


if __name__ == "__main__":
    main()
