"""Streams start on the first account with a free connection, and never on someone else's."""
import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import config
import hdhomerun_routes as hdhr
import provider_pool
import xtream_server_routes as xtream
from fastapi import HTTPException
from models import Base, Item, set_app_config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from streaming import metrics, registry

TV, OTHER_TV, SERVER = "10.0.0.1", "10.0.0.2", "10.0.0.9"


def row(number, limit=1):
    return SimpleNamespace(id=number, name=f"Account {number}", server_url=f"http://host{number}.test/",
                           username=f"user{number}", user_pass=f"pass{number}", max_sessions=limit)


def live(account, channel=10):
    return f"http://host{account}.test/live/user{account}/pass{account}/{channel}.ts"


def film(account, number=5):
    return f"http://host{account}.test/movie/user{account}/pass{account}/{number}.mkv"


class PoolCase(unittest.TestCase):
    def setUp(self):
        self.engines, self.sessions, self.titles, self.stopped = {}, {}, {}, []
        for target, name, value in (
            (registry, "_engines", self.engines), (hdhr, "_active_streams", self.sessions),
            (provider_pool, "_open_titles", self.titles), (provider_pool, "_same", {}),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.pool = [provider_pool.account_of(row(n)) for n in (1, 2)]

    def watch(self, account, *viewers, channel=10):
        key = metrics.channel_key(account, live(account, channel))
        self.engines[key] = SimpleNamespace(
            key=key, item_id=account, finished=False, stopping=False, idle_since=0, label="test",
            consumers=dict.fromkeys(viewers), client_ips=lambda: set(viewers),
            stop=lambda _reason: self.stopped.append(account), wait_ended=lambda _timeout: True)

    def movie(self, account, client, title="VOD:5", paused=False):
        session = f"{account}-{client}-{title}"
        self.titles[session] = (account, client, title)
        self.sessions[session] = {"item_id": account, "client_ip": client, "channel_name": title, "channel": title,
                                  "last_chunk_at": time.time() - (9999 if paused else 0)}

    def pick(self, url, client=TV, **options):
        choice = provider_pool.choose(self.pool, url, client, **options)
        return choice and (choice.account.id, choice.url)


class ChooseTest(PoolCase):
    def test_uses_the_first_account_when_it_is_free(self):
        self.assertEqual(self.pick(live(1), one_screen=True), (1, live(1)))
        self.assertEqual(self.pick(film(1), SERVER, title="VOD:5"), (1, film(1)))

    def test_a_second_tv_gets_the_second_account_and_its_own_login(self):
        self.watch(1, OTHER_TV, channel=99)
        self.assertEqual(self.pick(live(1), one_screen=True), (2, live(2)))
        self.assertEqual(self.pick(film(1), one_screen=True, title="VOD:5"), (2, film(2)))

    def test_a_movie_and_a_channel_count_together(self):
        self.movie(1, OTHER_TV)
        self.assertEqual(self.pick(live(1), one_screen=True), (2, live(2)))
        self.watch(2, SERVER, channel=99)
        with self.assertRaises(provider_pool.AllBusy):
            self.pick(live(1), one_screen=True)

    def test_the_same_channel_is_shared(self):
        self.watch(2, OTHER_TV, channel=10)
        self.assertEqual(self.pick(live(1), one_screen=True), (2, live(2)))
        self.watch(1, SERVER, channel=99)
        self.assertEqual(self.pick(live(1), one_screen=True), (2, live(2)))

    def test_a_tv_that_changes_channel_stays_on_its_account(self):
        self.watch(2, TV, channel=99)
        self.assertEqual(self.pick(live(1), one_screen=True), (2, live(2)))
        self.assertEqual(self.pick(film(1), one_screen=True, title="VOD:5"), (2, film(2)))

    def test_skipping_in_a_movie_stays_on_its_account(self):
        self.movie(2, TV, paused=True)
        self.assertEqual(self.pick(film(1), title="VOD:5", one_screen=True), (2, film(2)))
        self.assertEqual(self.pick(film(1), title="VOD:5"), (2, film(2)))

    def test_a_paused_movie_keeps_its_account_while_another_is_free(self):
        self.movie(1, OTHER_TV, paused=True)
        self.assertEqual(self.pick(live(1), one_screen=True)[0], 2)
        self.watch(2, SERVER, channel=99)
        self.assertEqual(self.pick(live(1), one_screen=True)[0], 1)

    def test_two_viewers_behind_one_server_get_an_account_each(self):
        self.watch(1, SERVER, channel=99)
        self.assertEqual(self.pick(live(1), SERVER), (2, live(2)))
        self.assertEqual(self.pick(film(1), SERVER, title="VOD:5"), (2, film(2)))
        self.sessions.clear()
        self.movie(2, SERVER)
        self.assertEqual(self.pick(live(1), SERVER), (1, live(1)))      # as before: replaces its old channel
        with self.assertRaises(provider_pool.AllBusy):
            self.engines.clear()
            self.movie(1, SERVER, "VOD:6")
            self.pick(live(1), SERVER)                                  # never ends its own viewers' movies

    def test_the_connection_limit_is_respected(self):
        self.pool = [provider_pool.account_of(row(1, limit=2))]
        self.movie(1, OTHER_TV)
        choice = provider_pool.choose(self.pool, live(1), TV, one_screen=True)
        self.assertEqual((choice.account.id, choice.engine_limit), (1, 1))
        self.watch(1, SERVER, channel=99)
        with self.assertRaises(provider_pool.AllBusy):
            self.pick(live(1), one_screen=True)

    def test_addresses_of_other_sources_are_left_alone(self):
        for url in ("http://tuner.test:5004/auto/v4.1", live(3), "", None):
            self.assertIsNone(self.pick(url), url)

    def test_logins_with_special_characters(self):
        odd = row(1)
        odd.user_pass = "p@ss word"
        self.pool[0] = provider_pool.account_of(odd)
        self.watch(1, OTHER_TV, channel=99)
        self.assertEqual(self.pick("http://host1.test/live/user1/p%40ss%20word/10.ts", one_screen=True), (2, live(2)))


class PlayTitleTest(PoolCase):
    """The real admission path for movies and episodes, up to the provider request."""

    def play(self, client, one_screen=True, limit=1, url=None):
        sent = []

        async def proxy(address, *_args, **options):
            sent.append((address, options["item_id"]))
            return "playing"

        request = SimpleNamespace(headers={}, client=SimpleNamespace(host=client))
        rows = [row(1, limit), row(2, limit)]
        with mock.patch.object(provider_pool, "_enabled", lambda _db: rows), \
                mock.patch.object(provider_pool, "same_lists", lambda _a, _b: True), \
                mock.patch.object(xtream, "_proxy_finite_stream", proxy):
            asyncio.run(xtream._play_title("VOD:5", url or film(1), request, mock.Mock(), rows[0], one_screen))
        return sent

    def test_moves_to_the_second_account_without_stopping_anyone(self):
        self.watch(1, OTHER_TV)
        self.assertEqual((self.play(TV), self.stopped), ([(film(2), 2)], []))

    def test_never_takes_the_connection_from_another_live_viewer(self):
        self.watch(1, OTHER_TV)
        self.watch(2, SERVER)
        for one_screen in (True, False):
            with self.assertRaises(HTTPException) as refused:
                self.play(TV, one_screen)
            self.assertEqual((refused.exception.status_code, refused.exception.headers["Retry-After"]), (429, "30"))
        self.assertEqual((self.stopped, self.sessions), ([], {}))

    def test_takes_over_from_this_tvs_own_channel(self):
        self.watch(1, TV)
        self.assertEqual((self.play(TV), self.stopped), ([(film(1), 1)], [1]))

    def test_starts_that_overlap_get_an_account_each(self):
        self.assertEqual(self.play(TV) + self.play(OTHER_TV), [(film(1), 1), (film(2), 2)])
        with self.assertRaises(HTTPException):
            self.play("10.0.0.3")

    def test_an_unknown_address_still_counts_against_its_account(self):
        url = "http://elsewhere.test/file.mkv"
        self.assertEqual(self.play(TV, url=url), [(url, 1)])
        with self.assertRaises(HTTPException):
            self.play(OTHER_TV, url=url)


class SameListsTest(PoolCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        patch = mock.patch.object(provider_pool.config, "M3U_DIR", self.folder)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, account, movies, channels=()):
        for name in (f"catalog_{account}.db", f"m3u_browser_index_{account}.db"):
            path = os.path.join(self.folder, name)
            if os.path.exists(path):
                os.remove(path)
        con = sqlite3.connect(os.path.join(self.folder, f"catalog_{account}.db"))
        con.execute("CREATE TABLE streams (stream_id INTEGER PRIMARY KEY, name, item_id, stream_type)")
        con.executemany("INSERT INTO streams VALUES (?, ?, ?, 'movie')",
                        [(account * 100_000_000 + n, name, account) for n, name in enumerate(movies)])
        con.commit()
        con.close()
        con = sqlite3.connect(os.path.join(self.folder, f"m3u_browser_index_{account}.db"))
        con.execute("CREATE TABLE channels (name, url)")
        con.executemany("INSERT INTO channels VALUES (?, ?)", [(name, live(account, n)) for n, name in enumerate(channels)])
        con.commit()
        con.close()

    def test_matching_lists(self):
        titles = [f"Film {n}" for n in range(50)]
        self.write(1, titles, ["News", "Sport"])
        self.write(2, titles, ["News", "Sport"])
        self.assertTrue(provider_pool.same_lists(1, 2))

    def test_different_movies_or_channels(self):
        titles = [f"Film {n}" for n in range(50)]
        self.write(1, titles, ["News", "Sport"])
        self.write(2, titles[::-1], ["News", "Sport"])
        self.write(3, titles, ["Sport", "News"])
        self.write(4, titles)
        for other in (2, 3, 4):
            self.assertFalse(provider_pool.same_lists(1, other), other)

    def test_renamed_event_channels_still_match(self):
        titles = [f"Film {n}" for n in range(50)]
        self.write(1, titles, [f"Channel {n}" for n in range(1000)])
        self.write(2, titles, [f"Tonight's event {n}" if n % 4 == 0 else f"Channel {n}" for n in range(1000)])
        for _ in range(20):         # the answer never depends on luck
            provider_pool._same.clear()
            self.assertTrue(provider_pool.same_lists(1, 2))

    def test_the_same_numbers_with_other_names_or_many_missing_channels_do_not_match(self):
        titles = [f"Film {n}" for n in range(50)]
        names = [f"Channel {n}" for n in range(1000)]
        self.write(1, titles, names)
        self.write(2, titles, [f"Other {n}" if n % 3 else name for n, name in enumerate(names)])
        self.write(3, titles, names[:800])
        for other in (2, 3):
            self.assertFalse(provider_pool.same_lists(1, other), other)

    def test_missing_broken_or_empty_lists_never_match(self):
        self.write(1, ["Film"])
        self.assertFalse(provider_pool.same_lists(1, 2))
        with open(os.path.join(self.folder, "catalog_2.db"), "w") as f:
            f.write("not a database at all")
        self.assertFalse(provider_pool.same_lists(1, 2))
        self.write(3, [])
        self.write(4, [])
        self.assertFalse(provider_pool.same_lists(3, 4))

    def test_looks_again_when_a_list_changes(self):
        self.write(1, ["Film"])
        self.write(2, ["Other"])
        self.assertFalse(provider_pool.same_lists(1, 2))
        self.write(2, ["Film"])
        os.utime(os.path.join(self.folder, "catalog_2.db"), (1, 1))
        self.assertTrue(provider_pool.same_lists(1, 2))

    def test_the_pool_holds_the_home_account_and_its_equals(self):
        for account, title in ((1, "Film"), (2, "Film"), (3, "Other")):
            self.write(account, [title])
        with mock.patch.object(provider_pool, "_enabled", lambda _db: [row(1), row(2), row(3)]):
            pool = asyncio.run(provider_pool.accounts(None, row(2)))
        self.assertEqual([account.id for account in pool], [2, 1])


class TunerCountTest(unittest.TestCase):
    """Plex and Jellyfin are told about as many tuners as the accounts can really play."""

    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.db = sessionmaker(bind=engine)()
        self.addCleanup(self.db.close)
        for patch in (mock.patch.object(config, "HDHR_TUNER_COUNT", 0),
                      mock.patch.object(provider_pool, "same_lists", lambda a, b: {a, b} == {1, 2})):
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, number, limit=1, enabled=True):
        self.db.add(Item(**vars(row(number, limit)), enabled=enabled))
        self.db.commit()

    def count(self, chosen=None):
        if chosen is not None:
            set_app_config(self.db, "hdhr_stream_provider_id", str(chosen))
            self.db.commit()
        return asyncio.run(provider_pool.tuner_count(self.db))

    def test_one_account_with_one_stream_is_one_tuner(self):
        self.add(1)
        self.assertEqual((self.count(), self.count(chosen=1)), (1, 1))

    def test_accounts_with_the_same_lists_add_up(self):
        self.add(1)
        self.add(2, 2)
        self.add(3)                     # another provider: never plays this one's channels
        self.assertEqual(self.count(chosen=1), 3)

    def test_a_switched_off_account_does_not_count(self):
        self.add(1)
        self.add(2, enabled=False)
        self.assertEqual((self.count(), self.count(chosen=1)), (1, 1))

    def test_no_account_yet_and_unlimited_stay_sensible(self):
        self.assertEqual(self.count(), 1)
        self.add(1, 99)
        self.assertEqual(self.count(), 8)

    def test_a_number_someone_set_wins(self):
        self.add(1)
        with mock.patch.object(config, "HDHR_TUNER_COUNT", 4):
            self.assertEqual(self.count(), 4)
            self.assertEqual(asyncio.run(hdhr.hdhr_discover(self.db))["TunerCount"], 4)
        self.assertEqual(asyncio.run(hdhr.hdhr_discover(self.db))["TunerCount"], 1)


class BackupOnRequestTest(PoolCase):
    def play(self, *asks, saved=None):
        """What the engine is asked for, per request. Each ask is (query parameters, arguments)."""
        played, seen = {}, []

        async def ts_response(**options):
            played.update(options)

        db = mock.Mock()
        db.query.return_value.filter.return_value.first.return_value = row(1)
        request = SimpleNamespace(client=SimpleNamespace(host=SERVER), headers={}, query_params={})
        answers = {"live_reserve": saved}
        with mock.patch.object(hdhr, "_channel_source_urls", {"5": live(1)}), \
                mock.patch.object(hdhr, "_channel_item_id", {"5": 1}), \
                mock.patch.object(hdhr, "get_app_config", lambda db, key, default=None: answers.get(key)), \
                mock.patch.object(provider_pool, "_enabled", return_value=[]), \
                mock.patch.object(config, "STREAM_ENGINE", "engine"), \
                mock.patch.object(provider_pool.output_ts, "ts_response", ts_response):
            for query, arguments in asks:
                request.query_params = query
                asyncio.run(hdhr.stream_channel("5", request, db=db, **arguments))
                seen.append(tuple(played[key] for key in ("url", "backup", "cushion", "reserve")))
        return seen

    def test_plex_and_jellyfin_get_the_reserve_and_the_tv_app_its_cushion(self):
        self.assertEqual(self.play(({}, {}), ({"cushion": "15"}, {"cushion": 15, "backup": 1})),
                         [(live(1), 0, 0, 10), (live(1), 1, 15, 0)])

    def test_the_tv_app_without_a_cushion_still_gets_no_reserve(self):
        self.assertEqual(self.play(({"cushion": "0"}, {})), [(live(1), 0, 0, 0)])

    def test_the_saved_reserve_counts(self):
        for saved, expected in (("0", 0), ("5", 5), ("10", 10), ("junk", 10), (None, 10)):
            self.assertEqual(self.play(({}, {}), saved=saved), [(live(1), 0, 0, expected)], saved)

    def test_one_player_can_turn_the_reserve_off(self):
        asks = [({"reserve": str(n)}, {"reserve": n}) for n in (0, -5, 999)]
        self.assertEqual([seen[3] for seen in self.play(*asks)], [0, 0, 60])


if __name__ == "__main__":
    unittest.main()
