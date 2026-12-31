"""Re-verify every saved record and correct the ones that don't hold up.

    .venv/bin/python correct_db.py ContactScraperTest              # 1. check everything; changes nothing
    .venv/bin/python correct_db.py ContactScraperTest --apply      # 2. save the corrections from step 1
    .venv/bin/python correct_db.py ContactScraperTest --undo RUN   # put the old values back

Use ContactScraper for production. Runs as the signed-in Azure user (`az login`).

Step 1 compares each record with the state registry and the vendor's own website (see evidence.py)
and writes reports/corrections_<database>_<time>.xlsx: a sheet of corrected records with old and new
values, a sheet of every single change, and a sheet of records a person needs to look at. It can be
stopped and restarted; it carries on where it left off. `--fresh` starts over.

Step 2 saves exactly what step 1 found. A record that somebody changed in between is skipped, values
typed by hand are never replaced, and every old value is kept in dbo.VendorCorrections.
"""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import db
import discovery
import enrich
import evidence
import pipeline

REPORTS = Path(__file__).parent / "reports"
NEVER_SAVED = {"EmailCheckedAt"}  # set by the database clock instead


def plan_file(database: str) -> Path:
    return REPORTS / f"plan_{database}.jsonl"


def read_plan(path: Path) -> dict[int, dict]:
    plan = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue  # the last line of an interrupted run
            plan[item["id"]] = item
    return plan


def load_all(cfg: db.DbConfig) -> list[dict]:
    conn = db.connect(cfg, wait_for_resume=240)
    try:
        cur = conn.cursor()
        cur.execute("SELECT COL_LENGTH(N'dbo.Vendors', N'FieldSources'), OBJECT_ID(N'dbo.VendorCorrections', N'U')")
        if None in tuple(cur.fetchone()):
            raise SystemExit(f"Run `.venv/bin/python migrate.py {cfg.database}` first (it adds the new columns).")
        cur.execute("SELECT Id FROM dbo.Vendors ORDER BY Id")
        ids = [int(r[0]) for r in cur.fetchall()]
    finally:
        conn.close()
    return [rec for i in range(0, len(ids), 500) for rec in db.load_records(cfg, ids[i:i + 500])]


def check_one(rec: dict, registry: list | None, search, critical: list[str]) -> dict:
    item = {"id": rec["Id"], "rowver": rec["RowVer"].hex(), "vendor": rec["VendorName"], "state": rec["State"],
            "license": rec["LicenseNumber"], "old": {c: rec.get(c) for c in pipeline.CHECKED_COLUMNS},
            "old_queue": rec["Queue"],
            # Records edited before the app tracked who typed what: any value might be hand-entered
            "hand_edited": bool(rec["LastEdited"]) and not rec["FieldSources"]}
    try:
        result = pipeline.recheck(rec, registry, search, critical)
    except Exception as exc:  # noqa: BLE001 - one bad record never stops the run
        return item | {"fields": {}, "changes": [], "reasons": [],
                       "review": [f"Couldn't be checked ({type(exc).__name__}: {str(exc)[:150]})"], "failed": True}
    fields = {k: v for k, v in result.fields.items() if k not in NEVER_SAVED}
    return item | {"fields": fields, "changes": pipeline.changes(rec, fields), "reasons": result.reasons,
                   "review": result.review, "failed": not fields}


def check(cfg: db.DbConfig, workers: int, fresh: bool, limit: int | None) -> dict[int, dict]:
    REPORTS.mkdir(exist_ok=True)
    path = plan_file(cfg.database)
    if fresh and path.exists():
        path.unlink()
    records = load_all(cfg)
    done = {i: p for i, p in read_plan(path).items() if not p["failed"]}
    todo = [r for r in records if done.get(r["Id"], {}).get("rowver") != r["RowVer"].hex()][:limit]
    print(f"{cfg.database}: {len(records)} records, {len(todo)} to check")
    registry, failed = discovery.registry_lookup([(r["LicenseNumber"], r["State"]) for r in todo if r["LicenseNumber"]])
    search, critical = enrich.WebSearch(), db.critical_fields(cfg)
    with path.open("a", encoding="utf-8") as out, ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(check_one, r, None if r["LicenseNumber"] in failed else registry.get(r["LicenseNumber"]),
                               search, critical) for r in todo]
        for n, fut in enumerate(as_completed(futures), start=1):
            item = fut.result()
            out.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
            out.flush()
            what = "corrected" if corrections(item) else "needs review" if item["review"] else "ok"
            print(f"[{n}/{len(todo)}] {item['vendor']}: {what}", flush=True)
    current = {r["Id"] for r in records}
    return {i: p for i, p in read_plan(path).items() if i in current}


def corrections(item: dict) -> list:
    """Changes that replace or remove a saved value (as opposed to filling an empty one)."""
    return [c for c in item["changes"] if c[1]]


def held_back(item: dict, include_edited: bool) -> bool:
    return item["hand_edited"] and bool(corrections(item)) and not include_edited


def write_report(cfg: db.DbConfig, plan: dict[int, dict], include_edited: bool, title: str = "corrections",
                 skipped: set[int] = frozenset(), run_id: str = "") -> Path:
    import pandas as pd
    corrected, every, review = [], [], []
    for p in plan.values():
        base = {"Record ID": p["id"], "Vendor": p["vendor"], "State": p["state"], "License #": p["license"]}
        held = held_back(p, include_edited)
        if p["id"] in skipped:
            p["review"].append("Changed by someone since it was checked, so it was not corrected. Run the check again.")
        elif held:
            p["review"].append("Someone edited this record by hand, so it was not corrected. Suggested: " + "; ".join(
                f"{c}: {o or '(empty)'} -> {n or '(empty)'}" for c, o, n in corrections(p)))
        elif p["changes"]:
            sources = evidence.load_sources(p["fields"].get("FieldSources"))
            if corrections(p):
                row = dict(base)
                for col in ("Website", "Email", "ContactName", "Phone", "Address"):
                    row[f"{col} before"] = p["old"].get(col)
                    row[f"{col} after"] = p["fields"].get(col)
                row["Queue before"], row["Queue after"] = p["old_queue"], p["fields"].get("Queue", p["old_queue"])
                row["Why"] = "; ".join(p["reasons"])
                row["Website proof"] = p["fields"].get("WebsiteEvidence")
                row["Official record"] = discovery.source_link(p["license"], p["state"])
                corrected.append(row)
            for col, old, new in p["changes"]:
                every.append(base | {"Field": col, "Change": "Filled" if not old else "Removed" if not new else "Replaced",
                                     "Before": old, "After": new, "Source of new value": sources.get(col)})
        if p["review"]:
            review.append(base | {"Website": p["fields"].get("Website", p["old"].get("Website")),
                                  "What to look at": "; ".join(p["review"])})
    path = REPORTS / f"{title}_{cfg.database}_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    summary = [("Database", cfg.database), ("Records checked", len(plan)), ("Records corrected", len(corrected)),
               ("Records needing a person", len(review)), ("Saved to the database", "Yes" if run_id else "No (check only)"),
               ("Run ID (for --undo)", run_id)]
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, rows in (("Summary", [{"": k, " ": v} for k, v in summary]), ("Corrected records", corrected),
                           ("Every change", every), ("Needs review", review)):
            pd.DataFrame(rows or [{"": "None"}]).to_excel(writer, sheet_name=name, index=False)
            ws = writer.sheets[name]
            for col in ws.columns:
                for cell in col:
                    if cell.data_type == "f":  # scraped text must never run as a formula
                        cell.data_type = "s"
                ws.column_dimensions[col[0].column_letter].width = min(50, max(len(str(c.value or "")) for c in col) + 2)
            if rows is not summary and name != "Summary":
                ws.freeze_panes = "C2"
                ws.auto_filter.ref = ws.dimensions
    print(f"{len(corrected)} records {'corrected' if run_id else 'to correct'}, {len(review)} need a person. List: {path}")
    return path


def apply(cfg: db.DbConfig, plan: dict[int, dict], include_edited: bool) -> tuple[str, set[int]]:
    """Save the plan in one transaction, keeping every old value. Returns (run ID, records skipped as changed)."""
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}"
    skipped: set[int] = set()
    conn = db.connect(cfg, wait_for_resume=240)
    try:
        cur = conn.cursor()
        for p in plan.values():
            fields = p["fields"]
            if not fields or held_back(p, include_edited):
                continue
            cur.execute("SELECT RowVer, " + ", ".join(fields) + " FROM dbo.Vendors WITH (UPDLOCK) WHERE Id = ?", [p["id"]])
            row = cur.fetchone()
            if row is None or bytes(row[0]).hex() != p["rowver"]:
                skipped.add(p["id"])
                continue
            before = dict(zip(fields, list(row)[1:]))
            cur.execute(f"UPDATE dbo.Vendors SET {', '.join(f'{c} = ?' for c in fields)}, "
                        f"EmailCheckedAt = {'SYSUTCDATETIME()' if fields.get('Email') else 'NULL'} WHERE Id = ?",
                        [*fields.values(), p["id"]])
            log = [[run_id, p["id"], c, None if before[c] is None else str(before[c]),
                    None if v is None else str(v), "; ".join(p["reasons"])] for c, v in fields.items() if before[c] != v]
            if log:
                cur.executemany("INSERT INTO dbo.VendorCorrections (RunId, VendorId, Field, OldValue, NewValue, Reason) "
                                "VALUES (?, ?, ?, ?, ?, ?)", log)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return run_id, skipped


def undo(cfg: db.DbConfig, run_id: str) -> None:
    """Put back the old values of one run, except where the value has been changed again since."""
    allowed = set(db.RESCAN_COLUMNS) | {"MissingFields", "CompletionScore", "EnrichmentStatus"}
    conn = db.connect(cfg, wait_for_resume=240)
    restored = kept = 0
    try:
        cur = conn.cursor()
        cur.execute("SELECT Id, VendorId, Field, OldValue, NewValue FROM dbo.VendorCorrections "
                    "WHERE RunId = ? AND UndoneAt IS NULL", [run_id])
        for log_id, vendor_id, col, old, new in cur.fetchall():
            if col not in allowed:
                continue
            cur.execute(f"SELECT {col} FROM dbo.Vendors WHERE Id = ?", [vendor_id])
            row = cur.fetchone()
            if row is None or (None if row[0] is None else str(row[0])) != new:
                kept += 1
                continue
            cur.execute(f"UPDATE dbo.Vendors SET {col} = ? WHERE Id = ?", [old, vendor_id])
            cur.execute("UPDATE dbo.VendorCorrections SET UndoneAt = SYSUTCDATETIME() WHERE Id = ?", [log_id])
            restored += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(f"Restored {restored} values; left {kept} that have changed again since.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("database", choices=["ContactScraperTest", "ContactScraper"])
    ap.add_argument("--apply", action="store_true", help="save the corrections found by the last check")
    ap.add_argument("--undo", metavar="RUN", help="restore the values a run replaced")
    ap.add_argument("--include-edited", action="store_true", help="also correct records that were edited by hand")
    ap.add_argument("--fresh", action="store_true", help="discard the last check and start over")
    ap.add_argument("--limit", type=int, help="check only this many records (for a quick trial)")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    base = db.load_config()
    if base is None:
        raise SystemExit("Azure SQL isn't configured (.streamlit/secrets.toml).")
    cfg = db.DbConfig(server=base.server, database=args.database, authentication=base.authentication)
    if args.undo:
        undo(cfg, args.undo)
    elif args.apply:
        plan = read_plan(plan_file(cfg.database))
        if not plan:
            raise SystemExit("Run the check first (the same command without --apply).")
        run_id, skipped = apply(cfg, plan, args.include_edited)
        db.reroute(cfg)  # whole table: the shared-website/email checks compare records with each other
        write_report(cfg, plan, args.include_edited, "corrected", skipped, run_id)
        plan_file(cfg.database).unlink()
        print(f"Saved. To undo: correct_db.py {cfg.database} --undo {run_id}")
    else:
        write_report(cfg, check(cfg, args.workers, args.fresh, args.limit), args.include_edited)
        print("Nothing has been changed yet. Look through the list, then run the same command with --apply.")


if __name__ == "__main__":
    main()
