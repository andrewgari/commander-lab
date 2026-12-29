"""Runs the deck-trade staging model under Node (src/web/static/js/deck_trade_model.js),
and syntax-checks the page controller. Skipped when Node is not installed.

Run: python tests/test_deck_trade_js.py
"""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
MODEL = ROOT / "src" / "web" / "static" / "js" / "deck_trade_model.js"
CONTROLLER = ROOT / "src" / "web" / "static" / "js" / "deck_trade.js"
CHECK = ROOT / "tests" / "js" / "deck_trade_model_test.js"


@unittest.skipUnless(NODE, "node not installed")
class TestDeckTradeModelJs(unittest.TestCase):
    def test_model_behaviour(self):
        res = subprocess.run([NODE, str(CHECK), str(MODEL)], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("all checks passed", res.stdout)

    def test_controller_parses(self):
        for script in (MODEL, CONTROLLER):
            res = subprocess.run([NODE, "--check", str(script)], capture_output=True, text=True, timeout=60)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
