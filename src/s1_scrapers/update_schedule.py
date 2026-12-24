"""
FoodSight — Extraction scheduler (UC9)

Run by run_1_extraction.py right after the change check (detect_changes.py):
it reads the change report of the extraction that just ran and sets that
source's next extraction date. OSM and Google each have their own schedule.

  first extraction (the report is a baseline: nothing to compare with)
      → the default interval (DEFAULT_DAYS: OSM 7, Google 14)
        (UC9's exception flow: no change summary yet)
  every later extraction
      → calculated, with no AI (decided_by "formula"):
        1. each of the last WINDOW extractions with change figures (this one
           included) gives a change amount, -ln(1 - change share), and its
           days since the previous one
        2. speed = the change amounts added up ÷ the days added up
        3. days = -ln(1 - threshold) ÷ speed, rounded down: the days until the
           share of records out of date reaches the source's THRESHOLDS value
           (OSM 3%, Google 7%)
        4. kept between MIN_DAYS and MAX_DAYS (7 and 60)
        Records are taken to change at random at a steady speed (a Poisson
        process), the model of Cho & Garcia-Molina, "Effective Page Refresh
        Policies for Web Crawlers" (ACM TODS 28(4), 2003), whose share of a
        copy still up to date t days after a refresh is e^(-speed × t).
  Google data fetched on an OSM day (only new or changed restaurants)
      → Google's schedule does not move; only a refresh counts.

Example (OSM on 2026-12-19): 0.66% changed in 9.8 days, 2.92% in 15.9 and
0.97% in 21.0 give 0.0460 in 46.7 days, about 0.099% of records a day, so 3%
is reached after 30.9 days: every 30 days. Its reason: "On average 3.4 of the
3,417 records changed each day over the last 3 extractions. At that speed, 3% of
the records are out of date after 30.9 days." With no change figures at all (an
older report without them), the interval is kept (decided_by "kept").

When a source was extracted but its date did not move (the change check or
this scheduler failed, so there is no report to decide with), the daily
runner (run_update.py) calls move_without_report(): the interval is kept and
the next date moves on from that extraction, so the source is not extracted
again every night (a full paid refresh each time for Google).

Kept in data/state/schedule.json: per source the interval, the last
extraction, the next due date, who decided (default, formula, kept, runner;
older entries also ai and hand) and why, and the history of every decision.
Each decision is also added to its change report
(data/reports/changes_<source>_<date_time>.json, under "schedule").
"""

import json
import math
import os
from datetime import datetime, timedelta

from src.cache_saving import save_json

STATE_FILE = os.path.join("data", "state", "schedule.json")
REPORTS_DIR = os.path.join("data", "reports")
DEFAULT_DAYS = {"osm": 7, "google": 14}
MIN_DAYS, MAX_DAYS = 7, 60
# The most of a source's records that may be out of date when its next extraction comes
# (also CHANGE_THRESHOLDS in backend/app/admin/history.py, for the admin chart: change both together)
THRESHOLDS = {"osm": 0.03, "google": 0.07}
WINDOW = 3  # extractions whose change speed is averaged, the latest one included
MAX_SHARE = 0.999  # a share of 100% would have no logarithm
RUNS = {"osm": ("extraction", "extractions"), "google": ("refresh", "refreshes")}


def load_schedule(path=None):
    path = path or STATE_FILE
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _report_path(source, report):
    stamp = datetime.fromisoformat(report["extracted_at"]).strftime("%Y-%m-%d_%H%M")
    return os.path.join(REPORTS_DIR, f"changes_{source}_{stamp}.json")


def _file_counts(report):
    """{"restaurants": "9 new, 30 changed, 1 removed", ...} for the files that changed."""
    out = {}
    for info in (report.get("files") or {}).values():
        c = info.get("counts") or {}
        changed = (c.get("changed") or 0) - (
            c.get("not_counted") or 0
        )  # as counted in the share
        if c.get("new") or changed or c.get("removed"):
            out[info.get("what")] = (
                f"{c['new']} new, {changed} changed, {c['removed']} removed"
            )
    return out


def _figures(item):
    """(change amount, days) of one extraction: -ln(1 - its change share) and
    the days since the previous one; None without change figures (a first
    extraction, or a runner entry after a failed change check)."""
    share, days = item.get("change_share"), item.get("days_since")
    if share is None or not days or days <= 0:
        return None
    share = min(max(float(share), 0.0), MAX_SHARE)
    return -math.log(1 - share), float(days)


def change_speed(items):
    """(speed, extractions used): the share of records that change a day,
    from the last WINDOW of `items` (oldest first) that have change figures.
    (None, 0) when none has."""
    figures = [f for f in map(_figures, items) if f][-WINDOW:]
    if not figures:
        return None, 0
    return sum(a for a, _ in figures) / sum(d for _, d in figures), len(figures)


def decide(source, report, entry):
    """(interval_days, decided_by, reason) for an extraction after the first:
    the days until THRESHOLDS[source] of the records are out of date at the
    change speed of the last WINDOW extractions (see the text at the top)."""
    current = entry["interval_days"]
    speed, used = change_speed(entry.get("history", []) + [report])
    if speed is None:
        return current, "kept", "no change figures to calculate with: interval kept"
    threshold = THRESHOLDS[source]
    one, many = RUNS[source]
    over = f"the last {used} {many}" if used > 1 else f"the last {one}"
    what = "places" if source == "google" else "records"
    if speed == 0:
        return MAX_DAYS, "formula", f"No {what} changed over {over}. {MAX_DAYS} days is the longest interval allowed."
    exact = -math.log(1 - threshold) / speed
    days = min(max(math.floor(exact), MIN_DAYS), MAX_DAYS)
    # "On average 3.4 of the 3,417 records changed each day over the last 3 extractions.
    #  At that speed, 3% of the records are out of date after 30.9 days."
    records = report.get("records")
    if records:
        count = speed * records
        count = f"{count:.0f}" if count >= 10 else f"{count:.1f}" if count >= 0.1 else f"{count:.2f}"
        reason = f"On average {count} of the {records:,} {what} changed each day over {over}."
    else:
        reason = f"On average {speed:.3%} of the {what} changed each day over {over}."
    reason += f" At that speed, {threshold:.0%} of the {what} are out of date after {exact:.1f} days"
    if exact < MIN_DAYS:
        reason += f"; {MIN_DAYS} days is the shortest interval allowed"
    elif math.floor(exact) > MAX_DAYS:
        reason += f"; {MAX_DAYS} days is the longest interval allowed"
    return days, "formula", reason + "."


def update_schedule(source, report, state_file=None):
    """Set the source's next extraction date from this extraction's change
    report (see the text at the top). Returns the source's schedule entry, or
    None when the report does not move the schedule."""
    state_file = state_file or STATE_FILE
    schedule = load_schedule(state_file)
    entry = schedule.get(source)
    title = "OSM" if source == "osm" else "Google"

    if (
        source == "google"
        and not report.get("baseline")
        and not str(report.get("kind", "")).startswith("refresh")
    ):
        print(
            f"\nSchedule: {title}'s next date stays "
            f"{(entry or {}).get('next_due', 'unset')} (only a full refresh moves it)"
        )
        return None
    if entry and entry.get("last_extraction") == report["extracted_at"]:
        print(
            f"\nSchedule: this {title} extraction was scheduled already; next {entry['next_due']}"
        )
        return entry

    before = entry["interval_days"] if entry else None
    if report.get("baseline") or not entry:
        days, decided_by = DEFAULT_DAYS[source], "default"
        reason = f"first extraction: the default {days} days (nothing to compare with)"
        entry = {"history": (entry or {}).get("history", [])}
    else:
        days, decided_by, reason = decide(source, report, entry)

    when = datetime.fromisoformat(report["extracted_at"])
    entry.update(
        interval_days=days,
        last_extraction=report["extracted_at"],
        next_due=(when.date() + timedelta(days=days)).isoformat(),
        decided_by=decided_by,
        reason=reason,
    )
    entry["history"].append(
        {
            "extracted_at": report["extracted_at"],
            "days_since": report.get("days_since"),
            "change_share": report.get("change_share"),
            "changes": report.get("changes"),
            "records": report.get("records"),
            "files": _file_counts(report),
            "interval_before": before,
            "interval_after": days,
            "decided_by": decided_by,
            "reason": reason,
        }
    )
    schedule[source] = entry
    save_json(state_file, schedule)

    path = _report_path(source, report)
    if os.path.exists(path):
        report["schedule"] = {
            k: entry[k] for k in ("interval_days", "next_due", "decided_by", "reason")
        }
        save_json(path, report)

    change = "" if before in (None, days) else f" (was {before})"
    print(
        f"\nSchedule ({title}): every {days} days{change}, next {entry['next_due']} — {decided_by}: {reason}"
    )
    return entry


def move_without_report(source, extracted_at, state_file=None):
    """The daily runner's fallback (see the text at the top): the source was
    extracted at `extracted_at` (ISO time), but the change check or the
    scheduler failed, so its date did not move. Keeps the current interval
    (the default for a source with no schedule yet) and sets the next date
    from this extraction. Returns the source's schedule entry."""
    state_file = state_file or STATE_FILE
    schedule = load_schedule(state_file)
    entry = schedule.get(source) or {"history": []}
    before = entry.get("interval_days")
    days = before or DEFAULT_DAYS[source]
    reason = (
        "the change check or the scheduler failed after this extraction (see the day's log), "
        "so there were no change figures to decide with: the daily runner kept the interval"
    )
    when = datetime.fromisoformat(extracted_at)
    entry.update(
        interval_days=days,
        last_extraction=extracted_at,
        next_due=(when.date() + timedelta(days=days)).isoformat(),
        decided_by="runner",
        reason=reason,
    )
    entry.setdefault("history", []).append(
        {
            "extracted_at": extracted_at,
            "days_since": None,
            "change_share": None,
            "changes": None,
            "records": None,
            "files": {},
            "interval_before": before,
            "interval_after": days,
            "decided_by": "runner",
            "reason": reason,
        }
    )
    schedule[source] = entry
    save_json(state_file, schedule)
    return entry


def status_lines(state_file=None):
    """One line per source, for a quick look at the schedule."""
    schedule = load_schedule(state_file)
    lines = []
    for source in ("osm", "google"):
        entry = schedule.get(source)
        title = "OSM" if source == "osm" else "Google"
        if not entry:
            lines.append(f"{title:7} no extraction yet")
            continue
        last = entry["history"][-1]
        if last.get("decided_by") == "runner":
            share = "change check failed"
        elif last.get("change_share") is None:
            share = "first extraction"
        else:
            share = f"{last['change_share']:.1%} changed"
        lines.append(
            f"{title:7} last {entry['last_extraction'][:10]} ({share})   next {entry['next_due']}   "
            f"every {entry['interval_days']} days ({entry['decided_by']}: {entry['reason']})"
        )
    return lines


if __name__ == "__main__":
    print("\n".join(status_lines()))
