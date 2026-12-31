"""A vendor with no license on record: its site must prove itself by name (pipeline._names_itself)."""
import pytest

import discovery
import pipeline

LOCAL, AWAY = ["(206) 484-3186"], ["(972) 484-3186"]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(discovery, "confirm_site", lambda *a, **k: None)


def proof(name, site, phones=LOCAL, text=""):
    return pipeline._names_itself(site, {"VendorName": name, "State": "WA"}, phones, text)


@pytest.mark.parametrize("name, site", [
    ("All Sound Plumbing", "https://www.allsoundplumbing.com/"),
    ("2 Sons Plumbing", "https://www.2sonsplumbing.com/"),
    ("Advanced Roofing WA LLC", "https://www.advancedroofing-wa.com/"),
    ("At Your Service Plumbing", "https://www.atyourserviceplumbing.com/"),
    ("ABV Plumbing", "https://abvplumbing.com/"),
])
def test_domain_is_the_name(name, site):
    assert proof(name, site)


def test_partial_domain_needs_the_full_name_on_the_site():
    assert not proof("Atlas Roofing Services Inc", "https://atlasroofingwa.com/", text="Atlas Roofing, Seattle")
    assert proof("Atlas Roofing Services Inc", "https://atlasroofingwa.com/", text="Call Atlas Roofing Services today")
    assert proof("Bowers Plumbing & Remodel LLC", "https://bowersplumbingllc.com/",
                 text="Bowers Plumbing & Remodel LLC serves Tacoma")
    assert not proof("Seattle Roofing Pros", "https://seattleroofing.com/", text="Seattle Roofing Company")


@pytest.mark.parametrize("name, site", [
    ("Grace Drywall&Paint LLC", "https://painterguide.com/"),   # directory
    ("Joe's Roofing", "https://roofing.com/"),
    ("A1 Plumbing", "https://a1.com/"),                         # too short to mean anything
    ("Ace Of Paints & Repairs Inc", "https://www.yelp.com/"),
])
def test_never_passes(name, site):
    assert not proof(name, site, text=name)


def test_needs_a_local_phone():
    assert not proof("2 Sons Plumbing", "https://www.2sonsplumbing.com/", phones=AWAY)
    assert not proof("2 Sons Plumbing", "https://www.2sonsplumbing.com/", phones=[])
