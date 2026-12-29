/* Deck trade staging model (pure: no DOM, no fetch). Used by deck_trade.js and
 * tested under Node by tests/test_deck_trade_js.py.
 *
 * A staged move is {id, card, from, to, qty}. `from` and `to` are a deck id or
 * COLLECTION. Nothing here touches the server: the server re-plans every move on
 * preview and commit, so these helpers only decide what the page offers.
 */
(function (root) {
    'use strict';

    var COLLECTION = 'collection';

    // ?decks=a,b (repeat-safe) -> unique deck ids, collection and blanks dropped.
    function parseDeckIds(search) {
        var out = [];
        String(search || '').replace(/^\?/, '').split('&').forEach(function (part) {
            var eq = part.indexOf('=');
            if (eq < 0) return;
            if (decodeURIComponent(part.slice(0, eq)) !== 'decks') return;
            decodeURIComponent(part.slice(eq + 1)).split(',').forEach(function (id) {
                id = id.trim();
                if (id && id !== COLLECTION && out.indexOf(id) < 0) out.push(id);
            });
        });
        return out;
    }

    function serializeDeckIds(ids) {
        return ids.map(encodeURIComponent).join(',');
    }

    // Returns a new staged list with the move appended, or throws on a bad move.
    function stageMove(staged, move, nextId) {
        var card = String((move && move.card) || '').trim();
        var from = move && move.from;
        var to = move && move.to;
        var qty = move && move.qty === undefined ? 1 : move.qty;
        if (!card) throw new Error('a card is needed');
        if (!from || !to) throw new Error('a source and destination are needed');
        if (from === to) throw new Error('a card is already there');
        if (!Number.isInteger(qty) || qty < 1) throw new Error('quantity must be a positive whole number');
        return staged.concat([{ id: nextId, card: card, from: from, to: to, qty: qty }]);
    }

    function unstage(staged, id) {
        return staged.filter(function (m) { return m.id !== id; });
    }

    function payloadMoves(staged) {
        return staged.map(function (m) {
            return { card: m.card, from: m.from, to: m.to, qty: m.qty };
        });
    }

    // Where a card from `fromRef` can go: the other trade decks, plus the
    // collection when the source is a deck. A collection copy can only go to a deck.
    function destinations(deckIds, fromRef) {
        var decks = deckIds.filter(function (id) { return id !== fromRef; });
        return fromRef === COLLECTION ? decks : decks.concat([COLLECTION]);
    }

    // Net copies gained (+) or lost (-) per card for one deck under the staged moves.
    function netDelta(staged, deckId) {
        var out = {};
        staged.forEach(function (m) {
            if (m.to === deckId) out[m.card] = (out[m.card] || 0) + m.qty;
            if (m.from === deckId) out[m.card] = (out[m.card] || 0) - m.qty;
        });
        return out;
    }

    // Copies of `card` still available to send from `ref` (a deck id or COLLECTION).
    // base = {decks: {deckId: {card: boundCopies}}, collection: {card: ownedCount}}.
    function available(base, staged, ref, card) {
        var start = ref === COLLECTION
            ? (base.collection || {})[card] || 0
            : ((base.decks || {})[ref] || {})[card] || 0;
        var left = start;
        staged.forEach(function (m) {
            if (m.card !== card) return;
            if (m.from === ref) left -= m.qty;
            if (m.to === ref) left += m.qty;
        });
        return left;
    }

    var api = {
        COLLECTION: COLLECTION,
        parseDeckIds: parseDeckIds,
        serializeDeckIds: serializeDeckIds,
        stageMove: stageMove,
        unstage: unstage,
        payloadMoves: payloadMoves,
        destinations: destinations,
        netDelta: netDelta,
        available: available
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    root.DeckTradeModel = api;
})(typeof window !== 'undefined' ? window : globalThis);
