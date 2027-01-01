"""Playlist Manager logic against an in-memory Tidal (tests/fake_tidal.py). No database,
no network: run with `python -m unittest discover -s tests`."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fake_tidal import FakeTidal  # noqa: E402
from manager import tidal as manager  # noqa: E402


def at(playlist_ids, *indices):
    """The {index, id} pairs a client would send for those positions."""
    return [{"index": index, "id": str(playlist_ids[index])} for index in indices]


class ManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.tidal = FakeTidal()

    def playlist(self, name="Vault", ids=(1, 2, 3, 4, 5, 6), **kwargs):
        return self.tidal.add_playlist(name, ids, **kwargs)

    def changes(self):
        return [call for call in self.tidal.calls if call[0] != "GET"]


class ReadTests(ManagerTestCase):
    def test_lists_only_the_users_own_playlists_across_pages(self):
        mine = {self.playlist(f"Mine {n}", ids=()) for n in range(120)}
        self.playlist("Someone else's", owner="999")
        listed = manager.list_playlists(self.tidal)
        self.assertEqual({p["id"] for p in listed}, mine)
        self.assertTrue(all(p["editable"] for p in listed))

    def test_reads_a_long_playlist_in_full_and_in_order(self):
        ids = list(range(1, 251))
        read = manager.read_playlist(self.tidal, self.playlist(ids=ids))
        self.assertEqual([int(t["id"]) for t in read["tracks"]], ids)
        self.assertEqual(read["tracks_total"], 250)
        self.assertFalse(read["truncated"])
        self.assertTrue(read["version"])

    def test_says_so_when_a_playlist_is_longer_than_it_will_load(self):
        read = manager.read_playlist(self.tidal, self.playlist(ids=range(1, 251)), max_items=120)
        self.assertEqual(len(read["tracks"]), 120)
        self.assertTrue(read["truncated"])
        self.assertEqual(read["tracks_total"], 250)

    def test_each_entry_has_its_own_uid_even_for_the_same_song_twice(self):
        read = manager.read_playlist(self.tidal, self.playlist(ids=(7, 7)))
        first, second = read["tracks"]
        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["uid"], second["uid"])
        self.assertEqual((first["name"], first["artist"], first["duration_ms"]), ("Song 7", "Artist 0", 180000))

    def test_someone_elses_playlist_can_be_read_but_is_not_editable(self):
        read = manager.read_playlist(self.tidal, self.playlist(owner="999"))
        self.assertFalse(read["editable"])
        self.assertEqual(len(read["tracks"]), 6)

    def test_a_missing_playlist_is_reported_as_such(self):
        with self.assertRaises(manager.PlaylistNotFound):
            manager.read_playlist(self.tidal, "no-such-playlist")

    def test_tidal_asking_to_slow_down_is_not_a_crash(self):
        playlist = self.playlist()
        self.tidal.fail_next = 429
        with self.assertRaises(manager.TidalUnavailable) as caught:
            manager.read_playlist(self.tidal, playlist)
        self.assertEqual((caught.exception.status, caught.exception.code), (429, "rate_limited"))


class ReorderTests(ManagerTestCase):
    def reorder(self, indices, to_index, ids=(1, 2, 3, 4, 5, 6)):
        playlist = self.playlist(ids=ids)
        manager.reorder(self.tidal, playlist, at(ids, *indices), to_index)
        return self.tidal.ids(playlist)

    def test_moves_a_song_down_to_sit_before_the_song_at_the_target_position(self):
        self.assertEqual(self.reorder([0], 4), [2, 3, 4, 1, 5, 6])

    def test_moves_a_song_up(self):
        self.assertEqual(self.reorder([4], 1), [1, 5, 2, 3, 4, 6])

    def test_moves_a_song_to_the_end(self):
        self.assertEqual(self.reorder([0], 6), [2, 3, 4, 5, 6, 1])

    def test_several_songs_move_together_and_keep_their_order(self):
        self.assertEqual(self.reorder([1, 3], 0), [2, 4, 1, 3, 5, 6])
        self.assertEqual(self.reorder([0, 3], 5), [2, 3, 5, 1, 4, 6])
        self.assertEqual(self.reorder([3, 0], 5), [2, 3, 5, 1, 4, 6])

    def test_dropping_a_song_where_it_already_is_changes_nothing(self):
        for to_index in (2, 3):
            with self.subTest(to_index=to_index):
                self.tidal.calls.clear()
                self.assertEqual(self.reorder([2], to_index), [1, 2, 3, 4, 5, 6])
                self.assertEqual(self.changes(), [])

    def test_reports_the_new_version_of_the_playlist(self):
        playlist = self.playlist()
        before = manager.read_playlist(self.tidal, playlist)["version"]
        result = manager.reorder(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0), 3)
        self.assertNotEqual(result["playlist"]["version"], before)
        self.assertEqual(result["playlist"]["tracks_total"], 6)

    def test_refuses_when_the_playlist_was_edited_somewhere_else(self):
        playlist = self.playlist()
        self.tidal.edit_elsewhere(playlist, [6, 5, 4, 3, 2, 1])
        with self.assertRaises(manager.PlaylistChanged):
            manager.reorder(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0), 3)
        self.assertEqual(self.tidal.ids(playlist), [6, 5, 4, 3, 2, 1])

    def test_refuses_when_it_changes_between_the_check_and_the_change(self):
        playlist = self.playlist()
        self.tidal.before_change = lambda: self.tidal.edit_elsewhere(playlist, [1, 2, 3])
        with self.assertRaises(manager.PlaylistChanged):
            manager.reorder(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0), 3)
        self.assertEqual(self.tidal.ids(playlist), [1, 2, 3])

    def test_refuses_a_position_past_the_end(self):
        playlist = self.playlist()
        with self.assertRaises(manager.PlaylistChanged):
            manager.reorder(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0), 7)

    def test_refuses_a_playlist_that_is_not_the_users(self):
        playlist = self.playlist(owner="999")
        with self.assertRaises(manager.NotEditable):
            manager.reorder(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0), 3)
        self.assertEqual(self.changes(), [])


class TransferTests(ManagerTestCase):
    VAULT = (1, 2, 3, 4, 5, 6)

    def setUp(self):
        super().setUp()
        self.vault = self.playlist("Vault", self.VAULT)
        self.small = self.playlist("Small", (10, 11))

    def transfer(self, *indices, copy, **kwargs):
        return manager.transfer(self.tidal, self.vault, self.small, at(self.VAULT, *indices), copy=copy, **kwargs)

    def test_copy_adds_to_the_end_and_leaves_the_source_alone(self):
        result = self.transfer(1, 3, copy=True)
        self.assertEqual(self.tidal.ids(self.small), [10, 11, 2, 4])
        self.assertEqual(self.tidal.ids(self.vault), list(self.VAULT))
        self.assertEqual(result["added"], ["2", "4"])
        self.assertIsNone(result["source"])
        self.assertEqual(result["target"]["tracks_total"], 4)

    def test_copy_to_a_position_keeps_the_songs_in_order(self):
        self.transfer(0, 1, 2, copy=True, to_index=1)
        self.assertEqual(self.tidal.ids(self.small), [10, 1, 2, 3, 11])

    def test_a_song_the_target_already_has_is_not_added_twice(self):
        self.tidal.edit_elsewhere(self.small, [10, 2])
        result = self.transfer(0, 1, copy=True)
        self.assertEqual(self.tidal.ids(self.small), [10, 2, 1])
        self.assertEqual((result["added"], result["already_in_target"], result["failed"]), (["1"], ["2"], []))

    def test_a_song_tidal_cannot_add_is_reported(self):
        vault = self.playlist("Odd", (1, 999999))
        result = manager.transfer(self.tidal, vault, self.small, at((1, 999999), 0, 1), copy=True)
        self.assertEqual((result["added"], result["failed"]), (["1"], ["999999"]))

    def test_move_takes_exactly_the_named_songs_out_of_the_source(self):
        result = self.transfer(1, 3, copy=False)
        self.assertEqual(self.tidal.ids(self.small), [10, 11, 2, 4])
        self.assertEqual(self.tidal.ids(self.vault), [1, 3, 5, 6])
        self.assertEqual(result["removed_indices"], [1, 3])
        self.assertEqual(result["source"]["tracks_total"], 4)
        self.assertFalse(result["remove_failed"])

    def test_moving_a_song_the_target_already_has_still_takes_it_out_of_the_source(self):
        self.tidal.edit_elsewhere(self.small, [10, 2])
        result = self.transfer(1, copy=False)
        self.assertEqual(self.tidal.ids(self.small), [10, 2])
        self.assertEqual(self.tidal.ids(self.vault), [1, 3, 4, 5, 6])
        self.assertEqual(result["already_in_target"], ["2"])

    def test_a_move_never_loses_a_song_tidal_could_not_add(self):
        ids = (1, 999999, 3)
        vault = self.playlist("Odd", ids)
        result = manager.transfer(self.tidal, vault, self.small, at(ids, 0, 1, 2), copy=False)
        self.assertEqual(self.tidal.ids(vault), [999999])
        self.assertEqual(self.tidal.ids(self.small), [10, 11, 1, 3])
        self.assertEqual(result["failed"], ["999999"])
        self.assertEqual(result["removed_indices"], [0, 2])

    def test_the_same_song_twice_in_the_source_lands_once_and_both_copies_leave(self):
        ids = (7, 8, 7)
        vault = self.playlist("Dupes", ids)
        manager.transfer(self.tidal, vault, self.small, at(ids, 0, 2), copy=False)
        self.assertEqual(self.tidal.ids(self.small), [10, 11, 7])
        self.assertEqual(self.tidal.ids(vault), [8])

    def test_more_than_a_page_of_songs_keeps_its_order(self):
        ids = tuple(range(100, 350))
        vault = self.playlist("Big", ids)
        manager.transfer(self.tidal, vault, self.small, at(ids, *range(250)), copy=True, to_index=1)
        self.assertEqual(self.tidal.ids(self.small), [10, *ids, 11])

    def test_move_refuses_when_the_source_was_edited_somewhere_else(self):
        self.tidal.edit_elsewhere(self.vault, [6, 5, 4, 3, 2, 1])
        with self.assertRaises(manager.PlaylistChanged):
            self.transfer(0, copy=False)
        self.assertEqual(self.tidal.ids(self.small), [10, 11])
        self.assertEqual(self.tidal.ids(self.vault), [6, 5, 4, 3, 2, 1])

    def test_when_taking_out_of_the_source_fails_it_says_so_and_nothing_is_lost(self):
        def after_the_add():
            self.tidal.before_change = lambda: self.tidal.edit_elsewhere(self.vault, [1, 2, 3, 4, 5, 6, 7])
        self.tidal.before_change = after_the_add
        result = self.transfer(1, copy=False)
        self.assertTrue(result["remove_failed"])
        self.assertEqual(result["removed_indices"], [])
        self.assertIn(2, self.tidal.ids(self.small))
        self.assertIn(2, self.tidal.ids(self.vault))
        self.assertEqual(result["source"]["tracks_total"], 7)

    def test_cannot_move_out_of_a_playlist_that_is_not_the_users(self):
        theirs = self.playlist("Theirs", self.VAULT, owner="999")
        with self.assertRaises(manager.NotEditable):
            manager.transfer(self.tidal, theirs, self.small, at(self.VAULT, 0), copy=False)
        self.assertEqual(self.tidal.ids(self.small), [10, 11])

    def test_can_copy_out_of_a_playlist_that_is_not_the_users(self):
        theirs = self.playlist("Theirs", self.VAULT, owner="999")
        manager.transfer(self.tidal, theirs, self.small, at(self.VAULT, 0), copy=True)
        self.assertEqual(self.tidal.ids(self.small), [10, 11, 1])

    def test_cannot_add_to_a_playlist_that_is_not_the_users(self):
        theirs = self.playlist("Theirs", (), owner="999")
        with self.assertRaises(manager.NotEditable):
            manager.transfer(self.tidal, self.vault, theirs, at(self.VAULT, 0), copy=True)
        self.assertEqual(self.changes(), [])

    def test_source_and_target_must_differ(self):
        with self.assertRaises(manager.ManagerError):
            manager.transfer(self.tidal, self.vault, self.vault, at(self.VAULT, 0), copy=True)


class RemoveTests(ManagerTestCase):
    def test_removes_the_named_entry_and_not_its_twin(self):
        ids = (7, 8, 7, 9)
        playlist = self.playlist(ids=ids)
        result = manager.remove(self.tidal, playlist, at(ids, 2))
        self.assertEqual(self.tidal.ids(playlist), [7, 8, 9])
        self.assertEqual((result["removed"], result["playlist"]["tracks_total"]), (1, 3))

    def test_removes_songs_from_different_pages_in_one_go(self):
        ids = tuple(range(1, 251))
        playlist = self.playlist(ids=ids)
        manager.remove(self.tidal, playlist, at(ids, 0, 120, 249))
        self.assertEqual(self.tidal.ids(playlist), [i for i in ids if i not in (1, 121, 250)])

    def test_refuses_when_the_playlist_was_edited_somewhere_else(self):
        playlist = self.playlist()
        self.tidal.edit_elsewhere(playlist, [2, 1, 3, 4, 5, 6])
        with self.assertRaises(manager.PlaylistChanged):
            manager.remove(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0))
        self.assertEqual(len(self.tidal.ids(playlist)), 6)

    def test_refuses_a_playlist_that_is_not_the_users(self):
        playlist = self.playlist(owner="999")
        with self.assertRaises(manager.NotEditable):
            manager.remove(self.tidal, playlist, at((1, 2, 3, 4, 5, 6), 0))


class CreateAndDeleteTests(ManagerTestCase):
    def test_a_new_playlist_is_empty_and_editable(self):
        created = manager.create_playlist(self.tidal, "  Late night  ")
        self.assertEqual((created["name"], created["tracks_total"], created["editable"]), ("Late night", 0, True))
        self.assertIn(created["id"], {p["id"] for p in manager.list_playlists(self.tidal)})

    def test_a_playlist_needs_a_name(self):
        for name in ("", "   ", None, 5):
            with self.subTest(name=name), self.assertRaises(manager.ManagerError):
                manager.create_playlist(self.tidal, name)
        self.assertEqual(self.changes(), [])

    def test_delete_removes_the_users_playlist(self):
        playlist = self.playlist()
        manager.delete_playlist(self.tidal, playlist)
        self.assertNotIn(playlist, self.tidal.playlists)

    def test_cannot_delete_a_playlist_that_is_not_the_users(self):
        playlist = self.playlist(owner="999")
        with self.assertRaises(manager.NotEditable):
            manager.delete_playlist(self.tidal, playlist)
        self.assertIn(playlist, self.tidal.playlists)


class InputTests(unittest.TestCase):
    def test_items_come_back_sorted_with_text_ids(self):
        parsed = manager.parse_items([{"index": 4, "id": 44}, {"index": 1, "id": "11"}])
        self.assertEqual(parsed, [{"index": 1, "id": "11"}, {"index": 4, "id": "44"}])

    def test_refuses_malformed_items(self):
        too_many = [{"index": n, "id": n} for n in range(manager.MAX_BATCH + 1)]
        bad = [None, [], "x", [5], [{"id": 1}], [{"index": 0}], [{"index": -1, "id": 1}],
               [{"index": True, "id": 1}], [{"index": "0", "id": 1}], [{"index": 0, "id": ""}],
               [{"index": 0, "id": 1}, {"index": 0, "id": 2}], too_many]
        for raw in bad:
            with self.subTest(raw=str(raw)[:40]), self.assertRaises(manager.ManagerError):
                manager.parse_items(raw)


if __name__ == "__main__":
    unittest.main()
