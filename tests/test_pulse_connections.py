"""Tests for the Pulse connection engine (pure functions, synthetic library).

Run from the server root:  python -m unittest discover -s tests
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pulse import connections as c  # noqa: E402

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def days_ago(n):
    return (NOW - timedelta(days=n)).isoformat()


def artist(artist_id, name, followed_at=None):
    return {"id": artist_id, "name": name, "image": f"img-{artist_id}", "followed_at": followed_at}


def album(album_id, title, artist_ids, liked_at=None):
    return {"id": album_id, "title": title, "cover": f"cover-{album_id}", "artist_ids": artist_ids,
            "release_date": None, "liked_at": liked_at}


def track(track_id, title, artist_ids, album_id, added_days_ago):
    return {"id": track_id, "title": title, "artist_ids": artist_ids, "album_id": album_id,
            "added_at": days_ago(added_days_ago)}


def credit(name, roles, cid=None):
    return {"name": name, "id": cid, "roles": roles}


def make_library():
    """Two long-time favorites (Old Garage, Old Punk) and one band liked 5 days ago."""
    return {
        "artists": {
            "new": artist("new", "New Band"),
            "garage": artist("garage", "Old Garage"),
            "punk": artist("punk", "Old Punk"),
            "guest": artist("guest", "Guest Singer"),
        },
        "albums": {
            "new-lp": album("new-lp", "New LP", ["new"]),
            "garage-lp": album("garage-lp", "Garage LP", ["garage"], liked_at=days_ago(400)),
            "punk-lp": album("punk-lp", "Punk LP", ["punk"]),
        },
        "tracks": [
            track("t1", "Fresh Song", ["new", "guest"], "new-lp", 5),
            track("t2", "Garage One", ["garage"], "garage-lp", 400),
            track("t3", "Garage Two", ["garage"], "garage-lp", 390),
            track("t4", "Punk One", ["punk"], "punk-lp", 300),
        ],
    }


def make_catalog():
    artists = {
        "new": {
            "similar": [
                {"id": "garage", "name": "Old Garage", "image": None},
                {"id": "missing-a", "name": "Missing A", "image": None},
                {"id": "missing-b", "name": "Missing B", "image": None},
            ],
            "bio": "New Band formed in a garage. They play loud.",
        },
        "garage": {"similar": [{"id": "missing-b", "name": "Missing B", "image": None}], "bio": None},
        "punk": {
            "similar": [
                {"id": "new", "name": "New Band", "image": None},
                {"id": "missing-b", "name": "Missing B", "image": None},
            ],
            "bio": None,
        },
    }
    albums = {
        "new-lp": {"credits": [
            credit("Pat Producer", ["Producer"], "p1"),
            credit("Max Master", ["Mastering Engineer"], "m1"),
            credit("Common Name", ["Mixer"], "x1"),
            credit("New Band", ["Composer", "Main Artist"]),
            credit("Big Label", ["Record Label"]),
        ]},
        "garage-lp": {"credits": [
            credit("Max Master", ["Mastering"], "m1"),
            credit("Common Name", ["Mixer"], "x2"),   # same name, different person
            credit("Big Label", ["Record Label"]),
        ]},
        "punk-lp": {"credits": [
            credit("pat producer", ["Producer", "Mixer"]),   # no id, different casing
        ]},
    }
    return artists, albums


class RoleCategoryTests(unittest.TestCase):
    def test_buckets(self):
        self.assertEqual(c.role_category("Producer"), "production")
        self.assertEqual(c.role_category("Co-Producer"), "production")
        self.assertEqual(c.role_category("Mixing Engineer"), "engineering")
        self.assertEqual(c.role_category("Mastering Engineer"), "mastering")
        self.assertEqual(c.role_category("Composer"), "writing")
        self.assertEqual(c.role_category("Drums"), "performance")

    def test_ignored_roles(self):
        for role in ("Record Label", "Music Publisher", "Main Artist", "Primary Artist", ""):
            self.assertIsNone(c.role_category(role), role)

    def test_best_category_prefers_production(self):
        self.assertEqual(c.best_category(["Guitar", "Producer", "Mastering"]), "production")


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.library = make_library()
        self.artists, self.albums = make_catalog()
        self.feed = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)
        self.card = self.feed["items"][0]

    def test_only_the_recently_liked_artist_is_in_the_feed(self):
        self.assertEqual([item["artist"]["id"] for item in self.feed["items"]], ["new"])
        self.assertTrue(self.card["is_new"])
        self.assertEqual(self.feed["summary"], {"artists_in_window": 1, "new_artists": 1, "likes_in_window": 1})

    def test_guest_on_a_liked_track_is_not_a_feed_artist(self):
        self.assertNotIn("guest", [item["artist"]["id"] for item in self.feed["items"]])

    def test_liked_items_describe_what_was_liked(self):
        self.assertEqual(self.card["liked"][0]["title"], "Fresh Song")
        self.assertEqual(self.card["liked"][0]["album_title"], "New LP")

    def test_similar_in_library_uses_both_directions(self):
        similar = {s["id"]: s for s in self.card["similar_in_library"]}
        self.assertEqual(set(similar), {"garage", "punk"})   # garage: listed; punk: lists me
        self.assertEqual(self.card["similar_in_library"][0]["id"], "garage")  # heavier in library

    def test_one_id_credited_under_two_spellings_is_one_person(self):
        # Tidal credits the same person id as e.g. "Neil Young" and, once, "Neil Youngg".
        self.albums["punk-lp"]["credits"].append(credit("Pat Producer", ["Producer"], "p1"))
        self.albums["garage-lp"]["credits"].append(credit("Pat Producerr", ["Mixer"], "p1"))
        card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]
        pats = [s for s in card["shared_credits"] if s["person"]["id"] == "p1"]
        self.assertEqual([s["person"]["name"] for s in pats], ["Pat Producer"])   # the usual spelling
        # the misspelt credit still links to the record it is on
        self.assertIn("garage", [o["artist"]["id"] for o in pats[0]["also_on"]])

    def test_shared_producer_is_found_across_name_casing_and_missing_id(self):
        people = {s["person"]["name"]: s for s in self.card["shared_credits"]}
        self.assertIn("Pat Producer", people)
        link = people["Pat Producer"]
        self.assertEqual(link["category"], "production")
        self.assertEqual(link["on"][0]["title"], "New LP")
        self.assertEqual(link["also_on"][0]["album"]["title"], "Punk LP")
        self.assertEqual(link["also_on"][0]["artist"]["name"], "Old Punk")

    def test_mastering_only_link_is_noise(self):
        self.assertNotIn("Max Master", [s["person"]["name"] for s in self.card["shared_credits"]])

    def test_same_name_with_different_ids_is_two_people(self):
        self.assertNotIn("Common Name", [s["person"]["name"] for s in self.card["shared_credits"]])

    def test_labels_are_never_connections(self):
        self.assertNotIn("Big Label", [s["person"]["name"] for s in self.card["shared_credits"]])

    def test_recommendations_exclude_library_and_rank_backed_candidates_first(self):
        recs = self.card["recommendations"]
        self.assertEqual([r["artist"]["id"] for r in recs], ["missing-b", "missing-a"])
        self.assertEqual({a["id"] for a in recs[0]["also_similar_to"]}, {"garage", "punk"})
        self.assertTrue(recs[0]["similar"])
        self.assertEqual(recs[0]["via_people"], [])

    def test_about_uses_the_bio(self):
        self.assertEqual(self.card["about"]["kind"], "bio")
        self.assertIn("formed in a garage", self.card["about"]["text"])

    def test_about_falls_back_to_a_review_of_the_liked_record(self):
        self.artists["new"]["bio"] = ""
        self.albums["new-lp"]["review"] = "A reissue label collects the early singles."
        card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]
        self.assertEqual(card["about"], {
            "kind": "review", "text": "A reissue label collects the early singles.", "album_title": "New LP"})

    def test_pending_flags(self):
        # Pat Producer (p1) is followed but his credits page has not been fetched yet.
        self.assertEqual(self.card["pending"], {"similar": False, "credits": False, "people": True})
        self.artists["p1"] = {"works": []}
        self.artists["x1"] = {"works": []}
        card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]
        self.assertEqual(card["pending"], {"similar": False, "credits": False, "people": False})

    def test_pending_when_catalog_is_empty(self):
        feed = c.build_feed(self.library, {}, {}, window_days=60, now=NOW)
        card = feed["items"][0]
        self.assertEqual(card["pending"], {"similar": True, "credits": True, "people": False})
        self.assertEqual(card["similar_in_library"], [])
        self.assertEqual(card["shared_credits"], [])

    def test_wider_window_brings_back_old_artists_but_not_as_new(self):
        feed = c.build_feed(self.library, self.artists, self.albums, window_days=350, now=NOW)
        by_id = {item["artist"]["id"]: item for item in feed["items"]}
        self.assertEqual(list(by_id), ["new", "punk"])
        self.assertTrue(by_id["punk"]["is_new"])   # first ever like falls inside 350 days

    def test_artist_liked_before_the_window_is_not_new(self):
        self.library["tracks"].append(track("t9", "Garage Again", ["garage"], "garage-lp", 2))
        feed = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)
        by_id = {item["artist"]["id"]: item for item in feed["items"]}
        self.assertFalse(by_id["garage"]["is_new"])
        self.assertEqual(feed["items"][0]["artist"]["id"], "garage")   # most recent like first

    def test_own_records_are_not_connections(self):
        """A producer shared only between two albums by the SAME artist says nothing."""
        self.library["albums"]["new-ep"] = album("new-ep", "New EP", ["new"])
        self.library["tracks"].append(track("t8", "EP Song", ["new"], "new-ep", 3))
        self.albums["new-ep"] = {"credits": [credit("Solo Helper", ["Producer"])]}
        self.albums["new-lp"]["credits"].append(credit("Solo Helper", ["Producer"]))
        feed = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)
        self.assertNotIn("Solo Helper", [s["person"]["name"] for s in feed["items"][0]["shared_credits"]])


class PeopleBehindTheRecordTests(unittest.TestCase):
    """Following a person's own credits page ("works")."""

    def setUp(self):
        self.library = make_library()
        self.artists, self.albums = make_catalog()
        self.artists["p1"] = {"works": [
            # Tie to an artist already in the library, through a record the user has NOT liked.
            {"artist": {"id": "garage", "name": "Old Garage", "image": None}, "tracks": 9,
             "roles": ["Producer"], "albums": [{"id": "garage-2", "title": "Second Garage LP", "cover": None}]},
            # Tie to an artist the user does not have.
            {"artist": {"id": "unknown", "name": "Unknown Band", "image": None}, "tracks": 12,
             "roles": ["Producer", "Mixer"], "albums": [{"id": "u1", "title": "Unknown LP", "cover": None}]},
            # The artist's own records are not news.
            {"artist": {"id": "new", "name": "New Band", "image": None}, "tracks": 10,
             "roles": ["Producer"], "albums": []},
            # One cover of a song is not a tie.
            {"artist": {"id": "cover-band", "name": "Cover Band", "image": None}, "tracks": 1,
             "roles": ["Composer"], "albums": []},
        ]}
        self.card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]

    def test_follows_people_with_an_id_and_skips_mastering(self):
        library_index = c.index_library(self.library)
        credit_index = c.build_credit_index(self.library, self.albums)
        followed = c.people_to_follow(library_index["new"], credit_index)
        self.assertEqual([p["id"] for p in followed], ["p1", "x1"])   # producer first; no m1, no id-less

    def test_artist_credited_on_own_record_is_followed_on_top_of_the_limit(self):
        self.albums["new-lp"]["credits"] = [
            credit("New Band", ["Producer"], "new"),
            credit("A", ["Producer"], "a"), credit("B", ["Producer"], "b"),
            credit("C", ["Producer"], "c"), credit("D", ["Producer"], "d"),
        ]
        credit_index = c.build_credit_index(self.library, self.albums)
        followed = c.people_to_follow(c.index_library(self.library)["new"], credit_index)
        self.assertEqual([p["id"] for p in followed], ["a", "b", "c", "new"])

    def test_writer_of_a_single_unliked_cover_is_not_followed(self):
        self.albums["new-lp"] = {"track_count": 12, "credits": [
            {"name": "Cover Writer", "id": "w1", "roles": ["Composer"], "track_ids": ["other-track"]},
            {"name": "Main Writer", "id": "w2", "roles": ["Composer"], "track_ids": ["t1"]},   # on the liked track
        ]}
        credit_index = c.build_credit_index(self.library, self.albums)
        followed = c.people_to_follow(c.index_library(self.library)["new"], credit_index)
        self.assertEqual([p["id"] for p in followed], ["w2"])

    def test_writing_only_ties_are_not_recommended(self):
        self.artists["p1"]["works"].append(
            {"artist": {"id": "tribute", "name": "Tribute Act", "image": None}, "tracks": 30,
             "roles": ["Composer", "Lyricist"], "albums": []})
        card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]
        self.assertNotIn("tribute", [r["artist"]["id"] for r in card["recommendations"]])

    def test_same_act_under_another_id_is_not_recommended(self):
        self.artists["p1"]["works"].append(
            {"artist": {"id": "new-dup", "name": "NEW BAND", "image": None}, "tracks": 30,
             "roles": ["Producer"], "albums": []})
        card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]
        self.assertNotIn("new-dup", [r["artist"]["id"] for r in card["recommendations"]])

    def test_works_link_the_producer_to_a_library_artist(self):
        link = next(s for s in self.card["shared_credits"] if s["person"]["name"] == "Pat Producer")
        ties = {item["artist"]["id"]: item for item in link["also_on"]}
        self.assertEqual(set(ties), {"punk", "garage"})   # punk: album credits; garage: his credits page
        self.assertEqual(ties["garage"]["album"]["title"], "Second Garage LP")

    def test_recommendation_through_the_producer(self):
        recs = {r["artist"]["id"]: r for r in self.card["recommendations"]}
        self.assertIn("unknown", recs)
        via = recs["unknown"]["via_people"][0]
        self.assertEqual(via["person"]["name"], "Pat Producer")
        self.assertEqual(via["category_here"], "production")
        self.assertEqual(via["albums"][0]["title"], "Unknown LP")
        self.assertFalse(recs["unknown"]["similar"])

    def test_one_off_and_own_records_are_not_recommended(self):
        ids = [r["artist"]["id"] for r in self.card["recommendations"]]
        self.assertNotIn("cover-band", ids)
        self.assertNotIn("new", ids)
        self.assertNotIn("garage", ids)   # already in the library

    def test_credit_based_suggestions_survive_a_long_similar_list(self):
        self.artists["new"]["similar"] = [
            {"id": f"s{n}", "name": f"Similar {n}", "image": None} for n in range(20)
        ]
        card = c.build_feed(self.library, self.artists, self.albums, window_days=60, now=NOW)["items"][0]
        self.assertEqual(len(card["recommendations"]), 6)
        self.assertIn("unknown", [r["artist"]["id"] for r in card["recommendations"]])


class CompilationTests(unittest.TestCase):
    def test_credit_on_another_bands_track_is_not_pinned_on_this_artist(self):
        library = make_library()
        _artists, albums = make_catalog()
        # "new-lp" is really a compilation: Pat produced only the track by some other band.
        albums["new-lp"] = {"credits": [
            {"name": "Pat Producer", "id": "p1", "roles": ["Producer"], "artists": ["someone-else"]},
            {"name": "Real Helper", "id": "h1", "roles": ["Producer"], "artists": ["new"]},
        ]}
        credit_index = c.build_credit_index(library, albums)
        behind = c.people_behind(c.index_library(library)["new"], credit_index)
        self.assertEqual([p["name"] for p in behind.values()], ["Real Helper"])


class KeyPeopleTests(unittest.TestCase):
    def test_person_across_two_artists_is_listed(self):
        library = make_library()
        _artists, albums = make_catalog()
        people = c.key_people(library, c.build_credit_index(library, albums))
        self.assertEqual([p["person"]["name"] for p in people], ["Pat Producer"])
        self.assertEqual(people[0]["artist_count"], 2)

    def test_self_produced_artist_is_not_their_own_key_person(self):
        library = make_library()
        albums = {
            "garage-lp": {"credits": [credit("Old Garage", ["Producer"])]},
            "punk-lp": {"credits": [credit("Old Garage", ["Producer"])]},
        }
        people = c.key_people(library, c.build_credit_index(library, albums))
        # Credited on their own LP and on Old Punk's: only one OTHER artist -> not listed.
        self.assertEqual(people, [])


class DateTests(unittest.TestCase):
    def test_parses_tidal_offsets(self):
        self.assertEqual(c.parse_dt("2026-12-01T10:00:00.000+0000").year, 2026)
        self.assertEqual(c.parse_dt("2026-12-01T10:00:00Z").tzinfo, timezone.utc)
        self.assertIsNone(c.parse_dt(None))
        self.assertIsNone(c.parse_dt("not a date"))


if __name__ == "__main__":
    unittest.main()
