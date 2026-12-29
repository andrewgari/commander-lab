"""Tests for card trades between decks and the collection (domain/decks/trades.py).

Run: python tests/test_deck_trades.py

Uses an in-repo Redis stand-in that implements WATCH/MULTI/EXEC semantics (CI has
no fakeredis). Legality runs through the real deck_validator; only the card
catalog is supplied by the test.
"""
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.server.domain.decks.registry as registry
import src.server.domain.decks.trades as trades
import src.server.domain.draft.deck_validator as dv
import src.server.domain.inventory.instances as instances
from tests.trade_fakes import (CATALOG, COMMANDER, FakePipe, FakeRedis, all_instance_ids,
                               bind_deck, copies_in, deck_names, legal_cards, make_deck, own, snapshot)


class TradeTestCase(unittest.TestCase):
    def setUp(self):
        self.r = FakeRedis()
        self.patch = patch.object(dv, "catalog_from_redis", lambda _r, names: CATALOG)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        # Deck A has Sol Ring (not in B); deck B has Arcane Signet (not in A).
        self.a = make_deck(self.r, 1, "Deck A", legal_cards(extra=["Sol Ring"], drop=["Filler 00"]))
        self.b = make_deck(self.r, 2, "Deck B", legal_cards(extra=["Arcane Signet"], drop=["Filler 01"]))
        self.a_rid, self.b_rid = "archidekt:1", "archidekt:2"
        bind_deck(self.r, self.a)
        bind_deck(self.r, self.b)
        self.r.executions = 0  # setUp's instance creation is not part of any trade

    def move(self, card, src, dst, qty=1):
        return {"card": card, "from": src, "to": dst, "qty": qty}


class TestNormalize(unittest.TestCase):
    def test_rejects_malformed_moves(self):
        for bad in ("nope", [{"card": "", "from": "a", "to": "b"}], [{"card": "X", "from": "a"}],
                    [{"card": "X", "from": "a", "to": "b", "qty": 0}], [{"card": "X", "from": "a", "to": "b", "qty": True}],
                    [1]):
            with self.assertRaises(trades.TradeError) as ctx:
                trades.normalize_moves(bad)
            self.assertEqual(ctx.exception.kind, "input")

    def test_deck_refs_need_two_distinct_decks(self):
        with self.assertRaises(trades.TradeError):
            trades.normalize_deck_refs(["archidekt:1"])
        with self.assertRaises(trades.TradeError):
            trades.normalize_deck_refs(["archidekt:1", "archidekt:1"])
        with self.assertRaises(trades.TradeError):
            trades.normalize_deck_refs(["archidekt:1", "collection"])
        self.assertEqual(trades.normalize_deck_refs(["archidekt:1", "archidekt:2"]), ["archidekt:1", "archidekt:2"])


class TestPlan(TradeTestCase):
    def test_swap_between_two_decks_previews_without_writing(self):
        before = snapshot(self.r)
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        self.assertTrue(report["valid"], report["errors"])
        self.assertFalse(report["committed"])
        self.assertEqual(len(report["changes"]), 2)
        self.assertEqual(snapshot(self.r), before)
        self.assertEqual(self.r.executions, 0)

    def test_swap_commit_updates_both_decklists_and_bindings(self):
        report = trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        self.assertTrue(report["committed"])
        self.assertIn("Sol Ring", deck_names(self.r, self.b_rid))
        self.assertNotIn("Sol Ring", deck_names(self.r, self.a_rid))
        self.assertIn("Arcane Signet", deck_names(self.r, self.a_rid))
        self.assertNotIn("Arcane Signet", deck_names(self.r, self.b_rid))
        self.assertEqual(len(copies_in(self.r, self.b_rid, "Sol Ring")), 1)
        self.assertEqual(len(copies_in(self.r, self.a_rid, "Arcane Signet")), 1)
        self.assertEqual(copies_in(self.r, self.a_rid, "Sol Ring"), [])

    def test_one_transaction_for_the_whole_commit(self):
        self.r.executions = 0
        trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        self.assertEqual(self.r.executions, 1)

    def test_collection_copy_added_and_replaced_card_returns_to_collection(self):
        spare = own(self.r, "Lightning Bolt")
        replaced = copies_in(self.r, self.a_rid, "Filler 05")[0]["id"]
        trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Lightning Bolt", "collection", self.a_rid),
            self.move("Filler 05", self.a_rid, "collection"),
        ])
        self.assertIn("Lightning Bolt", deck_names(self.r, self.a_rid))
        self.assertNotIn("Filler 05", deck_names(self.r, self.a_rid))
        bolt = instances.get_instance(self.r, spare)
        self.assertEqual((bolt["ownership_status"], bolt["deck_id"]), ("in_deck", self.a_rid))
        returned = instances.get_instance(self.r, replaced)
        self.assertEqual((returned["ownership_status"], returned["deck_id"]), ("in_collection", None))

    def test_moved_copy_keeps_its_identity(self):
        before_ids = set(all_instance_ids(self.r))
        copy_id = copies_in(self.r, self.a_rid, "Sol Ring")[0]["id"]
        report = trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        self.assertEqual(set(all_instance_ids(self.r)), before_ids, "no copy created or lost")
        self.assertEqual(instances.get_instance(self.r, copy_id)["deck_id"], self.b_rid)
        self.assertEqual(len(report["changes"]), 2)

    def test_illegal_result_rejects_commit_and_writes_nothing(self):
        before = snapshot(self.r)
        with self.assertRaises(trades.TradeError) as ctx:
            trades.commit(self.r, [self.a_rid, self.b_rid], [self.move("Sol Ring", self.a_rid, "collection")])
        self.assertEqual(ctx.exception.kind, "rule")
        codes = [e["code"] for e in ctx.exception.errors]
        self.assertIn("DECK_SIZE", codes)
        self.assertEqual(snapshot(self.r), before)
        self.assertEqual(self.r.executions, 0)

    def test_commander_moved_out_of_its_deck_is_illegal(self):
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [
            self.move(COMMANDER, self.a_rid, "collection"),
        ])
        self.assertFalse(report["valid"])
        self.assertIn("COMMANDER_MISSING", [e["code"] for e in report["errors"]])
        deck_a = next(d for d in report["decks"] if d["deck_id"] == self.a_rid)
        self.assertFalse(deck_a["legal"])

    def test_collection_copies_are_used_up_not_reused(self):
        own(self.r, "Lightning Bolt")  # one owned copy
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [
            self.move("Lightning Bolt", "collection", self.a_rid),
            self.move("Lightning Bolt", "collection", self.a_rid),
        ])
        self.assertEqual([e["code"] for e in report["errors"]], ["NO_COPY"])
        self.assertEqual(report["errors"][0]["move"], 2)

    def test_no_owned_copy_at_all_is_rejected(self):
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [self.move("Lightning Bolt", "collection", self.a_rid)])
        self.assertEqual([e["code"] for e in report["errors"]], ["NO_COPY"])

    def test_deck_cannot_give_a_card_it_does_not_hold(self):
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [self.move("Arcane Signet", self.a_rid, self.b_rid)])
        self.assertEqual([e["code"] for e in report["errors"]], ["NO_COPY"])

    def test_decklist_entry_without_bound_copy_is_not_tradeable(self):
        # The decklist lists Lightning Bolt, but no physical copy is bound to it.
        deck = registry.find_deck(self.r, self.a_rid)
        deck["cards"].append({"name": "Lightning Bolt", "quantity": 1})
        self.r.set("decks", json.dumps([deck if d["id"] == 1 else d for d in json.loads(self.r.get("decks"))]))
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [self.move("Lightning Bolt", self.a_rid, self.b_rid)])
        self.assertEqual([e["code"] for e in report["errors"]], ["NO_COPY"])

    def test_deck_outside_the_trade_is_rejected(self):
        make_deck(self.r, 3, "Deck C", legal_cards())
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [self.move("Sol Ring", self.a_rid, "archidekt:3")])
        self.assertEqual([e["code"] for e in report["errors"]], ["NOT_IN_TRADE"])

    def test_same_source_and_destination(self):
        report = trades.preview(self.r, [self.a_rid, self.b_rid], [self.move("Sol Ring", self.a_rid, self.a_rid)])
        self.assertEqual([e["code"] for e in report["errors"]], ["SAME_PLACE"])

    def test_unknown_deck_and_retired_deck(self):
        report = trades.preview(self.r, ["archidekt:1", "archidekt:99"], [self.move("Sol Ring", "archidekt:1", "collection")])
        self.assertIn("DECK_NOT_FOUND", [e["code"] for e in report["errors"]])
        make_deck(self.r, 4, "Old", legal_cards(), decommissioned_at="2026-01-01T00:00:00+00:00")
        report = trades.preview(self.r, ["archidekt:1", "archidekt:4"], [])
        self.assertIn("DECK_RETIRED", [e["code"] for e in report["errors"]])

    def test_invalid_variant_slot_card_blocks_commit(self):
        deck = registry.find_deck(self.r, self.a_rid)
        deck["slots"] = {"planar_deck": [{"name": "Blue Thing", "quantity": 1}]}
        decks = json.loads(self.r.get("decks"))
        self.r.set("decks", json.dumps([deck if d["id"] == 1 else d for d in decks]))
        before = snapshot(self.r)
        with self.assertRaises(trades.TradeError) as ctx:
            trades.commit(self.r, [self.a_rid, self.b_rid], [
                self.move("Sol Ring", self.a_rid, self.b_rid),
                self.move("Arcane Signet", self.b_rid, self.a_rid),
            ])
        self.assertIn("NOT_LEGAL", [e["code"] for e in ctx.exception.errors])
        self.assertEqual(snapshot(self.r), before)

    def test_physical_deck_is_flagged_but_tradeable(self):
        make_deck(self.r, 5, "Have", legal_cards(), status="physical", parent_folder_id=588380)
        report = trades.preview(self.r, [self.a_rid, "archidekt:5"], [])
        flagged = next(d for d in report["decks"] if d["deck_id"] == "archidekt:5")
        self.assertTrue(flagged["physical"])

    def test_raw_numeric_deck_id_bindings_are_found(self):
        # Copies bound under the raw deck id (42) belong to the deck whose
        # registry id is archidekt:42, and the trade must find and move them.
        raw = make_deck(self.r, 42, "Raw", legal_cards(extra=["Sol Ring"], drop=["Filler 02"]))
        for c in raw["cards"]:
            instances.create_instance(self.r, c["name"], ownership_status="in_deck", deck_id=42, deck_name="Raw")
        report = trades.commit(self.r, ["archidekt:42", self.b_rid], [
            self.move("Sol Ring", "archidekt:42", self.b_rid),
            self.move("Arcane Signet", self.b_rid, "archidekt:42"),
        ])
        self.assertTrue(report["committed"])
        self.assertNotIn("Sol Ring", deck_names(self.r, "archidekt:42"))
        self.assertIn("Arcane Signet", deck_names(self.r, "archidekt:42"))
        moved = copies_in(self.r, self.b_rid, "Sol Ring")
        self.assertEqual(len(moved), 1)


class TestCommitSafety(TradeTestCase):
    def test_watch_conflict_retries_with_fresh_state(self):
        # Another writer adds an unrelated owned copy between WATCH and EXEC.
        def interfere(r):
            instances.create_instance(r, "Filler 50", ownership_status="in_collection")
        self.r.on_watch = interfere
        report = trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        self.assertTrue(report["committed"])
        self.assertIn("Sol Ring", deck_names(self.r, self.b_rid))
        self.assertEqual(len(copies_in(self.r, self.b_rid, "Sol Ring")), 1)

    def test_concurrent_instance_edit_retries_without_overwriting_the_edit(self):
        moved = copies_in(self.r, self.a_rid, "Sol Ring")[0]
        def edit_note(r):
            rec = instances.get_instance(r, moved["id"])
            rec["notes"] = "changed while trade was previewed"
            r.set(f"instance:{rec['id']}", json.dumps(rec))
        self.r.on_execute = edit_note
        report = trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        self.assertTrue(report["committed"])
        updated = instances.get_instance(self.r, moved["id"])
        self.assertEqual(updated["deck_id"], self.b_rid)
        self.assertEqual(updated["notes"], "changed while trade was previewed")
        self.assertEqual(self.r.executions, 1)

    def test_persistent_conflict_writes_nothing(self):
        before_ids = all_instance_ids(self.r)
        before_decks = self.r.get("decks")

        def interfere(r):
            instances.create_instance(r, "Filler 51", ownership_status="in_collection")
        original_watch = FakePipe.watch

        def always(pipe, *keys):
            original_watch(pipe, *keys)
            interfere(pipe.r)
        with patch.object(FakePipe, "watch", always):
            with self.assertRaises(trades.TradeConflict):
                trades.commit(self.r, [self.a_rid, self.b_rid], [
                    self.move("Sol Ring", self.a_rid, self.b_rid),
                    self.move("Arcane Signet", self.b_rid, self.a_rid),
                ])
        self.assertEqual(self.r.get("decks"), before_decks)
        self.assertIn("Sol Ring", deck_names(self.r, self.a_rid))
        self.assertEqual(len(all_instance_ids(self.r)), len(before_ids) + 2 * trades.COMMIT_ATTEMPTS)

    def test_empty_commit_is_rejected_as_input(self):
        with self.assertRaises(trades.TradeError) as ctx:
            trades.commit(self.r, [self.a_rid, self.b_rid], [])
        self.assertEqual(ctx.exception.kind, "input")

    def test_index_membership_matches_records_after_commit(self):
        trades.commit(self.r, [self.a_rid, self.b_rid], [
            self.move("Sol Ring", self.a_rid, self.b_rid),
            self.move("Arcane Signet", self.b_rid, self.a_rid),
        ])
        for rec in instances.load_all_instances(self.r):
            in_deck_idx = {rid for rid, s in self.r.sets.items() if rid.startswith("idx:instances_by_deck:")
                           and rec["id"] in s}
            if rec["ownership_status"] == "in_deck":
                self.assertEqual(in_deck_idx, {f"idx:instances_by_deck:{rec['deck_id']}"})
            else:
                self.assertEqual(in_deck_idx, set())
            self.assertIn(rec["id"], self.r.sets.get(f"idx:instances_by_status:{rec['ownership_status']}", set()))


if __name__ == "__main__":
    unittest.main()
