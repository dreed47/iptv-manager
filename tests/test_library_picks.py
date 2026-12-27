import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import library_picks as picks


class TitleTest(unittest.TestCase):
    def test_language_prefix_and_year_become_a_folder(self):
        self.assertEqual(picks.clean_title("EN - The Princess Switch  (2018)"), "The Princess Switch (2018)")
        self.assertEqual(picks.clean_title("4K-EN - The Princess Bride (1987)"), "The Princess Bride (1987)")
        self.assertEqual(
            picks.movie_relpath("EN - The Princess Switch  (2018)"),
            "Movies/The Princess Switch (2018)/The Princess Switch (2018).strm",
        )

    def test_series_episode_path_uses_the_season_folder(self):
        rel = picks.episode_relpath("EN - The Office (US)", 1, 1)
        self.assertEqual(rel, "TV/The Office (US)/Season 01/The Office (US) S01E01.strm")

    def test_stream_url_uses_the_manager_and_not_a_provider_host(self):
        url = picks.movie_stream_url(
            "http://192.168.86.220:5102", "iptv-second", "user", "secret", 210053606, "mkv"
        )
        self.assertTrue(url.startswith("http://192.168.86.220:5102/iptv-second/movie/"))
        self.assertNotIn("provider.test", url)
        self.assertTrue(url.endswith("/210053606.mkv"))
        episode = picks.episode_stream_url(
            "http://192.168.86.220:5102/", "iptv-second", "user", "secret",
            picks.local_episode_id(2, 55), "mp4",
        )
        self.assertIn("/series/user/secret/2000000055.mp4", episode)

    def test_bad_extension_falls_back(self):
        self.assertEqual(picks.safe_ext("mkv?token=1"), "mkv")
        self.assertEqual(picks.safe_ext("../mp4"), "mp4")


class PickStoreTest(unittest.TestCase):
    def test_add_lists_and_remove_without_touching_another_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            con = picks.connect(os.path.join(directory, "picks.db"))
            picks.add_pick(con, 2, 10, "movie", "EN - One (2018)")
            picks.add_pick(con, 1, 10, "movie", "Other provider")
            picks.add_pick(con, 2, 20, "series", "EN - Show (US)")
            movies = picks.list_picks(con, 2, "movie")
            self.assertEqual(movies, [(10, "EN - One (2018)")])
            picks.remove_pick(con, 2, 10)
            self.assertEqual(picks.list_picks(con, 2, "movie"), [])
            self.assertEqual(picks.list_picks(con, 1, "movie"), [(10, "Other provider")])
            con.close()

    def test_search_supports_typos_and_language_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = os.path.join(directory, "catalog.db")
            con = sqlite3.connect(catalog)
            con.execute("CREATE TABLE streams (stream_id INTEGER, name TEXT, stream_type TEXT)")
            con.executemany(
                "INSERT INTO streams VALUES (?, ?, 'movie')",
                [
                    (1, "EN - The Princess Switch (2018)"),
                    (2, "ES - El Principe"),
                    (3, "EN - The Prestige"),
                    (4, "4K-EN - The Princess Bride (1987)"),
                ],
            )
            con.commit()
            con.close()

            fuzzy = picks.search_catalog(catalog, "movie", "prncess swtch", [], language="ALL", limit=5)
            self.assertEqual(fuzzy[0][0], 1)

            english = picks.search_catalog(catalog, "movie", "princess bride", [], language="EN", limit=10)
            self.assertTrue(any("4K-EN" in name for _sid, name in english))
            self.assertTrue(all(name.startswith(("EN -", "4K-EN -")) for _sid, name in english))

            spanish = picks.search_catalog(catalog, "movie", "principe", [], language="ES", limit=10)
            self.assertEqual([sid for sid, _ in spanish], [2])

            langs = picks.list_languages(catalog, "movie")
            values = [entry["value"] for entry in langs]
            self.assertEqual(values, ["EN", "ES", "ALL", "NONE"])
            self.assertEqual([entry["label"] for entry in langs][:2], ["English", "Spanish"])

    def test_language_covers_service_copies_and_never_finds_adult_titles(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog = os.path.join(directory, "catalog.db")
            con = sqlite3.connect(catalog)
            con.execute("CREATE TABLE streams (stream_id INTEGER, name TEXT, stream_type TEXT)")
            names = ["NF - Klaus", "4K-A+ - Klaus", "TOP - 3. Klaus", "ES-TOP - Klaus", "SC - Klaus", "Klaus",
                     "XXX - Klaus", "XXX-4K - Klaus", *(f"DE - Klaus {n}" for n in range(3000)), "EN - Klaus (2019)"]
            con.executemany("INSERT INTO streams VALUES (?, ?, 'movie')", enumerate(names, 1))
            con.commit()
            con.close()

            def found(language):
                return {name for _, name in picks.search_catalog(catalog, "movie", "klaus", [], limit=5000, language=language)}

            self.assertEqual(found("EN"), {"NF - Klaus", "4K-A+ - Klaus", "TOP - 3. Klaus", "EN - Klaus (2019)"})
            self.assertEqual(found("ES"), {"ES-TOP - Klaus"})
            self.assertEqual(found("NONE"), {"Klaus"})
            self.assertFalse([name for name in found("ALL") | found("XXX") if "XXX" in name])
            self.assertIn("SC - Klaus", found("ALL"))
            self.assertNotIn("XXX", [entry["value"] for entry in picks.list_languages(catalog, "movie")])
            self.assertEqual(picks.language_of("NF - Klaus"), "EN")


class TreeTest(unittest.TestCase):
    def test_refresh_writes_selected_files_and_removes_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            old = os.path.join(directory, "Movies", "Gone (2001)", "Gone (2001).strm")
            os.makedirs(os.path.dirname(old))
            with open(old, "w", encoding="utf-8") as handle:
                handle.write("http://old\n")
            kept = os.path.join(directory, "TV", "Kept", "Season 01", "Kept S01E01.strm")
            os.makedirs(os.path.dirname(kept))
            with open(kept, "w", encoding="utf-8") as handle:
                handle.write("http://kept\n")
            stats = picks.write_tree(
                directory,
                {"Movies/The Princess Switch (2018)/The Princess Switch (2018).strm": "http://manager/movie\n"},
                keep_prefixes=["TV/Kept"],
            )
            self.assertEqual(stats["written"], 1)
            self.assertEqual(stats["removed"], 1)
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(kept))
            written = os.path.join(
                directory, "Movies", "The Princess Switch (2018)", "The Princess Switch (2018).strm"
            )
            with open(written, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "http://manager/movie\n")
            self.assertTrue(os.path.isfile(os.path.join(directory, ".refresh")))

    def test_refuses_a_path_that_escapes_the_library(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                picks.write_tree(directory, {"../etc/passwd.strm": "nope"})
            with self.assertRaises(ValueError):
                picks.write_tree(directory, {"Movies/../../x.strm": "nope"})


class SharedLibraryTest(unittest.TestCase):
    """Every provider writes into one library, so one refresh must not delete another's files."""

    def test_nightly_refresh_keeps_the_titles_of_every_provider(self):
        import library_routes

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "picks.db")
            library = os.path.join(directory, "library")
            con = picks.connect(path)
            picks.add_pick(con, 1, 11, "movie", "EN - First (2001)")
            picks.add_pick(con, 2, 21, "movie", "EN - Second (2002)")
            picks.add_pick(con, 2, 22, "series", "EN - A Show (2003)")
            con.commit()
            con.close()
            old = {"Movies/Gone (1990)/Gone (1990).strm": "x", "TV/A Show (2003)/Season 01/A Show S01E01.strm": "x"}
            picks.write_tree(library, old)

            providers = [
                SimpleNamespace(id=i, enabled=1, slug=f"p{i}", proxy_username="u", proxy_password="p") for i in (1, 2)
            ]
            episodes = {"episodes": {"1": [{"episode_num": n, "season": 1, "id": n} for n in (1, 2)]}}
            seen = []

            def files():
                return sorted(
                    os.path.relpath(os.path.join(d, f), library)
                    for d, _, names in os.walk(library) for f in names if f.endswith(".strm")
                )

            with mock.patch.object(library_routes, "picks_path", return_value=path), \
                    mock.patch.object(library_routes, "library_dir", return_value=library), \
                    mock.patch.object(library_routes, "_catalog_row", return_value={"item_id": 1}), \
                    mock.patch.object(library_routes, "_movie_ext", return_value="mkv"), \
                    mock.patch.object(library_routes.xtream, "_fetch_series_info_from_row", return_value=episodes):
                for provider in providers:
                    db = mock.MagicMock()
                    db.query.return_value.filter.return_value.first.return_value = provider
                    self.assertTrue(library_routes._refresh_library_for_provider(db, provider.id)["ok"])
                    seen.append(files())

            show = "TV/A Show (2003)/Season 01/A Show S01E0"
            first = "Movies/First (2001)/First (2001).strm"
            self.assertEqual(seen[0], [first, show + "1.strm"])
            self.assertEqual(seen[1], [first, "Movies/Second (2002)/Second (2002).strm", show + "1.strm", show + "2.strm"])

