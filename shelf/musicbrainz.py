"""Record lookups in MusicBrainz: a barcode or an artist and title in, pressings out.

MusicBrainz is free and needs no account. Its rules: about one request per second, and a
User-Agent that says who is asking. When it is busy it answers 503 and expects a retry.

Answers are cached in `shelf_lookups`, so scanning the same record again costs nothing.
"""
import hashlib
import os
import re
import threading
import time
from datetime import datetime, timedelta

import requests

from models import ShelfLookup, db

API = "https://musicbrainz.org/ws/2/release/"
COVERS = "https://coverartarchive.org"

MIN_INTERVAL_S = 1.1     # between two requests from this process
# MusicBrainz sheds load by answering "busy" (503, Retry-After: 1) to a share of all
# searches, whoever asks. Measured on 2027-01-01: about two out of three. So a lookup
# keeps asking, one request a second, for a few seconds before it gives up.
TRIES = 7
MAX_RETRY_AFTER_S = 5
TIMEOUT_S = 10
MAX_MATCHES = 25
HIT_TTL = timedelta(days=30)
MISS_TTL = timedelta(days=1)   # a record missing today may be added tomorrow
MAX_SEARCH_CHARS = 200
MAX_TERMS = 12

# What this server calls itself. MusicBrainz asks for an app name and a contact (a URL or
# an e-mail); set MUSICBRAINZ_USER_AGENT to send one, e.g. "MyApp/1.0 ( https://my.app )".
# The default names nobody.
DEFAULT_USER_AGENT = "record-shelf/1.0"

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class CatalogError(Exception):
    code = "catalog_error"
    status = 400


class BadBarcode(CatalogError):
    code = "bad_barcode"


class BadSearch(CatalogError):
    code = "bad_search"


class CatalogUnavailable(CatalogError):
    code = "catalog_unavailable"
    status = 503


# ---- barcodes --------------------------------------------------------------------------

def _check_digit_ok(digits: str) -> bool:
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def barcode_forms(raw) -> list:
    """The ways one barcode may be stored. A US record's 12-digit UPC and the 13-digit
    EAN a scanner reads from it are the same number with a leading zero."""
    digits = re.sub(r"[\s\-]", "", str(raw if raw is not None else ""))
    if not digits.isdigit() or len(digits) not in (8, 12, 13):
        raise BadBarcode("A barcode has 8, 12 or 13 digits.")
    if not _check_digit_ok(digits):
        raise BadBarcode("That number is not a valid barcode. Check the digits.")
    if len(digits) == 12:
        return [digits, "0" + digits]
    if len(digits) == 13 and digits.startswith("0"):
        return [digits, digits[1:]]
    return [digits]


def canonical_barcode(raw) -> str:
    """One spelling per barcode: a 12-digit UPC is written as its 13-digit EAN."""
    digits = barcode_forms(raw)[0]
    return "0" + digits if len(digits) == 12 else digits


# ---- reading a release -----------------------------------------------------------------

def _artist(credit) -> str:
    return "".join((c.get("name") or "") + (c.get("joinphrase") or "") for c in credit or []).strip()


def _format(media) -> tuple:
    """('2×12" Vinyl + CD', 'vinyl') from the release's discs."""
    counts = {}
    for medium in media or []:
        name = (medium.get("format") or "").strip()
        if name:
            counts[name] = counts.get(name, 0) + 1
    if not counts:
        return None, None
    text = " + ".join(f"{n}×{name}" if n > 1 else name for name, n in counts.items())
    names = " ".join(counts).lower()
    if "vinyl" in names or "shellac" in names or "flexi" in names:
        kind = "vinyl"
    elif "cassette" in names:
        kind = "cassette"
    elif "cd" in names:
        kind = "cd"
    elif set(counts) == {"Digital Media"}:
        kind = "digital"
    else:
        kind = "other"
    return text[:160], kind


def _year(date):
    match = re.match(r"^(\d{4})", date or "")
    return int(match.group(1)) if match else None


def cover_urls(release_id, release_group_id=None) -> tuple:
    """(this pressing's cover, any pressing's cover). Either may turn out not to exist;
    the client falls back from one to the other to a placeholder."""
    cover = f"{COVERS}/release/{release_id}/front-250" if UUID.match(release_id or "") else None
    alt = f"{COVERS}/release-group/{release_group_id}/front-250" if UUID.match(release_group_id or "") else None
    return cover, alt


def _release(raw) -> dict:
    label = next(iter(raw.get("label-info") or []), {}) or {}
    group_id = (raw.get("release-group") or {}).get("id")
    text, kind = _format(raw.get("media"))
    cover, cover_alt = cover_urls(raw.get("id"), group_id)
    return {
        "source": "musicbrainz",
        "source_id": raw.get("id"),
        "release_group_id": group_id,
        "title": raw.get("title") or "",
        "artist": _artist(raw.get("artist-credit")),
        "year": _year(raw.get("date")),
        "country": raw.get("country"),
        "label": (label.get("label") or {}).get("name"),
        "catalog_number": label.get("catalog-number"),
        "format": text,
        "medium": kind,
        "barcode": raw.get("barcode") or None,
        "track_count": raw.get("track-count"),
        "note": raw.get("disambiguation") or None,
        "cover": cover,
        "cover_alt": cover_alt,
    }


def _releases(payload) -> list:
    found = [_release(raw) for raw in (payload or {}).get("releases") or [] if raw.get("id") and raw.get("title")]
    # Things you can put on a shelf first; downloads last. Otherwise MusicBrainz's order.
    return sorted(found, key=lambda release: release["medium"] == "digital")


# ---- talking to MusicBrainz ------------------------------------------------------------

_lock = threading.Lock()
_last_call = float("-inf")
_sleep = time.sleep


def _get(params):
    """One HTTP request. Returns (status, json or None, seconds the server asked us to
    wait or None); status None when the request never arrived."""
    headers = {
        "User-Agent": os.environ.get("MUSICBRAINZ_USER_AGENT") or DEFAULT_USER_AGENT,
        "Accept": "application/json",
    }
    try:
        response = requests.get(API, params=params, headers=headers, timeout=TIMEOUT_S)
    except requests.RequestException:
        return None, None, None
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        wait = None
    try:
        return response.status_code, response.json(), wait
    except ValueError:
        return response.status_code, None, wait


def _fetch(query: str) -> dict:
    global _last_call
    params = {"query": query, "fmt": "json", "limit": MAX_MATCHES}
    for attempt in range(1, TRIES + 1):
        with _lock:  # one request at a time, spaced out
            wait = _last_call + MIN_INTERVAL_S - time.monotonic()
            if wait > 0:
                _sleep(wait)
            try:
                status, payload, retry_after = _get(params)
            finally:
                _last_call = time.monotonic()
        if status == 200 and isinstance(payload, dict):
            return payload
        if status is not None and status not in (429, 500, 502, 503, 504):
            break  # it understood and refused: asking again will not help
        # The spacing between requests already covers the usual "Retry-After: 1".
        extra = min(retry_after or 0, MAX_RETRY_AFTER_S) - MIN_INTERVAL_S
        if attempt < TRIES and extra > 0:
            _sleep(extra)
    raise CatalogUnavailable("The record database is not answering right now. Try again in a moment.")


def _cached(key: str, query: str) -> list:
    if len(key) > 255:
        key = key.split(":", 1)[0] + ":sha256:" + hashlib.sha256(key.encode()).hexdigest()
    row = db.session.get(ShelfLookup, key)
    now = datetime.utcnow()
    if row is not None and now - row.fetched_at < (HIT_TTL if row.results else MISS_TTL):
        return row.results or []
    results = _releases(_fetch(query))
    try:
        if row is None:
            db.session.add(ShelfLookup(key=key, results=results, fetched_at=now))
        else:
            row.results, row.fetched_at = results, now
        db.session.commit()
    except Exception:
        db.session.rollback()  # another request stored the same answer first; ours is as good
    return results


# ---- the two lookups -------------------------------------------------------------------

def by_barcode(raw) -> dict:
    forms = barcode_forms(raw)
    barcode = canonical_barcode(raw)
    return {"barcode": barcode, "matches": _cached(f"barcode:{barcode}", "barcode:(" + " OR ".join(forms) + ")")}


_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def _terms(text) -> list:
    if not isinstance(text, str):
        return []
    words = re.findall(r"\S+", text[:MAX_SEARCH_CHARS])
    terms = []
    for word in words[:MAX_TERMS]:
        if not re.search(r"\w", word):
            continue  # punctuation on its own
        # Lower case, so AND / OR / NOT typed by the user are words and not operators.
        terms.append(_LUCENE_SPECIAL.sub(r"\\\1", word.lower()))
    return terms


def search(artist, title) -> list:
    artist_terms, title_terms = _terms(artist), _terms(title)
    if sum(len(term) for term in artist_terms + title_terms) < 2:
        raise BadSearch("Type an artist, a title, or both.")
    parts = []
    if artist_terms:
        parts.append("artist:(" + " AND ".join(artist_terms) + ")")
    if title_terms:
        parts.append("release:(" + " AND ".join(title_terms) + ")")
    query = " AND ".join(parts)
    return _cached("search:" + query, query)
