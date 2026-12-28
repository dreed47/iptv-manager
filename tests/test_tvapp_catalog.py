import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import tvapp_catalog
import tvapp_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from models import get_db

CATALOG = (
    (1, "NF - Klaus", "movie"), (2, "EN - Klaus (2019)", "movie"), (3, "4K-NF - Klaus (2019)", "movie"),
    (4, "SC - Klaus (2019)", "movie"), (5, "XXX - Klaus (2019)", "movie"),
    (10, "EN - Dune  (1984)", "movie"), (11, "EN - Dune (2021)", "movie"), (12, "EN - Dune", "movie"),
    (13, "MAX - Dune", "series"),
    (20, "4K-A+ - Severance (2022) (US)", "series"), (21, "EN - Ghosts (GB)", "series"), (22, "EN - Ghosts (US)", "series"),
    (30, "EN-TOP - 10. Heat (1995)", "movie"), (31, "EN - 10 Things I Hate About You (1999)", "movie"),
    (32, "TOP - 12 Angry Men (1957)", "movie"),
    (33, "ES - Klaus (2019)", "movie"), (34, "4K-ES - Klaus (2019)", "movie"), (35, "ES-TOP - 4. Heat (1995)", "movie"),
    (40, "D+ - Pokemon - Lets Go (2020)", "series"), (50, "EN - \u041c\u043e\u0441\u043a\u0432\u0430", "movie"),
)


def want(title, year=None, kind="movie", service="", countries=()):
    return {"kind": kind, "title": title, "year": year, "service": service, "countries": list(countries)}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "catalog_7.db")
        con = sqlite3.connect(self.path)
        con.execute("CREATE TABLE streams (stream_id INTEGER, name TEXT, stream_type TEXT, logo TEXT)")
        con.executemany("INSERT INTO streams (stream_id, name, stream_type) VALUES (?, ?, ?)", CATALOG)
        con.commit()
        con.close()

    def ids(self, *wanted, picked=None):
        return [f and f["id"] for f in tvapp_catalog.find(self.path, list(wanted), picked or {})]

    def test_names_are_taken_apart(self):
        self.assertEqual(tvapp_catalog.split_name("4K-A+ - Severance (2022) (US)"),
                         {"tag": "4K-A+", "is_4k": True, "title": "Severance", "year": "2022", "country": "US"})
        self.assertEqual(tvapp_catalog.split_name("EN - Shameless (US) (2011)")["title"], "Shameless")
        self.assertEqual(tvapp_catalog.split_name("EN - (2012)")["title"], "(2012)")
        for name in ("XXX - Film (2020)", "SC - Film", "4K -SC- Film", "Film", "", None):
            self.assertIsNone(tvapp_catalog.split_name(name), name)

    def test_other_languages_are_found_only_when_asked_for(self):
        def ids(language):
            wanted = [want("Klaus", 2019), want("Heat", 1995)]
            return [f and (f["id"], f["id_4k"]) for f in tvapp_catalog.find(self.path, wanted, {}, language)]
        self.assertEqual(ids("en"), [("2", "3"), ("30", None)])
        self.assertEqual(ids("es"), [("33", "34"), ("35", None)])
        self.assertEqual(ids("fr"), [None, None])
        self.assertEqual(tvapp_catalog.split_name("FR-4K - Film")["is_4k"], True)
        self.assertFalse([tag for tags in tvapp_catalog.TAGS.values() for tag in tags if "XXX" in tag])

    def test_regular_copy_first_with_the_4k_one_beside_it(self):
        found, = tvapp_catalog.find(self.path, [want("Klaus", 2019, service="netflix")], {})
        self.assertEqual(found, {"id": "2", "is_4k": False, "id_4k": "3", "picked": False})

    def test_only_a_4k_copy(self):
        found, = tvapp_catalog.find(self.path, [want("Severance", 2022, "series", "apple", ["US"])], {})
        self.assertEqual(found, {"id": "20", "is_4k": True, "id_4k": None, "picked": False})

    def test_a_copy_already_in_the_library_wins(self):
        found, = tvapp_catalog.find(self.path, [want("Klaus", 2019, service="netflix")], {"movie": {3}})
        self.assertEqual((found["id"], found["picked"]), ("3", True))
        self.assertEqual(self.ids(want("Klaus", 2019), picked={"series": {3}}), ["2"])

    def test_the_year_tells_remakes_apart(self):
        self.assertEqual(self.ids(want("Dune", 2021), want("Dune", 1984), want("Dune", 2022), want("Dune", 2000)),
                         ["11", "10", "11", None])

    def test_a_name_without_a_year(self):
        self.assertEqual(self.ids(want("Dune", 2024, "series", "max")), ["13"])
        self.assertEqual(self.ids(want("Ghosts", 2021, "series", countries=["US"]),
                                  want("Ghosts", 2019, "series", countries=["GB"])), ["22", "21"])

    def test_ranks_spelling_and_numbers(self):
        self.assertEqual(self.ids(want("Heat", 1995), want("10 Things I Hate About You", 1999), want("12 Angry Men", 1957),
                                  want("Pok\u00e9mon: Let\u2019s Go!", 2020, "series")), ["30", "31", "32", "40"])

    def test_other_alphabets_and_empty_titles_match_nothing_else(self):
        self.assertEqual(self.ids(want("\u6771\u4eac"), want("!!!")), [None, None])

    def search(self, text, kind="movie", picked=(), **more):
        return [(t["id"], t["id_4k"], t["year"]) for t in tvapp_catalog.search(self.path, text, kind, set(picked), **more)]

    def test_search_joins_copies_and_leaves_out_other_tags(self):
        self.assertEqual(self.search("klaus"), [("2", "3", "2019")])
        self.assertEqual(self.search("klaus", picked=[3]), [("3", None, "2019")])
        self.assertEqual(self.search("klaus", language="es"), [("33", "34", "2019")])

    def test_search_keeps_different_titles_apart(self):
        self.assertEqual(self.search("Dune"), [("11", None, "2021"), ("10", None, "1984"), ("12", None, None)])
        self.assertEqual([t["country"] for t in tvapp_catalog.search(self.path, "ghosts", "series", set())], ["GB", "US"])

    def test_search_takes_the_start_of_each_word_best_match_first(self):
        self.assertEqual(self.search("ang men"), [("32", None, "1957")])
        self.assertEqual([i for i, _, _ in self.search("1")], ["31", "32"])
        self.assertEqual(self.search("POK\u00e9mon", "series"), [("40", None, "2020")])
        for nothing in ("aus", "!!!", "heat dune"):
            self.assertEqual(self.search(nothing), [])
        self.assertEqual(len(self.search("d", limit=1)), 1)

    def test_search_forgives_a_few_wrong_letters_when_nothing_fits(self):
        self.assertEqual(self.search("klauss"), [("2", "3", "2019")])
        self.assertEqual(self.search("agnry men"), [("32", None, "1957")])       # changed places
        self.assertEqual(self.search("ghoosts", "series"), self.search("ghosts", "series"))
        for nothing in ("dunne x", "duna", "blaus", "klauses", "anggrry"):
            self.assertEqual(self.search(nothing), [], nothing)
        self.assertEqual(tvapp_catalog._slips("marshalls", "marshals"), 1)
        self.assertEqual(tvapp_catalog._slips("marshalls", "marshal"), 2)
        self.assertIsNone(tvapp_catalog._slips("marshalls", "martians"))

    def test_search_forgives_small_words_and_one_wrong_word(self):
        con = sqlite3.connect(self.path)
        con.executemany("INSERT INTO streams (stream_id, name, stream_type) VALUES (?, ?, 'series')", (
            (60, "EN - Annie & Mary's Big House (2024)"), (61, "EN - Annie (2020)"), (62, "EN - Super-Girl (2015)"), (63, "EN - The Yard"),
        ))
        con.commit()
        con.close()
        for typed in ("Annie & Mary", "annie and marys big", "Annie Mary", "ann and mary", "Annie Mary's the house", "Annie and Mary s Big",
                      "Annei and Mary's big", "Anna and Mary's big", "Mary's first big house"):
            self.assertEqual([i for i, _, _ in self.search(typed, "series")], ["60"], typed)
        self.assertEqual([i for i, _, _ in self.search("supergirl", "series")], ["62"])
        self.assertEqual([i for i, _, _ in self.search("a yard", "series")], ["63"])
        self.assertEqual([i for i, _, _ in self.search("the", "series")], ["63"])
        for nothing in ("Mary's cat", "one two three", "annie dog cat"):
            self.assertEqual(self.search(nothing, "series"), [], nothing)

    def test_search_reads_the_catalog_again_only_when_it_changed(self):
        def ids(stamp):
            return [t["id"] for t in tvapp_catalog.search(self.path, "klaus", "movie", set(), stamp=stamp)]

        self.assertEqual(ids(("a",)), ["2"])
        con = sqlite3.connect(self.path)
        con.execute("DELETE FROM streams")
        con.commit()
        con.close()
        self.assertEqual(ids(("a",)), ["2"])
        self.assertEqual(ids(("b",)), [])

    def test_the_endpoint_answers_in_order_without_addresses(self):
        async def cache(_db, _item):
            return SimpleNamespace(db_path=self.path, fingerprint=(("playlist", 1.0, 2),))

        provider = SimpleNamespace(id=7, max_sessions=1, username="person", user_pass="secret")
        for target, name, value in (
            (tvapp_routes.library_routes, "picks_path", lambda: os.path.join(self.dir.name, "picks.db")),
            (tvapp_routes, "streaming_provider", lambda _db: provider), (tvapp_routes.xtream, "get_xtream_cache", cache),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.include_router(tvapp_routes.router)
        app.dependency_overrides[get_db] = lambda: None
        client = TestClient(app)
        reply = client.post("/api/tv/find", json={"titles": [
            {"kind": "movie", "title": "Nothing"}, {"kind": "movie", "title": "Heat", "year": 1995, "service": "unheard of"}]})
        self.assertEqual(reply.json(), {"found": [None, {"id": "30", "is_4k": False, "id_4k": None, "picked": False}]})
        spanish = client.post("/api/tv/find", json={"titles": [{"kind": "movie", "title": "Heat"}], "language": "es"})
        self.assertEqual(spanish.json()["found"][0]["id"], "35")
        con = sqlite3.connect(self.path)
        con.execute("UPDATE streams SET logo = 'http://provider.test/person/secret/x.jpg' WHERE stream_id = 30")
        con.commit()
        con.close()
        self.assertEqual(client.get("/api/tv/search?kind=movie&q=heat").json(), {"found": [
            {"id": "30", "title": "Heat", "year": "1995", "country": None, "is_4k": False, "id_4k": None,
             "picked": False, "poster": ""}]})
        self.assertEqual(client.get("/api/tv/search?kind=live&q=heat").status_code, 422)
        self.assertEqual(client.post("/api/tv/find", json={"titles": [], "language": "xx"}).status_code, 422)
        self.assertEqual(client.post("/api/tv/find", json={"titles": [{"kind": "live", "title": "x"}]}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
