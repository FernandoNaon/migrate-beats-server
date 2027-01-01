"""An in-memory Tidal that behaves like the real playlist API did on 2027-01-01.

Covers only what manager/tidal.py uses. The behaviours that matter, each one observed on
the live API: pages of at most 100 items, an ETag that changes with every change and must
be sent back (412 otherwise), adds that skip songs already present and unknown ids, moves
whose target position counts the list without the moved items, 400 on a bad index.
"""
import itertools
import uuid
from types import SimpleNamespace


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.ok = status < 400

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeTidal:
    """Stands in for a logged-in tidalapi.Session."""

    def __init__(self, user_id="1001", catalog=range(1, 2001)):
        self.user = SimpleNamespace(id=user_id)
        self.config = SimpleNamespace(api_v2_location="https://v2.example/")
        self.access_token = "access"
        self.request = SimpleNamespace(basic_request=self._request)
        self.catalog = {str(track_id) for track_id in catalog}
        self.playlists = {}
        self.calls = []
        self._clock = itertools.count(1_700_000_000_000)
        self.before_change = None   # hook: called once before the next change is applied
        self.fail_next = None       # status code to answer the next request with

    # -- test helpers --
    def add_playlist(self, name, track_ids=(), *, owner=None, kind="USER"):
        playlist_id = str(uuid.uuid4())
        self.playlists[playlist_id] = {
            "uuid": playlist_id, "title": name, "description": "", "type": kind,
            "creator": {"id": self.user.id if owner is None else owner},
            "squareImage": "aaaa-bbbb", "items": [], "lastUpdated": next(self._clock),
        }
        self.playlists[playlist_id]["items"] = [self._entry(track_id) for track_id in track_ids]
        return playlist_id

    def ids(self, playlist_id):
        return [entry["item"]["id"] for entry in self.playlists[playlist_id]["items"]]

    def edit_elsewhere(self, playlist_id, track_ids):
        """As if the user changed the playlist in the Tidal app."""
        self.playlists[playlist_id]["items"] = [self._entry(track_id) for track_id in track_ids]
        self._touch(self.playlists[playlist_id])

    # -- internals --
    def _entry(self, track_id):
        return {"type": "track", "cut": None, "item": {
            "id": int(track_id), "title": f"Song {track_id}", "version": None, "duration": 180,
            "artist": {"name": f"Artist {int(track_id) % 7}"}, "artists": [{"name": f"Artist {int(track_id) % 7}"}],
            "album": {"title": f"Album {int(track_id) % 5}", "cover": "cccc-dddd"},
            "explicit": False, "allowStreaming": True, "itemUuid": str(uuid.uuid4()),
        }}

    def _touch(self, playlist):
        playlist["lastUpdated"] = next(self._clock)

    @staticmethod
    def _etag(playlist):
        return f'"{playlist["lastUpdated"]}"'

    def _json(self, playlist):
        body = {key: value for key, value in playlist.items() if key != "items"}
        body.update(numberOfTracks=len(playlist["items"]), numberOfVideos=0)
        return body

    def _request(self, method, path, params=None, data=None, headers=None, base_url=None):
        params, data, headers = params or {}, data or {}, headers or {}
        self.calls.append((method, path))
        if self.fail_next is not None:
            status, self.fail_next = self.fail_next, None
            return FakeResponse(status, {"status": status, "userMessage": "forced by the test"})
        parts = path.strip("/").split("/")

        if method == "GET" and parts[0] == "users" and parts[-1] == "playlists":
            own = [self._json(p) for p in self.playlists.values() if str(p["creator"]["id"]) == str(self.user.id)]
            offset, limit = int(params.get("offset", 0)), int(params.get("limit", 50))
            return FakeResponse(200, {"items": own[offset:offset + limit], "totalNumberOfItems": len(own)})

        if method == "PUT" and path.endswith("create-playlist"):
            playlist_id = self.add_playlist(params["name"])
            self.playlists[playlist_id]["description"] = params.get("description", "")
            return FakeResponse(200, {"data": self._json(self.playlists[playlist_id])})

        if parts[0] != "playlists" or parts[1] not in self.playlists:
            return FakeResponse(404, {"status": 404, "userMessage": "Playlist not found"})
        playlist = self.playlists[parts[1]]
        items = playlist["items"]

        if method == "GET" and len(parts) == 2:
            return FakeResponse(200, self._json(playlist), {"etag": self._etag(playlist)})

        if method == "GET" and parts[2] == "items":
            offset, limit = int(params.get("offset", 0)), int(params.get("limit", 100))
            if limit > 100:
                return FakeResponse(400, {"status": 400, "userMessage": "Invalid limit"})
            return FakeResponse(200, {"items": items[offset:offset + limit], "totalNumberOfItems": len(items)},
                                {"etag": self._etag(playlist)})

        # Everything below changes the playlist.
        if self.before_change is not None:
            hook, self.before_change = self.before_change, None
            hook()
        if str(playlist["creator"]["id"]) != str(self.user.id):
            return FakeResponse(403, {"status": 403, "userMessage": "Not allowed"})
        if method == "DELETE" and len(parts) == 2:
            del self.playlists[parts[1]]
            return FakeResponse(204)
        if headers.get("If-None-Match") != self._etag(playlist):
            return FakeResponse(412, {"status": 412, "userMessage": "You must send the correct Etag value"})

        if method == "POST" and len(parts) == 3 and parts[2] == "items":
            present = {str(entry["item"]["id"]) for entry in items}
            position = min(int(data["toIndex"]), len(items))
            added = []
            for track_id in data["trackIds"].split(","):
                if track_id in self.catalog and track_id not in present:
                    items.insert(position + len(added), self._entry(track_id))
                    present.add(track_id)
                    added.append(int(track_id))
            self._touch(playlist)
            return FakeResponse(200, {"lastUpdated": playlist["lastUpdated"], "addedItemIds": added})

        indices = [int(index) for index in parts[3].split(",")]
        if any(index < 0 or index >= len(items) for index in indices):
            return FakeResponse(400, {"status": 400, "subStatus": 1002, "userMessage": "Invalid indices"})
        if method == "POST":
            moved = [items[index] for index in sorted(indices)]
            rest = [entry for index, entry in enumerate(items) if index not in set(indices)]
            position = min(int(data["toIndex"]), len(rest))
            playlist["items"] = rest[:position] + moved + rest[position:]
            self._touch(playlist)
            return FakeResponse(200, {})
        if method == "DELETE":
            playlist["items"] = [entry for index, entry in enumerate(items) if index not in set(indices)]
            self._touch(playlist)
            return FakeResponse(200, {})
        return FakeResponse(405, {"status": 405, "userMessage": "Method not allowed"})
