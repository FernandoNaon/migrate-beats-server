"""
The user's liked library on Tidal, as one compact blob.

"Library" in Pulse means what the user explicitly liked: favorite tracks, albums and
followed artists. It is the ground truth for "what you already love", which every
connection is measured against.
"""
from __future__ import annotations

import base64
import gzip
import json
from datetime import datetime, timezone

from . import tidal_source as source

MAX_TRACKS = 5_000
MAX_ALBUMS = 2_000
MAX_ARTISTS = 2_000
SCHEMA_VERSION = 1


def encode_blob(library: dict) -> str:
    return base64.b64encode(gzip.compress(json.dumps(library).encode("utf-8"))).decode("ascii")


def decode_blob(blob: str | None) -> dict:
    if not blob:
        return {}
    return json.loads(gzip.decompress(base64.b64decode(blob)).decode("utf-8"))


def build_library(session) -> dict:
    """Fetch favorites from Tidal and normalize them into the library shape.

    {
      "tracks":  [{id, title, artist_ids, album_id, added_at}],   newest first
      "albums":  {album_id: {id, title, cover, artist_ids, release_date, liked_at}},
      "artists": {artist_id: {id, name, image, followed_at}},
    }
    Albums and artists include everything referenced by a liked track, with
    liked_at / followed_at set only when the user liked that album / artist itself.
    """
    raw_tracks, tracks_truncated = source.fetch_favorites(session, "tracks", MAX_TRACKS)
    raw_albums, albums_truncated = source.fetch_favorites(session, "albums", MAX_ALBUMS)
    raw_artists, artists_truncated = source.fetch_favorites(session, "artists", MAX_ARTISTS)

    artists: dict[str, dict] = {}
    albums: dict[str, dict] = {}
    tracks: list[dict] = []

    def remember_artists(refs: list[dict]) -> list[str]:
        ids = []
        for ref in refs:
            known = artists.setdefault(
                ref["id"], {"id": ref["id"], "name": ref["name"], "image": ref["image"], "followed_at": None}
            )
            if not known.get("image") and ref.get("image"):
                known["image"] = ref["image"]
            ids.append(ref["id"])
        return ids

    for raw in raw_tracks:
        track = source.track_summary(raw)
        artist_ids = remember_artists(track["artists"])
        if not artist_ids:
            continue
        if track["album_id"]:
            album = albums.setdefault(
                track["album_id"],
                {
                    "id": track["album_id"],
                    "title": track["album_title"],
                    "cover": track["cover"],
                    # Until (unless) the album itself is a favorite, its artists are
                    # the main artists of the tracks the user liked from it.
                    "artist_ids": [],
                    "release_date": None,
                    "liked_at": None,
                },
            )
            if artist_ids[0] not in album["artist_ids"]:
                album["artist_ids"].append(artist_ids[0])
        tracks.append(
            {
                "id": track["id"],
                "title": track["title"],
                "artist_ids": artist_ids,
                "album_id": track["album_id"],
                "added_at": track["added_at"],
            }
        )

    for raw in raw_albums:
        album = source.album_summary(raw)
        artist_ids = remember_artists(album["artists"])
        albums[album["id"]] = {
            "id": album["id"],
            "title": album["title"],
            "cover": album["cover"],
            "artist_ids": artist_ids,
            "release_date": album["release_date"],
            "liked_at": album["added_at"],
        }

    for raw in raw_artists:
        artist = source.artist_summary(raw)
        known = artists.setdefault(
            artist["id"], {"id": artist["id"], "name": artist["name"], "image": artist["image"], "followed_at": None}
        )
        known["followed_at"] = artist["added_at"]
        known["image"] = artist["image"] or known.get("image")

    return {
        "schema": SCHEMA_VERSION,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "tracks": tracks,
        "albums": albums,
        "artists": artists,
        "truncated": tracks_truncated or albums_truncated or artists_truncated,
    }


def counts(library: dict) -> dict:
    if not library:
        return {"tracks": 0, "albums": 0, "artists": 0}
    return {
        "tracks": len(library.get("tracks", [])),
        "albums": len(library.get("albums", {})),
        "artists": len(library.get("artists", {})),
    }
