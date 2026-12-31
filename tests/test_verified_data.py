"""Nothing is saved without proof. The E & L case mirrors a real mismatch, with invented details."""

import json

import pytest

import checks
import correct_db
import db
import discovery
import enrich
import evidence
import pipeline
import routing
import scraper
from discovery import Discovered

PAGES = {
    "https://www.eonline.com/": "<title>E! Online: Entertainment News, Celebrity News</title><h1>Celebrity news</h1>"
                                "<p>She hit the dance floor in Washington. support@eentertainment.example</p>",
    "http://www.eandlfloorsample.com/": "<title>E & L Flooring Services</title><h1>Carpet tile</h1>"
                                             "<p>Greater Seattle Area. Call 206-555-7378. info@eandlfloorsample.com "
                                             "designer@webshop.io</p><p>Owner: Jane Roe</p>",
}
EL = {"Id": 1, "VendorName": "E & L Flooring Services LLC", "VendorType": "Flooring", "State": "Washington",
      "Website": "https://www.eonline.com/", "WebsiteDomain": "eonline.com", "WebsiteSource": "Found by search",
      "ContactName": "Richard Allen Roe", "Email": "support@eentertainment.example", "Phone": "(206) 555-7378",
      "Address": "100 Sample St, Kirkland, WA 98033", "City": "Kirkland", "Zip": "98033", "UBI": "600000001",
      "LicenseNumber": "ELFLOEX000AA", "Source": "WA L&I registry", "Queue": "Primary", "QueueLocked": False,
      "EmailStatus": "OK", "InsuranceOrBond": None, "ServiceArea": None, "FieldSources": None, "WebsiteEvidence": None,
      "LastEdited": None, "Region": None, "RowVer": b"\x01"}
OFFICIAL = discovery._wa_item({
    "businessname": "E & L FLOORING SERVICES LLC", "phonenumber": "2065557378", "address1": "100 SAMPLE ST",
    "address2": "", "city": "KIRKLAND", "state": "WA", "zip": "98033", "ubi": "600000001",
    "primaryprincipalname": "ROE, RICHARD ALLEN", "contractorlicensenumber": "ELFLOEX000AA"}, "Flooring")


class Search:
    def __init__(self, *urls):
        self.urls = urls

    def search(self, query, **_):
        return [{"url": u, "title": "E! Online: Celebrity News" if "eonline" in u else "E & L Flooring"} for u in self.urls]


@pytest.fixture(autouse=True)
def web(monkeypatch):
    def fetch(session, url):
        if url not in PAGES:
            raise scraper.requests.exceptions.ConnectionError(url)
        return url, PAGES[url]
    monkeypatch.setattr(scraper, "fetch", fetch)
    monkeypatch.setattr(checks, "_domain_status", lambda d: checks.EMAIL_OK)


def recheck(rec=EL, registry=((OFFICIAL, "ACTIVE"),), urls=("https://www.eonline.com/", "http://www.eandlfloorsample.com/")):
    return pipeline.recheck(dict(rec), None if registry is None else list(registry), Search(*urls), routing.DEFAULT_CRITICAL)


def test_initials_do_not_match_inside_words():
    assert enrich.score_candidate(EL["VendorName"], "https://www.eonline.com/", "E! Online: Celebrity News") == (0, 0)
    assert enrich.score_candidate(EL["VendorName"], "http://eandlfloorsample.com/", "E & L Flooring")[0] >= 0.9


def test_wrong_site_and_email_are_replaced_with_the_proven_ones():
    got = recheck()
    assert got.fields["Website"] == "http://www.eandlfloorsample.com/"
    assert "555-7378" in got.fields["WebsiteEvidence"]
    assert got.fields["Email"] == "info@eandlfloorsample.com"  # not E!'s, not the web designer's
    assert got.fields["ContactName"] == OFFICIAL.owner and got.fields["Phone"] == "(206) 555-7378"
    assert {c for c, *_ in pipeline.changes(EL, got.fields)} == {"Website", "Email"}
    src = json.loads(got.fields["FieldSources"])
    assert src["Email"].startswith("http://www.eandl") and "ELFLOEX000AA" in src["Phone"]


def test_wrong_site_is_cleared_when_no_better_one_exists():
    got = recheck(urls=("https://www.eonline.com/",))
    assert got.fields["Website"] is None and got.fields["Email"] is None
    assert got.fields["Queue"] == "Secondary" and got.fields["Phone"] == "(206) 555-7378"


def test_site_that_does_not_load_leaves_the_record_alone():
    # Often a rate limit or bot block: never demote a vendor over it, just flag it
    got = recheck(rec={**EL, "Website": "https://down.example/"})
    assert got.fields == {} and "didn't load" in got.review[0]


def test_registry_outage_changes_nothing():
    assert recheck(registry=None).fields == {}


def test_lapsed_license_phone_is_not_treated_as_official():
    got = recheck(registry=())
    assert got.fields["WebsiteSource"] == enrich.SRC_UNVERIFIED and got.review


def test_hand_entered_values_survive():
    rec = {**EL, "Website": "http://www.eandlfloorsample.com/", "Email": "rick@elsewhere.com", "WebsiteSource": "Provided",
           "FieldSources": json.dumps({"Email": evidence.HAND_ENTERED, "Website": evidence.HAND_ENTERED})}
    got = recheck(rec)
    assert got.fields["Email"] == "rick@elsewhere.com" and not pipeline.changes(rec, got.fields)


def test_new_record_deep_dive_rejects_the_wrong_site():
    rec = {**EL, "Website": None, "WebsiteSource": None, "Email": None}
    fields, _ = pipeline.deep_dive(rec, Search("https://www.eonline.com/"), routing.DEFAULT_CRITICAL, 6)
    assert "Website" not in fields and "Email" not in fields and fields["Queue"] == "Secondary"


def test_phone_scraped_from_a_site_cannot_prove_that_site():
    rec = {**EL, "FieldSources": json.dumps({"Phone": "https://somewhere.example/contact"})}
    assert pipeline._trusted_phones(rec) == set()


@pytest.mark.parametrize("text,ok", [("Call (206) 555-7378", True), ("206.555.7378", True), ("+1 206 555 7378", True),
                                     ("order 12065557378500", False), ("a 206 b 555 c 7378", False)])
def test_phone_must_be_written_as_one_number(text, ok):
    assert evidence.phone_in_text("2065557378", text) is ok


def test_directory_listing_many_phones_proves_nothing():
    phones = [f"(206) 555-{n:04d}" for n in range(1000, 1030)] + ["(206) 555-7378"]
    assert evidence.website_proof(EL, "206-555-7378", phones, {"2065557378"}) is None


def test_name_and_address_prove_a_site_but_name_alone_does_not():
    name = "E&L Flooring Services"
    assert evidence.website_proof(EL, f"{name}, 100 Sample Street, Kirkland WA 98033", [], set())
    assert evidence.website_proof(EL, f"{name} in Washington", [], set()) is None


def test_email_from_another_company_is_not_valid_for_routing():
    queue, missing, _ = routing.evaluate(EL, routing.DEFAULT_CRITICAL)
    assert queue == "Secondary" and "ANOTHER COMPANY" in missing


def test_names_need_a_stated_role():
    page = lambda t: scraper.extract_names(scraper.BeautifulSoup(t, "html.parser"), t)  # noqa: E731
    assert page("Jane Roe, Owner") == {"Jane Roe"}
    assert page("Meet Jane Roe. Call Jane Roe at noon. Jane Roe, Owner of Roe Bakery") == set()


def test_sentences_are_not_turned_into_email_addresses():
    text = "Contact us at www.dgc-sample.com or joe [at] sample-floors [dot] com. Sale at www.shop.com"
    assert scraper.extract_emails(scraper.BeautifulSoup(text, "html.parser"), text) == {"joe@sample-floors.com"}
    assert scraper._clean_email("us@www.dgc-sample.com") is None


def test_copyright_line_is_not_part_of_the_name():
    page = scraper.BeautifulSoup("<footer>© Copyright 2020 Sample Tile. All rights reserved</footer>", "html.parser")
    assert discovery._site_name(page, "https://locations.other.com/") == "Sample Tile"


def test_tied_phone_numbers_are_not_picked_at_random():
    assert discovery.main_phone(["(206) 555-7378", "(206) 777-1234"], "206-555-7378 206-777-1234", "WA") is None
    assert discovery.main_phone(["(206) 555-7378", "(206) 777-1234"], "206-777-1234 (206) 777-1234 206-555-7378", "WA") == "(206) 777-1234"


def test_same_name_different_company_is_not_merged():
    have = {"VendorName": "A & B Flooring LLC", "UBI": "1", "LicenseNumber": "X", "State": "Washington", "Phone": None,
            "Zip": "98033", "City": "Kirkland"}
    other = Discovered("A & B Flooring LLC", "Flooring", ubi="2", zip="98033")
    assert db._same_business(have, other, "name") is None
    assert db._same_business(have, Discovered("A & B Flooring", "Flooring", ubi="1"), "name") is have


def test_web_discovery_does_not_guess_the_city(monkeypatch):
    html = ("<title>Joe's Roofing</title><h1>Roofing</h1><p>Roof repair around Dallas, Texas. (214) 555-7000</p>"
            "<footer>© 2026 Joe's Roofing.</footer>")

    class Resp:
        status_code, headers, text, url = 200, {"Content-Type": "text/html"}, html, "https://joesroofing.com/"
    monkeypatch.setattr(discovery.requests, "get", lambda *a, **k: Resp)
    got = discovery.confirm_site("https://joesroofing.com/", "Roofers", "TX")
    assert got.name == "Joe's Roofing" and got.city is None and got.phone == "(214) 555-7000"


def test_report_lists_the_correction(tmp_path, monkeypatch):
    import openpyxl
    monkeypatch.setattr(correct_db, "REPORTS", tmp_path)
    item = correct_db.check_one(EL, [(OFFICIAL, "ACTIVE")], Search("http://www.eandlfloorsample.com/"), routing.DEFAULT_CRITICAL)
    json.dumps(item)
    path = correct_db.write_report(db.DbConfig("s", "ContactScraperTest"), {1: item}, False)
    rows = list(openpyxl.load_workbook(path)["Corrected records"].values)
    row = dict(zip(rows[0], rows[1]))
    assert row["Website before"] == "https://www.eonline.com/" and row["Email after"] == "info@eandlfloorsample.com"
    assert correct_db.held_back({**item, "hand_edited": True}, False)
