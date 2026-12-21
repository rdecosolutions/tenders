"""
The new tntenders.gov.in, read through its own JSON API.

In December 2026 the portal was rebuilt as a single-page app. The URL the
old scraper walked -- FrontEndListTendersbyDate -- now answers "Your session
in the client area has expired", and every listing route behind the new UI
(Tenders by Closing Date, Active Tenders) asks for a captcha before it will
return a single row. We do not solve captchas, so the HTML sweep in
scrape.py cannot be repaired. It is kept for reference, not used.

Two routes are still served publicly with no captcha, and this module uses
only those:

  POST /home/get-home-page-active-tenders   the homepage feed: the 10 most
                                            recent tenders and the 10 most
                                            recent corrigenda
  POST /home/tender-details                 one tender in full, given the
                                            opaque id the feed carries

Both need a JSESSIONID, which GET /home/getToken hands out to anyone who
asks. No login, no captcha, no browser: this is plain HTTP against the same
endpoints the public site calls to render its own front page.

What we gain. The API returns structured JSON -- value, EMD, every critical
date, documents with sizes, the inviting officer and address -- which is
richer and far less brittle than the HTML we used to parse, and it needs no
Chromium in CI.

What we lose, and it is the real cost: DISCOVERY. The old sweep could walk
the whole state, roughly 5,000 open tenders, because the 14-day listing was
open. That listing is now gated. The homepage feed shows ten at a time, so
the engine can no longer enumerate what exists -- it can only watch what is
published and accumulate forward. Everything about the polling design below
follows from that one constraint.
"""

from __future__ import annotations

import http.cookiejar
import json
import time
import urllib.error
import urllib.request

from scrape import _money, find_district, split_org_chain

ORIGIN = "https://tntenders.gov.in"
BASE = f"{ORIGIN}/nggepnic_home_service"

# The old scraper's rule was 1-2 full runs a day because each one meant ~500
# rendered pages. One feed poll is a single small JSON response, so the same
# politeness budget buys far more frequent checking. Still throttled: these
# are the endpoints the portal's own front page calls, and we should not be
# a heavier visitor than a person reading it.
THROTTLE_SECONDS = 1.5

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class PortalError(RuntimeError):
    pass


class Portal:
    """One session against the public API. Create it, use it, drop it."""

    def __init__(self, throttle: float = THROTTLE_SECONDS):
        self.throttle = throttle
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar))
        self._last_call = 0.0
        self._open_session()

    # ---------------------------------------------------------- plumbing

    def _open_session(self) -> None:
        """
        Every endpoint 500s without a JSESSIONID, and getToken is what sets
        one. It answers the plain text "Server is up"; the cookie is the
        point, not the body.
        """
        self._call("/home/getToken", method="GET", raw=True)
        if not any(c.name == "JSESSIONID" for c in self._jar):
            raise PortalError("portal did not issue a session cookie")

    def _call(self, path: str, payload=None, method: str = "POST",
              raw: bool = False, attempts: int = 3):
        wait = self.throttle - (time.monotonic() - self._last_call)
        if wait > 0:
            time.sleep(wait)

        headers = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/",
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = payload if isinstance(payload, bytes) \
                else json.dumps(payload).encode()

        last = None
        for attempt in range(1, attempts + 1):
            try:
                req = urllib.request.Request(BASE + path, data=data,
                                             headers=headers, method=method)
                with self._opener.open(req, timeout=40) as r:
                    body = r.read().decode("utf-8", "replace")
                self._last_call = time.monotonic()
                if raw:
                    return body
                try:
                    return json.loads(body)
                except json.JSONDecodeError as exc:
                    raise PortalError(
                        f"{path} returned non-JSON: {body[:120]}") from exc
            except urllib.error.HTTPError as exc:
                # HTTPError subclasses URLError, so the catch below would
                # have swallowed it and retried EVERY non-2xx three times.
                # Retrying a 403 or 429 is exactly how being throttled turns
                # into being banned, and this project only works for as long
                # as the portal tolerates us.
                if exc.code in (408, 429) or exc.code >= 500:
                    last = exc
                    time.sleep(self.throttle * 2 * attempt)
                    continue
                self._last_call = time.monotonic()
                raise PortalError(f"{path} returned HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
                time.sleep(self.throttle * 2 * attempt)
        self._last_call = time.monotonic()
        raise PortalError(f"{path} failed after {attempts} attempts: {last}")

    # ------------------------------------------------------------- reads

    def feed(self) -> dict:
        """
        The homepage feed. Body is the literal `1`, which is what the site
        itself posts.

        Returns {"tenders": [...], "corrigenda": [...]}, each entry carrying
        the opaque `id` that tender_detail() needs. That id is stable across
        sessions -- checked by reading one in a fresh session with a new
        cookie -- so it is safe to store and re-fetch later.
        """
        d = self._call("/home/get-home-page-active-tenders", b"1")
        return {
            "tenders": (d.get("latestTenders") or {}).get(
                "latestTendersList") or [],
            "corrigenda": (d.get("latestCorregendum") or {}).get(
                "latestCorregendumList") or [],
        }

    def tender_detail(self, work_item_id: str) -> dict:
        return self._call("/home/tender-details", {"workItemId": work_item_id})

    def corrigendum_work_item(self, corr_id: str, corr_type: str) -> tuple:
        """
        Resolve a corrigendum feed entry to the tender it amends.

        The corrigendum feed's `id` is NOT a workItemId -- it belongs to a
        different id space. Passing it to tender-details does not error: it
        quietly returns an unrelated tender. Every one of the four checked
        came back as a different July 2023 tender while the feed entry was
        for January 2027, and the only reason it was caught is that the
        dates were absurd. Had they been plausible we would have published
        wrong tenders under real reference numbers.

        The right call is corrigendum-view-details, which returns the real
        tender, its id, and its reference number so the result can be
        verified against what the feed said.
        """
        d = self._call("/home/corrigendum-view-details",
                       {"encryptedValue": corr_id, "stringValue": corr_type})
        dto = d.get("tenderDetailListDTO") or {}
        return dto.get("id") or "", (dto.get("tenderRefNo") or "").strip()


# --------------------------------------------------------------- mapping

def _cash(raw) -> str:
    """
    Normalise a money field the way the HTML scraper did.

    Two separate hazards. The API returns the literal string "NA" when a
    value is not published, and _money() maps that to "" -- without it the
    card renders "\u20b9NA" and, worse, suppresses the EMD-derived estimate
    that exists to cover exactly those tenders. And these fields are not
    reliably typed: _money() itself calls .replace() on its argument, so a
    numeric one raises AttributeError, which inside store._parse_amount
    becomes a TypeError that aborts the whole poll. Coerce, then clean.
    """
    return _money("" if raw is None else str(raw))


def _docs(detail_other: dict) -> str:
    """Documents as "name|KB;name|KB", the shape store.py already holds."""
    out, seen = [], set()
    for key in ("nitDocuments", "workItemDocuments"):
        for d in detail_other.get(key) or []:
            name = (d.get("documentName") or "").strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            try:
                kb = float(d.get("docSize") or 0)
            except (TypeError, ValueError):
                kb = 0.0
            out.append(f"{name}|{kb:.0f}")
    return ";".join(out[:12])


def _status(detail: dict) -> str:
    """
    The old listing had no status column either; 'active' was assumed and a
    corrigendum was inferred from the detail page. Same rule here, read from
    the corrigendum array the API gives us directly.
    """
    other = detail.get("tenderOtherInfo") or {}
    return "corrigendum" if (other.get("tenderCorrigendums") or []) else "active"


def to_row(detail: dict, portal_id: str) -> dict:
    """
    Turn one tender-details response into the row shape store.py expects.

    Deliberately maps onto the EXISTING schema rather than inventing a new
    one. classify.py, store.py, export.py and the site are all tested and
    working; the portal changed, our side of the contract did not have to.
    """
    td = detail.get("tenderDetails") or {}
    other = detail.get("tenderOtherInfo") or {}
    # A reply carrying tenderDetails but no tenderOtherInfo used to yield a
    # perfectly plausible row with blank value, EMD, fee and closing date --
    # and store.upsert writes those unconditionally, so one degraded response
    # WIPED a good tender, fired a CORRIGENDUM saying the value and deadline
    # had been withdrawn, then fired another restoring them on the next poll.
    # At a poll a minute that is a push notification a minute. Refuse it.
    if td and not other:
        raise PortalError(
            f"detail for {td.get('tenderId') or '?'} had no tenderOtherInfo "
            "— refusing to overwrite a stored tender with blanks")
    basic = other.get("tenderBasicDetails") or {}
    work = other.get("tenderWorkItemDetails") or {}
    dates = other.get("tenderCriticalDates") or {}
    fee = other.get("tenderFeeDetails") or {}
    emd = other.get("emdfeeDetails") or {}

    chain = td.get("orgChain") or ""
    org, circle, local_body = split_org_chain(chain)
    title = td.get("tenderTitle") or ""
    description = work.get("workDescription") or ""

    return {
        "tender_id": td.get("tenderId") or "",
        "portal_id": portal_id,
        "ref_number": td.get("tenderRefNo") or "",
        "title": title,
        "org": org,
        "org_chain": chain,
        "circle": circle,
        "local_body": local_body,
        "district": find_district(chain, local_body, title, description,
                                  work.get("location") or ""),
        "work_description": description,
        "tender_category": basic.get("tenderCategory") or "",
        "tender_type": basic.get("tenderType") or "",
        "tenderer_class": work.get("tenderClass") or "",
        "product_category": work.get("productCategory") or "",
        "sub_category": work.get("productSubCategory") or "",
        "period_of_work": str(work.get("periodOfWork") or ""),
        "bid_validity": str(work.get("bidValidity") or ""),
        "location": work.get("location") or "",
        "pincode": str(work.get("pincode") or ""),
        # Through _money(), exactly as the HTML scraper did. The API hands
        # back the literal string "NA" for an unpublished value, and without
        # this it reaches the card as a truthy string and renders "\u20b9NA"
        # -- which also suppresses the EMD-derived estimate that exists to
        # cover precisely those tenders. _money() also coerces: these fields
        # are not reliably typed, and a numeric one raises TypeError inside
        # store._parse_amount and aborts the whole poll mid-hour.
        "est_amount_raw": _cash(work.get("tenderValue")),
        "emd": _cash(emd.get("emdAmount")),
        "tender_fee": _cash(fee.get("totalTenderFee")
                            or fee.get("tenderFee")),
        "eligibility": work.get("preQualDetails") or "",
        "published_date": dates.get("publishDate") or "",
        "bid_start": dates.get("bidSubStartDate") or "",
        "closing_date": dates.get("bidSubEndDate") or "",
        "opening_date": dates.get("bidOpeningDate") or "",
        "documents": _docs(other),
        "status": _status(detail),
        # The SPA has no shareable per-tender URL -- it posts an id into a
        # client-side route -- so, as before, we store the portal root and
        # rely on tender_id, which is what a person searches on.
        "doc_link": ORIGIN,
        "apply_link": ORIGIN,
        "_detail_fetched": True,
        # The scraper also fed product/sub category and location to the
        # classifier; dropping them here quietly lowered work-tag recall.
        "_raw": " | ".join(x for x in (
            title, description, chain, work.get("productCategory"),
            work.get("productSubCategory"), work.get("location")) if x),
    }


# ------------------------------------------------------------ the sweep

def fetch_rows(ids, portal=None, progress=None, expect=None,
                stats=None):
    """
    Yield a row for each portal id given, skipping any that fail.

    Deliberately dumb: WHICH ids are worth a request is a judgement about
    cost and staleness, and that belongs in main.py where the database is,
    not in the client.
    """
    say = progress or (lambda m: None)
    p = portal or Portal()
    done, failed = 0, 0
    for pid in ids:
        try:
            detail = p.tender_detail(pid)
        except PortalError as exc:
            failed += 1
            say(f"detail {pid[:10]} failed: {exc}")
            continue
        row = to_row(detail, pid)
        if not row["tender_id"]:
            failed += 1
            say(f"detail {pid[:10]} carried no tender id")
            continue
        # Refuse anything that is not what we asked for. The corrigendum id
        # mix-up above returned a valid-looking tender for the wrong id, so
        # "it parsed" is not evidence that it is right.
        want = (expect or {}).get(pid)
        if want and want != (row["ref_number"] or "").strip():
            failed += 1
            say(f"MISMATCH for {pid[:10]}: asked for ref {want!r}, "
                f"portal returned {row['ref_number']!r} — discarded")
            continue
        done += 1
        if stats is not None:
            stats.setdefault("succeeded", set()).add(pid)
        yield row
    say(f"details fetched: {done} ok, {failed} failed")
    if stats is not None:
        stats["ok"], stats["failed"] = done, failed


if __name__ == "__main__":
    import sys

    p = Portal()
    f = p.feed()
    print(f"feed: {len(f['tenders'])} tenders, {len(f['corrigenda'])} corrigenda")
    for t in f["tenders"][:5]:
        print(f"  {t.get('closingDate','?'):24} {t.get('tenderTitle','')[:66]}")
    if f["tenders"]:
        row = to_row(p.tender_detail(f["tenders"][0]["id"]), f["tenders"][0]["id"])
        print("\nfirst tender in full:")
        for k in ("tender_id", "org_chain", "district", "local_body",
                  "est_amount_raw", "emd", "tender_fee", "closing_date",
                  "tender_category", "documents"):
            print(f"  {k:18} {str(row.get(k))[:72]}")
    if "--probe" in sys.argv:
        print("\nAPI reachable, session established, mapping works.")
