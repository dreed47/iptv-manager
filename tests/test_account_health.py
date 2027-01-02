"""An account the provider refuses is noticed, skipped and explained. A provider that is only down never counts."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import account_health as health
import config
import account_routes
import provider_pool
import requests
import xtream_server_routes as xtream
from fastapi import HTTPException
from models import Base, Item
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from test_provider_pool import OTHER_TV, TV, PoolCase, film, live, row

WORKS = {"ok": True, "message": "Connected.", "status": "Active", "ends": "Jan 05, 2030"}
ENDED = {"ok": False, "message": "", "refused": "ended", "ended": "Jan 05, 2026"}
LOGIN = {"ok": False, "message": "", "refused": "login"}
BLOCKED = {"ok": False, "message": "", "refused": "blocked"}
DOWN = {"ok": False, "message": "Could not reach the server."}


class HealthCase(PoolCase):
    def setUp(self):
        super().setUp()
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.db = sessions()
        for number in (1, 2):
            account = vars(row(number))
            self.db.add(Item(slug=f"account-{number}", enabled=True, **account))
        self.db.commit()
        self.addCleanup(engine.dispose)
        self.addCleanup(self.db.close)
        self.now = 1000.0
        self.answers = {}       # by username; a list is used up one by one
        self.asked = []

        def provider(_server, username, _password, timeout=None):
            self.asked.append(username)
            found = self.answers.get(username, WORKS)
            return (found.pop(0) if isinstance(found, list) else found), None

        for target, name, value in (
            (health, "_records", {}), (health, "SessionLocal", sessions),
            (health.provider_setup, "check", provider), (provider_pool, "same_lists", lambda a, b: True),
            (health, "time", SimpleNamespace(time=lambda: self.now, sleep=lambda _secs: None)),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def refuse(self, number, answer=ENDED):
        self.answers[f"user{number}"] = answer
        health.check(self.pool[number - 1])


class CheckTest(HealthCase):
    def test_an_ended_account_is_refused_and_saved(self):
        self.assertTrue(health.stream_refused(1, live(1)))
        self.assertEqual(health.explain(1), "This subscription ended on Jan 05, 2026. Renew it with your provider.")
        item = self.db.get(Item, 1)
        self.db.refresh(item)
        self.assertEqual((item.provider_status, item.provider_exp_date), ("Expired", "Jan 05, 2026"))

    def setUp(self):
        super().setUp()
        self.answers["user1"] = ENDED

    def test_a_provider_that_is_down_says_nothing(self):
        self.answers["user1"] = DOWN
        self.assertFalse(health.stream_refused(1, live(1)))
        self.assertEqual(health.problems(), [])

    def test_a_refusal_has_to_be_repeated(self):
        for second in (WORKS, DOWN):
            health._records.clear()
            self.answers["user1"] = [LOGIN, second]
            self.assertFalse(health.check(self.pool[0]))

    def test_a_block_counts_only_when_a_stream_fails_too(self):
        self.answers["user1"] = BLOCKED
        self.assertFalse(health.check(self.pool[0]))
        self.now += 100
        self.assertTrue(health.check(self.pool[0], stream_failed=True))

    def test_failing_streams_ask_once_a_minute(self):
        self.answers["user1"] = WORKS
        for _ in range(5):
            self.assertFalse(health.stream_refused(1, live(1)))
        self.assertEqual(len(self.asked), 1)
        self.now += 61
        health.stream_refused(1, live(1))
        self.assertEqual(len(self.asked), 2)

    def test_an_address_without_this_login_is_never_the_accounts_fault(self):
        for url in ("http://192.168.1.20:5004/auto/v5.1", live(2), ""):
            self.assertFalse(health.stream_refused(1, url), url)
        self.assertEqual(self.asked, [])

    def test_a_renewed_account_comes_back(self):
        self.assertTrue(health.check(self.pool[0]))
        self.answers["user1"] = WORKS
        health.check_due()
        self.assertTrue(health.refused(self.pool[0]))     # its turn is later
        self.now += 901
        health.check_due()
        self.assertFalse(health.refused(self.pool[0]))

    def test_down_later_keeps_the_refusal_and_when_it_began(self):
        health.check(self.pool[0])
        self.now += 1000
        self.answers["user1"] = DOWN
        self.assertTrue(health.check(self.pool[0]))
        self.assertEqual(health.problems()[0]["since"], 1000)

    def test_a_new_password_starts_from_nothing(self):
        health.check(self.pool[0])
        changed = provider_pool.account_of(SimpleNamespace(**{**vars(row(1)), "user_pass": "new"}))
        self.assertFalse(health.refused(changed))

    def test_a_disabled_account_is_left_alone(self):
        self.db.get(Item, 1).enabled = False
        self.db.commit()
        health.check_due()
        self.assertEqual(self.asked, ["user2"])


class NoticeTest(HealthCase):
    def test_says_what_is_wrong_and_who_covers_but_never_the_login(self):
        self.refuse(1)
        found = account_routes.account_problems()["problems"]
        self.assertEqual([(p["id"], p["name"], p["covered"]) for p in found], [(1, "Account 1", True)])
        for secret in ("user1", "pass1", "host1"):
            self.assertNotIn(secret, str(found))

    def test_nobody_covers_when_all_are_refused(self):
        self.refuse(1)
        self.refuse(2, LOGIN)
        self.assertEqual([p["covered"] for p in health.problems()], [False, False])

    def test_lookups_use_the_account_that_works(self):
        self.assertEqual(health.asker(self.pool[0]).id, 1)
        self.refuse(1)
        self.assertEqual(health.asker(self.pool[0]).id, 2)
        self.refuse(2)
        self.assertEqual(health.asker(self.pool[0]).id, 1)


class ChooseTest(HealthCase):
    def test_a_refused_account_is_skipped(self):
        self.refuse(1)
        self.assertEqual(self.pick(live(1)), (2, live(2)))
        self.assertEqual(self.pick(film(1), TV, title="VOD:5"), (2, film(2)))

    def test_it_is_still_tried_when_nothing_else_works(self):
        self.refuse(1)
        self.refuse(2)
        self.assertEqual(self.pick(live(1)), (1, live(1)))

    def test_the_working_account_keeps_its_limit(self):
        self.refuse(1)
        self.watch(2, OTHER_TV, channel=99)
        with self.assertRaises(provider_pool.AllBusy):
            self.pick(live(1))


class PlayTest(HealthCase):
    def live(self, refusing, pool=None):
        played = []

        async def ts_response(**options):
            played.append((options["item_id"], options["url"]))
            if options["item_id"] in refusing:
                self.refuse(options["item_id"])
                raise provider_pool.output_ts.AccountRefused(status_code=503, detail="ended")
            return "stream"

        with mock.patch.object(provider_pool.output_ts, "ts_response", ts_response):
            try:
                answer = asyncio.run(provider_pool.play_live(
                    pool or self.pool, live(1), TV, home_id=1, home_limit=1, busy_status=503))
            except HTTPException as exc:
                answer = exc.status_code
        return answer, played

    def test_a_channel_moves_to_the_other_account(self):
        self.assertEqual(self.live({1}), ("stream", [(1, live(1)), (2, live(2))]))

    def test_a_channel_fails_once_per_account(self):
        self.assertEqual(self.live({1, 2}), (503, [(1, live(1)), (2, live(2))]))
        health._records.clear()
        self.assertEqual(self.live({1}, self.pool[:1]), (503, [(1, live(1))]))

    def test_a_working_account_plays_as_before(self):
        self.assertEqual(self.live(set()), ("stream", [(1, live(1))]))

    def film(self, status):
        """Play a movie when the first account answers this status. Returns (status, accounts asked)."""
        asked = []

        def session(account):
            def get(*_args, **_kwargs):
                asked.append(account)
                code = status if account == 1 else 200

                def raise_for_status():
                    if code >= 400:
                        raise requests.HTTPError(response=SimpleNamespace(status_code=code, reason="No", text=""))
                return SimpleNamespace(status_code=code, headers={"Content-Type": "video/mp4"}, close=lambda: None,
                                       raise_for_status=raise_for_status, iter_content=lambda chunk_size: iter([b"x"]))
            return SimpleNamespace(get=get)

        request = SimpleNamespace(headers={}, client=SimpleNamespace(host=TV))
        async def accounts(_db, _home):
            return self.pool

        with mock.patch.object(xtream, "get_provider_session", session), \
                mock.patch.object(provider_pool, "accounts", accounts), \
                mock.patch.object(xtream, "_active_streams", self.sessions), \
                mock.patch.object(config, "STREAM_RETRY_DELAY", 0):
            try:
                answer = asyncio.run(xtream._play_title("VOD:5", film(1), request, mock.Mock(), row(1), False))
                code = answer.status_code
            except HTTPException as exc:
                code = exc.status_code
        return code, asked

    def test_a_movie_moves_to_the_other_account(self):
        self.answers["user1"] = ENDED
        code, asked = self.film(403)
        self.assertEqual((code, asked[-1]), (200, 2))
        self.assertEqual({s["item_id"] for s in self.sessions.values()}, {2})

    def test_a_movie_that_is_only_missing_stays_put(self):
        code, asked = self.film(404)
        self.assertNotIn(2, asked)
        self.assertGreaterEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
