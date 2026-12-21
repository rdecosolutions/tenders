# CLAUDE.md — Project context (auto-loaded every session)

## What this project is
The backend engine for a **Tamil Nadu-wide government tender monitoring app**.
It scrapes tntenders.gov.in (GePNIC), classifies each tender by department
and work category, stores full history in SQLite, and detects five event
types. The end goal is a filterable app with daily alerts.

## The person you're helping
Runs a digital agency; **not a developer**. Explain choices in plain
language. They want a working product, built in steady steps, verified as
you go. Do not dump large amounts of code without explaining what it does.

## Coverage (do not narrow this)
Statewide, five departments: **MAWS, RD&PR, DTP, ADW, HR&CE** (use HR&CE,
never HRNC). Source: the Proposed Flow doc, captured in
`docs/TN_Tender_App_Build_Spec.docx`.

## Current state of the code  (Phase 1 + 2 done, 09-Sep-2026)
- `engine/portal_api.py` — the live collector. Reads the portal's public
  JSON API (see below). No browser, no Playwright.
- `engine/scrape.py` — DEAD since the Dec-2026 rebuild. Kept for reference
  and for `split_org_chain` / `find_district`, which portal_api imports.
- `engine/classify.py` — dept + work-category tagging. Tuned on 311 real
  tenders: department 100%, work-category 87%. Working.
- `engine/store.py` — SQLite history + 5 event types. Two real bugs fixed
  (see below). Working.
- `engine/main.py` — scrape→classify→store runner, with detail-fetch
  gating and the five-department filter. Working.
- `*.py.orig` files are the pre-live-fix originals, kept for reference.

## The portal was rebuilt — Dec 2026 (read this first)
tntenders.gov.in is now a **single-page app with a JSON API**. The old
server-rendered URLs are gone: `FrontEndListTendersbyDate` answers "Your
session in the client area has expired". **Every listing route now demands
a CAPTCHA** — Tenders by Closing Date, Active Tenders, all of them. We do
not solve CAPTCHAs, so `engine/scrape.py` (the Playwright HTML sweep) is
DEAD. It is kept only for reference; nothing calls it.

Two routes are still public with no CAPTCHA and the engine uses only those:
  - `POST /nggepnic_home_service/home/get-home-page-active-tenders` (body
    the literal `1`) — the homepage feed: 10 newest tenders + 10 newest
    corrigenda.
  - `POST /nggepnic_home_service/home/tender-details` with
    `{"workItemId": "<id>"}` — one tender in full.
Both need a `JSESSIONID`, which `GET /home/getToken` gives anyone. No
login, no browser: plain HTTP. See `engine/portal_api.py`.

**The corrigendum feed uses a DIFFERENT id space.** Its `id` is not a
workItemId. Passing it to `tender-details` does not error — it silently
returns an unrelated tender (four checked, all came back as July 2023
tenders). Resolve it first through
`POST /home/corrigendum-view-details` with
`{"encryptedValue": id, "stringValue": corrigendumType}`, which returns the
real tender and its reference number. `fetch_rows(expect=...)` then checks
the reference matches what we asked for and discards it if not.

**What this costs us: DISCOVERY.** The old sweep could walk the whole
state (~5,000 open tenders) because the 14-day listing was open. It is not
any more. The feed shows ten at a time, so the engine cannot enumerate what
exists — it can only watch and accumulate forward. That is why polling runs
every 20 minutes: anything published while we are not looking is pushed off
the ten slots and never seen. **There is no backfill.** The database grows
from the day the new collector started.

## A run that collects nothing must FAIL
From 25-Nov to 21-Dec-2026 the engine collected nothing and **26
consecutive runs reported success**, because `main.py` printed a warning on
an empty sweep and exited 0. Kim found out when the app showed 1 open
tender. `run_api()` now exits non-zero when the feed returns no tenders,
and `audit.py` reports a `freshness` check that shouts when no new tender
has arrived in 24 hours. Never soften either one.

## Two real bugs that were fixed (do not reintroduce)
1. `store.py` used Python's `hash()` for change detection. String hashing
   is salted per process, so stored hashes never matched on the next run
   and EVERY tender raised a phantom CORRIGENDUM daily. Now sha256.
2. `upsert()` inserted every key the scraper produced, so any extra field
   crashed the INSERT with "no such column". Now filtered to real columns.
Both only ever appear across separate runs on live data, which is why the
in-process self-tests passed.

Verify the tested parts yourself anytime, offline:
`python3 engine/classify.py` and `python3 engine/store.py`.

## Ground rules
- **Be polite to the portal:** 1–2 full runs/day, throttled. Aggressive
  scraping risks CAPTCHA and IP bans.
- **Mayiladuthurai gotcha:** became a district in 2020; its tenders often
  still sit under Thanjavur/Nagapattinam circles. Keep `district` and
  `local_body` as separate fields (schema already does).
- Don't rewrite the tested modules unless there's a real bug; refine keyword
  lists as you see real data.
- Keep secrets (any email/API creds) out of git.

## If you ever change `_hash_fields`, re-hash afterwards
Stored rows carry a fingerprint computed by the OLD definition, so the next
run sees every tender as amended and fires a phantom CORRIGENDUM for each.
After any change to `_hash_fields`, run once:
```
python3 -c "import sys; sys.path.insert(0,'engine'); import store; \
            print(store.rehash_all(store.connect()))"
```

## Change detection: what counts as a change
`_hash_fields` in store.py must only contain fields THE PORTAL controls
(title, amount, closing date, status, EMD, tender fee). Do not add
`work_categories` or any other field we derive ourselves — it was in there
originally, and it meant every improvement to the keyword lists re-tagged
old tenders and fired a fake "corrected" alert for each one.

## How this is hosted (decided 09-Sep-2026)
Free, entirely on GitHub — no server:
  - **GitHub Actions** runs `engine/main.py` nightly (21:00 UTC = 02:30 IST).
  - **The repo is the database.** Actions runners are ephemeral, but change
    detection needs yesterday's state, so `engine/export.py` dumps the
    tables to sorted NDJSON in `data/`, which is committed. Each run does
    restore -> scrape -> dump -> commit. NDJSON not the .db file, because
    git diffs text cheaply and would otherwise store a fresh ~2 MB binary
    every night.
  - **GitHub Pages** serves `site/`, which is static: `site/index.html`
    loads `site/data.json` (~300 KB gzipped) and filters in the browser.
    `data.json` is BUILT by the workflow, not committed.
  - Live at **tenders.rdecosolutions.org** (CNAME -> rdecosolutions.github.io).

This is why the repo is public: Pages on a private repo needs a paid plan,
and at that price a VPS is better value. `deploy/` still holds a complete
VPS kit if that trade ever changes — the engine is identical either way.

Consequence: **no Web Push.** A static site has nowhere to send from.
Email digests from Actions are the realistic alert channel.

`app/server.py` is now only for local development. The published site is
`site/`. Change both if you change the tender card.

## Version control
This is a git repo (branch `main`). `data/` is ignored — the database is
accumulated state that lives on the server, and a laptop copy must never
overwrite it. `.env` / `config.txt` are ignored ready for Phase 4 secrets.
The `*.py.orig` files are the original handoff versions, kept deliberately
so the live-site rewrite stays inspectable.

## Decisions Kim has made
- Audience is Kim plus a few people, NOT a distributed product. So the
  mobile route is a **PWA** (installable web app + Web Push), not a native
  app — no app store, no Apple Developer fee, reuses `app/` entirely.
- Hosting comes before notifications, because push cannot fire from a
  sleeping laptop.

## Where to go next
Phases 1-3 done: engine works, `app/` is a working web front-end
(`python3 app/server.py`). `deploy/` holds a complete server kit
(systemd units, Caddy, setup.sh, guide) — Kim creates the VPS and domain
himself, then runs `deploy/setup.sh`. After that: PWA manifest + service
worker + Web Push, and an email digest.
