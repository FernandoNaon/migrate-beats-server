"""Record lookups (shelf/musicbrainz.py): barcodes, reading a MusicBrainz answer, and
what happens when MusicBrainz is busy. No database, no network: the answers in
tests/fixtures/ were saved from the real service.

    python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shelf import musicbrainz as catalog  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as handle:
        return json.load(handle)


class BarcodeTests(unittest.TestCase):
    def test_a_us_record_is_looked_up_as_upc_and_as_ean(self):
        # A scanner reads a 12-digit UPC as a 13-digit EAN with a leading zero.
        self.assertEqual(catalog.barcode_forms("081227908775"), ["081227908775", "0081227908775"])
        self.assertEqual(catalog.barcode_forms("0081227908775"), ["0081227908775", "081227908775"])

    def test_both_spellings_are_one_barcode(self):
        self.assertEqual(catalog.canonical_barcode("081227908775"), "0081227908775")
        self.assertEqual(catalog.canonical_barcode("0081227908775"), "0081227908775")

    def test_a_european_barcode_has_one_form(self):
        self.assertEqual(catalog.barcode_forms("4943674095568"), ["4943674095568"])

    def test_spaces_and_dashes_as_printed_on_the_sleeve(self):
        self.assertEqual(catalog.canonical_barcode("0 8122-79087 7 5"), "0081227908775")

    def test_a_mistyped_digit_is_refused_before_asking_anyone(self):
        for wrong in ("081227908776", "4943674095569"):
            with self.subTest(barcode=wrong), self.assertRaises(catalog.BadBarcode):
                catalog.barcode_forms(wrong)

    def test_things_that_are_not_barcodes(self):
        for wrong in (None, "", "abc", "12345", "12345678901234567", 12.5, "R1 624972"):
            with self.subTest(barcode=wrong), self.assertRaises(catalog.BadBarcode):
                catalog.barcode_forms(wrong)


class ReadingAnAnswerTests(unittest.TestCase):
    def test_a_real_barcode_answer(self):
        [release] = catalog._releases(fixture("musicbrainz_barcode.json"))
        self.assertEqual(release["title"], "Fun House")
        self.assertEqual(release["artist"], "The Stooges")
        self.assertEqual(release["year"], 2020)
        self.assertEqual(release["country"], "US")
        self.assertEqual(release["label"], "Elektra")
        self.assertEqual(release["catalog_number"], "R1 624972")
        self.assertEqual(release["barcode"], "081227908775")
        self.assertEqual(release["medium"], "vinyl")
        self.assertEqual(release["format"], '15×12" Vinyl + 2×7" Vinyl')
        self.assertEqual(release["source"], "musicbrainz")
        self.assertEqual(release["cover"], f"https://coverartarchive.org/release/{release['source_id']}/front-250")
        self.assertTrue(release["cover_alt"].startswith("https://coverartarchive.org/release-group/"))

    def test_a_real_search_answer_keeps_every_pressing(self):
        releases = catalog._releases(fixture("musicbrainz_search.json"))
        self.assertEqual(len(releases), 8)
        self.assertTrue(all(r["title"] and r["artist"] and r["source_id"] for r in releases))
        self.assertIn("cd", {r["medium"] for r in releases})
        self.assertIn("vinyl", {r["medium"] for r in releases})

    def test_a_record_with_no_barcode_label_or_date(self):
        [release] = catalog._releases({"releases": [{
            "id": "11111111-2222-3333-4444-555555555555", "title": "Private Press",
            "artist-credit": [{"name": "A"}, {"name": "B"}],
        }]})
        self.assertEqual(release["artist"], "AB")
        for empty in ("year", "country", "label", "catalog_number", "format", "medium", "barcode", "cover_alt"):
            self.assertIsNone(release[empty], empty)

    def test_joined_artists_read_as_printed(self):
        [release] = catalog._releases({"releases": [{
            "id": "11111111-2222-3333-4444-555555555555", "title": "Together",
            "artist-credit": [{"name": "Nick Cave", "joinphrase": " & "}, {"name": "Warren Ellis"}],
        }]})
        self.assertEqual(release["artist"], "Nick Cave & Warren Ellis")

    def test_downloads_come_after_things_you_can_put_on_a_shelf(self):
        def raw(release_id, fmt):
            return {"id": release_id, "title": "T", "media": [{"format": fmt}]}
        found = catalog._releases({"releases": [
            raw("11111111-2222-3333-4444-555555555551", "Digital Media"),
            raw("11111111-2222-3333-4444-555555555552", "CD"),
            raw("11111111-2222-3333-4444-555555555553", "Cassette"),
        ]})
        self.assertEqual([r["medium"] for r in found], ["cd", "cassette", "digital"])

    def test_an_empty_or_odd_answer_is_no_matches(self):
        for payload in ({}, {"releases": []}, {"releases": [{"title": "no id"}]}, None):
            with self.subTest(payload=payload):
                self.assertEqual(catalog._releases(payload), [])

    def test_a_cover_address_is_only_built_from_a_real_release_id(self):
        self.assertEqual(catalog.cover_urls("../../evil", "javascript:alert(1)"), (None, None))


class SearchQueryTests(unittest.TestCase):
    def query_for(self, artist, title):
        with mock.patch.object(catalog, "_cached", side_effect=lambda key, query: query):
            return catalog.search(artist, title)

    def test_artist_and_title(self):
        self.assertEqual(self.query_for("The Stooges", "Fun House"), "artist:(the AND stooges) AND release:(fun AND house)")

    def test_either_one_is_enough(self):
        self.assertEqual(self.query_for("", "Fun House"), "release:(fun AND house)")
        self.assertEqual(self.query_for("Stooges", None), "artist:(stooges)")

    def test_what_the_user_types_cannot_change_the_query(self):
        query = self.query_for('AC/DC" OR barcode:*', "(What's) NOT here?")
        self.assertEqual(query, r'artist:(ac\/dc\" AND or AND barcode\:\*) AND release:(\(what' "'" r's\) AND not AND here\?)')

    def test_nothing_to_search_for(self):
        for artist, title in (("", ""), (None, None), ("-", "!"), ("a", "")):
            with self.subTest(artist=artist, title=title), self.assertRaises(catalog.BadSearch):
                catalog.search(artist, title)


class BusyServiceTests(unittest.TestCase):
    """MusicBrainz answers 503 when it is busy and expects the caller to come back."""

    def setUp(self):
        self.naps = []
        for patcher in (mock.patch.object(catalog, "_sleep", side_effect=self.naps.append),
                        mock.patch.object(catalog, "_last_call", float("-inf"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def answers(self, *responses):
        patcher = mock.patch.object(catalog, "_get", side_effect=list(responses))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_a_busy_answer_is_asked_again(self):
        get = self.answers((503, None, 1), (503, None, 1), (200, {"releases": []}, None))
        self.assertEqual(catalog._fetch("barcode:(1)"), {"releases": []})
        self.assertEqual(get.call_count, 3)

    def test_it_gives_up_after_a_few_tries(self):
        get = self.answers(*[(503, None, 1)] * catalog.TRIES)
        with self.assertRaises(catalog.CatalogUnavailable):
            catalog._fetch("barcode:(1)")
        self.assertEqual(get.call_count, catalog.TRIES)

    def test_no_connection_is_reported_the_same_way(self):
        self.answers(*[(None, None, None)] * catalog.TRIES)
        with self.assertRaises(catalog.CatalogUnavailable) as raised:
            catalog._fetch("barcode:(1)")
        self.assertEqual(raised.exception.status, 503)

    def test_a_refused_query_is_not_repeated(self):
        get = self.answers((400, {"error": "bad query"}, None))
        with self.assertRaises(catalog.CatalogUnavailable):
            catalog._fetch("barcode:(1)")
        self.assertEqual(get.call_count, 1)

    def test_two_requests_in_a_row_are_spaced_out(self):
        self.answers((200, {"releases": []}, None), (200, {"releases": []}, None))
        catalog._fetch("barcode:(1)")
        catalog._fetch("barcode:(2)")
        self.assertEqual(len(self.naps), 1)
        self.assertGreater(self.naps[0], 0.9)
        self.assertLessEqual(self.naps[0], catalog.MIN_INTERVAL_S)

    def test_retries_are_spaced_like_any_other_request(self):
        self.answers((503, None, 1), (503, None, 1), (200, {"releases": []}, None))
        catalog._fetch("barcode:(1)")
        self.assertEqual(len(self.naps), 2)
        self.assertTrue(all(0.9 < nap <= catalog.MIN_INTERVAL_S for nap in self.naps), self.naps)

    def test_a_longer_wait_asked_by_the_service_is_respected_up_to_a_limit(self):
        self.answers((503, None, 3), (503, None, 600), (200, {"releases": []}, None))
        catalog._fetch("barcode:(1)")
        self.assertAlmostEqual(sum(self.naps), 3 + catalog.MAX_RETRY_AFTER_S, delta=0.3)

    def test_it_says_who_it_is_and_names_nobody_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(catalog.requests, "get") as get:
            os.environ.pop("MUSICBRAINZ_USER_AGENT", None)
            get.return_value = mock.Mock(status_code=200, headers={}, json=lambda: {"releases": []})
            catalog._fetch("barcode:(1)")
        headers = get.call_args.kwargs["headers"]
        self.assertEqual(headers["User-Agent"], "record-shelf/1.0")
        self.assertNotIn("@", headers["User-Agent"])

    def test_the_contact_comes_from_the_server_setting(self):
        with mock.patch.dict(os.environ, {"MUSICBRAINZ_USER_AGENT": "MyApp/1.0 ( https://my.app )"}), \
                mock.patch.object(catalog.requests, "get") as get:
            get.return_value = mock.Mock(status_code=200, headers={}, json=lambda: {"releases": []})
            catalog._fetch("barcode:(1)")
        self.assertEqual(get.call_args.kwargs["headers"]["User-Agent"], "MyApp/1.0 ( https://my.app )")


if __name__ == "__main__":
    unittest.main()
