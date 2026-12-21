"""
Main runner — ties the engine together.

  scrape (raw rows) -> classify (dept + work tags) -> store (upsert + events)

Run:
  python3 engine/main.py                    # full statewide run, five depts
  python3 engine/main.py --all-depts        # keep every department
  python3 engine/main.py --district Thanjavur
  python3 engine/main.py --since-hours 24   # print alerts from last 24h
  python3 engine/main.py --dry-run          # scrape + classify, store nothing

HOW A RUN SPENDS ITS REQUESTS
  Walking the listing is cheap: ~47 pages for the whole state. Detail pages
  are the expensive part, so we open one ONLY when a tender is new to us or
  its closing date moved, and only for the five departments we track. A
  first run therefore costs a few hundred detail hits; every run after it
  costs a few dozen. That is what keeps us inside "polite".

This is the process a scheduler calls once a day. The app UI then reads
data/tenders.db directly (tenders + events tables) and never scrapes.
"""

from __future__ import annotations

import argparse
import json
import time
import pathlib
import re
import sys
from datetime import datetime, timedelta, timezone

from classify import DEPARTMENTS, classify, classify_department
from store import connect, recent_events, upsert

# Fields that only the detail page can fill. If we skip the detail fetch for
# a tender we already know, we must carry these forward from the stored row —
# otherwise they come back empty, the change-hash differs, and the tender
# raises a phantom CORRIGENDUM on every single run.
# Fields ONLY the detail page knows. When we skip the detail fetch these
# come back empty (or, for status, wrong), so they must be restored from
# the stored row UNCONDITIONALLY — not merely when the scraped value is
# blank.
#
# That distinction is the whole bug: the listing always reports
# status="active", which is truthy, so a fill-only-if-empty rule silently
# left it alone. A tender whose detail page showed a corrigendum flipped
# corrigendum -> active every night, the change-hash moved, and it raised a
# phantom CORRIGENDUM alert. Every night. Forever.
#
# org_chain is deliberately NOT here: the listing does supply it.
DETAIL_ONLY_FIELDS = ("est_amount_raw", "emd", "tender_fee", "eligibility",
                      "location", "pincode", "status")

# Tenders stored before we kept the description have none. Rather than
# re-fetch thousands of detail pages at once -- which would be exactly the
# hammering the portal rules warn about -- each run tops up a small batch.
# At this rate a couple of thousand fill in over a few weeks, unnoticed.
# The listing only ever shows tenders closing within 14 days, so a top-up
# only touches tenders that are still live -- about 2,600 of them lack the
# detail-page fields. At 200 a run that is 13 nights, which is too long for
# a filter to sit visibly empty, so 500. The nightly sweep already makes
# roughly 500 listing requests; this takes the total to about 1,000 over an
# hour and a half, around 11 a minute, which stays well inside polite.
BACKFILL_DETAIL_PER_RUN = 500


def _load_known(conn) -> dict[str, dict]:
    """Snapshot what we already store, keyed by tender_id."""
    cols = ("tender_id, closing_date, work_description, tender_category, "
            + ", ".join(DETAIL_ONLY_FIELDS))
    return {r["tender_id"]: dict(r)
            for r in conn.execute(f"SELECT {cols} FROM tenders")}


def run(headless: bool = True,
        district_filter: str | None = None,
        window: str = "14",
        max_pages: int = 1000,
        all_depts: bool = False,
        fetch_detail: bool = True,
        dry_run: bool = False,
        verbose: bool = True) -> dict:
    conn = connect()
    known = _load_known(conn)
    counts = {"scanned": 0, "in_scope": 0, "detail_fetched": 0, "skipped": 0,
              "NEW": 0, "CORRIGENDUM": 0, "RETENDER": 0,
              "DATE_EXTENSION": 0, "CANCELLATION": 0}

    def in_scope(raw: dict) -> bool:
        dept = classify_department(raw.get("title", ""), raw.get("org", ""),
                                   raw.get("tender_id", ""))
        return all_depts or dept in DEPARTMENTS

    topups = {"left": BACKFILL_DETAIL_PER_RUN}

    def needs_detail(raw: dict) -> bool:
        """Open the detail page only when it will tell us something new."""
        if not fetch_detail or not in_scope(raw):
            return False
        prev = known.get(raw["tender_id"])
        if prev is None:
            return True                                  # never seen it
        if (prev.get("closing_date") or "") != raw.get("closing_date", ""):
            return True                                  # dates moved
        # Bounded catch-up for rows stored before we kept the description
        # and the portal's own Works/Goods/Services classification.
        missing = (not (prev.get("work_description") or "")
                   or not (prev.get("tender_category") or ""))
        if missing and topups["left"] > 0:
            topups["left"] -= 1
            return True
        return False

    say = (lambda m: print(f"  {m}", file=sys.stderr)) if verbose else None

    notes: list[str] = []

    def say_and_keep(msg: str) -> None:
        if say:
            say(msg)
        if "INCOMPLETE" in msg or "reached the end" in msg:
            notes.append(msg)

    from scrape import scrape        # dead path; needs Playwright

    for raw in scrape(headless=headless, max_pages=max_pages, window=window,
                      needs_detail=needs_detail, progress=say_and_keep,
                      reverse=True):
        counts["scanned"] += 1

        if not in_scope(raw):
            counts["skipped"] += 1
            continue
        counts["in_scope"] += 1

        # Optional district narrowing (statewide by default).
        if district_filter:
            hay = (f"{raw.get('district','')} {raw.get('local_body','')} "
                   f"{raw.get('title','')} {raw.get('location','')}").lower()
            if district_filter.lower() not in hay:
                continue

        prev = known.get(raw["tender_id"])
        if raw.get("_detail_fetched"):
            counts["detail_fetched"] += 1
        elif prev is not None:
            raw["work_description"] = prev.get("work_description") or ""
            raw["tender_category"] = prev.get("tender_category") or ""
            # Detail was skipped this run, so nothing in the scraped row can
            # be trusted for these fields — restore all of them from what we
            # stored, or the change-hash shifts and we invent an amendment.
            for field in DETAIL_ONLY_FIELDS:
                raw[field] = prev.get(field) or ""

        tags = classify(raw.get("title", ""), raw.get("org", ""),
                        raw.get("_raw", ""), raw.get("tender_id", ""))
        raw["department"] = tags["department"]
        raw["work_categories"] = tags["work_categories"]

        if dry_run:
            continue
        for ev in upsert(conn, raw):
            counts[ev] = counts.get(ev, 0) + 1

    conn.close()
    counts["notes"] = notes
    if not dry_run:
        _record_run(counts)
    return counts


# A sweep once covered a fifth of the listing and reported success, and the
# only trace was a line in a log nobody can read without admin rights. Each
# run now leaves a row behind, so "did we actually see the whole state last
# night?" is a number audit.py can answer instead of a guess.
RUNS_NDJSON = pathlib.Path(__file__).resolve().parent.parent / "data" / "runs.ndjson"


def _record_run(counts: dict) -> None:
    walked = total = None
    complete = True
    for note in counts.get("notes", []):
        m = re.search(r"after (\d+) pages(?: of (\d+))?", note)
        if m:
            walked = int(m.group(1))
            total = int(m.group(2)) if m.group(2) else total
        m = re.search(r"stopped after (\d+) pages \((\d+)% of (\d+) pages\)", note)
        if m:
            walked, total, complete = int(m.group(1)), int(m.group(3)), False
    api_mode = counts.get("mode") == "api"
    row = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": counts.get("mode") or "sweep",
        "scanned": counts.get("scanned", 0),
        "in_scope": counts.get("in_scope", 0),
        "detail_fetched": counts.get("detail_fetched", 0),
        "pages_walked": walked,
        "pages_total": total,
        "complete": None if api_mode else complete,
        "coverage_pct": None if api_mode else (
            round(100.0 * walked / total, 1)
            if walked and total else (100.0 if complete else None)),
    }
    try:
        RUNS_NDJSON.parent.mkdir(parents=True, exist_ok=True)
        with RUNS_NDJSON.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass            # never let bookkeeping fail a scrape


# --------------------------------------------------------------------------
# The portal was rebuilt in December 2026 and the statewide listing the old
# run() walked is now behind a captcha. See engine/portal_api.py. What is
# left is a ten-slot homepage feed, so the engine changed shape: instead of
# sweeping the state once a night, it watches the feed often and accumulates.
# --------------------------------------------------------------------------

# How many stored open tenders to re-read per run, so a date change or a
# cancellation on something we already hold is noticed even if it never
# appears in the corrigendum feed. Each one is a request; at a run every
# 15 minutes, 8 a run is ~770 a day on top of the feed polls.
REFRESH_PER_RUN = 8

# A corrigendum id stays in the feed long after we have read it. Re-reading
# it every 15 minutes would be ~960 pointless requests a day, so each id is
# left alone for this long once fetched.
CORRIGENDUM_COOLDOWN_HOURS = 12

SEEN_PATH = pathlib.Path(__file__).resolve().parent.parent / "data" / "portal_seen.json"


def _load_seen() -> dict:
    try:
        return json.loads(SEEN_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_seen(seen: dict) -> None:
    # Keep it from growing without bound: ids older than a month cannot
    # still be in a feed of the ten most recent anything.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    trimmed = {k: v for k, v in seen.items() if v >= cutoff}
    try:
        SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        SEEN_PATH.write_text(json.dumps(trimmed, indent=0, sort_keys=True),
                             encoding="utf-8")
    except OSError:
        pass


def run_api(all_depts: bool = False, dry_run: bool = False,
            verbose: bool = True, refresh_count: int = REFRESH_PER_RUN) -> dict:
    """
    One poll of the public feed: read what is new, re-read what may have
    changed, store it.

    Returns counts. `fetched` being zero is a failure, not a quiet night --
    the feed always carries ten tenders, so zero means we could not read the
    portal at all. main() exits non-zero on it. The old runner printed a
    warning instead, and that is precisely how twenty-six nightly runs went
    green while the scraper was dead.
    """
    from portal_api import Portal, PortalError, fetch_rows

    say = (lambda m: print(f"  {m}", file=sys.stderr)) if verbose else (lambda m: None)
    conn = connect()
    counts = {"feed_tenders": 0, "feed_corrigenda": 0, "fetched": 0,
              "in_scope": 0, "skipped": 0, "NEW": 0, "CORRIGENDUM": 0,
              "RETENDER": 0, "DATE_EXTENSION": 0, "CANCELLATION": 0}

    held = {r["portal_id"] for r in
            conn.execute("SELECT portal_id FROM tenders WHERE portal_id<>''")
            if r["portal_id"]}
    seen = _load_seen()
    now = datetime.now(timezone.utc)
    cooldown = (now - timedelta(hours=CORRIGENDUM_COOLDOWN_HOURS)).isoformat()

    portal = Portal()
    feed = portal.feed()
    counts["feed_tenders"] = len(feed["tenders"])
    counts["feed_corrigenda"] = len(feed["corrigenda"])
    say(f"feed: {counts['feed_tenders']} tenders, "
        f"{counts['feed_corrigenda']} corrigenda")

    wanted: list[str] = []
    for t in feed["tenders"]:
        pid = t.get("id")
        if not pid or pid in held:
            continue
        # `held` only contains tenders we STORED, and we store only our five
        # departments. Every other tender in the feed was therefore fetched,
        # found out of scope, discarded -- and fetched again on the next
        # poll, forever. Measured in production: fetched=12, in_scope=2 on
        # every consecutive poll, i.e. ten wasted detail requests each time,
        # which at this cadence is thousands a day against a portal we have
        # promised to be gentle with. The cooldown below is the same one the
        # corrigenda use; `seen` was already being written for these ids and
        # simply never read.
        if seen.get(pid, "") >= cooldown:
            continue
        wanted.append(pid)
    # A corrigendum is the clearest signal the rebuilt portal gives us that
    # something has changed. Its feed id belongs to a different id space
    # though, so it has to be resolved first -- see portal_api. Read once
    # per cooldown, and remember the reference number so the tender we get
    # back can be checked against the one we asked for.
    expect: dict[str, str] = {}
    corr_for: dict[str, str] = {}
    for c in feed["corrigenda"]:
        cid = c.get("id")
        if not cid or seen.get(cid, "") >= cooldown:
            continue
        try:
            work_id, ref = portal.corrigendum_work_item(
                cid, c.get("corrigendumType") or "")
        except PortalError as exc:
            say(f"corrigendum {cid[:10]} unresolved: {exc}")
            continue
        corr_for[work_id] = cid            # cooled down only once it lands
        if work_id:
            wanted.append(work_id)
            if ref:
                expect[work_id] = ref

    # Keep what we already hold from going stale. Oldest-seen first.
    if refresh_count:
        rows = conn.execute(
            "SELECT portal_id FROM tenders "
            "WHERE portal_id<>'' AND status<>'cancelled' "
            "ORDER BY last_seen ASC LIMIT ?", (refresh_count,))
        wanted += [r["portal_id"] for r in rows if r["portal_id"]]

    ordered = list(dict.fromkeys(wanted))
    say(f"fetching {len(ordered)} details")

    stats: dict = {}
    for raw in fetch_rows(ordered, portal=portal, progress=say,
                          expect=expect, stats=stats):
        counts["fetched"] += 1
        seen[raw["portal_id"]] = now.isoformat()
        cid = corr_for.get(raw["portal_id"])
        if cid:
            # The corrigendum is only "handled" once its tender actually
            # stored. Stamping the cooldown at resolution time meant a
            # failed detail fetch silently hid the amendment for 12 hours.
            seen[cid] = now.isoformat()

        dept = classify_department(raw.get("title", ""), raw.get("org", ""),
                                   raw.get("tender_id", ""))
        if not (all_depts or dept in DEPARTMENTS):
            counts["skipped"] += 1
            continue
        counts["in_scope"] += 1

        tags = classify(raw.get("title", ""), raw.get("org", ""),
                        raw.get("_raw", ""), raw.get("tender_id", ""))
        raw["department"] = tags["department"]
        raw["work_categories"] = tags["work_categories"]

        if dry_run:
            continue
        for ev in upsert(conn, raw):
            counts[ev] = counts.get(ev, 0) + 1

    conn.close()
    counts["detail_failed"] = stats.get("failed", 0)
    # Every detail fetch failing while the feed still parses is the shape of
    # the next silent outage: feed_tenders stays at 10, nothing is stored,
    # and without this the run reports "nothing new, that is normal".
    if ordered and counts["fetched"] == 0:
        raise PortalError(
            f"all {len(ordered)} detail fetches failed — the tender-details "
            "endpoint has changed or is refusing us")
    if not dry_run:
        _save_seen(seen)
        # Deliberately NOT claiming page coverage. _record_run infers
        # complete=True / coverage_pct=100 when no notes say otherwise, and
        # those fields describe walking a paginated listing -- a thing this
        # collector no longer does. Reporting a confident 100% for a measure
        # that no longer applies is how "the one direct recall signal" ends
        # up hardcoded green.
        _record_run({"scanned": counts["fetched"],
                     "in_scope": counts["in_scope"],
                     "detail_fetched": counts["fetched"],
                     "notes": [], "mode": "api"})
    return counts


def run_loop(minutes: int, interval: int, all_depts: bool = False,
             verbose: bool = True, dry_run: bool = False) -> dict:
    """
    Poll repeatedly inside ONE job, instead of relying on a frequent cron.

    The feed holds ten slots. Measured against our own publication history --
    median 245 tenders a day across five departments, which is roughly 45%
    of the state, so ~545 statewide, concentrated in about eight working
    hours -- those ten slots refill every ~9 minutes on a normal day and
    every ~3 at peak. A tender that lands and is pushed off before we look
    is gone: there is no listing left to find it in.

    So a 20-minute cron would have quietly missed most of the state, which
    is the same silent-partial-collection failure as the old truncated
    sweep, just arriving by a different road. Polling every minute inside an
    hourly job keeps us comfortably inside even the peak refill rate, and
    avoids GitHub's scheduled-run jitter, which is minutes to tens of
    minutes and would eat a tight cron anyway.
    """
    say = (lambda m: print(m, flush=True)) if verbose else (lambda m: None)
    deadline = time.monotonic() + minutes * 60
    # Spread the refresh budget across the hour rather than every poll.
    refresh_budget = max(1, minutes // 15)
    refresh_every = (minutes * 60) / max(refresh_budget, 1)
    last_refresh = -refresh_every
    totals = {"polls": 0, "fetched": 0, "in_scope": 0, "NEW": 0,
              "CORRIGENDUM": 0, "RETENDER": 0, "DATE_EXTENSION": 0,
              "CANCELLATION": 0, "empty_feeds": 0}
    while True:
        try:
            # REFRESH_PER_RUN is an hourly budget, not a per-poll one. Spending
            # it every poll would be ~45x the intended load, and because each
            # refresh touches last_seen the "oldest first" query would just
            # re-read the same few tenders all hour.
            due = refresh_budget > 0 and (
                time.monotonic() - last_refresh >= refresh_every)
            # verbose stays ON: muting it threw away "detail failed",
            # "MISMATCH discarded" and "corrigendum unresolved" in the only
            # mode the workflow actually runs.
            c = run_api(all_depts=all_depts, verbose=verbose, dry_run=dry_run,
                        refresh_count=REFRESH_PER_RUN if due else 0)
            if due:
                last_refresh = time.monotonic()
                refresh_budget -= 1
            totals["polls"] += 1
            if c["feed_tenders"] == 0:
                totals["empty_feeds"] += 1
            for k in ("fetched", "in_scope", "NEW", "CORRIGENDUM",
                      "RETENDER", "DATE_EXTENSION", "CANCELLATION"):
                totals[k] += c.get(k, 0)
            if c["in_scope"]:
                say(f"  poll {totals['polls']}: +{c['in_scope']} in scope "
                    f"({c['NEW']} new, {c['CORRIGENDUM']} corrigendum)")
        except Exception as exc:                       # noqa: BLE001
            # One bad poll must not end the hour -- the next one is a minute
            # away and the feed will still be there.
            say(f"  poll failed: {exc}")
            totals.setdefault("errors", 0)
            totals["errors"] += 1
        if time.monotonic() + interval >= deadline:
            break
        time.sleep(interval)
    return totals


def show_alerts(since_hours: int) -> None:
    conn = connect()
    since = (datetime.now(timezone.utc) -
             timedelta(hours=since_hours)).isoformat()
    rows = recent_events(conn, since)
    if not rows:
        print(f"No events in the last {since_hours}h.")
        conn.close()
        return
    print(f"{len(rows)} event(s) in last {since_hours}h:\n")
    for r in rows:
        print(f"[{r['event_type']}] {r['department']} | "
              f"{r['district'] or '?'}/{r['local_body'] or '?'} | "
              f"{r['title'][:60]}")
        print(f"    closing: {r['closing_date']}  amt: {r['est_amount_raw']}")
        print(f"    {r['doc_link']}\n")
    conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="TN tender engine — one full run.")
    ap.add_argument("--district", default=None)
    ap.add_argument("--since-hours", type=int, default=None)
    ap.add_argument("--show", action="store_true", help="visible browser")
    ap.add_argument("--window", default="14", choices=["today", "7", "14"],
                    help="closing-date window to walk (default 14 days)")
    ap.add_argument("--max-pages", type=int, default=1000)
    ap.add_argument("--all-depts", action="store_true",
                    help="keep every department, not just the five")
    ap.add_argument("--no-detail", action="store_true",
                    help="skip detail pages (fast; money fields stay empty)")
    ap.add_argument("--dry-run", action="store_true",
                    help="scrape and classify but write nothing")
    ap.add_argument("--refresh", type=int, default=REFRESH_PER_RUN,
                    help="how many stored tenders to re-read this run")
    ap.add_argument("--loop-minutes", type=int, default=0,
                    help="keep polling for this many minutes in one run")
    ap.add_argument("--interval", type=int, default=60,
                    help="seconds between polls in loop mode")
    args = ap.parse_args()

    if args.since_hours is not None:
        show_alerts(args.since_hours)
    else:
        if args.loop_minutes:
            result = run_loop(args.loop_minutes, args.interval,
                              all_depts=args.all_depts,
                              dry_run=args.dry_run)
            print("\nLoop complete:", result)
            errors = result.get("errors", 0)
            attempts = result["polls"] + errors
            if result["polls"] == 0 or result["polls"] == result["empty_feeds"]:
                sys.exit("\nFAILED: every poll came back empty. The portal's "
                         "public API has changed or is unreachable. Probe it "
                         "with: python3 engine/portal_api.py --probe")
            # A handful of failed polls is weather. Most of them failing is a
            # broken hour that happens to contain one lucky success, and the
            # gate above would have waved it through.
            if attempts and errors > result["polls"]:
                sys.exit(f"\nFAILED: {errors} of {attempts} polls errored. "
                         "The portal is unreachable or refusing us.")
            raise SystemExit(0)
        result = run_api(all_depts=args.all_depts, dry_run=args.dry_run,
                         refresh_count=args.refresh)
        print("\nRun complete:", result)

        # A run that read nothing is a FAILURE, and must look like one.
        # The old code printed this warning and exited 0, so twenty-six
        # consecutive nightly runs reported success while the portal had
        # changed under us and not one tender was being collected. Nobody
        # was told until the app had been empty for a month.
        if result["feed_tenders"] == 0:
            sys.exit("\nFAILED: the feed returned no tenders at all. The "
                     "portal's public API has changed or is unreachable. "
                     "Probe it with: python3 engine/portal_api.py --probe")
        if result["fetched"] == 0 and result["feed_tenders"] > 0:
            print("\nNothing new this run — the feed held only tenders we "
                  "already have. That is normal between publications.")
