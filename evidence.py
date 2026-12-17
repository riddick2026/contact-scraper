"""Proof rules: what must be true before the app saves something as fact.

Nothing here scores or guesses. A website found by search belongs to a business only if the site
itself shows something unique to that business (its registry phone number, its license number, or
its full legal name together with its address). Emails must be on the business's own domain or a
personal mailbox provider, and must appear on the verified site.
"""

from __future__ import annotations

import json
import re

# Mailbox providers a small business may genuinely use as its published address
MAILBOX_PROVIDERS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com", "hotmail.com", "outlook.com",
    "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "comcast.net", "att.net",
    "sbcglobal.net", "verizon.net", "frontier.com", "centurylink.net", "q.com", "qwestoffice.net", "cox.net",
    "charter.net", "spectrum.net", "earthlink.net", "suddenlink.net", "protonmail.com", "proton.me", "pm.me",
    "bellsouth.net", "wavecable.com", "juno.com", "netzero.net", "zoho.com", "gmx.com", "mail.com",
}
HAND_ENTERED = "Entered by hand"
# A site listing more numbers than this is a directory, so one of them matching proves nothing
MAX_PHONES_ON_OWN_SITE = 25

_ENTITY = {"llc", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "pllc", "lp", "llp", "pc", "dba"}


def phone_digits(value) -> set[str]:
    """The 10-digit numbers in a phone cell ("(206) 555-1234, 425...")."""
    out = set()
    for part in re.split(r"[,;/]", str(value or "")):
        d = re.sub(r"\D", "", part)
        if len(d) == 11 and d[0] == "1":
            d = d[1:]
        if len(d) == 10:
            out.add(d)
    return out


def phone_count(digits: str, text: str) -> int:
    """How often the number is written out as one phone number (never digits that merely sit side by side)."""
    a, b, c = digits[:3], digits[3:6], digits[6:]
    return len(re.findall(rf"(?<!\d)(?:\+?1[\s.-]?)?\(?{a}\)?[\s.\-–]{{0,3}}{b}[\s.\-–]{{0,3}}{c}(?!\d)", text))


def phone_in_text(digits: str, text: str) -> bool:
    return phone_count(digits, text) > 0


def _words(text: str) -> list[str]:
    text = text.lower().replace("’", "'").replace("'", "").replace("&", " and ").replace("+", " and ")
    return re.findall(r"[a-z0-9]+", text)


def full_name_in_text(name: str, text: str) -> bool:
    """The whole business name (minus LLC/Inc) as consecutive whole words."""
    words = [w for w in _words(re.sub(r"(?i)\bL\.?L\.?C\b\.?", " ", name)) if w not in _ENTITY]
    if len(words) < 2 or len("".join(words)) < 6:
        return False  # one word or a couple of letters could be anybody
    return f" {' '.join(words)} " in f" {' '.join(_words(text))} "


def _id_in_text(value: str | None, text: str) -> bool:
    """A state license number or business ID, as a whole token."""
    raw = str(value or "").strip()
    token = raw.split()[-1] if raw else ""
    core = re.sub(r"[^A-Za-z0-9]", "", token)
    if len(core) < 9:  # short numbers (CCB 221811) also occur as prices, ZIPs and phone fragments
        prefix = re.sub(r"[^A-Za-z]", "", raw.split()[0]) if " " in raw else ""
        return bool(prefix and len(core) >= 4 and
                    re.search(rf"(?i)\b{prefix}\W{{0,3}}(?:(?:license|lic|no|number)\W{{0,3}}){{0,2}}{core}\b", text))
    return bool(re.search(r"(?i)(?<![A-Za-z0-9])" + r"[\s*-]?".join(map(re.escape, core)) + r"(?![A-Za-z0-9])", text))


def _address_in_text(address: str | None, zip5: str | None, text: str) -> bool:
    """Street number and street name together on the page, with the ZIP code."""
    m = re.match(r"\s*(\d+)\s+(.+?)(?:,|$)", str(address or ""))
    if not (m and zip5):
        return False
    street = [w for w in _words(m.group(2)) if w not in {"n", "s", "e", "w", "ne", "nw", "se", "sw"} and len(w) > 1]
    if not street:
        return False
    low = " ".join(_words(text))
    return bool(re.search(rf"\b{m.group(1)}\b(?: [nsew]{{1,2}})? {re.escape(street[0])}\b", low)
                and re.search(rf"\b{re.escape(str(zip5)[:5])}\b", low))


def website_proof(rec: dict, text: str, site_phones, trusted_phones: set[str]) -> str | None:
    """Why this site is the business's own, or None if the site doesn't prove it.

    `trusted_phones` must come from a registry or a person, never from a scraped website.
    """
    if len(phone_digits(",".join(site_phones))) > MAX_PHONES_ON_OWN_SITE:
        return None
    for p in sorted(trusted_phones):
        if p in phone_digits(",".join(site_phones)) or phone_in_text(p, text):
            return f"Site shows the business's phone number ({p[:3]}) {p[3:6]}-{p[6:]}"
    for col, label in (("LicenseNumber", "license number"), ("UBI", "state business ID")):
        if _id_in_text(rec.get(col), text):
            return f"Site shows the business's {label} {rec[col]}"
    if full_name_in_text(rec.get("VendorName") or "", text) and _address_in_text(rec.get("Address"), rec.get("Zip"), text):
        return "Site shows the business's full name and street address"
    return None


def email_belongs(email: str, website: str | None) -> bool:
    """On the website's own domain, or a personal mailbox provider."""
    from enrich import _registered_domain
    from urllib.parse import urlparse
    if "@" not in email:
        return False
    domain = _registered_domain(email.rsplit("@", 1)[1].strip().lower())
    if domain in MAILBOX_PROVIDERS:
        return True
    site = str(website or "")
    host = urlparse(site if "//" in site else f"//{site}").hostname or ""
    return bool(host) and domain == _registered_domain(host)


# --------------------------------------------------------------------------- #
# Where each saved value came from: {"Email": "https://site/contact", "Phone": "https://data.wa.gov/..."}
# --------------------------------------------------------------------------- #

def load_sources(value) -> dict:
    try:
        data = json.loads(value) if value else {}
        return data if isinstance(data, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def dump_sources(sources: dict) -> str | None:
    return json.dumps(sources, ensure_ascii=False) if sources else None
