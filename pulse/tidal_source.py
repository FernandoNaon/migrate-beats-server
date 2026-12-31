"""
Raw Tidal fetchers for Pulse. Pure I/O: every function takes a logged-in tidalapi
session and returns plain dicts/lists, so the rest of Pulse never touches tidalapi
objects (whose parsers raise on values they don't know, e.g. new artist role types).

Credits are not wrapped by tidalapi, so those go through its request layer directly.
"""
from __future__ import annotations

import time

from tidalapi.exceptions import TidalBackoffError

PAGE_SIZE = 100
VARIOUS_ARTISTS_ID = "2935"  # Tidal's catch-all "Various Artists"


class FetchFailed(Exception):
    """Tidal did not give a usable answer (outage, auth...).

    Distinct from "Tidal has nothing here" (a 404), which fetchers return as an empty
    value: an empty value gets cached for good, a failure must be retried later.
    """

    def __init__(self, path: str, status: int):
        super().__init__(f"Tidal request failed ({status}): {path}")
        self.status = status


class Throttled(FetchFailed):
    """Tidal is rate limiting us (or flagged the traffic). Stop asking for now:
    pushing on only prolongs the limit and can get the account banned."""

    def __init__(self, path: str, retry_after_s: float):
        super().__init__(path, 429)
        self.retry_after_s = retry_after_s


def image_url(uuid: str | None, size: int = 320) -> str | None:
    if not uuid:
        return None
    return f"https://resources.tidal.com/images/{uuid.replace('-', '/')}/{size}x{size}.jpg"


def _get(session, path: str, params: dict | None = None, *, retries: int = 3):
    """GET returning the parsed JSON, or None when Tidal says 404 (nothing there).

    Retries 5xx with a short backoff. A rate limit is never retried here: tidalapi
    holds every request back for a while after one, and we surface that as Throttled.
    Anything else that is not 200 / 404 raises FetchFailed.
    """
    delay = 1.5
    for attempt in range(retries + 1):
        try:
            response = session.request.basic_request("GET", path, params=params)
        except TidalBackoffError as exc:
            raise Throttled(path, exc.seconds_remaining) from exc
        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError:
                raise FetchFailed(path, status)
        if status == 404:
            return None
        if status == 429:
            raise Throttled(path, session.request.backoff_remaining())
        if status >= 500 and attempt < retries:
            time.sleep(delay)
            delay *= 2
            continue
        raise FetchFailed(path, status)
    raise FetchFailed(path, 0)


# ==================== FAVORITES ====================

def _artist_ref(artist: dict | None) -> dict | None:
    if not artist or artist.get("id") is None:
        return None
    return {"id": str(artist["id"]), "name": artist.get("name") or "", "image": image_url(artist.get("picture"))}


def _artist_refs(item: dict) -> list[dict]:
    """All artists on a track/album, primary first, without duplicates."""
    refs, seen = [], set()
    for artist in [item.get("artist")] + list(item.get("artists") or []):
        ref = _artist_ref(artist)
        if ref and ref["id"] not in seen:
            seen.add(ref["id"])
            refs.append(ref)
    return refs


def fetch_favorites(session, kind: str, cap: int) -> tuple[list[dict], bool]:
    """Fetch the user's favorite tracks / albums / artists, newest first.

    Returns (items, truncated). Each item is the raw Tidal object plus `added_at`.
    """
    assert kind in ("tracks", "albums", "artists")
    items: list[dict] = []
    offset = 0
    total = None
    while len(items) < cap:
        body = _get(
            session,
            f"users/{session.user.id}/favorites/{kind}",
            {"limit": PAGE_SIZE, "offset": offset, "order": "DATE", "orderDirection": "DESC"},
        )
        if not isinstance(body, dict):
            break
        page = body.get("items") or []
        total = body.get("totalNumberOfItems", total)
        for entry in page:
            raw = entry.get("item") or {}
            if raw.get("id") is None:
                continue
            raw["added_at"] = entry.get("created") or raw.get("dateAdded")
            items.append(raw)
        offset += PAGE_SIZE
        # Tidal drops unavailable items from a page, so a short page is NOT the end:
        # only the total (or an empty page) says we are done.
        if not page or total is None or offset >= total:
            break
    truncated = total is not None and offset < total
    return items[:cap], truncated


def track_summary(raw: dict) -> dict:
    album = raw.get("album") or {}
    return {
        "id": str(raw["id"]),
        "title": raw.get("title") or "",
        "artists": _artist_refs(raw),
        "album_id": str(album["id"]) if album.get("id") is not None else None,
        "album_title": album.get("title") or "",
        "cover": image_url(album.get("cover")),
        "added_at": raw.get("added_at"),
    }


def album_summary(raw: dict) -> dict:
    return {
        "id": str(raw["id"]),
        "title": raw.get("title") or "",
        "artists": _artist_refs(raw),
        "cover": image_url(raw.get("cover")),
        "release_date": raw.get("releaseDate"),
        "added_at": raw.get("added_at"),
    }


def artist_summary(raw: dict) -> dict:
    return {
        "id": str(raw["id"]),
        "name": raw.get("name") or "",
        "image": image_url(raw.get("picture")),
        "added_at": raw.get("added_at"),
    }


# ==================== CATALOG METADATA ====================

def fetch_similar(session, artist_id: str, limit: int = 30) -> list[dict]:
    """Artists Tidal considers similar. Empty list when Tidal has none."""
    body = _get(session, f"artists/{artist_id}/similar", {"limit": limit})
    if not isinstance(body, dict):
        return []
    out = []
    for raw in body.get("items") or []:
        ref = _artist_ref(raw)
        if ref and ref["id"] != str(artist_id):
            out.append(ref)
    return out


def fetch_bio(session, artist_id: str) -> str:
    """Artist biography as plain text ('' when Tidal has none)."""
    body = _get(session, f"artists/{artist_id}/bio")
    if not isinstance(body, dict):
        return ""
    return strip_wimp_links(body.get("summary") or body.get("text") or "")


def strip_wimp_links(text: str) -> str:
    """Tidal bios embed links as [wimpLink artistId="1"]Name[/wimpLink]; keep the name."""
    import re

    text = re.sub(r"\[wimpLink[^\]]*\]", "", text)
    text = text.replace("[/wimpLink]", "")
    text = re.sub(r"<br\s*/?>", "\n", text)
    return text.strip()


def fetch_album_credits(session, album_id: str) -> dict:
    """Everyone credited on an album, merged across its tracks.

    Returns {"title", "track_count", "credits": [{name, id, roles, track_ids}]}.
    `id` is the contributor's Tidal artist id when they have a page, else None;
    `track_ids` are the album tracks the person is credited on.

    On a compilation (tracks by different artists) each credit also carries
    `artists`: the ids of the track artists it belongs to, so a producer of one
    band's track is not pinned on every other band of the compilation.
    """
    merged: dict[tuple, dict] = {}
    title = ""
    track_count = 0
    track_artists: set[str] = set()
    offset = 0
    while True:
        body = _get(
            session,
            f"albums/{album_id}/items/credits",
            {"replace": "true", "includeContributors": "true", "offset": offset, "limit": PAGE_SIZE},
        )
        if not isinstance(body, dict):
            break
        page = body.get("items") or []
        total = body.get("totalNumberOfItems") or 0
        track_count = max(track_count, total)
        for entry in page:
            item = entry.get("item") or {}
            title = title or ((item.get("album") or {}).get("title") or "")
            artist_id = (item.get("artist") or {}).get("id")
            artist_id = str(artist_id) if artist_id is not None else None
            if artist_id:
                track_artists.add(artist_id)
            track_id = str(item["id"]) if item.get("id") is not None else None
            _merge_credits(merged, entry.get("credits") or [], artist_id, track_id)
        offset += PAGE_SIZE
        if not page or offset >= total:
            break

    if not merged:
        # Some releases only carry album-level credits.
        body = _get(session, f"albums/{album_id}/credits", {"limit": PAGE_SIZE})
        if isinstance(body, list):
            _merge_credits(merged, body, None, None)

    mixed = len(track_artists) > 1
    credits = sorted(merged.values(), key=lambda c: (-len(c["track_ids"]), c["name"]))
    for credit in credits:
        credit["roles"] = sorted(credit["roles"])
        credit["track_ids"] = sorted(credit["track_ids"])
        artists = sorted(credit.pop("artists"))
        if mixed:
            credit["artists"] = artists
    return {"title": title, "track_count": track_count, "credits": credits}


def _merge_credits(merged: dict, groups: list[dict], track_artist_id: str | None, track_id: str | None) -> None:
    """Fold one track's credit groups ([{type, contributors: [{name, id}]}]) into `merged`."""
    for group in groups:
        role = (group.get("type") or "").strip()
        if not role:
            continue
        for contributor in group.get("contributors") or []:
            name = (contributor.get("name") or "").strip()
            if not name:
                continue
            cid = str(contributor["id"]) if contributor.get("id") is not None else None
            entry = merged.setdefault(
                (name.casefold(), cid),
                {"name": name, "id": cid, "roles": set(), "track_ids": set(), "artists": set()},
            )
            entry["roles"].add(role)
            if track_artist_id:
                entry["artists"].add(track_artist_id)
            if track_id:
                entry["track_ids"].add(track_id)


def fetch_album_review(session, album_id: str) -> str:
    """Editorial album review as plain text ('' when Tidal has none)."""
    body = _get(session, f"albums/{album_id}/review")
    if not isinstance(body, dict):
        return ""
    return strip_wimp_links(body.get("text") or body.get("summary") or "")


WORKS_PAGE_SIZE = 50  # Tidal rejects bigger pages on this endpoint


def fetch_contributor_works(session, contributor_id: str, max_pages: int = 2) -> list[dict]:
    """Who else this person has worked with, from Tidal's per-person credits page.

    Tidal lists the person's credited tracks most popular first; we read the first
    `max_pages` pages and group them by track artist:
    [{artist: {id, name, image}, tracks: int, roles: [str], albums: [{id, title, cover}]}]
    sorted by track count. Empty when the person has no credits page.
    """
    params = {"artistId": contributor_id, "deviceType": "BROWSER", "locale": "en_US"}
    body = _get(session, "pages/contributor", params)
    if not isinstance(body, dict):
        return []

    paged = None
    for row in body.get("rows") or []:
        for module in row.get("modules") or []:
            if module.get("type") == "ITEM_LIST_WITH_ROLES":
                paged = module.get("pagedList") or {}
    if not paged:
        return []

    entries = list(paged.get("items") or [])
    total = paged.get("totalNumberOfItems") or len(entries)
    data_path = (paged.get("dataApiPath") or "").split("?")[0]
    offset = len(entries)
    pages = 1
    while data_path and offset < total and pages < max_pages:
        body = _get(session, data_path, {**params, "offset": offset, "limit": WORKS_PAGE_SIZE})
        if not isinstance(body, dict):
            break
        page = body.get("items") or []
        if not page:
            break
        entries.extend(page)
        offset += len(page)
        pages += 1

    by_artist: dict[str, dict] = {}
    for entry in entries:
        item = entry.get("item") or {}
        roles = [role.get("name") for role in entry.get("roles") or [] if role.get("name")]
        album = item.get("album") or {}
        for ref in _artist_refs(item)[:1]:  # credit the track's main artist only
            work = by_artist.setdefault(ref["id"], {"artist": ref, "tracks": 0, "roles": set(), "albums": {}})
            work["tracks"] += 1
            work["roles"].update(roles)
            if album.get("id") is not None and len(work["albums"]) < 4:
                work["albums"].setdefault(
                    str(album["id"]),
                    {"id": str(album["id"]), "title": album.get("title") or "", "cover": image_url(album.get("cover"))},
                )

    works = []
    for work in by_artist.values():
        works.append(
            {
                "artist": work["artist"],
                "tracks": work["tracks"],
                "roles": sorted(work["roles"]),
                "albums": list(work["albums"].values()),
            }
        )
    works.sort(key=lambda w: (-w["tracks"], w["artist"]["name"]))
    return works[:40]
