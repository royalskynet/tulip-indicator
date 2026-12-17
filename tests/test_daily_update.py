import csv
import datetime
import importlib.util
import io
import random
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tulip import fred, score

SCRIPT = ROOT / "scripts" / "daily_update.py"
spec = importlib.util.spec_from_file_location("daily_update", SCRIPT)
daily_update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily_update)


def write_series(path, newest, count, seed, base, width):
    rng = random.Random(seed)
    rows = []
    day = datetime.date.fromisoformat(newest)
    while len(rows) < count:
        if day.weekday() < 5:
            rows.append((day.isoformat(), base + rng.random() * width))
        day -= datetime.timedelta(days=1)
    rows.reverse()

    lines = ["observation_date,SERIES"]
    for index, (date_text, value) in enumerate(rows):
        rendered = "." if index == 5 else format(value, ".2f")
        lines.append(f"{date_text},{rendered}")
    lines.append("bad-date,not-a-float")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_history(path, date_text="2026-12-17", note="seed (2026-12-15 source)"):
    proxies = {
        "M1": {"bdc_navdisc_gate": 95.0, "hy_ig": 30.0, "hy_oas": 10.0},
        "M2": {"ai_credit_fast": 50.0},
        "M3": {"ipo_withdrawal_rate": 40.0},
        "M4": {"margin_debt_yoy": 60.0},
        "M5": {"mag7_share": 70.0},
        "M6": {"vix_term": 30.0},
        "M7": {"us_sentiment_positioning": 65.0},
    }
    with redirect_stdout(io.StringIO()):
        score.run(proxies, date=date_text, history=str(path), note=note)


def make_inputs(tmp_path, hy_latest="2026-12-18", ig_latest="2026-12-18"):
    hy = tmp_path / "hy.csv"
    ig = tmp_path / "ig.csv"
    write_series(hy, hy_latest, 760, 7, 3.0, 1.5)
    write_series(ig, ig_latest, 760, 11, 1.0, 0.5)
    return hy, ig


def run_update(history, hy, ig, today="2026-12-18"):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--history",
            str(history),
            "--hy-csv",
            str(hy),
            "--ig-csv",
            str(ig),
            "--today",
            today,
        ],
        capture_output=True,
        text=True,
    )


def test_parse_series_text_skips_bad_rows_and_sorts_descending():
    text = (
        "observation_date,SERIES\n"
        "2026-01-01,1.0\n"
        "2026-01-03,.\n"
        "2026-01-02,2.0\n"
        "not-a-date,3.0\n"
        "2026-01-04,not-a-float\n"
    )
    assert daily_update.parse_series_text(text, "fixture") == [
        ("2026-01-02", 2.0),
        ("2026-01-01", 1.0),
    ]


def test_update_appends_one_row_with_fresh_m1_and_carried_proxies(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy, ig = make_inputs(tmp_path)

    result = run_update(history, hy, ig)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "WROTE 2026-12-18"
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows) == 2
    new = rows[-1]
    assert new["date"] == "2026-12-18"
    assert "FRED_obs=2026-12-18" in new["note"]
    assert "沿用 2026-12-17 列" in new["note"]
    assert float(new["M2.ai_credit_fast"]) == 50.0

    hy_rows = daily_update.parse_series_text(hy.read_text(encoding="utf-8"), "hy")
    ig_rows = daily_update.parse_series_text(ig.read_text(encoding="utf-8"), "ig")
    assert float(new["M1.hy_oas"]) == pytest.approx(fred.percentile_high(hy_rows, 756)[1], abs=0.051)
    assert float(new["M1.hy_ig"]) == pytest.approx(fred.spread_percentile(hy_rows, ig_rows, 756)[1], abs=0.051)


def test_update_skips_when_fred_observation_is_not_newer(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history, note="seed FRED_obs=2026-12-18")
    hy, ig = make_inputs(tmp_path)

    result = run_update(history, hy, ig)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("SKIP")
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows) == 1


def test_mismatched_latest_dates_exit_3_without_writing(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy, ig = make_inputs(tmp_path, ig_latest="2026-12-17")

    result = run_update(history, hy, ig)

    assert result.returncode == 3
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows) == 1


def test_non_utf8_fixture_exits_2_without_writing(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy = tmp_path / "hy_big5.csv"
    hy.write_bytes("觀測日期,SERIES\n2026-12-18,3.5\n".encode("big5"))
    ig = tmp_path / "ig.csv"
    write_series(ig, "2026-12-18", 760, 11, 1.0, 0.5)

    result = run_update(history, hy, ig)

    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows) == 1


def test_existing_today_row_does_not_skip_input_validation(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy = tmp_path / "hy_short.csv"
    ig = tmp_path / "ig_short.csv"
    write_series(hy, "2026-12-18", 100, 7, 3.0, 1.5)
    write_series(ig, "2026-12-18", 100, 11, 1.0, 0.5)

    result = run_update(history, hy, ig, today="2026-12-17")

    assert result.returncode == 2
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows) == 1


def test_existing_today_row_skips_after_input_validation(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy, ig = make_inputs(tmp_path)

    result = run_update(history, hy, ig, today="2026-12-17")

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("SKIP")
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows) == 1

def test_non_utf8_history_exits_2_without_traceback(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy, ig = make_inputs(tmp_path)
    history.write_bytes("date,note\n2026-12-17,備註\n".encode("big5"))

    result = run_update(history, hy, ig)

    assert result.returncode == 2
    assert "Traceback" not in result.stderr


def test_non_numeric_proxy_is_validated_before_skip(tmp_path):
    history = tmp_path / "history.csv"
    write_history(history)
    hy, ig = make_inputs(tmp_path)
    rows = list(csv.DictReader(open(history, encoding="utf-8")))
    rows[-1]["M2.ai_credit_fast"] = "N/A"
    with open(history, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    result = run_update(history, hy, ig, today="2026-12-17")

    assert result.returncode == 2
    assert "not numeric" in result.stderr
    rows_after = list(csv.DictReader(open(history, encoding="utf-8")))
    assert len(rows_after) == 1


def test_fetch_series_retries_network_failures(monkeypatch):
    body = b"observation_date,S\n2026-12-18,3.5\n2026-12-17,3.4\n"

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls = []
    sleeps = []

    def flaky_urlopen(request, timeout=None):
        calls.append(timeout)
        if len(calls) < 3:
            raise OSError("timed out")
        return Response(body)

    monkeypatch.setattr(daily_update.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(daily_update.time, "sleep", sleeps.append)

    rows = daily_update.fetch_series("X", datetime.date(2026, 12, 18))

    assert rows == [("2026-12-18", 3.5), ("2026-12-17", 3.4)]
    assert calls == [60, 60, 60]
    assert sleeps == [2, 5]


def test_fetch_series_decode_failure_does_not_retry(monkeypatch):
    body = b"observation_date,S\n2026-12-18,\xff\n"

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls = []

    def invalid_utf8_urlopen(request, timeout=None):
        calls.append(timeout)
        return Response(body)

    monkeypatch.setattr(daily_update.urllib.request, "urlopen", invalid_utf8_urlopen)
    monkeypatch.setattr(daily_update.time, "sleep", lambda seconds: None)

    with pytest.raises(daily_update.UpdateFailure) as excinfo:
        daily_update.fetch_series("X", datetime.date(2026, 12, 18))

    assert excinfo.value.code == 2
    assert calls == [60]
