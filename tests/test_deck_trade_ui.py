"""DOM flow test for the /trade page (jsdom under Node).

The page is the real rendered /trade HTML. Every API response the page uses comes
from the real endpoints run against the in-repo Redis stand-in, so the UI test and
the API contract cannot drift apart. Skipped when node or jsdom is unavailable
(to enable: npm i --prefix /tmp/jsd jsdom and set JSDOM_PATH=/tmp/jsd/node_modules).

Run: python tests/test_deck_trade_ui.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import src.server.app.main as app_module
import src.server.domain.draft.deck_validator as dv
from tests.trade_fakes import CATALOG, FakeRedis, bind_deck, legal_cards, make_deck, own

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
FLOW = ROOT / "tests" / "js" / "trade_flow_test.js"
MODEL = ROOT / "src" / "web" / "static" / "js" / "deck_trade_model.js"
CONTROLLER = ROOT / "src" / "web" / "static" / "js" / "deck_trade.js"
A, B = "archidekt:1", "archidekt:2"
DECK_A_NAME = 'Deck A <img src=x onerror="window.__xss=1">'


def _node_env():
    env = dict(os.environ)
    if os.environ.get("JSDOM_PATH"):
        env["NODE_PATH"] = os.environ["JSDOM_PATH"] + os.pathsep + env.get("NODE_PATH", "")
    return env


def _has_jsdom():
    if not NODE:
        return False
    return subprocess.run([NODE, "-e", "require('jsdom')"], env=_node_env(), capture_output=True).returncode == 0


def _key(moves):
    return ";".join(f"{m['card']}|{m['from']}|{m['to']}|{m['qty']}" for m in moves)


@unittest.skipUnless(_has_jsdom(), "node with jsdom not available")
class TestTradePageFlow(unittest.TestCase):
    def test_stage_preview_commit_flow(self):
        r = FakeRedis()
        catalog = patch.object(dv, "catalog_from_redis", lambda _r, names: CATALOG)
        catalog.start()
        self.addCleanup(catalog.stop)
        store = patch.object(app_module, "r", r)
        store.start()
        self.addCleanup(store.stop)
        client = TestClient(app_module.app)

        a = make_deck(r, 1, DECK_A_NAME, legal_cards(extra=["Sol Ring"], drop=["Filler 00"]))
        b = make_deck(r, 2, "Deck B", legal_cards(extra=["Arcane Signet"], drop=["Filler 01"]))
        bind_deck(r, a)
        bind_deck(r, b)
        own(r, "Lightning Bolt")

        sol = {"card": "Sol Ring", "from": A, "to": B, "qty": 1}
        arc = {"card": "Arcane Signet", "from": B, "to": A, "qty": 1}
        fixtures = {
            "decks": client.get("/api/decks").json(),
            "workspace": client.get("/api/trades/workspace", params={"deck_ids": [A, B]}).json(),
            "previews": {},
        }
        for moves in ([sol], [sol, arc]):
            fixtures["previews"][_key(moves)] = client.post(
                "/api/trades/preview", json={"deck_ids": [A, B], "moves": moves}).json()
        fixtures["commit"] = client.post(
            "/api/trades/commit", json={"deck_ids": [A, B], "moves": [sol, arc]}).json()
        self.assertTrue(fixtures["commit"]["committed"])

        page = client.get("/trade")
        self.assertEqual(page.status_code, 200)
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "trade.html"
            fixtures_path = Path(tmp) / "fixtures.json"
            html_path.write_text(page.text, encoding="utf-8")
            fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")
            res = subprocess.run(
                [NODE, str(FLOW), str(MODEL), str(CONTROLLER), str(html_path), str(fixtures_path)],
                env=_node_env(), capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("flow checks passed", res.stdout)


if __name__ == "__main__":
    unittest.main()
