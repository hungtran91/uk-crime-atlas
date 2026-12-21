"""Helpers for the monthly data-refresh job (.github/workflows/data-refresh.yml).

Standard library only. The job runs these steps in order:

  refresh.py find [--test]                 newest police archive after ARCHIVE_MONTH (HEAD requests)
  refresh.py bump --month M --size S       set ARCHIVE_MONTH / ARCHIVE_SIZE in ingest.py, README window
  refresh.py sizes                         size limits on the files the job commits
  refresh.py guard                         the job changed no tracked file outside its allowlist
  refresh.py report --old-meta F --checks name=pass ...   pull request body (markdown)

Run from the repo root.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INGEST = ROOT / "scripts" / "ingest.py"
README = ROOT / "README.md"
META = ROOT / "data" / "meta.json"

ARCHIVE_URL = "https://policeuk-data.s3.amazonaws.com/archive/{month}.zip"
USER_AGENT = "uk-crime-atlas-refresh"
WINDOW = 12

# Rule 10 (approved by H, 18 Dec 2026): a data file over 1 MB means a broken run (today's largest,
# counts.json, is ~550 KB); the repo-wide 5 MB rule stays as the outer limit for every committed file.
DATA_FILE_LIMIT = 1_000_000
ANY_FILE_LIMIT = 5_000_000

# Rule 5: the only files the job may commit.
ALLOWED_CHANGES = {
    "scripts/ingest.py",
    "README.md",
    "data/counts.json",
    "data/forces.json",
    "data/meta.json",
    "data/reference.json",
    "public/geo/pfa.topo.json",
}

MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
README_WINDOW = re.compile(r"\(currently [A-Z][a-z]{2} \d{4} – [A-Z][a-z]{2} \d{4}\)")


class RefreshError(RuntimeError):
    """The job must stop without opening a pull request."""


def add_months(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:])
    idx = y * 12 + (m - 1) + n
    return f"{idx // 12}-{idx % 12 + 1:02d}"


def month_label(month: str) -> str:
    return f"{MONTH_NAMES[int(month[5:]) - 1]} {month[:4]}"


def window_label(latest: str) -> str:
    return f"{month_label(add_months(latest, -(WINDOW - 1)))} – {month_label(latest)}"


def read_constants(text: str) -> tuple[str, int]:
    month = re.search(r'^ARCHIVE_MONTH = "(\d{4}-\d{2})"$', text, re.M)
    size = re.search(r"^ARCHIVE_SIZE = ([\d_]+)$", text, re.M)
    if not month or not size:
        raise RefreshError("ARCHIVE_MONTH / ARCHIVE_SIZE not found in scripts/ingest.py")
    return month[1], int(size[1].replace("_", ""))


def set_constants(text: str, month: str, size: int) -> str:
    read_constants(text)  # fails loudly if the format changed
    text = re.sub(r'^ARCHIVE_MONTH = "\d{4}-\d{2}"$', f'ARCHIVE_MONTH = "{month}"', text, count=1, flags=re.M)
    return re.sub(r"^ARCHIVE_SIZE = [\d_]+$", f"ARCHIVE_SIZE = {size:_}", text, count=1, flags=re.M)


def set_readme_window(text: str, latest: str) -> str:
    if not README_WINDOW.search(text):
        raise RefreshError('README.md: "(currently Mmm YYYY – Mmm YYYY)" not found')
    return README_WINDOW.sub(f"(currently {window_label(latest)})", text, count=1)


def head_size(url: str) -> int | None:
    """Content-Length of a published archive, or None if it is not there (S3 answers 403/404)."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return int(resp.headers["Content-Length"])
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise


def find_newest(
    current: str, today: str, head: Callable[[str], int | None], test: bool = False
) -> tuple[str, int, bool]:
    """Rule 3: the newest archive after `current` up to `today`'s month.

    Returns (month, size, new_data). With test=True (rule 11) it falls back to the current archive
    when nothing newer exists, so a pull-request test run always has something to process.
    """
    found: tuple[str, int] | None = None
    month = add_months(current, 1)
    while month <= today:
        size = head(ARCHIVE_URL.format(month=month))
        if size is not None:
            found = (month, size)
        month = add_months(month, 1)
    if found:
        return found[0], found[1], True
    if test:
        size = head(ARCHIVE_URL.format(month=current))
        if size is None:
            raise RefreshError(f"archive {current} is not published any more")
        return current, size, False
    return current, 0, False


def size_problems(paths: list[Path]) -> list[str]:
    problems = []
    for p in paths:
        size = p.stat().st_size
        rel = p.relative_to(ROOT).as_posix()
        if size > ANY_FILE_LIMIT:
            problems.append(f"{rel}: {size:,} bytes, over the 5 MB repo limit")
        elif rel.startswith("data/") and size > DATA_FILE_LIMIT:
            problems.append(f"{rel}: {size:,} bytes, over the 1 MB data-file limit")
    return problems


def changed_files() -> list[str]:
    out = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    return sorted(line[3:].strip() for line in out.splitlines() if line.strip())


def disallowed(changes: list[str]) -> list[str]:
    return [c for c in changes if c not in ALLOWED_CHANGES]


def data_notes(old: dict, new: dict) -> list[str]:
    """Rule 9: force-months newly missing or incomplete compared with the committed data."""
    old_missing = {(m, f) for m, ids in old.get("missing", {}).items() for f in ids}
    old_incomplete = {(m, e["forceId"]) for m, es in old.get("incomplete", {}).items() for e in es}
    notes = []
    for month, entries in sorted(new.get("incomplete", {}).items()):
        for e in entries:
            if (month, e["forceId"]) not in old_incomplete:
                share = e["count"] / e["medianCount"]
                notes.append(f"Incomplete (excluded): {e['forceId']} {month}, {share:.0%} of its median month")
    new_incomplete = {(m, e["forceId"]) for m, es in new.get("incomplete", {}).items() for e in es}
    # A force missing in every month of the new window (Greater Manchester today) is already
    # explained on /methodology, so it is named once instead of once per month.
    months = new.get("months") or sorted(new.get("missing", {}))
    per_force: dict[str, int] = {}
    for ids in new.get("missing", {}).values():
        for fid in ids:
            per_force[fid] = per_force.get(fid, 0) + 1
    always = {f for f, n in per_force.items() if months and n >= len(months)}
    for month, ids in sorted(new.get("missing", {}).items()):
        for fid in ids:
            if fid in always or (month, fid) in old_missing or (month, fid) in new_incomplete:
                continue
            notes.append(f"No data published: {fid} {month}")
    for fid in sorted(always):
        notes.append(f"No data in any month of the window: {fid}")
    gone = sorted({f for _, f in old_missing} - {f for ids in new.get("missing", {}).values() for f in ids})
    for fid in gone:
        notes.append(f"No missing months any more: {fid}")
    return notes


def build_report(old: dict, new: dict, checks: dict[str, str], trigger: str, size: int) -> str:
    # Only a real failure is listed; a step that was not run (e.g. npm run build) is not one.
    failed = [name for name, result in checks.items() if result == "fail"]
    lines = [
        "## Report",
        f"**Trigger:** data-refresh job ({trigger}), {datetime.now(timezone.utc):%Y-%m-%d}",
        "",
        "### What changed",
        f"- Data window {window_label(old['latestMonth'])} → **{window_label(new['latestMonth'])}**, "
        f"from archive {new['latestMonth']}.zip ({size:,} bytes, downloaded on the job's runner and not committed).",
        "- Files: scripts/ingest.py (ARCHIVE_MONTH, ARCHIVE_SIZE), data/*.json, README.md window line, "
        "and public/geo/pfa.topo.json if the boundaries changed.",
        "",
        "### Checks",
        "| Check | Result |",
        "| --- | --- |",
        *[f"| {name} | {result} |" for name, result in checks.items()],
        "",
        "CI (web, python) is started on this branch by the job, because pull requests it opens don't start CI.",
        "",
        "### Data notes",
        *([f"- {n}" for n in data_notes(old, new)] or ["- No force-month newly missing or incomplete."]),
        "- Check that /methodology still describes these correctly (Greater Manchester, Northumbria, low-but-kept months).",
        "",
        "### Skipped or failed",
        *([f"- {name} failed: see the job log. This pull request stays a draft." for name in failed] or ["- Nothing."]),
        "",
        "### Verify",
        "- [ ] CI jobs web and python are green.",
        "- [ ] Vercel preview: overview map and one force page, both themes, latest month is "
        f"{month_label(new['latestMonth'])}.",
        "- [ ] Merge (that puts the new data live).",
    ]
    return "\n".join(lines) + "\n"


def write_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    for key, value in values.items():
        print(f"{key}={value}")
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("--test", action="store_true")
    b = sub.add_parser("bump")
    b.add_argument("--month", required=True)
    b.add_argument("--size", required=True, type=int)
    sub.add_parser("sizes")
    sub.add_parser("guard")
    r = sub.add_parser("report")
    r.add_argument("--old-meta", required=True, type=Path)
    r.add_argument("--trigger", required=True)
    r.add_argument("--size", required=True, type=int)
    r.add_argument("--checks", nargs="*", default=[])
    args = ap.parse_args(argv)

    try:
        if args.cmd == "find":
            current, _ = read_constants(INGEST.read_text(encoding="utf-8"))
            today = datetime.now(timezone.utc).strftime("%Y-%m")
            month, size, new = find_newest(current, today, head_size, test=args.test)
            write_output(current=current, month=month, size=str(size), new_data=str(new).lower())
        elif args.cmd == "bump":
            INGEST.write_text(set_constants(INGEST.read_text(encoding="utf-8"), args.month, args.size), encoding="utf-8", newline="\n")
            README.write_text(set_readme_window(README.read_text(encoding="utf-8"), args.month), encoding="utf-8", newline="\n")
            print(f"ARCHIVE_MONTH={args.month} ARCHIVE_SIZE={args.size:,}; README window {window_label(args.month)}")
        elif args.cmd == "sizes":
            paths = [ROOT / c for c in ALLOWED_CHANGES if (ROOT / c).exists()]
            if problems := size_problems(paths):
                raise RefreshError("; ".join(problems))
            print("sizes ok")
        elif args.cmd == "guard":
            if bad := disallowed(changed_files()):
                raise RefreshError(f"changed files outside the allowlist: {bad}")
            print("guard ok")
        elif args.cmd == "report":
            old = json.loads(args.old_meta.read_text(encoding="utf-8"))
            new = json.loads(META.read_text(encoding="utf-8"))
            checks = dict(c.split("=", 1) for c in args.checks)
            sys.stdout.write(build_report(old, new, checks, args.trigger, args.size))
    except RefreshError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
