"""Playlist Manager on Tidal.

Lists the user's own playlists, reads one in full, and changes them: reorder items, copy or
move items between playlists, remove items, create and delete playlists.

What this code relies on, checked against the live Tidal API on 2027-01-01:

- A page of playlist items holds at most 100; asking for more is refused.
- Every change must send the playlist's current ETag in `If-None-Match`. A stale or
  missing one is refused with 412. The ETag changes with every change to the playlist.
- Adding: `toIndex` is a position in the current list. Tracks already in the playlist are
  skipped (`onDupes=SKIP`), unknown ids are skipped too, and the response lists only the
  ids that were added.
- Moving: `toIndex` is a position in the list once the moved items have been taken out.
- Removing takes the items' current indices.
- Indices count videos as well as tracks, so items are read from `/items`, not `/tracks`.

Every change names the items by index *and* id. Before changing anything the indices are
checked against Tidal: if the playlist no longer holds those items at those positions (it
was edited somewhere else), nothing is changed and `PlaylistChanged` is raised.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from tidalapi.exceptions import TidalAPIError

PAGE = 100          # Tidal's maximum page size for playlist items
LIST_PAGE = 50      # page size when listing the user's playlists
MAX_ITEMS = 5000    # items of one playlist the Manager will load
MAX_BATCH = 500     # items one change may name
_WORKERS = 4

_IMAGES = "https://resources.tidal.com/images"


class ManagerError(Exception):
    """A problem the client should be told about. `code` is stable; the message is for people."""
    status = 400
    code = "bad_request"

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code


class PlaylistChanged(ManagerError):
    status = 409
    code = "playlist_changed"


class NotEditable(ManagerError):
    status = 403
    code = "not_editable"


class PlaylistNotFound(ManagerError):
    status = 404
    code = "playlist_not_found"


class TidalUnavailable(ManagerError):
    status = 502
    code = "tidal_unavailable"


# ---- talking to Tidal ------------------------------------------------------------------

def _send(session, method, path, *, params=None, data=None, etag=None, base_url=None):
    headers = {"If-None-Match": etag} if etag else None
    try:
        response = session.request.basic_request(
            method, path, params=params, data=data, headers=headers, base_url=base_url
        )
    except TidalAPIError as e:
        raise TidalUnavailable(f"Tidal did not answer: {e}") from e
    status = response.status_code
    if status < 400:
        return response
    if status == 404:
        raise PlaylistNotFound("That playlist does not exist any more.")
    if status == 412:
        raise PlaylistChanged("The playlist changed in Tidal.")
    if status == 429:
        raise TidalUnavailable("Tidal is asking us to slow down. Try again in a minute.", status=429, code="rate_limited")
    message = ""
    try:
        message = response.json().get("userMessage", "")
    except ValueError:
        pass
    if status == 400 and "indices" in message.lower():
        raise PlaylistChanged("The playlist changed in Tidal.")
    if status == 403:
        raise NotEditable("Tidal does not let you change this playlist.")
    raise TidalUnavailable(f"Tidal refused the request ({status}). {message}".strip())


def _image(uuid, size):
    return f"{_IMAGES}/{uuid.replace('-', '/')}/{size}x{size}.jpg" if uuid else None


def _summary(session, playlist, etag=None):
    creator = playlist.get("creator") or {}
    return {
        "id": playlist["uuid"],
        "name": playlist.get("title") or "Untitled",
        "description": playlist.get("description") or "",
        "image": playlist.get("customImageUrl") or _image(playlist.get("squareImage"), 320),
        "tracks_total": int(playlist.get("numberOfTracks") or 0) + int(playlist.get("numberOfVideos") or 0),
        "editable": playlist.get("type") == "USER" and str(creator.get("id")) == str(session.user.id),
        "updated_at": playlist.get("lastUpdated"),
        "version": etag.strip('"') if etag else None,
    }


class _Meta:
    """A playlist as Tidal has it right now: its summary and the ETag a change must send."""

    def __init__(self, session, playlist_id):
        response = _send(session, "GET", f"playlists/{playlist_id}")
        self.etag = response.headers["etag"]
        self.summary = _summary(session, response.json(), self.etag)
        self.total = self.summary["tracks_total"]
        self.editable = self.summary["editable"]

    def require_editable(self):
        if not self.editable:
            raise NotEditable(f"“{self.summary['name']}” is not yours to change.")


def _item(entry):
    item = entry.get("item") or {}
    album = item.get("album") or {}
    artists = [a.get("name") for a in (item.get("artists") or []) if a.get("name")]
    if not artists and (item.get("artist") or {}).get("name"):
        artists = [item["artist"]["name"]]
    name = item.get("title") or "Untitled"
    if item.get("version"):
        name = f"{name} ({item['version']})"
    return {
        "uid": item.get("itemUuid") or f"{item.get('id')}@{item.get('index')}",
        "id": str(item.get("id")),
        "kind": "video" if entry.get("type") == "video" else "track",
        "name": name,
        "artist": ", ".join(artists) or "Unknown artist",
        "album": album.get("title") or "",
        "duration_ms": int(item.get("duration") or 0) * 1000,
        "image": _image(album.get("cover") or item.get("imageId"), 160),
        "explicit": bool(item.get("explicit")),
        "available": item.get("allowStreaming", True) is not False,
    }


def _page(session, playlist_id, offset, limit=PAGE):
    response = _send(session, "GET", f"playlists/{playlist_id}/items", params={"limit": limit, "offset": offset})
    return response.headers.get("etag"), response.json().get("items", [])


def _pages(session, playlist_id, offsets):
    """[(etag, entries)] for each offset, in the order given."""
    offsets = list(offsets)
    if len(offsets) <= 1:
        return [_page(session, playlist_id, offset) for offset in offsets]
    with ThreadPoolExecutor(min(_WORKERS, len(offsets))) as pool:
        return list(pool.map(lambda offset: _page(session, playlist_id, offset), offsets))


# ---- validating what the client sent ---------------------------------------------------

def parse_items(raw) -> list[dict]:
    """[{index, id}] sorted by index. Refuses anything malformed."""
    if not isinstance(raw, list) or not raw:
        raise ManagerError("Name at least one song.")
    if len(raw) > MAX_BATCH:
        raise ManagerError(f"That is more than {MAX_BATCH} songs at once. Do it in smaller groups.")
    items, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ManagerError("Each song needs an index and an id.")
        index, track_id = entry.get("index"), entry.get("id")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or track_id in (None, ""):
            raise ManagerError("Each song needs an index and an id.")
        if index in seen:
            raise ManagerError("The same position was named twice.")
        seen.add(index)
        items.append({"index": index, "id": str(track_id)})
    return sorted(items, key=lambda item: item["index"])


def _playlist_id(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManagerError("A playlist id is required.")
    return value.strip()


def _verify(session, meta: _Meta, playlist_id, items):
    """Raise PlaylistChanged unless the playlist holds exactly these ids at these indices."""
    if any(item["index"] >= meta.total for item in items):
        raise PlaylistChanged("The playlist changed in Tidal.")
    offsets = sorted({(item["index"] // PAGE) * PAGE for item in items})
    found = {}
    for offset, (_etag, entries) in zip(offsets, _pages(session, playlist_id, offsets)):
        for position, entry in enumerate(entries):
            found[offset + position] = str((entry.get("item") or {}).get("id"))
    for item in items:
        if found.get(item["index"]) != item["id"]:
            raise PlaylistChanged("The playlist changed in Tidal.")


def _indices(items):
    return ",".join(str(item["index"]) for item in items)


# ---- reading ---------------------------------------------------------------------------

def list_playlists(session) -> list[dict]:
    """The playlists the user created, in Tidal's order."""
    playlists, offset = [], 0
    while True:
        body = _send(
            session, "GET", f"users/{session.user.id}/playlists", params={"limit": LIST_PAGE, "offset": offset}
        ).json()
        page = body.get("items", [])
        playlists.extend(_summary(session, playlist) for playlist in page)
        offset += LIST_PAGE
        if not page or offset >= int(body.get("totalNumberOfItems") or 0):
            return playlists


def read_playlist(session, playlist_id, *, max_items=MAX_ITEMS) -> dict:
    """One playlist with all of its items (up to max_items), in order."""
    playlist_id = _playlist_id(playlist_id)
    for attempt in range(2):
        meta = _Meta(session, playlist_id)
        wanted = min(meta.total, max_items)
        pages = _pages(session, playlist_id, range(0, wanted, PAGE))
        # A page read while the playlist was being edited belongs to another version.
        if all(etag == meta.etag for etag, _ in pages) or attempt == 1:
            break
    tracks = [_item(entry) for _etag, entries in pages for entry in entries][:wanted]
    return {**meta.summary, "tracks": tracks, "truncated": meta.total > len(tracks)}


# ---- changing --------------------------------------------------------------------------

def reorder(session, playlist_id, raw_items, to_index) -> dict:
    """Move items within a playlist so they sit, in their current order, before the item
    that is at `to_index` now (`to_index` == length puts them last)."""
    playlist_id = _playlist_id(playlist_id)
    items = parse_items(raw_items)
    if isinstance(to_index, bool) or not isinstance(to_index, int) or to_index < 0:
        raise ManagerError("to_index must be a position in the playlist.")
    meta = _Meta(session, playlist_id)
    meta.require_editable()
    if to_index > meta.total:
        raise PlaylistChanged("The playlist changed in Tidal.")
    _verify(session, meta, playlist_id, items)

    # Tidal wants the position in the list without the moved items.
    target = to_index - sum(1 for item in items if item["index"] < to_index)
    already_there = [item["index"] for item in items] == list(range(target, target + len(items)))
    if not already_there:
        _send(session, "POST", f"playlists/{playlist_id}/items/{_indices(items)}",
              data={"toIndex": target}, etag=meta.etag)
        meta = _Meta(session, playlist_id)
    return {"playlist": meta.summary, "moved": len(items), "position": target}


def _add(session, meta: _Meta, playlist_id, track_ids, position) -> list[str]:
    """Add ids at `position`, keeping their order. Returns the ids Tidal actually added."""
    added, etag = [], meta.etag
    for start in range(0, len(track_ids), PAGE):
        chunk = track_ids[start:start + PAGE]
        response = _send(
            session, "POST", f"playlists/{playlist_id}/items", params={"limit": PAGE}, etag=etag,
            data={
                "onArtifactNotFound": "SKIP",
                "onDupes": "SKIP",
                "trackIds": ",".join(chunk),
                "toIndex": position + len(added),
            },
        )
        added.extend(str(track_id) for track_id in (response.json().get("addedItemIds") or []))
        if start + PAGE < len(track_ids):
            etag = _Meta(session, playlist_id).etag
    return added


def _ids_in(session, playlist_id, total) -> set[str]:
    pages = _pages(session, playlist_id, range(0, total, PAGE))
    return {str((entry.get("item") or {}).get("id")) for _etag, entries in pages for entry in entries}


def transfer(session, source_id, target_id, raw_items, *, copy: bool, to_index=None) -> dict:
    """Copy or move items from one playlist to another.

    A song the target already has is not added twice. A move only takes out of the source
    what is known to be in the target afterwards, so a song Tidal could not add stays put.
    """
    source_id, target_id = _playlist_id(source_id), _playlist_id(target_id)
    if source_id == target_id:
        raise ManagerError("Source and target are the same playlist.")
    items = parse_items(raw_items)
    if to_index is not None and (isinstance(to_index, bool) or not isinstance(to_index, int) or to_index < 0):
        raise ManagerError("to_index must be a position in the playlist.")

    target = _Meta(session, target_id)
    target.require_editable()
    source = None
    if not copy:
        source = _Meta(session, source_id)
        source.require_editable()
        _verify(session, source, source_id, items)

    ids = list(dict.fromkeys(item["id"] for item in items))
    position = target.total if to_index is None else min(to_index, target.total)
    added = _add(session, target, target_id, ids, position)
    target = _Meta(session, target_id)

    added_set = set(added)
    already, failed = [], []
    not_added = [track_id for track_id in ids if track_id not in added_set]
    if not_added:
        in_target = _ids_in(session, target_id, target.total)
        already = [track_id for track_id in not_added if track_id in in_target]
        failed = [track_id for track_id in not_added if track_id not in in_target]

    result = {
        "added": added,
        "already_in_target": already,
        "failed": failed,
        "position": position,
        "target": target.summary,
        "source": None,
        "removed_indices": [],
        "remove_failed": False,
    }
    if copy:
        return result

    landed = added_set | set(already)
    leaving = [item for item in items if item["id"] in landed]
    if leaving:
        try:
            _send(session, "DELETE", f"playlists/{source_id}/items/{_indices(leaving)}", etag=source.etag)
            result["removed_indices"] = [item["index"] for item in leaving]
        except ManagerError:
            # The songs are in the target; taking them out of the source did not work.
            result["remove_failed"] = True
    result["source"] = _Meta(session, source_id).summary
    return result


def remove(session, playlist_id, raw_items) -> dict:
    playlist_id = _playlist_id(playlist_id)
    items = parse_items(raw_items)
    meta = _Meta(session, playlist_id)
    meta.require_editable()
    _verify(session, meta, playlist_id, items)
    _send(session, "DELETE", f"playlists/{playlist_id}/items/{_indices(items)}", etag=meta.etag)
    return {"playlist": _Meta(session, playlist_id).summary, "removed": len(items)}


def create_playlist(session, name, description="") -> dict:
    name = (name or "").strip() if isinstance(name, str) else ""
    if not name:
        raise ManagerError("Give the playlist a name.")
    if len(name) > 200:
        raise ManagerError("That name is too long.")
    body = _send(
        session, "PUT", "my-collection/playlists/folders/create-playlist",
        base_url=session.config.api_v2_location,
        params={"name": name, "description": (description or "")[:500], "folderId": "root"},
    ).json()
    created = body.get("data") or {}
    if not created.get("uuid"):
        raise TidalUnavailable("Tidal did not confirm the new playlist.")
    return _Meta(session, created["uuid"]).summary


def delete_playlist(session, playlist_id) -> dict:
    playlist_id = _playlist_id(playlist_id)
    meta = _Meta(session, playlist_id)
    meta.require_editable()
    _send(session, "DELETE", f"playlists/{playlist_id}")
    return {"deleted": playlist_id, "name": meta.summary["name"]}
