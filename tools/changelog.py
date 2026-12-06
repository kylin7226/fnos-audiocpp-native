#!/usr/bin/env python3
"""取 CHANGELOG.md 中某个修订号的更新说明。"""
import argparse
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def section(text, version):
    match = re.search(rf"^## {re.escape(version)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return match.group(1).strip() if match else ""


def summary(text, version):
    return " ".join(section(text, version).split("\n\n")[0].split())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="修订号，例如 0.9.7-005")
    parser.add_argument("--file", type=Path, default=ROOT / "CHANGELOG.md")
    parser.add_argument("--summary", action="store_true", help="只输出首段，折叠为单行")
    args = parser.parse_args()
    text = (summary if args.summary else section)(args.file.read_text(encoding="utf-8"), args.version)
    if text:
        sys.stdout.write(text + "\n")
