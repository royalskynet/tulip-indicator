#!/usr/bin/env python3
"""Append a daily Tulip Indicator row with fresh FRED credit-spread percentiles."""
import argparse
import csv
import datetime
import os
import re
import sys
import time
import urllib.parse
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tulip import fred, score

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
HY_SERIES = "BAMLH0A0HYM2"
IG_SERIES = "BAMLC0A0CM"
MIN_OBSERVATIONS = 756


class UpdateFailure(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Daily Tulip Indicator updater")
    parser.add_argument("--history", required=True, help="path to ti_history_v2.csv")
    parser.add_argument("--hy-csv", help="offline high-yield OAS CSV fixture")
    parser.add_argument("--ig-csv", help="offline investment-grade OAS CSV fixture")
    parser.add_argument("--today", help="override date, YYYY-MM-DD")
    return parser.parse_args(argv)


def taipei_today():
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).date()


def parse_today(value):
    if value is None:
        return taipei_today()
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise UpdateFailure(f"invalid --today {value!r}: {exc}")


def four_years_before(day):
    try:
        return day.replace(year=day.year - 4)
    except ValueError:
        return day.replace(year=day.year - 4, day=28)


def parse_series_text(text, source):
    lines = text.splitlines()
    if not lines:
        raise UpdateFailure(f"{source}: empty CSV")

    reader = csv.reader(lines)
    try:
        next(reader)
    except StopIteration:
        raise UpdateFailure(f"{source}: empty CSV")

    rows = []
    for row in reader:
        if len(row) < 2:
            continue
        day_text = row[0].strip()
        value_text = row[1].strip()
        if value_text in ("", "."):
            continue
        try:
            value = float(value_text)
        except ValueError:
            continue
        try:
            datetime.date.fromisoformat(day_text)
        except ValueError:
            continue
        rows.append((day_text, value))

    rows.sort(key=lambda item: item[0], reverse=True)
    return rows


def load_series_file(path, source):
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except UnicodeDecodeError as exc:
        raise UpdateFailure(f"{source}: cannot decode {path} as UTF-8: {exc}")
    except OSError as exc:
        raise UpdateFailure(f"{source}: cannot read {path}: {exc}")
    return parse_series_text(text, source)


def fetch_series(series_id, today):
    query = urllib.parse.urlencode({
        "id": series_id,
        "cosd": four_years_before(today).isoformat(),
    })
    url = f"{FRED_CSV_URL}?{query}"
    delays = (2, 5)
    for attempt in range(3):
        try:
            request = urllib.request.Request(url)
            with urllib.request.urlopen(request, timeout=60) as response:
                text = response.read().decode("utf-8-sig")
            return parse_series_text(text, series_id)
        except UnicodeDecodeError as exc:
            raise UpdateFailure(f"{series_id}: cannot decode FRED CSV as UTF-8: {exc}")
        except Exception as exc:
            if attempt == 2:
                raise UpdateFailure(f"{series_id}: network fetch failed: {exc}")
            time.sleep(delays[attempt])
    raise UpdateFailure(f"{series_id}: network fetch failed")


def load_series(csv_path, series_id, today, label):
    if csv_path:
        return load_series_file(csv_path, label)
    return fetch_series(series_id, today)


def load_history(path):
    if not os.path.exists(path):
        raise UpdateFailure(f"history file not found: {path}")
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or "date" not in reader.fieldnames:
                raise UpdateFailure(f"history file has no date header: {path}")
            rows = list(reader)
    except UnicodeDecodeError as exc:
        raise UpdateFailure(f"cannot decode history {path} as UTF-8: {exc}")
    except UpdateFailure:
        raise
    except (OSError, csv.Error) as exc:
        raise UpdateFailure(f"cannot parse history {path}: {exc}")
    if not rows:
        raise UpdateFailure(f"history file has no rows: {path}")
    return rows


def base_proxies(previous_row):
    proxies = {}
    for key, raw in previous_row.items():
        if not isinstance(key, str) or not re.match(r"^M\d\.", key):
            continue
        mechanism, proxy = key.split(".", 1)
        if raw in (None, ""):
            value = None
        else:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                raise UpdateFailure(f"history proxy {key} is not numeric: {raw!r}")
        proxies.setdefault(mechanism, {})[proxy] = value
    return proxies


def previous_fred_observation(note):
    note = note or ""
    match = re.search(r"FRED_obs=(\d{4}-\d{2}-\d{2})", note)
    if match:
        return match.group(1)
    match = re.search(r"\((\d{4}-\d{2}-\d{2})", note)
    if match:
        return match.group(1)
    return ""


def require_enough(rows, label):
    if len(rows) < MIN_OBSERVATIONS:
        raise UpdateFailure(f"{label}: only {len(rows)} observations, need {MIN_OBSERVATIONS}")


def update(args):
    today = parse_today(args.today)
    today_text = today.isoformat()
    history_rows = load_history(args.history)
    previous = history_rows[-1]
    proxies = base_proxies(previous)

    hy = load_series(args.hy_csv, HY_SERIES, today, "hy")
    ig = load_series(args.ig_csv, IG_SERIES, today, "ig")
    require_enough(hy, "hy")
    require_enough(ig, "ig")

    latest = hy[0][0]
    if latest != ig[0][0]:
        raise UpdateFailure(f"latest observation mismatch: hy {latest}, ig {ig[0][0]}", code=3)

    previous_obs = previous_fred_observation(previous.get("note", ""))
    if latest <= previous_obs:
        print(f"SKIP latest FRED observation {latest} is not newer than {previous_obs}")
        return 0
    if any(row.get("date") == today_text for row in history_rows):
        print(f"SKIP history already has {today_text}")
        return 0

    hy_oas = fred.percentile_high(hy, MIN_OBSERVATIONS)[1]
    hy_ig = fred.spread_percentile(hy, ig, MIN_OBSERVATIONS)[1]
    if hy_oas is None or hy_ig is None:
        raise UpdateFailure("cannot compute FRED percentiles from aligned observations")

    proxies.setdefault("M1", {})["hy_oas"] = hy_oas
    proxies.setdefault("M1", {})["hy_ig"] = hy_ig
    note = (
        f"M1.hy_oas/hy_ig 更新至 {latest}（FRED 公開 CSV）；"
        f"其餘代理沿用 {previous.get('date', '')} 列，未重新查證 | FRED_obs={latest}"
    )

    try:
        score.run(proxies, date=today_text, history=args.history, note=note)
    except (OSError, csv.Error, ValueError, KeyError) as exc:
        raise UpdateFailure(f"cannot append history {args.history}: {exc}")

    print(f"WROTE {today_text}")
    return 0


def main(argv=None):
    args = parse_args(argv)
    try:
        return update(args)
    except UpdateFailure as exc:
        print(str(exc), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
