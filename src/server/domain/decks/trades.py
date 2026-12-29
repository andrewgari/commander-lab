"""Card trades between decks (and the collection).

A trade is 2+ decks plus a list of staged moves. Each move sends `qty` copies of
one card from a source to a destination, where a source or destination is either
a deck in the trade or the collection (owned copies that are not in any deck).
Removing a card from a deck and not adding it elsewhere is a move to the
collection, so nothing is ever dropped: every copy ends up in exactly one place.

- `preview` runs the plan read-only: resulting decklists, per-deck legality
  (deck_validator.validate_deck, the same rules the Reconstruct builder uses) and
  copy ownership. Nothing is written.
- `commit` re-runs the same plan under Redis WATCH and applies it in one
  MULTI/EXEC: every moved instance record, every ownership index, and the decks
  list. It refuses (TradeError) unless every deck in the trade is legal afterwards.
  If anything the plan read changes before the write, the transaction aborts and
  the plan is recomputed (TradeConflict after COMMIT_ATTEMPTS).

Copy rules: a copy moved out of a deck must be a copy bound to that deck; a copy
taken from the collection must be in_collection. A decklist entry without a bound
copy cannot be traded, because there is no physical copy to move.
"""
from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from redis.exceptions import WatchError

import src.server.domain.decks.registry as registry
import src.server.domain.inventory.instances as instance_store
from src.server.domain.draft import deck_validator as dv

COLLECTION = "collection"
MAX_TRADE_DECKS = 10
MAX_MOVES = 200
MAX_QTY = 99
COMMIT_ATTEMPTS = 3


class TradeError(ValueError):
    """The trade can't be applied. `errors` is a list of {code, message, deck_id, cards}.
    kind="input" for a malformed request, "rule" when the plan breaks a rule
    (ownership, trade membership, legality)."""

    def __init__(self, message: str, errors: Optional[List[dict]] = None, kind: str = "rule"):
        super().__init__(message)
        self.kind = kind
        self.errors = errors or [{"code": "INVALID", "message": message, "deck_id": None, "cards": []}]


def _bad(message: str) -> TradeError:
    return TradeError(message, kind="input")


class TradeConflict(RuntimeError):
    """A deck or copy changed between planning and writing, on every attempt."""


def _err(code: str, message: str, deck_id: Optional[str] = None, cards: Sequence[str] = ()) -> dict:
    return {"code": code, "message": message, "deck_id": deck_id, "cards": list(cards)}


def normalize_moves(raw: Any) -> List[dict]:
    """Validate the request's move list. Returns [{card, from, to, qty}]."""
    if not isinstance(raw, list):
        raise _bad("moves must be a list")
    if len(raw) > MAX_MOVES:
        raise _bad(f"too many moves (max {MAX_MOVES})")
    out = []
    for i, m in enumerate(raw, 1):
        if not isinstance(m, Mapping):
            raise _bad(f"move {i} must be an object")
        card, src, dst = m.get("card"), m.get("from"), m.get("to")
        qty = m.get("qty", 1)
        if not isinstance(card, str) or not card.strip():
            raise _bad(f"move {i} needs a card name")
        for label, value in (("from", src), ("to", dst)):
            if not isinstance(value, str) or not value.strip():
                raise _bad(f"move {i} needs '{label}': a deck id or \"{COLLECTION}\"")
        if not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= MAX_QTY:
            raise _bad(f"move {i}: qty must be an integer from 1 to {MAX_QTY}")
        out.append({"card": card.strip(), "from": src.strip(), "to": dst.strip(), "qty": qty})
    return out


def normalize_deck_refs(raw: Any) -> List[str]:
    if not isinstance(raw, list) or not all(isinstance(x, (str, int)) and str(x).strip() for x in raw):
        raise _bad("deck_ids must be a list of deck ids")
    refs = list(dict.fromkeys(str(x).strip() for x in raw))
    if len(refs) < 2:
        raise _bad("a trade needs at least two decks")
    if len(refs) > MAX_TRADE_DECKS:
        raise _bad(f"too many decks in one trade (max {MAX_TRADE_DECKS})")
    if COLLECTION in refs:
        raise _bad(f"\"{COLLECTION}\" is always available and is not a deck id")
    return refs


def _find(decks: Sequence[dict], ref: str) -> Optional[dict]:
    for d in decks:
        if registry.registry_id_of(d) == ref or str(d.get("id")) == ref:
            return d
    return None


def _take_copy(cards: List[dict], name: str) -> bool:
    for i, c in enumerate(cards):
        if c.get("name") == name:
            left = int(c.get("quantity") or 1) - 1
            if left > 0:
                c["quantity"] = left
            else:
                del cards[i]
            return True
    return False


def _give_copy(cards: List[dict], name: str) -> None:
    for c in cards:
        if c.get("name") == name:
            c["quantity"] = int(c.get("quantity") or 1) + 1
            return
    cards.append({"name": name, "quantity": 1})


def _legality(catalog_source, deck: dict) -> Tuple[List[dict], dv.ValidationResult]:
    """Run the Commander rules (deck_validator.validate_deck) on the decklist as it
    will be after the trade. Archidekt lists each commander inside `cards` too; the
    validator counts it separately, so a commander missing from `cards` would still
    pass the size check. That case is reported here explicitly."""
    rid = deck.get("_rid")
    slots = deck.get("slots") or {}
    slot_cards = [c for entries in slots.values() for c in (entries or []) if isinstance(c, Mapping) and c.get("name")]
    names = [c["name"] for c in deck.get("cards") or [] if c.get("name")]
    names += [c for c in deck.get("commanders") or [] if c]
    names += [c["name"] for c in slot_cards]
    present = {c["name"] for c in deck.get("cards") or [] if c.get("name")}
    errs = [_err("COMMANDER_MISSING",
                 f"{cmd} is no longer on {deck.get('name') or 'this deck'}'s decklist; a commander can't be traded away",
                 rid, [cmd])
            for cmd in deck.get("commanders") or [] if cmd and cmd not in present]
    catalog = dv.catalog_from_redis(catalog_source, list(dict.fromkeys(names)))
    dd = dv.DraftDeck.from_builder_draft({
        "name": deck.get("name") or "",
        "commanders": list(deck.get("commanders") or []),
        "cards": [{"name": c["name"], "quantity": int(c.get("quantity") or 1)}
                  for c in deck.get("cards") or [] if c.get("name")],
    })
    dd.slots = {
        key: [dv.DraftCard(c["name"], int(c.get("quantity") or 1))
              for c in entries or [] if isinstance(c, Mapping) and c.get("name")]
        for key, entries in slots.items()
    }
    res = dv.validate_deck(dd, catalog)
    errs += [_err(str(getattr(e.code, "value", e.code)), e.message, rid, e.cards) for e in res.errors]
    return errs, res


def _home(rec: dict, alias: Mapping[str, str]) -> str:
    """Canonical deck id a copy sits in, or COLLECTION."""
    if rec["ownership_status"] != "in_deck":
        return COLLECTION
    return alias.get(str(rec.get("deck_id"))) or COLLECTION


def _plan(reader, catalog_source, decks_all: Sequence[dict], deck_refs: Sequence[str],
          moves: Sequence[dict]) -> Tuple[dict, List[Tuple[dict, dict]], Dict[str, dict]]:
    """Compute the trade without writing. Returns (report, changes, updated_decks)

    changes: [(record_as_read, final_location)] for every instance whose ownership
    differs from where it started; final_location is {status, deck_id, deck_name, card}.
    updated_decks: {registry_id: deck dict with the new decklist}.
    """
    errors: List[dict] = []
    trade: Dict[str, dict] = {}
    for ref in deck_refs:
        d = _find(decks_all, ref)
        if d is None:
            errors.append(_err("DECK_NOT_FOUND", f"deck not found: {ref}", ref))
            continue
        rid = registry.registry_id_of(d)
        if rid in trade:
            continue
        if d.get("decommissioned_at"):
            errors.append(_err("DECK_RETIRED", f"{d.get('name') or rid} is decommissioned and can't be traded", rid))
        trade[rid] = copy.deepcopy(d)
    if errors:
        return {"valid": False, "errors": errors, "decks": [], "moves": []}, [], {}

    alias = {}
    for rid, d in trade.items():
        alias[rid] = rid
        alias[str(d.get("id"))] = rid

    def resolve(ref: str) -> Tuple[Optional[str], Optional[dict]]:
        if ref == COLLECTION:
            return COLLECTION, None
        rid = alias.get(ref)
        if rid is None:
            return None, _err("NOT_IN_TRADE", f"{ref} is not one of the decks in this trade", ref)
        return rid, None

    names = {m["card"] for m in moves}
    records: Dict[str, dict] = {}
    coll_pool: Dict[str, List[dict]] = {}
    for name in names:
        coll_pool[name] = list(instance_store.list_instances(reader, card_name=name, ownership_status="in_collection"))
        for rec in coll_pool[name]:
            records[rec["id"]] = rec
    deck_pool: Dict[Tuple[str, str], List[dict]] = {}
    for rid, d in trade.items():
        for rec in instance_store.list_deck_instances(reader, registry.deck_instance_ids(d), ownership_status="in_deck"):
            records[rec["id"]] = rec
            if rec["card_name"] in names:
                deck_pool.setdefault((rid, rec["card_name"]), []).append(rec)

    # Where each copy is now. A copy bound to a trade deck may carry either the
    # raw deck id or the registry id (registry.deck_instance_ids); `alias` folds both.
    loc: Dict[str, dict] = {}
    for iid, rec in records.items():
        in_deck = rec["ownership_status"] == "in_deck"
        loc[iid] = {"status": rec["ownership_status"],
                    "deck_id": alias.get(str(rec.get("deck_id"))) if in_deck else None,
                    "deck_name": rec.get("deck_name", "") if in_deck else "",
                    "card": rec["card_name"]}
    applied: List[dict] = []
    for i, m in enumerate(moves, 1):
        name, qty = m["card"], m["qty"]
        src_kind, src_err = resolve(m["from"])
        dst_kind, dst_err = resolve(m["to"])
        if src_err or dst_err:
            errors.append(dict(src_err or dst_err, move=i))
            continue
        if src_kind == dst_kind:
            errors.append(dict(_err("SAME_PLACE", f"move {i}: {name} is moved to where it already is", None, [name]), move=i))
            continue
        for _ in range(qty):
            if src_kind == COLLECTION:
                pool = coll_pool.get(name, [])
                if not pool:
                    errors.append(dict(_err("NO_COPY", f"no owned copy of {name} is in the collection", None, [name]), move=i))
                    break
                rec = pool.pop(0)
            else:
                pool = deck_pool.get((src_kind, name), [])
                if not pool:
                    label = trade[src_kind].get("name") or src_kind
                    errors.append(dict(_err("NO_COPY", f"{label} has no owned copy of {name} to move", src_kind, [name]), move=i))
                    break
                if not _take_copy(trade[src_kind].setdefault("cards", []), name):
                    errors.append(dict(_err("NOT_IN_DECK", f"{name} is not on the decklist of {trade[src_kind].get('name') or src_kind}", src_kind, [name]), move=i))
                    break
                rec = pool.pop(0)
            if dst_kind == COLLECTION:
                loc[rec["id"]] = {"status": "in_collection", "deck_id": None, "deck_name": "", "card": name}
                coll_pool.setdefault(name, []).append(rec)
            else:
                _give_copy(trade[dst_kind].setdefault("cards", []), name)
                dst_name = trade[dst_kind].get("name") or ""
                loc[rec["id"]] = {"status": "in_deck", "deck_id": dst_kind, "deck_name": dst_name, "card": name}
                deck_pool.setdefault((dst_kind, name), []).append(rec)
        applied.append({"card": name, "qty": qty, "from": src_kind, "to": dst_kind})

    if errors:
        return {"valid": False, "errors": errors, "decks": [], "moves": applied}, [], {}

    for rid, d in trade.items():
        d["_rid"] = rid
    deck_reports, legal_errors = [], []
    for rid, d in trade.items():
        errs, _ = _legality(catalog_source, d)
        legal_errors.extend(errs)
        copies: Dict[str, int] = {}
        for l in loc.values():
            if l["status"] == "in_deck" and l["deck_id"] == rid:
                copies[l["card"]] = copies.get(l["card"], 0) + 1
        cards_out = [{"name": c["name"], "quantity": int(c.get("quantity") or 1), "copies": copies.get(c["name"], 0)}
                     for c in d.get("cards") or []]
        deck_reports.append({
            "deck_id": rid, "name": d.get("name") or rid, "status": d.get("status"),
            "physical": registry.is_locked(d), "commanders": list(d.get("commanders") or []),
            "size": sum(c["quantity"] for c in cards_out), "legal": not errs, "errors": errs,
            "cards": cards_out,
        })
    errors.extend(legal_errors)

    changes = []
    for rec_id, final in loc.items():
        base = records[rec_id]
        was_deck = alias.get(str(base.get("deck_id"))) if base["ownership_status"] == "in_deck" else None
        if (base["ownership_status"], was_deck) != (final["status"], final["deck_id"]):
            changes.append((base, final))

    updated = {rid: {k: v for k, v in d.items() if k != "_rid"} for rid, d in trade.items()}
    report = {
        "valid": not errors,
        "errors": errors,
        "decks": deck_reports,
        "moves": applied,
        "changes": [{"instance_id": rec["id"], "card": rec["card_name"],
                     "from": _home(rec, alias), "to": final["deck_id"] or COLLECTION}
                    for rec, final in changes],
    }
    return report, changes, updated


def preview(r, deck_ids: Any, raw_moves: Any) -> dict:
    """Read-only plan: what the trade would do and whether every deck stays legal."""
    refs = normalize_deck_refs(deck_ids)
    moves = normalize_moves(raw_moves or [])
    decks_all = registry._load_decks(r)
    report, _changes, _updated = _plan(r, r, decks_all, refs, moves)
    report["committed"] = False
    return report


def commit(r, deck_ids: Any, raw_moves: Any) -> dict:
    """Apply the trade in one transaction. Raises TradeError (invalid, nothing
    written) or TradeConflict (state changed under us on every attempt)."""
    refs = normalize_deck_refs(deck_ids)
    moves = normalize_moves(raw_moves)
    if not moves:
        raise _bad("nothing to commit: stage at least one move")
    names = sorted({m["card"] for m in moves})

    for _attempt in range(COMMIT_ATTEMPTS):
        pre = registry._load_decks(r)
        deck_keys: List[str] = []
        for ref in refs:
            d = _find(pre, ref)
            if d is not None:
                deck_keys.extend(registry.deck_instance_ids(d))
        pipe = r.pipeline()
        try:
            # Watch the decklist and candidate indexes first. Then discover all
            # matching copies, watch each record, and only then compute the plan.
            # Index writes catch added/removed candidates; instance-key watches
            # catch a note/condition/status edit that doesn't change an index.
            pipe.watch(registry.DECKS_KEY, *instance_store.watch_keys(deck_keys, names))
            candidate_ids = set()
            for name in names:
                for rec in instance_store.list_instances(pipe, card_name=name):
                    candidate_ids.add(rec["id"])
            for did in deck_keys:
                for rec in instance_store.list_deck_instances(pipe, [did], ownership_status="in_deck"):
                    if rec["card_name"] in names:
                        candidate_ids.add(rec["id"])
            pipe.watch(*instance_store.watch_keys([], [], candidate_ids))
            decks_all = registry._load_decks(pipe)
            report, changes, updated = _plan(pipe, r, decks_all, refs, moves)
            if not report["valid"]:
                raise TradeError(_summary(report["errors"]), report["errors"])
            now = instance_store._now()
            pipe.multi()
            for rec, final in changes:
                instance_store.queue_transition(pipe, rec, final["status"],
                                                deck_id=final["deck_id"] if final["status"] == "in_deck" else None,
                                                deck_name=final["deck_name"], now=now)
            merged = [updated.get(registry.registry_id_of(d), d) for d in decks_all]
            pipe.set(registry.DECKS_KEY, json.dumps(merged))
            pipe.execute()
        except WatchError:
            continue
        finally:
            pipe.reset()
        report["committed"] = True
        return report
    raise TradeConflict("decks or copies changed while the trade was being applied; reload and try again")


def _summary(errors: Sequence[dict]) -> str:
    if not errors:
        return "trade is invalid"
    first = errors[0]["message"]
    more = len(errors) - 1
    return first + (f" (+{more} more)" if more else "")
