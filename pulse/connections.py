"""
Pulse connection engine. Pure functions: library + cached catalog metadata in,
feed out. No network, no database.

For every artist the user liked recently it answers three questions:

1. similar_in_library  Which artists the user already likes are similar to this one?
2. shared_credits      Who worked on this artist's records (producer, engineer, writer,
                       player) and ALSO worked with other artists the user likes?
3. recommendations     What is the user still missing: similar artists, and other
                       artists the people behind this record have worked with.

Every connection carries the evidence it is based on, so the client can say WHY.

Inputs
------
library          see pulse/library.py
catalog_artists  {artist_id: {"similar": [...]|None, "bio": str|None, "works": [...]|None}}
catalog_albums   {album_id:  {"credits": [...]|None, "review": str|None}}
A missing entry / None means "not fetched yet"; an empty value means "nothing there".
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

VARIOUS_ARTISTS_ID = "2935"

# ---- credit roles -------------------------------------------------------------------

# Roles that say nothing about who shaped the record's sound.
_IGNORED_ROLE = re.compile(
    r"label|publish|copyright|^(main|primary) artist$|^artist$"
    r"|director|design|photo|artwork|liner|a&r|management|legal",
    re.I,
)

# First match wins, so "Mastering Engineer" is mastering, not engineering.
_ROLE_CATEGORIES = [
    ("mastering", re.compile(r"master", re.I)),
    ("production", re.compile(r"produc", re.I)),
    ("engineering", re.compile(r"mix|engineer|record|programm|studio personnel", re.I)),
    ("writing", re.compile(r"compos|lyric|writer|author|arrang", re.I)),
]

# How much a shared credit in each category says about a record's sound.
CATEGORY_WEIGHT = {
    "production": 3.0,
    "engineering": 2.0,
    "writing": 1.5,
    "performance": 1.5,
    "mastering": 0.5,
}
_CATEGORY_ORDER = sorted(CATEGORY_WEIGHT, key=CATEGORY_WEIGHT.get, reverse=True)

# A shared credit scores (weight here) x (weight there, summed with diminishing returns).
# Below this it is noise, e.g. two records that merely share a mastering engineer.
MIN_CREDIT_SCORE = 1.0
_DIMINISHING = 0.7

# How many people per artist we follow to "who else did they work with".
FOLLOW_PEOPLE = 3

# A person's credits page also lists one-off appearances (a cover of their song, a
# single guest spot). Tracks needed with another artist before it counts as a real tie:
# lenient when that artist is already in the library, strict when recommending one.
_MIN_TRACKS_FOR_TIE = {"production": 1, "engineering": 1, "writing": 3, "performance": 2}
_MIN_TRACKS_TO_RECOMMEND = {"production": 2, "engineering": 3, "writing": 4, "performance": 4}

# A writer or player "defines" an artist's records when they are on a liked track, or
# on at least this share of the tracks (or this many). Producers and engineers always do.
_DEFINING_SHARE = 0.3
_DEFINING_TRACKS = 4


def role_category(role: str) -> str | None:
    """Bucket a raw Tidal role name. None means the role should be ignored."""
    role = (role or "").strip()
    if not role or _IGNORED_ROLE.search(role):
        return None
    for category, pattern in _ROLE_CATEGORIES:
        if pattern.search(role):
            return category
    return "performance"


def best_category(roles) -> str | None:
    categories = {role_category(role) for role in roles}
    for category in _CATEGORY_ORDER:
        if category in categories:
            return category
    return None


def normalize_name(name: str) -> str:
    """Case-, accent- and punctuation-insensitive key for matching contributor names."""
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


# ---- dates --------------------------------------------------------------------------

def parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            # Tidal sends offsets like +0000, which older fromisoformat rejects.
            try:
                dt = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S.%f%z")
            except ValueError:
                return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---- library index ------------------------------------------------------------------

def index_library(library: dict) -> dict:
    """Per-artist view of the library.

    Returns {artist_id: {id, name, image, weight, track_count, album_count, track_ids,
    album_ids, events, first_like, last_like}} where `events` are the user's like actions attributed to
    that artist: (when, kind, payload), kind in track | album | artist.

    A liked track counts toward every artist on it (that is what makes an artist
    "in your library"), but the like EVENT belongs to its first-listed artist only,
    so a guest verse does not make someone a newly discovered artist.
    """
    artists = library.get("artists", {})
    albums = library.get("albums", {})
    index: dict[str, dict] = {}

    def entry(artist_id: str) -> dict | None:
        if artist_id == VARIOUS_ARTISTS_ID or artist_id not in artists:
            return None
        if artist_id not in index:
            ref = artists[artist_id]
            index[artist_id] = {
                "id": artist_id,
                "name": ref.get("name") or "",
                "image": ref.get("image"),
                "weight": 0.0,
                "track_count": 0,     # liked tracks the artist is on
                "album_count": 0,     # liked albums
                "track_ids": set(),   # liked tracks where they are the main artist
                "album_ids": set(),
                "events": [],
            }
        return index[artist_id]

    for track in library.get("tracks", []):
        when = parse_dt(track.get("added_at"))
        for position, artist_id in enumerate(track.get("artist_ids", [])):
            artist = entry(artist_id)
            if not artist:
                continue
            artist["track_count"] += 1
            artist["weight"] += 1.0
            if position == 0:
                artist["track_ids"].add(track["id"])
                if track.get("album_id"):
                    artist["album_ids"].add(track["album_id"])
                if when:
                    artist["events"].append((when, "track", track))

    for album in albums.values():
        liked_at = parse_dt(album.get("liked_at"))
        for position, artist_id in enumerate(album.get("artist_ids", [])):
            artist = entry(artist_id)
            if not artist:
                continue
            artist["album_ids"].add(album["id"])
            if liked_at:
                artist["weight"] += 3.0
                artist["album_count"] += 1
                if position == 0:
                    artist["events"].append((liked_at, "album", album))

    for artist_id, ref in artists.items():
        followed_at = parse_dt(ref.get("followed_at"))
        if followed_at:
            artist = entry(artist_id)
            if artist:
                artist["weight"] += 2.0
                artist["events"].append((followed_at, "artist", ref))

    for artist in index.values():
        artist["events"].sort(key=lambda event: event[0], reverse=True)
        artist["last_like"] = artist["events"][0][0] if artist["events"] else None
        artist["first_like"] = artist["events"][-1][0] if artist["events"] else None
    return index


def recent_artist_ids(index: dict, *, window_days: int, now: datetime, limit: int | None = None) -> list[str]:
    """Artists with a like inside the window, most recently liked first."""
    since = now - timedelta(days=window_days)
    recent = [a for a in index.values() if a["last_like"] and a["last_like"] >= since]
    recent.sort(key=lambda a: a["last_like"], reverse=True)
    ids = [a["id"] for a in recent]
    return ids[:limit] if limit else ids


# ---- credits graph ------------------------------------------------------------------

def build_credit_index(library: dict, catalog_albums: dict) -> dict:
    """{normalized person name: [{album_id, owner_ids, id, name, roles, track_ids, album_tracks}]}.

    `owner_ids` are the library artists a credit is attributed to: the album's
    artists, narrowed on compilations to the artists whose tracks carry the credit.
    """
    entries: list[dict] = []
    for album_id, album in library.get("albums", {}).items():
        cached = catalog_albums.get(album_id) or {}
        credits = cached.get("credits")
        owners = [a for a in album.get("artist_ids", []) if a != VARIOUS_ARTISTS_ID]
        for credit in credits or []:
            credit_owners = owners
            if "artists" in credit:  # compilation: only the artists this credit is on
                credit_owners = [a for a in owners if a in credit["artists"]]
            roles = [role for role in credit.get("roles", []) if role_category(role)]
            if roles and normalize_name(credit.get("name", "")) and credit_owners:
                entries.append(
                    {
                        "album_id": album_id,
                        "owner_ids": credit_owners,
                        "id": credit.get("id"),
                        "name": credit["name"],
                        "roles": roles,
                        "track_ids": credit.get("track_ids") or [],
                        "album_tracks": cached.get("track_count") or 0,
                    }
                )

    # Tidal now and then credits one person (one id) under a misspelt name
    # ("Neil Youngg"). An id is the stronger identity: file all of its credits
    # under the spelling it is credited with most often.
    spellings: dict[str, Counter] = defaultdict(Counter)
    for entry in entries:
        if entry["id"]:
            spellings[entry["id"]][entry["name"]] += 1
    by_name: dict[str, list[dict]] = defaultdict(list)
    for entry in entries:
        if entry["id"]:
            entry["name"] = spellings[entry["id"]].most_common(1)[0][0]
        by_name[normalize_name(entry["name"])].append(entry)
    return by_name


def _same_person(id_a, id_b) -> bool:
    """Same normalized name; only two DIFFERENT known ids prove they are two people."""
    return not (id_a and id_b and id_a != id_b)


def people_behind(artist: dict, credit_index: dict) -> dict:
    """Everyone credited on this artist's library records, most defining first.

    {name_key: {name, id, roles, album_ids, tracks, category, defining}}
    `defining` separates the people who shaped these records from one-off credits
    (the writers of a single cover, a guest on a track the user did not like).
    """
    people: dict[str, dict] = {}
    for key, entries in credit_index.items():
        for credit in entries:
            if artist["id"] not in credit["owner_ids"]:
                continue
            person = people.setdefault(
                key,
                {"name": credit["name"], "id": credit["id"], "roles": set(), "album_ids": [],
                 "tracks": 0, "album_tracks": 0, "on_liked": False},
            )
            if not _same_person(person["id"], credit["id"]):
                continue
            person["roles"].update(credit["roles"])
            person["album_ids"].append(credit["album_id"])
            person["tracks"] += max(len(credit["track_ids"]), 1)
            person["album_tracks"] += credit["album_tracks"]
            person["on_liked"] = person["on_liked"] or bool(artist["track_ids"].intersection(credit["track_ids"]))
            person["id"] = person["id"] or credit["id"]

    for person in people.values():
        person["category"] = best_category(person["roles"])
        share = person["tracks"] / person["album_tracks"] if person["album_tracks"] else 1.0
        person["defining"] = (
            person["category"] in ("production", "engineering")
            or person["on_liked"]
            or share >= _DEFINING_SHARE
            or person["tracks"] >= _DEFINING_TRACKS
        )
    return dict(
        sorted(
            people.items(),
            key=lambda kv: (-CATEGORY_WEIGHT[kv[1]["category"]], not kv[1]["on_liked"], -kv[1]["tracks"], kv[1]["name"]),
        )
    )


# Whose other work is most worth a lookup: the people who shape the sound first,
# songwriters last (their credits pages are mostly other people's covers).
_FOLLOW_ORDER = ["production", "engineering", "performance", "writing"]


def people_to_follow(artist: dict, credit_index: dict, *, limit: int = FOLLOW_PEOPLE) -> list[dict]:
    """The few people on this artist's records worth looking up elsewhere.

    They must define the records, have a Tidal id (no id, no credits page) and be
    more than the mastering engineer. An artist credited on their own records is
    followed too, on top of the limit: that is how a solo artist's production or
    session work for others shows up.
    """
    own_name = normalize_name(artist["name"])
    eligible = [
        person
        for person in people_behind(artist, credit_index).values()
        if person["defining"] and person["id"] and person["category"] in _FOLLOW_ORDER
    ]
    eligible.sort(
        key=lambda p: (_FOLLOW_ORDER.index(p["category"]), not p["on_liked"], -p["tracks"], p["name"])
    )
    out, others = [], 0
    for person in eligible:
        is_self = person["id"] == artist["id"] or normalize_name(person["name"]) == own_name
        if not is_self:
            if others == limit:
                continue
            others += 1
        out.append({"id": person["id"], "name": person["name"]})
    return out


def _ties(person_id: str | None, catalog_artists: dict, min_tracks: dict) -> list[dict]:
    """A person's ties to other artists from their credits page, minus one-offs."""
    works = (catalog_artists.get(person_id) or {}).get("works") if person_id else None
    out = []
    for work in works or []:
        categories = {role_category(role) for role in work.get("roles", [])} - {None}
        category = best_category(work.get("roles", []))
        if category in min_tracks and work.get("tracks", 0) >= min_tracks[category]:
            out.append({**work, "category": category, "categories": categories})
    return out


def shared_credits(
    artist: dict,
    library: dict,
    credit_index: dict,
    artist_index: dict,
    catalog_artists: dict,
    *,
    limit: int = 6,
) -> list[dict]:
    """People on this artist's records who also worked with other artists in the library.

    Evidence comes from two places: credits of other albums in the library, and (for
    the people we follow) their own credits page, which also covers records of a
    library artist that the user has not liked.
    """
    albums = library.get("albums", {})
    connections = []

    for key, person in people_behind(artist, credit_index).items():
        also_on = []
        seen_artists = set()

        for credit in credit_index[key]:
            if artist["id"] in credit["owner_ids"] or not _same_person(person["id"], credit["id"]):
                continue
            album = albums[credit["album_id"]]
            owner_id = credit["owner_ids"][0]
            owner = artist_index.get(owner_id) or {}
            seen_artists.add(owner_id)
            also_on.append(
                {
                    "artist": {"id": owner_id, "name": owner.get("name"), "image": owner.get("image")},
                    "album": {"id": album["id"], "title": album.get("title"), "cover": album.get("cover")},
                    "roles": sorted(credit["roles"]),
                    "category": best_category(credit["roles"]),
                }
            )

        for work in _ties(person["id"], catalog_artists, _MIN_TRACKS_FOR_TIE):
            other_id = work["artist"]["id"]
            if other_id == artist["id"] or other_id in seen_artists or other_id not in artist_index:
                continue
            seen_artists.add(other_id)
            other = artist_index[other_id]
            also_on.append(
                {
                    "artist": {"id": other_id, "name": other["name"], "image": other["image"]},
                    "album": work["albums"][0] if work.get("albums") else None,
                    "roles": [role for role in work["roles"] if role_category(role)],
                    "category": work["category"],
                }
            )

        if not also_on:
            continue
        also_on.sort(key=lambda item: -CATEGORY_WEIGHT[item["category"]])
        score = CATEGORY_WEIGHT[person["category"]] * sum(
            CATEGORY_WEIGHT[item["category"]] * _DIMINISHING**position for position, item in enumerate(also_on)
        )
        if score < MIN_CREDIT_SCORE:
            continue

        connections.append(
            {
                "person": {"name": person["name"], "id": person["id"]},
                "roles": sorted(person["roles"]),
                "category": person["category"],
                "on": [
                    {"id": album_id, "title": albums[album_id].get("title"), "cover": albums[album_id].get("cover")}
                    for album_id in dict.fromkeys(person["album_ids"])
                ][:4],
                "also_on": also_on[:8],
                "also_on_total": len(also_on),
                "score": round(score, 2),
            }
        )

    connections.sort(key=lambda c: -c["score"])
    return connections[:limit]


def key_people(library: dict, credit_index: dict, *, limit: int = 12) -> list[dict]:
    """The hidden hands of the library: people credited across the most different artists.

    Only production and engineering credits count, and an artist producing their own
    records does not make them a key person of their own work.
    """
    albums = library.get("albums", {})
    artists = library.get("artists", {})
    people = []
    for key, entries in credit_index.items():
        first_id = next((credit["id"] for credit in entries if credit["id"]), None)
        by_artist: dict[str, list[dict]] = defaultdict(list)
        for credit in entries:
            if best_category(credit["roles"]) not in ("production", "engineering"):
                continue
            if not _same_person(first_id, credit["id"]):
                continue
            for owner_id in credit["owner_ids"]:
                if normalize_name(artists.get(owner_id, {}).get("name", "")) != key:
                    by_artist[owner_id].append(credit)
        if len(by_artist) < 2:
            continue
        roles = {role for credits in by_artist.values() for credit in credits for role in credit["roles"]}
        album_ids = list(dict.fromkeys(c["album_id"] for credits in by_artist.values() for c in credits))
        people.append(
            {
                "person": {"name": entries[0]["name"], "id": first_id},
                "category": best_category(roles),
                "roles": sorted(role for role in roles if role_category(role) in ("production", "engineering")),
                "artist_count": len(by_artist),
                "album_count": len(album_ids),
                "artists": [
                    {"id": owner_id, "name": artists.get(owner_id, {}).get("name"), "image": artists.get(owner_id, {}).get("image")}
                    for owner_id in list(by_artist)[:8]
                ],
                "albums": [
                    {"id": album_id, "title": albums[album_id].get("title"), "cover": albums[album_id].get("cover")}
                    for album_id in album_ids[:8]
                ],
            }
        )
    people.sort(key=lambda p: (-p["artist_count"], -p["album_count"], p["person"]["name"]))
    return people[:limit]


# ---- similarity graph ---------------------------------------------------------------

def build_similarity(artist_index: dict, catalog_artists: dict) -> dict:
    """reverse[x] = library artists that list x as similar."""
    reverse: dict[str, set] = defaultdict(set)
    for artist_id in artist_index:
        for ref in (catalog_artists.get(artist_id) or {}).get("similar") or []:
            reverse[ref["id"]].add(artist_id)
    return reverse


def similar_in_library(artist: dict, artist_index: dict, catalog_artists: dict, reverse: dict, *, limit: int = 8) -> list[dict]:
    """Library artists similar to this one, in either direction, heaviest first."""
    listed = {ref["id"] for ref in (catalog_artists.get(artist["id"]) or {}).get("similar") or []}
    lists_me = reverse.get(artist["id"], set())
    out = []
    for other_id in (listed | lists_me) - {artist["id"]}:
        other = artist_index.get(other_id)
        if not other:
            continue
        out.append(
            {
                "id": other_id,
                "name": other["name"],
                "image": other["image"],
                "track_count": other["track_count"],
                "album_count": other["album_count"],
                "mutual": other_id in listed and other_id in lists_me,
                "_weight": other["weight"],
            }
        )
    out.sort(key=lambda item: (-item["_weight"], item["name"]))
    for item in out:
        del item["_weight"]
    return out[:limit]


# ---- recommendations ----------------------------------------------------------------

def recommendations(
    artist: dict,
    artist_index: dict,
    credit_index: dict,
    catalog_artists: dict,
    reverse: dict,
    *,
    limit: int = 6,
) -> list[dict]:
    """Artists the user does not have yet, each with the reason it is suggested.

    Two sources, merged per candidate:
    - similar:    Tidal's similar artists of this one.
    - via_people: artists that the people behind this record also worked with.
    Either kind is lifted when OTHER artists the user likes point at the same
    candidate as similar (returned as `also_similar_to`): that is what tells a
    producer's kindred records from the unrelated ones in a long career.
    The credit-based ones are what no "similar artists" rail shows, so up to two of
    them are always kept in the list.
    """
    own_name = normalize_name(artist["name"])
    candidates: dict[str, dict] = {}

    def candidate(ref: dict) -> dict | None:
        if (
            ref["id"] == artist["id"]
            or ref["id"] in artist_index
            or ref["id"] == VARIOUS_ARTISTS_ID
            or normalize_name(ref.get("name") or "") == own_name   # same act under another id
        ):
            return None
        return candidates.setdefault(
            ref["id"],
            {
                "artist": {"id": ref["id"], "name": ref.get("name"), "image": ref.get("image")},
                "similar": False,
                "also_similar_to": [],
                "also_similar_to_total": 0,
                "via_people": [],
                "score": 0.0,
            },
        )

    similar = (catalog_artists.get(artist["id"]) or {}).get("similar") or []
    for position, ref in enumerate(similar):
        item = candidate(ref)
        if item:
            item["similar"] = True
            item["score"] += (len(similar) - position) / len(similar)

    followed = {person["id"] for person in people_to_follow(artist, credit_index)}
    for person in people_behind(artist, credit_index).values():
        if person["id"] not in followed:
            continue
        for work in _ties(person["id"], catalog_artists, _MIN_TRACKS_TO_RECOMMEND):
            if work["categories"] <= {"writing", "mastering"}:
                continue  # writing-only ties are other people's covers of their songs
            item = candidate(work["artist"])
            if not item:
                continue
            item["via_people"].append(
                {
                    "person": {"name": person["name"], "id": person["id"]},
                    "roles_here": sorted(person["roles"]),
                    "category_here": person["category"],
                    "roles_there": [role for role in work["roles"] if role_category(role)],
                    "category_there": work["category"],
                    "tracks": work["tracks"],
                    "albums": work.get("albums", [])[:2],
                }
            )
            item["score"] += 0.3 + 0.4 * CATEGORY_WEIGHT[person["category"]] / 3 + 0.3 * min(work["tracks"], 10) / 10

    for candidate_id, item in candidates.items():
        backers = sorted(
            (artist_index[b] for b in reverse.get(candidate_id, set()) if b != artist["id"] and b in artist_index),
            key=lambda b: -b["weight"],
        )
        item["also_similar_to"] = [{"id": b["id"], "name": b["name"]} for b in backers[:3]]
        item["also_similar_to_total"] = len(backers)
        item["score"] += 1.2 * math.log1p(len(backers))

    # One act can sit in Tidal under several ids: keep the best-scored per name.
    by_name: dict[str, dict] = {}
    for item in sorted(candidates.values(), key=lambda c: -c["score"]):
        by_name.setdefault(normalize_name(item["artist"]["name"] or item["artist"]["id"]), item)
    ranked = list(by_name.values())

    top = ranked[:limit]
    credit_based = [c for c in ranked if c["via_people"]]
    wanted = min(2, len(credit_based)) - sum(1 for c in top if c["via_people"])
    for extra in [c for c in credit_based if c not in top][: max(0, wanted)]:
        # Swap out the weakest suggestion that is only "similar".
        for position in range(len(top) - 1, -1, -1):
            if not top[position]["via_people"]:
                top[position] = extra
                break
    top.sort(key=lambda c: -c["score"])
    for item in top:
        item["score"] = round(item["score"], 2)
    return top


# ---- feed ---------------------------------------------------------------------------

def _snippet(text: str | None, max_chars: int = 420) -> str | None:
    if not text:
        return None
    text = text.strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return (cut[: stop + 1] if stop > max_chars // 2 else cut.rsplit(" ", 1)[0] + "…").strip()


def _about(artist: dict, events: list, catalog_artists: dict, catalog_albums: dict, albums: dict) -> dict | None:
    """Something to read about the artist: their bio, else a review of a liked record."""
    bio = (catalog_artists.get(artist["id"]) or {}).get("bio")
    if bio:
        return {"kind": "bio", "text": _snippet(bio)}
    liked_album_ids = [
        payload.get("album_id") if kind == "track" else payload.get("id")
        for _when, kind, payload in events
        if kind in ("track", "album")
    ]
    for album_id in dict.fromkeys(liked_album_ids + sorted(artist["album_ids"])):
        review = (catalog_albums.get(album_id) or {}).get("review")
        if review and album_id in albums:
            return {"kind": "review", "text": _snippet(review), "album_title": albums[album_id].get("title")}
    return None


def _liked_item(event, albums: dict) -> dict:
    when, kind, payload = event
    if kind == "track":
        album = albums.get(payload.get("album_id")) or {}
        return {
            "type": "track",
            "id": payload["id"],
            "title": payload.get("title"),
            "album_id": payload.get("album_id"),
            "album_title": album.get("title"),
            "cover": album.get("cover"),
            "liked_at": when.isoformat(),
        }
    if kind == "album":
        return {
            "type": "album",
            "id": payload["id"],
            "title": payload.get("title"),
            "album_id": payload["id"],
            "album_title": payload.get("title"),
            "cover": payload.get("cover"),
            "liked_at": when.isoformat(),
        }
    return {"type": "artist", "id": payload["id"], "title": payload.get("name"), "liked_at": when.isoformat()}


def build_feed(
    library: dict,
    catalog_artists: dict,
    catalog_albums: dict,
    *,
    window_days: int = 60,
    now: datetime | None = None,
    limit: int = 30,
) -> dict:
    """The Pulse feed: one card per recently liked artist, newest like first."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=window_days)
    albums = library.get("albums", {})

    artist_index = index_library(library)
    credit_index = build_credit_index(library, catalog_albums)
    reverse = build_similarity(artist_index, catalog_artists)

    recent_ids = recent_artist_ids(artist_index, window_days=window_days, now=now)
    items = []
    for artist_id in recent_ids[:limit]:
        artist = artist_index[artist_id]
        cached = catalog_artists.get(artist_id) or {}
        events_in_window = [event for event in artist["events"] if event[0] >= since]
        home_album_ids = [album_id for album_id in artist["album_ids"] if album_id in albums]
        followed = people_to_follow(artist, credit_index)

        items.append(
            {
                "artist": {"id": artist_id, "name": artist["name"], "image": artist["image"]},
                "is_new": bool(artist["first_like"] and artist["first_like"] >= since),
                "first_like_at": artist["first_like"].isoformat() if artist["first_like"] else None,
                "last_like_at": artist["last_like"].isoformat(),
                "library_track_count": artist["track_count"],
                "liked": [_liked_item(event, albums) for event in events_in_window[:6]],
                "liked_total": len(events_in_window),
                "about": _about(artist, events_in_window, catalog_artists, catalog_albums, albums),
                "similar_in_library": similar_in_library(artist, artist_index, catalog_artists, reverse),
                "shared_credits": shared_credits(artist, library, credit_index, artist_index, catalog_artists),
                "recommendations": recommendations(artist, artist_index, credit_index, catalog_artists, reverse),
                "pending": {
                    "similar": cached.get("similar") is None,
                    "credits": any((catalog_albums.get(a) or {}).get("credits") is None for a in home_album_ids),
                    "people": any((catalog_artists.get(p["id"]) or {}).get("works") is None for p in followed),
                },
            }
        )

    return {
        "window_days": window_days,
        "items": items,
        "summary": {
            "artists_in_window": len(recent_ids),
            "new_artists": sum(
                1 for a in recent_ids if artist_index[a]["first_like"] and artist_index[a]["first_like"] >= since
            ),
            "likes_in_window": sum(
                1 for artist in artist_index.values() for event in artist["events"] if event[0] >= since
            ),
        },
        "key_people": key_people(library, credit_index),
    }
