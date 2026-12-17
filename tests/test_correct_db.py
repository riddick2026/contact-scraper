"""Saving, skipping and undoing corrections, and merging scans, against a small SQLite stand-in for Azure SQL."""

import re
import sqlite3

import pytest

import correct_db
import db
from discovery import Discovered

CFG = db.DbConfig("s", "ContactScraperTest")
COLS = sorted(set(db.RESCAN_COLUMNS) | {"MissingFields", "CompletionScore", "EnrichmentStatus", "EmailCheckedAt",
                                        "ScanRunId", "EnrichedAt", "RecordKey"})


class Cursor:
    def __init__(self, conn):
        self.cur = conn.cursor()

    def _sql(self, sql):
        sql = sql.replace("dbo.", "").replace(" WITH (UPDLOCK)", "").replace("N'", "'")
        sql = re.sub(r"DATEADD\(day, (-\d+), SYSUTCDATETIME\(\)\)", r"datetime('now', '\1 days')", sql)
        return sql.replace("SYSUTCDATETIME()", "CURRENT_TIMESTAMP")

    def execute(self, sql, params=()):
        self.cur.execute(self._sql(sql), params)

    def executemany(self, sql, params):
        self.cur.executemany(self._sql(sql), params)

    def __getattr__(self, name):
        return getattr(self.cur, name)


class Conn:
    def __init__(self, raw):
        self.raw = raw

    def cursor(self):
        return Cursor(self.raw)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        pass


@pytest.fixture
def raw(monkeypatch):
    raw = sqlite3.connect(":memory:")
    raw.execute(f"CREATE TABLE Vendors ({', '.join(c + (' INTEGER PRIMARY KEY' if c == 'Id' else '') for c in COLS)}, "
                "RowVer BLOB DEFAULT x'01')")
    raw.execute("CREATE TRIGGER v AFTER UPDATE ON Vendors WHEN NEW.RowVer = OLD.RowVer BEGIN "
                "UPDATE Vendors SET RowVer = randomblob(8) WHERE Id = NEW.Id; END")
    raw.execute("CREATE TABLE VendorCorrections (Id INTEGER PRIMARY KEY, RunId, VendorId, Field, OldValue, NewValue, "
                "Reason, UndoneAt)")
    raw.execute("CREATE TABLE ScanRunRecords (ScanRunId, VendorId, Outcome)")
    monkeypatch.setattr(db, "connect", lambda *a, **k: Conn(raw))
    return raw


def plan_item(i, hand=False):
    return {"id": i, "rowver": "01", "vendor": f"V{i}", "state": "Washington", "license": None, "old": {}, "old_queue": "Primary",
            "hand_edited": hand, "fields": {"Website": None, "Email": None, "Queue": "Secondary"}, "reasons": ["wrong site"],
            "review": [], "failed": False, "changes": [["Website", "https://bad/", None], ["Email", "x@bad", None]]}


def test_apply_skip_and_undo(raw):
    for i in (1, 2, 3):
        raw.execute("INSERT INTO Vendors (Id, VendorName, Website, Email, Queue) VALUES (?, ?, 'https://bad/', 'x@bad', 'Primary')",
                    (i, f"V{i}"))
    raw.execute("UPDATE Vendors SET Email = 'new@typed' WHERE Id = 2")  # changed after the check
    run, skipped = correct_db.apply(CFG, {1: plan_item(1), 2: plan_item(2), 3: plan_item(3, hand=True)}, False)
    rows = lambda: raw.execute("SELECT Website, Email, Queue FROM Vendors ORDER BY Id").fetchall()  # noqa: E731
    assert skipped == {2}
    assert rows() == [(None, None, "Secondary"), ("https://bad/", "new@typed", "Primary"), ("https://bad/", "x@bad", "Primary")]
    raw.execute("UPDATE Vendors SET Email = 'later@typed' WHERE Id = 1")
    correct_db.undo(CFG, run)
    assert rows()[0] == ("https://bad/", "later@typed", "Primary")  # a later edit is never overwritten


def test_scan_keeps_same_named_companies_apart(raw):
    a = Discovered("A & B Flooring LLC", "Flooring", ubi="111", license_number="AAA", zip="98033", phone="(206) 555-7378")
    b = Discovered("A & B Flooring LLC", "Flooring", ubi="222", license_number="BBB", zip="98101", phone="(206) 777-1234")
    assert db.merge_discovered(CFG, 1, [a, b])[0] == 2
    assert db.merge_discovered(CFG, 1, [a, b])[0] == 0  # running it again adds nothing
    got = raw.execute("SELECT UBI, Phone, FieldSources FROM Vendors ORDER BY UBI").fetchall()
    assert [g[:2] for g in got] == [("111", "(206) 555-7378"), ("222", "(206) 777-1234")]
    assert "contractorlicensenumber=AAA" in got[0][2]
