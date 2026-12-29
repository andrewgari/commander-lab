"""HTTP tests for the deck-trade endpoints (/api/trades/*, /trade).

Run: python tests/test_deck_trades_api.py
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import src.server.app.main as app_module
import src.server.domain.draft.deck_validator as dv
import src.server.domain.inventory.instances as instances
from tests.trade_fakes import (CATALOG, FakePipe, FakeRedis, bind_deck, deck_names, legal_cards, make_deck,
                               own, snapshot)

A, B = "archidekt:1", "archidekt:2"


class TestTradeApi(unittest.TestCase):
    def setUp(self):
        self.r = FakeRedis()
        self.catalog_patch = patch.object(dv, "catalog_from_redis", lambda _r, names: CATALOG)
        self.catalog_patch.start()
        self.addCleanup(self.catalog_patch.stop)
        self.r_patch = patch.object(app_module, "r", self.r)
        self.r_patch.start()
        self.addCleanup(self.r_patch.stop)
        self.client = TestClient(app_module.app)
        a = make_deck(self.r, 1, "Deck A", legal_cards(extra=["Sol Ring"], drop=["Filler 00"]))
        b = make_deck(self.r, 2, "Deck B", legal_cards(extra=["Arcane Signet"], drop=["Filler 01"]))
        bind_deck(self.r, a)
        bind_deck(self.r, b)
        own(self.r, "Lightning Bolt")
        self.swap = [{"card": "Sol Ring", "from": A, "to": B, "qty": 1},
                     {"card": "Arcane Signet", "from": B, "to": A, "qty": 1}]

    def test_workspace_lists_decks_legality_and_collection(self):
        res = self.client.get("/api/trades/workspace", params={"deck_ids": [A, B]})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual({d["deck_id"] for d in body["decks"]}, {A, B})
        self.assertTrue(all(d["legal"] for d in body["decks"]))
        self.assertIn({"name": "Lightning Bolt", "count": 1}, body["collection"])

    def test_workspace_needs_two_decks(self):
        res = self.client.get("/api/trades/workspace", params={"deck_ids": [A]})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["success"], False)

    def test_preview_reports_changes_and_writes_nothing(self):
        before = snapshot(self.r)
        res = self.client.post("/api/trades/preview", json={"deck_ids": [A, B], "moves": self.swap})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["valid"])
        self.assertFalse(body["committed"])
        self.assertEqual(len(body["changes"]), 2)
        self.assertEqual(snapshot(self.r), before)

    def test_commit_applies_the_swap(self):
        res = self.client.post("/api/trades/commit", json={"deck_ids": [A, B], "moves": self.swap})
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["success"] and body["committed"])
        self.assertIn("Sol Ring", deck_names(self.r, B))
        self.assertIn("Arcane Signet", deck_names(self.r, A))

    def test_commit_with_illegal_result_is_422_and_writes_nothing(self):
        before = snapshot(self.r)
        res = self.client.post("/api/trades/commit", json={"deck_ids": [A, B], "moves": [
            {"card": "Sol Ring", "from": A, "to": "collection"}]})
        self.assertEqual(res.status_code, 422)
        body = res.json()
        self.assertFalse(body["success"])
        self.assertIn("DECK_SIZE", [e["code"] for e in body["errors"]])
        self.assertEqual(snapshot(self.r), before)

    def test_missing_copy_is_422(self):
        res = self.client.post("/api/trades/preview", json={"deck_ids": [A, B], "moves": [
            {"card": "Sol Ring", "from": B, "to": A}]})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["valid"])
        commit = self.client.post("/api/trades/commit", json={"deck_ids": [A, B], "moves": [
            {"card": "Sol Ring", "from": B, "to": A}]})
        self.assertEqual(commit.status_code, 422)
        self.assertEqual([e["code"] for e in commit.json()["errors"]], ["NO_COPY"])

    def test_malformed_requests_are_400(self):
        for payload in ([], {"deck_ids": [A, B], "moves": "x"}, {"deck_ids": [A], "moves": self.swap},
                        {"deck_ids": [A, B], "moves": [{"card": "Sol Ring", "from": A, "to": B, "qty": 0}]}):
            res = self.client.post("/api/trades/preview", json=payload)
            self.assertEqual(res.status_code, 400, payload)
            self.assertFalse(res.json()["success"])
        res = self.client.post("/api/trades/commit", json={"deck_ids": [A, B], "moves": []})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/trades/commit", content=b"not json",
                               headers={"content-type": "application/json"})
        self.assertEqual(res.status_code, 400)

    def test_persistent_conflict_is_409(self):
        before = snapshot(self.r)

        original_watch = FakePipe.watch

        def always_changes(pipe, *keys):
            original_watch(pipe, *keys)
            instances.create_instance(pipe.r, "Filler 60", ownership_status="in_collection")
        with patch.object(FakePipe, "watch", always_changes):
            res = self.client.post("/api/trades/commit", json={"deck_ids": [A, B], "moves": self.swap})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["errors"][0]["code"], "CONFLICT")
        self.assertEqual(self.r.get("decks"), before[0]["decks"])
        self.assertIn("Sol Ring", deck_names(self.r, A))
        self.assertNotIn("Sol Ring", deck_names(self.r, B))

    def test_trade_page_renders(self):
        res = self.client.get("/trade")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Trade", res.text)
        self.assertIn("/static/js/deck_trade.js", res.text)


if __name__ == "__main__":
    unittest.main()
