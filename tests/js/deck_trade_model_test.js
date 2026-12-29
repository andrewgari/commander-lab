// Behavioural checks for src/web/static/js/deck_trade_model.js. Run by
// tests/test_deck_trade_js.py; exits non-zero on the first failed assertion.
'use strict';
const assert = require('assert');
const path = require('path');
const M = require(path.resolve(process.argv[2]));

// parseDeckIds: ?decks=a,b, repeats and junk are tolerated
assert.deepStrictEqual(M.parseDeckIds('?decks=archidekt%3A1,archidekt%3A2'), ['archidekt:1', 'archidekt:2']);
assert.deepStrictEqual(M.parseDeckIds('?decks=a,a,,collection,b'), ['a', 'b']);
assert.deepStrictEqual(M.parseDeckIds('?x=1&decks=a'), ['a']);
assert.deepStrictEqual(M.parseDeckIds(''), []);
assert.strictEqual(M.serializeDeckIds(['archidekt:1', 'a b']), 'archidekt%3A1,a%20b');

// stageMove validates and returns a new list
let staged = [];
staged = M.stageMove(staged, { card: 'Sol Ring', from: 'a', to: 'b' }, 1);
staged = M.stageMove(staged, { card: 'Arcane Signet', from: 'b', to: 'a', qty: 2 }, 2);
assert.strictEqual(staged.length, 2);
assert.deepStrictEqual(staged[0], { id: 1, card: 'Sol Ring', from: 'a', to: 'b', qty: 1 });
assert.throws(() => M.stageMove(staged, { card: '', from: 'a', to: 'b' }, 3), /card/);
assert.throws(() => M.stageMove(staged, { card: 'X', from: 'a', to: 'a' }, 3), /already there/);
assert.throws(() => M.stageMove(staged, { card: 'X', from: 'a', to: 'b', qty: 0 }, 3), /quantity/);
assert.throws(() => M.stageMove(staged, { card: 'X', from: 'a', to: undefined }, 3), /destination/);
assert.strictEqual(staged.length, 2, 'failed stage leaves the list unchanged');

// unstage removes by id; payload drops ids
assert.deepStrictEqual(M.unstage(staged, 1).map((m) => m.id), [2]);
assert.deepStrictEqual(M.payloadMoves(staged)[1], { card: 'Arcane Signet', from: 'b', to: 'a', qty: 2 });

// destinations: a deck can send to the other trade decks or the collection;
// the collection can only send to a deck
assert.deepStrictEqual(M.destinations(['a', 'b', 'c'], 'a'), ['b', 'c', M.COLLECTION]);
assert.deepStrictEqual(M.destinations(['a', 'b'], M.COLLECTION), ['a', 'b']);

// netDelta: copies gained (+) and lost (-) per deck
const swap = [
    { id: 1, card: 'Sol Ring', from: 'a', to: 'b', qty: 1 },
    { id: 2, card: 'Arcane Signet', from: 'b', to: 'a', qty: 1 },
    { id: 3, card: 'Lightning Bolt', from: M.COLLECTION, to: 'a', qty: 1 },
    { id: 4, card: 'Filler', from: 'a', to: M.COLLECTION, qty: 1 },
];
assert.deepStrictEqual(M.netDelta(swap, 'a'), { 'Sol Ring': -1, 'Arcane Signet': 1, 'Lightning Bolt': 1, Filler: -1 });
assert.deepStrictEqual(M.netDelta(swap, 'b'), { 'Sol Ring': 1, 'Arcane Signet': -1 });

// available: copies still sendable after staged moves, never counting one copy twice
const base = { decks: { a: { 'Sol Ring': 1, Filler: 1 }, b: { 'Arcane Signet': 1 } }, collection: { 'Lightning Bolt': 1 } };
assert.strictEqual(M.available(base, [], 'a', 'Sol Ring'), 1);
assert.strictEqual(M.available(base, swap, 'a', 'Sol Ring'), 0, 'sent out already');
assert.strictEqual(M.available(base, swap, 'b', 'Sol Ring'), 1, 'received copy can be sent on');
assert.strictEqual(M.available(base, swap, M.COLLECTION, 'Lightning Bolt'), 0, 'collection copy used');
assert.strictEqual(M.available(base, swap, 'a', 'Missing'), 0);
const back = M.stageMove(swap, { card: 'Filler', from: M.COLLECTION, to: 'a', qty: 1 }, 9);
assert.strictEqual(M.available(base, back, M.COLLECTION, 'Filler'), 0, 'no collection copy of Filler');

console.log('deck_trade_model: all checks passed');
