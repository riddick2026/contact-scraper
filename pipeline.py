"""Scan pipeline: Stage 1 discovery -> Stage 2 deep dive -> queue routing.

A scan runs in a background thread of the app server, so it keeps going if the browser tab is
closed. Progress lives in the database: Stage 1 saves every discovered business as a 'Pending'
record, and Stage 2 saves each record as soon as its deep dive finishes. A scan interrupted by a
restart (or cancelled) can be resumed: it simply picks up the records still 'Pending'.
"""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

import checks
import db
import discovery
import enrich
import evidence
import routing
from scraper import INSURANCE_UNKNOWN, ScrapeResult, crawl_site


@dataclass
class ScanParams:
    trades: list[str]
    state: str = "WA"
    custom_trades: list[str] = field(default_factory=list)
    area_presets: list[str] = field(default_factory=list)
    custom_areas: str = ""
    critical: list[str] = field(default_factory=lambda: list(routing.DEFAULT_CRITICAL))
    max_new: int = 100          # cap on new businesses added per scan
    workers: int = 6            # sites crawled at once
    max_pages: int = 6          # pages crawled per site
    brave_key: str = ""         # optional; not saved with the run

    def describe(self) -> dict:
        d = asdict(self)
        d.pop("brave_key")
        return d


@dataclass
class RunState:
    run_id: int
    stage: str = "Starting"
    total: int = 0
    done: int = 0
    primary: int = 0
    secondary: int = 0
    lines: list[str] = field(default_factory=list)
    unflushed: list[str] = field(default_factory=list)
    last_flush: float = field(default_factory=time.monotonic)
    cancel: threading.Event = field(default_factory=threading.Event)
    finished: bool = False


_RUNS: dict[int, RunState] = {}
_LOCK = threading.Lock()


def active_run() -> RunState | None:
    with _LOCK:
        return next((s for s in _RUNS.values() if not s.finished), None)


def get_state(run_id: int) -> RunState | None:
    with _LOCK:
        return _RUNS.get(run_id)


def reconcile(cfg: db.DbConfig) -> None:
    """Mark runs left 'Running' by a previous server process as Interrupted (resumable)."""
    with _LOCK:
        alive = {i for i, s in _RUNS.items() if not s.finished}
    db.mark_interrupted(cfg, alive)


def start(cfg: db.DbConfig, params: ScanParams, user: str | None) -> int:
    if active_run():
        raise RuntimeError("A scan is already running; wait for it to finish or cancel it.")
    trades = params.trades + params.custom_trades
    run_id = db.create_run(cfg, StartedBy=user, Trades=", ".join(trades),
                           Areas=f"{discovery.STATES.get(params.state, params.state)}: " + ", ".join(
                               [a.strip() for a in params.area_presets] + ([params.custom_areas] if params.custom_areas else [])),
                           CriticalFields=", ".join(params.critical), Params=json.dumps(params.describe()),
                           Status="Running")
    _launch(cfg, run_id, params, discover=True)
    return run_id


def resume(cfg: db.DbConfig, run_id: int, params: ScanParams) -> None:
    if active_run():
        raise RuntimeError("A scan is already running.")
    db.update_run(cfg, run_id, Status="Running", FinishedAt=None, log=_stamp("Resumed"))
    _launch(cfg, run_id, params, discover=False)


def cancel(run_id: int) -> None:
    state = get_state(run_id)
    if state:
        state.cancel.set()


def _launch(cfg, run_id, params, discover):
    state = RunState(run_id)
    with _LOCK:
        _RUNS[run_id] = state
    threading.Thread(target=_run, args=(cfg, run_id, params, state, discover), daemon=True,
                     name=f"scan-{run_id}").start()


def _stamp(msg: str) -> str:
    return f"{datetime.now(timezone.utc):%H:%M:%S} {msg}\n"


def _log(cfg, state: RunState, msg: str, force: bool = False) -> None:
    line = _stamp(msg)
    with _LOCK:
        state.lines.append(line.rstrip())
        state.unflushed.append(line)
        due = force or len(state.unflushed) >= 25 or time.monotonic() - state.last_flush > 5
        text = "".join(state.unflushed) if due else ""
        if due:
            state.unflushed.clear()
            state.last_flush = time.monotonic()
    if text:
        try:
            db.update_run(cfg, state.run_id, log=text)
        except Exception:  # noqa: BLE001 - logging must never stop the scan
            pass


# --------------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------------- #

def _run(cfg, run_id: int, params: ScanParams, state: RunState, discover: bool) -> None:
    try:
        db.set_setting(cfg, db.CRITICAL_SETTING, params.critical)
        if discover:
            state.stage = "Stage 1: discovery"
            trades = [discovery.TRADES[t] for t in params.trades] + [discovery.custom_trade(t)
                                                                      for t in params.custom_trades]
            area = discovery.build_area_filter(params.area_presets, params.custom_areas, params.state)
            plan = "; ".join(f"{t.label}: {', '.join(discovery.sources_for(params.state, t))}" for t in trades)
            _log(cfg, state, f"Stage 1: {discovery.STATES[params.state]}, {', '.join(area.labels)} ({plan})",
                 force=True)
            # Each batch is saved as soon as it's found, so an interrupted Stage 1 keeps what it found
            # (resume then deep-dives it).
            totals = {"new": 0, "matched": 0, "fresh": 0}

            def save_batch(batch: list) -> None:
                room = max(0, params.max_new - totals["new"])
                try:
                    new, matched, fresh = db.merge_discovered(cfg, run_id, batch, limit=room)
                except db.DbError as exc:
                    _log(cfg, state, f"Stage 1: couldn't save {len(batch)} businesses yet ({exc}); "
                                     "they'll be saved at the end of Stage 1")
                    return
                totals["new"] += new
                totals["matched"] += matched
                totals["fresh"] += fresh
                state.stage = f"Stage 1: discovery ({totals['new'] + totals['matched']} saved so far)"
                _log(cfg, state, f"Stage 1: saved {totals['new']} new businesses so far "
                                 f"({totals['matched']} already in the database)")
                db.update_run(cfg, run_id, NewRecords=totals["new"])

            items = discovery.discover(params.state, trades, area, search=enrich.WebSearch(params.brave_key),
                                       web_limit=params.max_new, log=lambda m: _log(cfg, state, m),
                                       on_found=save_batch, cancel=state.cancel)
            _log(cfg, state, f"Stage 1: discovered {len(items)} unique businesses (duplicates across trades/areas merged)")
            save_batch(items)  # catches anything a failed batch missed; already-saved ones aren't counted again
            new, matched, fresh = totals["new"], totals["matched"], totals["fresh"]
            skipped = max(0, len(items) - matched - new)
            _log(cfg, state, f"Stage 1: {new} new records added, {matched} already in the database (gaps filled"
                             + (f"; {fresh} deep-dived in the last {db.REDIVE_AFTER_DAYS} days, not crawled again"
                                if fresh else "") + ")"
                             + (f", {skipped} not added (limit of {params.max_new} new per scan)" if skipped else ""),
                 force=True)
            db.update_run(cfg, run_id, Discovered=len(items), NewRecords=new)

        records = db.pending_records(cfg, run_id)
        state.stage, state.total = "Stage 2: deep dive", len(records)
        _log(cfg, state, f"Stage 2: deep diving {len(records)} records ({params.workers} at a time, "
                         f"up to {params.max_pages} pages per site)", force=True)
        search = enrich.WebSearch(params.brave_key)
        with ThreadPoolExecutor(max_workers=params.workers) as pool:
            futures = {pool.submit(deep_dive, r, search, params.critical, params.max_pages, state.cancel): r
                       for r in records}
            for fut in as_completed(futures):
                rec = futures[fut]
                if fut.cancelled():
                    continue  # never started: stays Pending for a later resume
                try:
                    fields, note = fut.result()
                except Exception as exc:  # noqa: BLE001 - one bad record never stops the batch
                    fields = {"EnrichmentStatus": "Failed", "ScrapeStatus": f"Deep dive error: {type(exc).__name__}",
                              **routing.route(rec, params.critical)}
                    note = f"error ({type(exc).__name__})"
                if fields.get("EnrichmentStatus") == "Cancelled":
                    continue  # left Pending for a later resume
                try:
                    db.save_enrichment(cfg, rec["Id"], fields)
                    # Shared-website/email checks need the whole table, so routing is finished here
                    routed = db.reroute(cfg, [rec["Id"]], params.critical)
                    if not rec.get("QueueLocked"):
                        fields["Queue"] = routing.PRIMARY if routed["Primary"] else routing.SECONDARY
                except Exception as exc:  # noqa: BLE001
                    note = f"couldn't save ({exc})"
                state.done += 1
                queue = fields.get("Queue", rec.get("Queue"))
                if queue == routing.PRIMARY:
                    state.primary += 1
                else:
                    state.secondary += 1
                _log(cfg, state, f"[{state.done}/{state.total}] {rec['VendorName']}: {note} -> {queue}"
                                 + (f" {fields['MissingFields']}" if fields.get("MissingFields") else ""))
                if state.cancel.is_set():
                    for f in futures:
                        f.cancel()

        counts = db.run_counts(cfg, run_id)
        status = "Cancelled" if state.cancel.is_set() else "Completed"
        left = counts["total"] - counts["done"]
        _log(cfg, state, f"{status}: {state.done} records deep-dived this run"
                         + (f", {left} still pending (resume to finish)" if left else "")
                         + f". This scan's {counts['total']} businesses: {counts['primary']} in Primary, "
                           f"{counts['secondary']} in Secondary", force=True)
        db.update_run(cfg, run_id, Status=status, FinishedAt=datetime.now(timezone.utc).replace(tzinfo=None),
                      Enriched=counts["done"], PrimaryCount=counts["primary"], SecondaryCount=counts["secondary"])
    except Exception as exc:  # noqa: BLE001
        _log(cfg, state, f"Scan failed: {exc}\n{traceback.format_exc()[-1500:]}", force=True)
        try:
            db.update_run(cfg, run_id, Status="Failed", FinishedAt=datetime.now(timezone.utc).replace(tzinfo=None))
        except Exception:  # noqa: BLE001
            pass
    finally:
        state.stage = "Finished"
        state.finished = True


# --------------------------------------------------------------------------- #
# Stage 2 for one record
# --------------------------------------------------------------------------- #

def _gap(value) -> bool:
    return not routing._filled(value)


def _state(rec: dict) -> str:
    state = rec.get("State") or ""
    return state if state in discovery.STATES else discovery.STATE_ABBR.get(state, "WA")


def _location(rec: dict) -> str:
    abbr = _state(rec)
    place = rec.get("City") or " ".join(discovery.search_places_for(abbr, rec.get("Region"))[:3])
    return f"{place} {abbr}".strip()


def _registry_link(rec: dict) -> str | None:
    return discovery.source_link(rec.get("LicenseNumber"), _state(rec))


def _trusted_phones(rec: dict) -> set[str]:
    """The record's phone numbers, unless they were themselves read off a website (that would prove nothing)."""
    src = evidence.load_sources(rec.get("FieldSources")).get("Phone")
    if src and src not in (evidence.HAND_ENTERED, _registry_link(rec)):
        return set()
    return evidence.phone_digits(rec.get("Phone"))


def _from_site(result: ScrapeResult, rec: dict, site: str) -> tuple[dict, dict]:
    """({column: value}, {column: page that shows it}) stated on a site already proven to be the vendor's."""
    abbr = _state(rec)
    names = enrich.clean_names(sorted(result.names), rec.get("VendorName") or "")[:4]
    emails = sorted(e for e in result.emails if evidence.email_belongs(e, site))
    phone = discovery.main_phone([p for p in sorted(result.phones) if checks.phone_is_valid(p)], result.text, abbr)
    in_state = re.compile(rf"\b(?:{abbr}|{discovery.STATES[abbr]})\.?,?\s+\d{{5}}")
    addresses = [a for a in result.addresses if in_state.search(a)]
    insurance = result.insurance_summary()
    values = {
        "ContactName": ", ".join(names), "Email": ", ".join(emails), "Phone": phone or "",
        "Address": addresses[0] if len(addresses) == 1 else "",  # several: can't tell which is the vendor's
        "ServiceArea": next(iter(result.service_areas), ""),
        "InsuranceOrBond": "" if insurance == INSURANCE_UNKNOWN else insurance,
    }
    first = {"ContactName": names[:1], "Email": emails[:1], "Phone": [phone], "InsuranceOrBond": ["insurance"]}
    home = result.pages_scraped[0] if result.pages_scraped else site
    pages = {c: result.sources.get((first.get(c) or [v])[0] if first.get(c) else v, home) for c, v in values.items() if v}
    return {c: v for c, v in values.items() if v}, pages


def _compact(text: str, state: str) -> str:
    """Letters and digits only, without company suffixes or the state ("Atlas Roofing WA LLC" -> atlasroofing)."""
    low = re.sub(r"\b(llc|inc|co|company|corp|the)\b", " ", str(text or "").lower().replace("&", " and "))
    low = re.sub(rf"\b({state.lower()}|{discovery.STATES.get(state, '').lower()})\b", " ", low)
    return re.sub(r"[^a-z0-9]", "", low)


def _domain_label(host: str, state: str) -> str:
    """The name part of a domain, without a trailing suffix or state (bowersplumbingllc.com -> bowersplumbing)."""
    label = re.sub(r"[^a-z0-9]", "", enrich._registered_domain(host).split(".")[0])
    return re.sub(rf"(llc|inc|co|corp|{state.lower()})$", "", label)


def _names_itself(site: str, rec: dict, site_phones=(), text: str = "") -> str | None:
    """Proof for a vendor with no official phone or license to compare with. One of:
    - the site's domain is the business's name, and the site shows a local phone number;
    - the domain is most of the name (or the name plus a word), the site states the full name and
      shows a local phone number;
    - the site's own name is the business's name and it says it does this trade in this area.
    Directories never pass."""
    state = _state(rec)
    name = rec.get("VendorName") or ""
    host = urlparse(site if "//" in site else f"//{site}").hostname or ""
    if not host or enrich._is_directory(site, ""):
        return None
    label, key = _domain_label(host, state), _compact(name, state)
    local = any(d[:3] in discovery.STATE_AREA_CODES.get(state, set()) for d in evidence.phone_digits(",".join(site_phones)))
    if local and len(key) >= 6 and label == key:
        return f"The site's domain ({host}) is the business's name and the site shows a local phone number"
    shorter = min(len(label), len(key))
    if (local and shorter >= 10 and (key.startswith(label) or label.startswith(key))
            and evidence.full_name_in_text(name, text)):
        return f"The site's domain ({host}) matches the business's name, and the site states the full name and a local phone number"
    found = discovery.confirm_site(site, rec.get("VendorType"), state)
    if found and _compact(found.name, state) == key:
        return "The site states this business name, trade and area"
    return None


def _search_site(rec: dict, search: enrich.WebSearch, trusted: set[str], max_pages: int,
                 skip_domain: str | None = None) -> tuple[str, str, str, ScrapeResult | None, list[str]]:
    """Find a site that proves it's the vendor's: (url, source label, proof, crawl of it, rejected sites)."""
    phone = next(iter(sorted(trusted)), "")
    phone = f"{phone[:3]}-{phone[3:6]}-{phone[6:]}" if phone else ""

    def proof(res: ScrapeResult) -> str | None:
        if skip_domain and db._domain(res.pages_scraped[0]) == skip_domain:
            return None
        why = evidence.website_proof(rec, res.text, res.phones, trusted)
        if why or not res.pages_scraped:
            return why
        return _names_itself(res.pages_scraped[0], rec, res.phones, res.text)

    url, source, why, rejected = enrich.find_website(search, rec.get("VendorName") or "", _location(rec), proof,
                                                     phone=phone, crawl=crawl_site)
    result = crawl_site(url, max_pages) if url else None
    if result is not None and not result.status.startswith("OK"):
        return "", enrich.SRC_NONE, "", None, rejected + [f"{url} (didn't load)"]
    return url, source, why, result, rejected


def _finish(rec: dict, fields: dict, critical: list[str]) -> dict:
    """Check the email(s) the record will have, then route it."""
    merged = {**rec, **fields}
    if _gap(merged.get("Email")):
        fields.update(EmailStatus=None, EmailCheckedAt=None)
    else:
        fields["EmailStatus"] = checks.check_emails(merged["Email"])
        fields["EmailCheckedAt"] = datetime.now(timezone.utc).replace(tzinfo=None)
    fields.update(routing.route({**rec, **fields}, critical))
    fields["EnrichmentStatus"] = "Done"
    return fields


def is_unproven(rec: dict) -> bool:
    """A website chosen by search in an older version, saved without any proof of who owns it."""
    return (not _gap(rec.get("Website")) and _gap(rec.get("WebsiteEvidence"))
            and rec.get("WebsiteSource") not in (enrich.SRC_PROVIDED, SRC_WEB_DISCOVERY))


def deep_dive(rec: dict, search: enrich.WebSearch, critical: list[str], max_pages: int,
              cancel: threading.Event | None = None) -> tuple[dict, str]:
    """({column: value} to save, short note).

    Fills only empty fields, and only with what a proven site states. A record whose website was
    saved without proof is re-verified first, which can replace values taken from a wrong site.
    """
    if cancel is not None and cancel.is_set():
        return {"EnrichmentStatus": "Cancelled"}, "cancelled"
    if is_unproven(rec):
        registry = None
        if rec.get("LicenseNumber"):
            found, failed = discovery.registry_lookup([(rec["LicenseNumber"], _state(rec))], log=lambda m: None)
            registry = None if rec["LicenseNumber"] in failed else found.get(rec["LicenseNumber"])
        check = recheck(rec, registry, search, critical, max_pages)
        return check.fields, "; ".join(check.reasons + check.review) or "re-verified"

    fields: dict = {}
    notes: list[str] = []
    sources = evidence.load_sources(rec.get("FieldSources"))
    result = None
    site = None if _gap(rec.get("Website")) else rec["Website"]
    if site:
        result = crawl_site(site, max_pages)
    elif rec.get("VendorName"):
        url, source, why, result, rejected = _search_site(rec, search, _trusted_phones(rec), max_pages)
        fields["WebsiteSource"] = source
        if url:
            site = url
            fields.update(Website=url, WebsiteDomain=db._domain(url), WebsiteEvidence=why)
            sources["Website"] = url
            notes.append(f"website found ({why[0].lower() + why[1:]})")
        elif source == enrich.SRC_FAILED:
            notes.append("search failed (try again later)")
        else:
            notes.append("no website proven to be theirs" + (f" (rejected {', '.join(rejected[:3])})" if rejected else ""))

    if result is not None and result.status.startswith("OK"):
        values, pages = _from_site(result, rec, site)
        filled = [c for c in values if _gap(rec.get(c))]
        fields.update({c: values[c] for c in filled})
        sources.update({c: pages[c] for c in filled})
        if not rec.get("VendorType") and (vtype := enrich.vendor_type(rec.get("VendorName"))):
            fields["VendorType"] = vtype
        fields["PagesScraped"] = " | ".join(result.pages_scraped)
        if filled:
            notes.append("filled " + ", ".join(c.replace("ContactName", "contact").replace("InsuranceOrBond", "insurance")
                                               .lower() for c in filled))
        elif rec.get("Website"):
            notes.append("nothing new on site")
        fields["ScrapeStatus"] = f"Deep dive: {len(result.pages_scraped)} pages" + (
            "" if result.status == "OK" else f" ({result.status})")
    elif result is not None:
        notes.append(f"website unreachable ({result.status})")
        fields["ScrapeStatus"] = result.status
    else:
        fields["ScrapeStatus"] = (notes[0][:1].upper() + notes[0][1:])[:500] if notes else "No website found"
    fields["FieldSources"] = evidence.dump_sources(sources)
    return _finish(rec, fields, critical), "; ".join(notes) or "done"


# --------------------------------------------------------------------------- #
# Re-verifying a saved record from scratch
# --------------------------------------------------------------------------- #

SRC_WEB_DISCOVERY = "Web search discovery"
CHECKED_COLUMNS = ["Website", "Email", "ContactName", "Phone", "Address", "City", "Zip", "ServiceArea",
                   "InsuranceOrBond"]


@dataclass
class Recheck:
    fields: dict                    # columns to save
    reasons: list[str]              # why saved values change
    review: list[str]               # what a person has to decide


def _same(col: str, a, b) -> bool:
    if _gap(a) or _gap(b):
        return _gap(a) and _gap(b)
    if col == "Phone":
        return evidence.phone_digits(a) == evidence.phone_digits(b)
    if col == "Website":
        return db._domain(a) == db._domain(b)
    return re.sub(r"[^a-z0-9@]", "", str(a).lower()) == re.sub(r"[^a-z0-9@]", "", str(b).lower())


def _official(registry: list, rec: dict):
    """The registry entry for this record: same license and same business name. (entry or None, problem)"""
    if not registry:
        return None, f"License {rec['LicenseNumber']} is no longer in the state registry"
    named = [(d, s) for d, s in registry if db._name_key(d.name) == db._name_key(rec.get("VendorName"))]
    if not named:
        return None, f"License {rec['LicenseNumber']} now belongs to \"{registry[0][0].name}\""
    named.sort(key=lambda x: x[1] not in ("ACTIVE", "CURRENT"))
    entry, status = named[0]
    return entry, "" if status in ("ACTIVE", "CURRENT") else f"License {rec['LicenseNumber']} is {status.title()}"


def recheck(rec: dict, registry: list | None, search: enrich.WebSearch, critical: list[str],
            max_pages: int = 6) -> Recheck:
    """Check every contact value in a saved record against the state registry and the vendor's own site.

    `registry` is discovery.registry_lookup's entry for the license; None means it couldn't be checked.
    Values typed by a person are never changed. Values without proof are cleared; when there isn't
    enough to judge either way, the website is marked Unverified (which keeps it out of Primary).
    """
    reasons: list[str] = []
    review: list[str] = []
    if rec.get("LicenseNumber") and registry is None and _registry_link(rec):
        return Recheck({}, [], ["The state registry couldn't be reached, so this record was not checked. Run it again."])

    was = evidence.load_sources(rec.get("FieldSources"))
    hand = {c for c, src in was.items() if src == evidence.HAND_ENTERED}
    now = {c: (None if _gap(rec.get(c)) else rec.get(c)) for c in CHECKED_COLUMNS}
    sources = {c: was[c] for c in ("VendorName", *hand) if c in was}
    settled = set(hand)  # columns whose value no longer depends on a website
    trusted: set[str] = evidence.phone_digits(now["Phone"]) if "Phone" in hand else set()

    # 1. The state registry is the authority for everything it publishes
    if rec.get("LicenseNumber") and _registry_link(rec):
        entry, problem = _official(registry, rec)
        if problem:
            review.append(problem)
        if entry:
            link = _registry_link(rec)
            sources["VendorName"] = link
            for col, value in (("Phone", entry.phone), ("ContactName", entry.owner), ("Address", entry.address),
                               ("City", entry.city), ("Zip", entry.zip), ("InsuranceOrBond", entry.insurance)):
                if _gap(value) or col in hand:
                    continue
                if not _gap(now[col]) and not _same(col, now[col], value):
                    reasons.append(f"{col}: saved value didn't match the state registry")
                if not _same(col, now[col], value):
                    now[col] = value
                settled.add(col)
                sources[col] = link
            trusted |= evidence.phone_digits(entry.phone)

    # 2. The website: proven, disproven, or undecidable
    site, source, why = now["Website"], rec.get("WebsiteSource"), None
    result = None
    from_site = [c for c in ("Email", "ContactName", "Phone", "Address", "ServiceArea", "InsuranceOrBond")
                 if c not in settled]
    old_domain = None
    if site:
        result = crawl_site(site, max_pages)
        loaded = result.status.startswith("OK") and bool(result.pages_scraped)
        if "Website" in hand or source == enrich.SRC_PROVIDED:
            why = evidence.HAND_ENTERED if "Website" in hand else "Supplied by a person, not checked by the app"
            if not loaded:
                review.append(f"Website didn't load ({result.status})")
        elif not loaded:
            # Often temporary (rate limits, bot blocking): leave the record as it is rather than demote it
            return Recheck({}, [], [f"Website didn't load ({result.status}), so this record was not checked. "
                                    "Run it again later."])
        elif source == SRC_WEB_DISCOVERY:
            found = discovery.confirm_site(site, rec.get("VendorType"), _state(rec))
            if found and db._name_key(found.name) == db._name_key(rec.get("VendorName")):
                why = "The site states this business name, trade and area"
                if now["City"] and "City" not in settled and not _same("City", now["City"], found.city):
                    reasons.append("City: was the town being searched, not an address on the site")
                    now["City"], now["Zip"] = found.city, found.zip
            else:
                source = enrich.SRC_UNVERIFIED
                review.append(f"The site calls the business \"{found.name}\"" if found else
                              "The site doesn't clearly state this business name, trade and area")
        else:
            # The registry's phone is often the owner's cell, so a site can also prove itself by name
            why = (evidence.website_proof(rec, result.text, result.phones, trusted)
                   or _names_itself(site, rec, result.phones, result.text))
            if why:
                source = enrich.SRC_FOUND
            elif not trusted:
                source = enrich.SRC_UNVERIFIED
                review.append("No official phone number to compare the website with, and the site doesn't prove "
                              "by its name and domain that it's this business's, so its owner can't be confirmed")
            else:
                old_domain = db._domain(site)
                reasons.append(f"Website: {old_domain} shows neither the registry phone number, the license number, "
                               "nor the business's name and address")
                for col in ("Website", *from_site):
                    if col != "Website" and now[col]:
                        reasons.append(f"{col}: came from {old_domain} or has no source")
                    now[col] = None
                site, source, result = None, enrich.SRC_NONE, None
    elif from_site and any(now[c] for c in from_site):
        unsourced = [c for c in from_site if now[c]]
        review.append(f"No website or registry entry backs up: {', '.join(unsourced)}")

    # 3. No website (or a wrong one): look for one that proves itself
    if not site and rec.get("VendorName"):
        site, source, why, result, rejected = _search_site(rec | {c: now[c] for c in ("Address", "Zip", "City") if now[c]},
                                                           search, trusted, max_pages, old_domain)
        site = site or None
        if site:
            now["Website"] = site
        elif source == enrich.SRC_FAILED:
            review.append("Web search failed, so no replacement website was looked for. Rescan it later.")

    # 4. Values read from a proven site must still be on it
    if why and result is not None and result.status.startswith("OK"):
        sources["Website"] = evidence.HAND_ENTERED if "Website" in hand else site
        values, pages = _from_site(result, rec, site)
        complete = result.status == "OK"
        for col in from_site:
            old = now[col]
            if old and col == "Email":
                listed = [e.strip().lower() for e in str(old).split(",") if e.strip()]
                keep = [e for e in listed if evidence.email_belongs(e, site) and (e in result.emails or not complete)]
                if keep == listed:
                    sources[col] = result.sources.get(keep[0], pages.get(col, site))
                    continue
                foreign = [e for e in listed if not evidence.email_belongs(e, site)]
                reasons.append(f"Email: {', '.join(foreign)} belongs to another organization" if foreign
                               else "Email: no longer shown on the vendor's website")
                if keep:
                    now[col] = ", ".join(keep)
                    sources[col] = result.sources.get(keep[0], pages.get(col, site))
                    continue
            elif old:
                shown = {
                    "Phone": lambda: any(evidence.phone_in_text(d, result.text) or d in evidence.phone_digits(
                        ",".join(result.phones)) for d in evidence.phone_digits(old)),
                    "ContactName": lambda: all(n.strip() in result.names for n in str(old).split(",")),
                    "Address": lambda: any(_same("Address", old, a) for a in result.addresses),
                    "ServiceArea": lambda: old in result.service_areas,
                    "InsuranceOrBond": lambda: col in values,
                }[col]()
                if shown or not complete:
                    sources[col] = pages.get(col, site)
                    continue
                reasons.append(f"{col}: not stated on the vendor's website")
            now[col] = values.get(col)
            if now[col]:
                sources[col] = pages[col]

    fields = {**now, "WebsiteDomain": db._domain(now["Website"]), "WebsiteSource": source if now["Website"] else
              (source if source in (enrich.SRC_NONE, enrich.SRC_FAILED) else None),
              "WebsiteEvidence": why or None, "FieldSources": evidence.dump_sources(sources)}
    if result is not None and result.pages_scraped:
        fields["PagesScraped"] = " | ".join(result.pages_scraped)
        fields["ScrapeStatus"] = f"Verified {datetime.now(timezone.utc):%Y-%m-%d}" if why else "Not verified"
    elif not now["Website"]:
        fields["PagesScraped"] = None
        fields["ScrapeStatus"] = "No website proven to be theirs"
    _finish(rec, fields, critical)
    if rec.get("QueueLocked") and rec.get("Queue") == routing.PRIMARY and fields["MissingFields"]:
        review.append(f"Was moved to Primary by hand, but is missing {fields['MissingFields']}")
    return Recheck(fields, reasons, review)


def changes(rec: dict, fields: dict) -> list[tuple[str, object, object]]:
    """(column, old, new) for each contact value that really changes."""
    return [(c, None if _gap(rec.get(c)) else rec.get(c), fields[c]) for c in CHECKED_COLUMNS
            if c in fields and not _same(c, rec.get(c), fields[c])]
