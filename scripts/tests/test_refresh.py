"""refresh.py on synthetic inputs: no network, no git changes."""

from __future__ import annotations

import pytest

import refresh

INGEST_SNIPPET = '''WINDOW = 12
ARCHIVE_MONTH = "2026-07"
ARCHIVE_URL = f"https://policeuk-data.s3.amazonaws.com/archive/{ARCHIVE_MONTH}.zip"
ARCHIVE_SIZE = 1_733_868_300
'''


def fake_head(published: dict[str, int]):
    def head(url: str) -> int | None:
        return published.get(url.rsplit("/", 1)[1].removesuffix(".zip"))

    return head


def test_add_months_and_window():
    assert refresh.add_months("2026-11", 2) == "2027-01"
    assert refresh.add_months("2026-01", -1) == "2025-12"
    assert refresh.window_label("2026-10") == "Nov 2025 – Oct 2026"
    assert refresh.window_label("2026-12") == "Jan 2026 – Dec 2026"


def test_constants_round_trip():
    assert refresh.read_constants(INGEST_SNIPPET) == ("2026-07", 1_733_868_300)
    out = refresh.set_constants(INGEST_SNIPPET, "2026-10", 1_732_978_348)
    assert refresh.read_constants(out) == ("2026-10", 1_732_978_348)
    assert 'ARCHIVE_SIZE = 1_732_978_348' in out
    assert "{ARCHIVE_MONTH}.zip" in out  # the URL line is untouched
    assert out.count("\n") == INGEST_SNIPPET.count("\n")


def test_constants_missing_fails():
    with pytest.raises(refresh.RefreshError):
        refresh.set_constants("ARCHIVE_MONTH = '2026-07'\n", "2026-10", 1)


def test_readme_window():
    text = "latest 12 months in the archive (currently Aug 2025 – Jul 2026) |"
    assert refresh.set_readme_window(text, "2026-10") == (
        "latest 12 months in the archive (currently Nov 2025 – Oct 2026) |"
    )
    with pytest.raises(refresh.RefreshError):
        refresh.set_readme_window("no window here", "2026-10")


def test_real_files_still_match_the_patterns():
    month, size = refresh.read_constants(refresh.INGEST.read_text(encoding="utf-8"))
    assert size > 0
    assert refresh.README_WINDOW.search(refresh.README.read_text(encoding="utf-8"))
    assert refresh.month_label(month) in refresh.README.read_text(encoding="utf-8")


def test_find_newest_jumps_to_the_latest():
    head = fake_head({"2026-07": 7, "2026-08": 8, "2026-09": 9, "2026-10": 10})
    assert refresh.find_newest("2026-07", "2026-12", head) == ("2026-10", 10, True)


def test_find_newest_ignores_months_after_today():
    head = fake_head({"2026-08": 8, "2026-09": 9})
    assert refresh.find_newest("2026-07", "2026-08", head) == ("2026-08", 8, True)


def test_find_newest_nothing_new():
    head = fake_head({"2026-07": 7})
    assert refresh.find_newest("2026-07", "2026-12", head) == ("2026-07", 0, False)
    assert refresh.find_newest("2026-07", "2026-12", head, test=True) == ("2026-07", 7, False)


def test_size_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(refresh, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "public").mkdir()
    ok = tmp_path / "data" / "counts.json"
    ok.write_bytes(b"x" * 900_000)
    big_data = tmp_path / "data" / "meta.json"
    big_data.write_bytes(b"x" * 1_000_001)
    geo = tmp_path / "public" / "pfa.topo.json"
    geo.write_bytes(b"x" * 1_500_000)  # not data/: only the 5 MB limit applies (validate.py checks 1 MB)
    huge = tmp_path / "public" / "huge.json"
    huge.write_bytes(b"x" * 5_000_001)
    problems = refresh.size_problems([ok, big_data, geo, huge])
    assert len(problems) == 2
    assert "data/meta.json" in problems[0] and "1 MB" in problems[0]
    assert "public/huge.json" in problems[1] and "5 MB" in problems[1]


def test_disallowed():
    assert refresh.disallowed(["data/counts.json", "README.md", "scripts/ingest.py"]) == []
    assert refresh.disallowed(["data/raw/2026-10.zip", "app/page.tsx"]) == ["data/raw/2026-10.zip", "app/page.tsx"]


OLD = {
    "latestMonth": "2026-07",
    "missing": {"2026-01": ["greater-manchester", "northumbria"], "2026-07": ["greater-manchester", "north-yorkshire"]},
    "incomplete": {"2026-01": [{"forceId": "northumbria", "count": 2719, "medianCount": 11003.5}]},
}
NEW = {
    "latestMonth": "2026-10",
    "months": ["2026-01", "2026-10"],
    "missing": {
        "2026-01": ["greater-manchester", "northumbria"],
        "2026-10": ["greater-manchester", "kent", "dorset"],
    },
    "incomplete": {
        "2026-01": [{"forceId": "northumbria", "count": 2719, "medianCount": 11003.5}],
        "2026-10": [{"forceId": "dorset", "count": 1000, "medianCount": 4000}],
    },
}


def test_data_notes():
    notes = refresh.data_notes(OLD, NEW)
    assert notes == [
        "Incomplete (excluded): dorset 2026-10, 25% of its median month",
        "No data published: kent 2026-10",
        "No data in any month of the window: greater-manchester",
        "No missing months any more: north-yorkshire",
    ]


def test_report_marks_failures():
    body = refresh.build_report(OLD, NEW, {"validate.py": "pass", "pytest": "fail"}, "schedule", 1_732_978_348)
    assert body.startswith("## Report\n")
    assert "Aug 2025 – Jul 2026 → **Nov 2025 – Oct 2026**" in body
    assert "| pytest | fail |" in body
    assert "pytest failed" in body
    assert "1,732,978,348 bytes" in body
    for heading in ("### What changed", "### Checks", "### Skipped or failed", "### Verify"):
        assert heading in body


def test_report_not_run_is_not_a_failure():
    checks = {"pytest": "pass", "npm run build": "not run (Vercel builds the preview)"}
    body = refresh.build_report(OLD, NEW, checks, "schedule", 1_732_978_348)
    assert "| npm run build | not run (Vercel builds the preview) |" in body
    assert "npm run build failed" not in body
    assert "### Skipped or failed\n- Nothing.\n" in body
