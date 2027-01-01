"""Many searches at once must not stop live TV: one runs at a time, and none holds on to the database."""
import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import models
import tvapp_routes


class SearchesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.engine = models.open_database(f"sqlite:///{folder.name}/app.db")
        self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(self.engine)
        self.sessions = []
        make = sessionmaker(bind=self.engine)
        with make() as db:
            db.add(models.Item(name="Example", server_url="http://provider.test", username="person", user_pass="secret"))
            db.commit()

        def get_db():
            db = make()
            self.sessions.append(db)
            try:
                yield db
            finally:
                db.close()

        self.running, self.most, self.looked = 0, 0, []
        self.lock = threading.Lock()
        self.pause = 0.02

        async def cache(_db, _item):
            return SimpleNamespace(db_path="", fingerprint=())

        async def index(_number):
            return SimpleNamespace(db_path="", fingerprint=())

        for target, name, value in (
            (tvapp_routes, "picked", lambda *_: []), (tvapp_routes, "_index", index),
            (tvapp_routes, "GONE_CHECK_SECONDS", 0.05), (tvapp_routes.xtream, "get_xtream_cache", cache),
            (tvapp_routes.tvapp_catalog, "search", self.look), (tvapp_routes.tvapp_catalog, "find", self.look),
            (tvapp_routes.tvapp_channels, "search", self.look), (tvapp_routes.tvapp_channels, "current", self.look),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.app = FastAPI()
        self.app.include_router(tvapp_routes.router)
        self.app.get("/other")(self.other)
        self.app.dependency_overrides[models.get_db] = get_db

    async def other(self):
        return "ok"

    def look(self, _path, asked, *_args, **_more):
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
            self.looked.append(asked)
        time.sleep(self.pause)
        with self.lock:
            self.running -= 1
        return []

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(self.app), base_url="http://manager.test", timeout=30)

    def test_forty_searches_wait_their_turn_while_others_are_answered(self):
        async def ask():
            async with self.client() as client:
                searches = [asyncio.ensure_future(job) for n in range(10) for job in (
                    client.get(f"/api/tv/search?kind=movie&q=film{n}"),
                    client.get(f"/api/tv/channels/find?q=news{n}"),
                    client.post("/api/tv/find", json={"titles": []}),
                    client.post("/api/tv/channels/current", json={"channels": []}),
                )]
                await asyncio.sleep(0.1)
                holding = sum(db.in_transaction() for db in self.sessions)      # all are waiting by now
                began = time.monotonic()
                self.assertEqual((await client.get("/other")).status_code, 200)
                took = time.monotonic() - began
                self.assertFalse(all(search.done() for search in searches))
                return holding, took, [reply.status_code for reply in await asyncio.gather(*searches)]

        holding, took, replies = asyncio.run(ask())
        self.assertEqual(replies, [200] * 40)
        self.assertEqual((self.most, holding, len(self.looked)), (1, 0, 40))
        self.assertLess(took, 0.5)

    def test_a_search_nobody_waits_for_is_skipped(self):
        gone = SimpleNamespace(is_disconnected=mock.AsyncMock(return_value=True))
        here = SimpleNamespace(is_disconnected=mock.AsyncMock(return_value=False))
        self.pause = 0.3

        async def ask():
            return await asyncio.gather(*(
                tvapp_routes._in_turn(who, self.look, "", word)
                for who, word in ((here, "first"), (gone, "left"), (here, "last"))), return_exceptions=True)

        first, left, last = asyncio.run(ask())
        self.assertEqual((first, left.status_code, last), ([], 499, []))
        self.assertEqual(self.looked, ["first", "last"])

    def test_open_streams_never_use_up_the_database(self):
        held = [self.engine.connect() for _ in range(40)]
        for connection in held:
            connection.close()


if __name__ == "__main__":
    unittest.main()
