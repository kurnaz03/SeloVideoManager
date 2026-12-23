"""Increment the stable release version in VERSION."""
import argparse
import re
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--series", help="Start a newer major.minor series at patch 1")
    args = parser.parse_args()
    version_file = Path(__file__).resolve().parents[1] / "VERSION"
    current = version_file.read_text(encoding="utf-8").strip()
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", current)
    if not match:
        parser.error("VERSION must contain major.minor.patch")
    major, minor, patch = map(int, match.groups())
    if args.series:
        series = re.fullmatch(r"(\d+)\.(\d+)", args.series)
        if not series or tuple(map(int, series.groups())) <= (major, minor):
            parser.error("--series must be newer than the current major.minor")
        major, minor = map(int, series.groups())
        patch = 1
    else:
        patch += 1
    next_version = f"{major}.{minor}.{patch}"
    version_file.write_text(next_version + "\n", encoding="utf-8")
    print(next_version)


if __name__ == "__main__":
    main()
