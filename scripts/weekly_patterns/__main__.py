"""Render to stdout only. No publication or changes to the source profile."""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from .history import GoogleSources, read
from .report import render


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--garmin-source", required=True)
    parser.add_argument("--google-sleep-source")
    parser.add_argument("--google-hrv-source")
    parser.add_argument("--google-exercise-source")
    parser.add_argument(
        "--include-comparisons",
        action="store_true",
        help="Add saved schedule, timed event and comparable weight summaries locally.",
    )
    args = parser.parse_args()
    google = GoogleSources(
        args.google_sleep_source, args.google_hrv_source, args.google_exercise_source
    )
    end, history = read(
        args.profile.resolve(strict=True),
        args.garmin_source,
        datetime.now(UTC),
        google=google,
        comparisons=args.include_comparisons,
    )
    sys.stdout.buffer.write(render(history, end))


if __name__ == "__main__":
    main()
