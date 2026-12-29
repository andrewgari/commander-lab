# Deck trades (Trade cards)

Move card copies between two or more decks and the collection in one step.
Page: `/trade` (Decks > Trade cards). Domain: `src/server/domain/decks/trades.py`.
Endpoints: `GET /api/trades/workspace`, `POST /api/trades/preview`, `POST /api/trades/commit`
(in `src/server/app/main.py`, beside the other Redis-backed deck endpoints).

## Model

A trade is a set of 2 to 10 decks plus an ordered list of moves. A move is
`{card, from, to, qty}`, where `from` and `to` are a trade deck's id or `"collection"`.
Every move takes `qty` owned copies, one physical copy at a time.

- **Swap**: two moves, A to B and B to A.
- **Add from the collection**: `collection -> A`. To keep the size at 100, send a
  card back with `A -> collection`.
- **Remove**: `A -> collection`. A card removed from a deck and not added elsewhere
  always goes to the collection, so no copy is lost.

Copies come from instance records (`docs/CARD_DATABASE.md`). A copy moved out of a
deck must be bound to that deck. A copy moved from the collection must be `in_collection`.
Each moved copy keeps its instance id, so its history and provenance stay intact.

## Rules

- Nothing is written until commit. Preview runs the same plan read-only.
- Every deck in the trade must be legal after the commit. Legality is
  `deck_validator.validate_deck` (the Reconstruct and Brew rules: 100 cards, colour
  identity, singleton, banned list, and so on), plus an explicit check that each
  commander is still on its decklist (Archidekt lists commanders in `cards`, and the
  validator counts them separately, so a removed commander would otherwise pass).
- A decklist entry with no bound copy cannot be traded, because there is no
  physical copy to move. Removing such a card is not supported yet.
- Decommissioned decks are rejected. Physical decks are allowed (the same policy as
  manual add and remove); the preview marks them `physical`.
- Commit validates against the current state. If a deck or copy changed between
  planning and writing, the commit retries (up to 3 times) and then returns 409.

## Commit = one transaction

`commit` WATCHes the decks list, the ownership status sets, each deck's bound-copy
index and each card's copy index. It recomputes the plan under the watch, then
runs one `MULTI/EXEC` that writes every moved instance (record and index membership,
through `instances.queue_transition`) and the decks list. Any failure writes nothing.

Redis is the authoritative store while `PG_CUTOVER` is off (`docs/redis-postgres-cutover.md`).
The atomic unit is therefore the Redis transaction, not a Postgres one. The v2
draft-mode commit (`docs/DRAFT_MODE.md`) is the Postgres equivalent for new-deck
builds and is not used here.

## API

| Method & path | Purpose |
| --- | --- |
| `GET /api/trades/workspace?deck_ids=A&deck_ids=B` | Decklists, owned copies and legality of the decks, and the collection grouped by card name. |
| `POST /api/trades/preview` | Body `{deck_ids, moves}`. Read-only. Returns `valid`, `errors` (move-level errors carry `move`, the 1-based index), per-deck `decks[]` with `legal`, `size` and `cards[]`, and `changes[]`. |
| `POST /api/trades/commit` | Same body. 200 with `committed: true` when applied; 400 malformed request; 422 the trade breaks a rule (nothing written); 409 concurrent change on every attempt. |

Error codes: `DECK_NOT_FOUND`, `DECK_RETIRED`, `NOT_IN_TRADE`, `SAME_PLACE`, `NO_COPY`,
`NOT_IN_DECK`, `COMMANDER_MISSING`, and the validator's rule codes (`DECK_SIZE`, `COLOR_IDENTITY`,
`SINGLETON`, `BANNED`, ...), plus `CONFLICT`.

## UI

Pick decks on the page (or open `/trade?decks=...`), then stage moves with the
Send and Add controls. Each deck column shows the staged change, owned copies and
legality from the last preview. Commit is enabled only when the preview is valid.
Discarding staged moves changes nothing.

## Tests

- `tests/test_deck_trades.py`: planner and commit rules, one transaction, illegal
  results writing nothing, collection and replacement flows, raw-id bindings, WATCH
  conflict retry and exhaustion.
- `tests/test_deck_trades_api.py`: the HTTP contract (400/422/409, preview without writes).
- `tests/test_deck_trade_js.py`: the staging model under Node.
- `tests/test_deck_trade_ui.py`: the rendered page driven in jsdom against real API
  responses. Needs `node` and `jsdom` (`JSDOM_PATH`).
