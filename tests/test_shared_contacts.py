"""A website or email saved on more than one vendor keeps them all out of Primary.

Mirrors the Dec 2026 production cleanup: 9 painters saved with painterguide.com and its claims@/quotes@
inboxes, 2 painters sharing one mailbox, and directory sites under names no list contained.
"""

import db
import enrich
import evidence
import routing

CRITICAL = routing.DEFAULT_CRITICAL


def rec(i, name, site=None, email=None, **kw):
    r = {"Id": i, "VendorName": name, "Website": site and f"https://{site}/", "WebsiteDomain": site,
         "WebsiteSource": "Found by search", "WebsiteEvidence": "Site shows the business's phone number",
         "Email": email, "EmailStatus": "OK" if email else None, "Phone": "(206) 484-3186",
         "QueueLocked": False, "Queue": "Primary", "FieldSources": None}
    r.update(kw)
    return r


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        self.last = sql

    def fetchall(self):
        return [(r["Id"], r["WebsiteDomain"], r["Email"]) for r in self.rows]


def route_all(rows):
    by_domain, by_email = db.shared_contacts(FakeCursor(rows))
    db.mark_shared(rows, by_domain, by_email)
    return {r["Id"]: routing.route(r, CRITICAL) for r in rows}


def test_directory_site_on_many_vendors_leaves_primary():
    pg = "claims@painterguide.com, quotes@painterguide.com"
    rows = [rec(i, f"Painter {i}", "painterguide.com", pg) for i in range(1, 4)] + [
        rec(9, "Own Site Painting", "ownsitepainting.com", "office@ownsitepainting.com")]
    out = route_all(rows)
    for i in (1, 2, 3):
        assert out[i]["Queue"] == routing.SECONDARY
        assert routing.SHARED_WEBSITE_LABEL in out[i]["MissingFields"]
        assert routing.SHARED_EMAIL_LABEL in out[i]["MissingFields"]
    assert out[9]["Queue"] == routing.PRIMARY and not out[9]["MissingFields"]


def test_one_mailbox_on_two_businesses_flags_both():
    rows = [rec(747, "American Home Painting Inc", "americanhomepainting.com", "damon@americanhomepainting.com"),
            rec(749, "American Painting", "americanhomepainting.com", "damon@americanhomepainting.com")]
    out = route_all(rows)
    assert all(o["Queue"] == routing.SECONDARY for o in out.values())


def test_after_cleanup_the_rightful_owner_returns_to_primary():
    rows = [rec(747, "American Home Painting Inc", "americanhomepainting.com", "damon@americanhomepainting.com"),
            rec(749, "American Painting")]  # site and mailbox removed from the other business
    out = route_all(rows)
    assert out[747]["Queue"] == routing.PRIMARY
    assert out[749]["Queue"] == routing.SECONDARY and "[NO DOMAIN FOUND]" in out[749]["MissingFields"]


def test_hand_entered_values_are_trusted():
    hand = evidence.dump_sources({"Email": evidence.HAND_ENTERED})
    rows = [rec(1, "Twin A", "twins.com", "office@twins.com", WebsiteEvidence=evidence.HAND_ENTERED, FieldSources=hand),
            rec(2, "Twin B", "twins.com", "office@twins.com")]
    out = route_all(rows)
    assert out[1]["Queue"] == routing.PRIMARY      # a person confirmed these
    assert out[2]["Queue"] == routing.SECONDARY    # the scraped copy still needs a look


def test_email_case_and_separators_dont_hide_sharing():
    rows = [rec(1, "A Roofing", "aroofing.com", "Info@Shared.com; office@aroofing.com"),
            rec(2, "B Roofing", "broofing.com", "info@shared.com")]
    out = route_all(rows)
    assert routing.SHARED_EMAIL_LABEL in out[1]["MissingFields"] and routing.SHARED_EMAIL_LABEL in out[2]["MissingFields"]
    assert routing.SHARED_WEBSITE_LABEL not in (out[1]["MissingFields"] or "")


def test_sharing_partners_are_found_for_rerouting():
    by_domain = {"painterguide.com": {1, 2, 3}, "own.com": {9}}
    by_email = {"x@y.com": {4, 5}}
    assert db._sharing_partners(by_domain, by_email, {2}) == {1, 2, 3}
    assert db._sharing_partners(by_domain, by_email, {9}) == set()


def test_directories_recognised_by_name_pattern():
    for url in ["https://painterguide.com/", "https://contractorcheckusa.com/", "https://spokane.contractors/",
                "https://theroofinglist.com/", "https://prosinmyarea.com/", "https://floorguides.net/",
                "https://contractorfinder.io/", "https://bestroofers.reviews/"]:
        assert enrich._is_directory(url), url
    for url in ["https://gutterempirevancouver.com/", "https://americanhomepainting.com/", "https://guidestoneroofing.com/",
                "https://checkmateplumbing.com/", "https://blacklistroofing.com/", "https://tristate.pro/",
                "https://raptorroofingspokane.net/", "https://amg-floor.com/"]:
        assert not enrich._is_directory(url), url
