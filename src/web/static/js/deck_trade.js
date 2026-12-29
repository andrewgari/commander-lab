/* Trade page controller (/trade). Staging is local; every change is previewed by
 * the server (POST /api/trades/preview) and only POST /api/trades/commit writes.
 * Deck and card names are user data: they are always inserted with textContent.
 */
(function () {
    'use strict';

    var M = window.DeckTradeModel;
    var COLLECTION = M.COLLECTION;
    var COLLECTION_LIMIT = 200;

    var state = {
        decksById: {},      // registry id -> {id, name, status}
        picked: [],         // deck ids checked in the picker
        deckIds: [],        // decks in the open trade
        base: null,         // workspace snapshot from GET /api/trades/workspace
        baseCopies: { decks: {}, collection: {} },
        staged: [],
        nextId: 1,
        preview: null,      // last POST /api/trades/preview body (ok or not)
        previewTimer: null,
        previewSeq: 0,
        busy: false,
        filter: ''
    };

    function $(id) { return document.getElementById(id); }

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function clear(node) {
        while (node.firstChild) node.removeChild(node.firstChild);
    }

    function say(text, tone) {
        var msg = $('trMsg');
        msg.textContent = text || '';
        msg.className = 'tr-msg' + (tone ? ' is-' + tone : '');
    }

    function deckIdOf(d) {
        return d.registry_id || ((d.source || 'archidekt') + ':' + (d.source_id || d.id));
    }

    function nameOf(ref) {
        if (ref === COLLECTION) return 'Collection';
        var fromTrade = state.base && state.base.decks.find(function (d) { return d.deck_id === ref; });
        if (fromTrade) return fromTrade.name;
        return (state.decksById[ref] && state.decksById[ref].name) || ref;
    }

    function readJson(res) {
        return res.json().catch(function () { return {}; }).then(function (body) {
            return { ok: res.ok, status: res.status, body: body };
        });
    }

    function errorText(body) {
        if (body && body.errors && body.errors.length) {
            return body.errors.map(function (e) { return e.message; }).join(' ');
        }
        return (body && body.error) || 'Request failed.';
    }

    function post(payload) {
        return {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify(payload)
        };
    }

    // -- picker ----------------------------------------------------------------

    function loadDecks() {
        fetch('/api/decks', { headers: { Accept: 'application/json' } })
            .then(readJson)
            .then(function (res) {
                if (!res.ok) throw new Error('Could not load decks.');
                (res.body.decks || []).forEach(function (d) {
                    var id = deckIdOf(d);
                    state.decksById[id] = { id: id, name: d.name || id, status: d.status || '' };
                });
                renderPicker();
                var ids = M.parseDeckIds(window.location.search);
                if (ids.length >= 2 && ids.every(function (id) { return state.decksById[id]; })) {
                    state.picked = ids;
                    renderPicker();
                    openTrade(ids);
                }
            })
            .catch(function (err) { say(err.message || 'Could not load decks.', 'bad'); });
    }

    function renderPicker() {
        var list = $('trPickList');
        clear(list);
        var ids = Object.keys(state.decksById).sort(function (a, b) {
            return state.decksById[a].name.localeCompare(state.decksById[b].name);
        });
        ids.forEach(function (id) {
            var d = state.decksById[id];
            var label = el('label', 'tr-pick');
            var box = el('input');
            box.type = 'checkbox';
            box.value = id;
            box.checked = state.picked.indexOf(id) >= 0;
            box.addEventListener('change', function () {
                state.picked = Array.prototype.filter.call(list.querySelectorAll('input[type="checkbox"]'),
                    function (input) { return input.checked; }).map(function (input) { return input.value; });
                renderPicker();
            });
            label.appendChild(box);
            label.appendChild(el('span', 'tr-pick-name', d.name));
            if (d.status) label.appendChild(el('span', 'hud-chip hud-chip--neutral', d.status));
            list.appendChild(label);
        });
        var open = $('trOpen');
        open.disabled = state.picked.length < 2;
        $('trPickMeta').textContent = state.picked.length + ' selected';
        $('trPickHint').textContent = state.picked.length < 2
            ? 'Choose at least two decks.'
            : 'Open the trade to stage moves between these decks and the collection.';
    }

    // -- workspace ----------------------------------------------------------------

    function openTrade(ids) {
        if (state.staged.length && ids.join(',') !== state.deckIds.join(',')) {
            state.staged = [];
        }
        state.deckIds = ids.slice();
        state.preview = null;
        history.replaceState(null, '', '/trade?decks=' + M.serializeDeckIds(ids));
        say('');
        return fetchWorkspace();
    }

    function fetchWorkspace() {
        var qs = state.deckIds.map(function (id) { return 'deck_ids=' + encodeURIComponent(id); }).join('&');
        return fetch('/api/trades/workspace?' + qs, { headers: { Accept: 'application/json' } })
            .then(readJson)
            .then(function (res) {
                if (!res.ok) throw new Error(errorText(res.body));
                state.base = res.body;
                state.baseCopies = buildBaseCopies(res.body);
                $('trLayout').hidden = false;
                renderAll();
            })
            .catch(function (err) {
                state.base = null;
                $('trLayout').hidden = true;
                say(err.message || 'Could not load the trade.', 'bad');
            });
    }

    function buildBaseCopies(ws) {
        var decks = {};
        ws.decks.forEach(function (d) {
            decks[d.deck_id] = {};
            d.cards.forEach(function (c) { decks[d.deck_id][c.name] = c.copies; });
        });
        var collection = {};
        ws.collection.forEach(function (c) { collection[c.name] = c.count; });
        return { decks: decks, collection: collection };
    }

    // -- staging and preview --------------------------------------------------------

    function stage(card, from, to, qty) {
        try {
            state.staged = M.stageMove(state.staged, { card: card, from: from, to: to, qty: qty }, state.nextId);
        } catch (err) {
            say(err.message, 'bad');
            return;
        }
        state.nextId += 1;
        say('');
        schedulePreview();
    }

    function unstageMove(id) {
        state.staged = M.unstage(state.staged, id);
        schedulePreview();
    }

    function discardStaged() {
        state.staged = [];
        state.preview = null;
        clearTimeout(state.previewTimer);
        say('Staged moves discarded. Nothing was changed.', 'ok');
        renderAll();
    }

    function schedulePreview() {
        clearTimeout(state.previewTimer);
        state.previewSeq += 1; // invalidate any response for the previous staged set
        state.preview = null;
        if (!state.staged.length) {
            renderAll();
            return;
        }
        renderAll();
        state.previewTimer = setTimeout(runPreview, 150);
    }

    function runPreview() {
        var seq = ++state.previewSeq;
        setBusy(true);
        fetch('/api/trades/preview', post({ deck_ids: state.deckIds, moves: M.payloadMoves(state.staged) }))
            .then(readJson)
            .then(function (res) {
                if (seq !== state.previewSeq) return;
                state.preview = res.ok ? res.body : { valid: false, errors: res.body.errors || [], decks: [], error: res.body.error };
                setBusy(false);
                renderAll();
            })
            .catch(function () {
                if (seq !== state.previewSeq) return;
                setBusy(false);
                say('Preview failed. Check your connection and try again.', 'bad');
            });
    }

    function commit() {
        if (!canCommit()) return;
        var count = state.staged.length;
        setBusy(true);
        fetch('/api/trades/commit', post({ deck_ids: state.deckIds, moves: M.payloadMoves(state.staged) }))
            .then(readJson)
            .then(function (res) {
                setBusy(false);
                if (!res.ok) {
                    state.preview = { valid: false, errors: res.body.errors || [], decks: [] };
                    say(errorText(res.body), 'bad');
                    renderAll();
                    return null;
                }
                state.staged = [];
                state.preview = null;
                say('Trade applied: ' + count + (count === 1 ? ' move' : ' moves') + '. Every deck in it was checked for legality first.', 'ok');
                return fetchWorkspace();
            })
            .catch(function () {
                setBusy(false);
                say('Commit failed. Nothing was confirmed; reload the trade to see the current decks.', 'bad');
            });
    }

    function setBusy(value) {
        state.busy = value;
        renderCommit();
    }

    function canCommit() {
        return !state.busy && state.staged.length > 0 && !!state.preview && state.preview.valid === true;
    }

    // Legality shown on a deck column: the preview's view while moves are staged,
    // the workspace's view otherwise. Unknown while the preview is pending or broken.
    function legalityFor(deckId) {
        if (!state.staged.length) {
            var base = state.base.decks.find(function (d) { return d.deck_id === deckId; });
            return { known: true, legal: base.legal, errors: base.errors || [] };
        }
        var pv = state.preview && (state.preview.decks || []).find(function (d) { return d.deck_id === deckId; });
        if (pv) return { known: true, legal: pv.legal, errors: pv.errors || [] };
        return { known: false, legal: false, errors: [] };
    }

    // -- rendering ------------------------------------------------------------------

    function renderAll() {
        if (!state.base) return;
        renderDecks();
        renderCollection();
        renderStaged();
        renderCommit();
    }

    function renderDecks() {
        var host = $('trDecks');
        clear(host);
        state.base.decks.forEach(function (d) { host.appendChild(deckColumn(d)); });
    }

    function deckColumn(d) {
        var delta = M.netDelta(state.staged, d.deck_id);
        var baseCopies = state.baseCopies.decks[d.deck_id] || {};
        var legal = legalityFor(d.deck_id);
        var section = el('section', 'hud-panel tr-deck');
        section.setAttribute('aria-label', d.name);

        var head = el('header', 'hud-panel-head');
        head.appendChild(el('h2', 'hud-panel-title', d.name));
        if (d.status) head.appendChild(el('span', 'hud-chip hud-chip--neutral', d.status));
        if (d.physical) head.appendChild(el('span', 'hud-chip hud-chip--signal', 'physical'));
        section.appendChild(head);

        var size = d.size + Object.keys(delta).reduce(function (sum, k) { return sum + delta[k]; }, 0);
        var legalLine;
        if (!legal.known) legalLine = 'Checking the staged moves…';
        else if (legal.legal) legalLine = 'Legal · ' + size + ' cards';
        else legalLine = 'Not legal · ' + size + ' cards · ' + (legal.errors[0] ? legal.errors[0].message : '');
        var legality = el('p', 'tr-legal' + (legal.known && !legal.legal ? ' is-bad' : ''), legalLine);
        legality.setAttribute('role', 'status');
        section.appendChild(legality);

        var byName = {};
        d.cards.forEach(function (c) { byName[c.name] = c.quantity; });
        var names = Object.keys(byName).concat(Object.keys(delta).filter(function (n) { return !(n in byName); }));
        names.sort();

        var list = el('ul', 'tr-rows');
        var dests = M.destinations(state.deckIds, d.deck_id);
        names.forEach(function (name) {
            var qty = byName[name] || 0;
            var change = delta[name] || 0;
            var row = el('li', 'tr-row');
            row.appendChild(el('span', 'tr-name', name));
            row.appendChild(el('span', 'tr-qty', '×' + (qty + change)));
            var copies = baseCopies[name] || 0;
            row.appendChild(el('span', 'tr-copies', copies + ' owned here'));
            if (change) row.appendChild(el('span', 'hud-chip ' + (change > 0 ? 'hud-chip--ok' : 'hud-chip--danger'), (change > 0 ? '+' : '') + change));
            var controls = el('span', 'tr-actions');
            var avail = M.available(state.baseCopies, state.staged, d.deck_id, name);
            var sel = destinationSelect(dests, M.COLLECTION);
            var btn = el('button', 'hud-btn hud-btn--sm', 'Send');
            btn.type = 'button';
            btn.disabled = avail <= 0 || !dests.length;
            btn.setAttribute('aria-label', 'Send ' + name + ' from ' + d.name);
            btn.addEventListener('click', function () { stage(name, d.deck_id, sel.value, 1); });
            controls.appendChild(sel);
            controls.appendChild(btn);
            row.appendChild(controls);
            list.appendChild(row);
        });
        if (!names.length) list.appendChild(el('li', 'hud-empty', 'No cards in this deck.'));
        section.appendChild(list);
        return section;
    }

    // `preferred` is selected by default: a card sent from a deck defaults to the
    // collection, so a plain "Send" removes it rather than moving it into another deck.
    function destinationSelect(refs, preferred) {
        var sel = el('select', 'tr-dest');
        sel.setAttribute('aria-label', 'Send to');
        refs.forEach(function (ref) {
            var opt = el('option', null, nameOf(ref));
            opt.value = ref;
            if (ref === preferred) opt.selected = true;
            sel.appendChild(opt);
        });
        return sel;
    }

    function renderCollection() {
        if (!state.base) return;
        var list = $('trCollectionList');
        clear(list);
        var needle = state.filter.trim().toLowerCase();
        var matches = state.base.collection.filter(function (c) {
            return !needle || c.name.toLowerCase().indexOf(needle) >= 0;
        });
        var shown = matches.slice(0, COLLECTION_LIMIT);
        shown.forEach(function (c) {
            var avail = M.available(state.baseCopies, state.staged, COLLECTION, c.name);
            var row = el('li', 'tr-row');
            row.appendChild(el('span', 'tr-name', c.name));
            row.appendChild(el('span', 'tr-copies', avail + ' free'));
            var dests = state.deckIds.slice();
            var controls = el('span', 'tr-actions');
            var sel = destinationSelect(dests, dests[0]);
            var btn = el('button', 'hud-btn hud-btn--sm', 'Add');
            btn.type = 'button';
            btn.disabled = avail <= 0 || !dests.length;
            btn.setAttribute('aria-label', 'Add ' + c.name + ' from the collection');
            btn.addEventListener('click', function () { stage(c.name, COLLECTION, sel.value, 1); });
            controls.appendChild(sel);
            controls.appendChild(btn);
            row.appendChild(controls);
            list.appendChild(row);
        });
        if (!shown.length) list.appendChild(el('li', 'hud-empty', needle ? 'No owned card matches.' : 'The collection is empty.'));
        $('trCollectionMeta').textContent = matches.length > COLLECTION_LIMIT
            ? 'Showing ' + COLLECTION_LIMIT + ' of ' + matches.length + '; filter to find more'
            : matches.length + ' cards';
    }

    function renderStaged() {
        var list = $('trStagedList');
        clear(list);
        var errs = (state.preview && state.preview.errors) || [];
        state.staged.forEach(function (m, index) {
            var row = el('li', 'tr-staged-row');
            var text = (m.qty > 1 ? m.qty + '× ' : '') + m.card + ': ' + nameOf(m.from) + ' → ' + nameOf(m.to);
            row.appendChild(el('span', 'tr-staged-text', text));
            var own = errs.filter(function (e) { return e.move === index + 1; });
            if (own.length) row.appendChild(el('span', 'tr-err', own[0].message));
            var rm = el('button', 'hud-btn hud-btn--ghost hud-btn--sm', 'Remove');
            rm.type = 'button';
            rm.setAttribute('aria-label', 'Remove ' + m.card + ' move');
            rm.addEventListener('click', function () { unstageMove(m.id); });
            row.appendChild(rm);
            list.appendChild(row);
        });
        if (!state.staged.length) list.appendChild(el('li', 'hud-empty', 'No moves staged.'));

        var general = el('ul', 'tr-errors');
        errs.filter(function (e) { return e.move === undefined; }).forEach(function (e) {
            general.appendChild(el('li', 'tr-err', e.message));
        });
        var box = $('trStagedErrors');
        clear(box);
        box.appendChild(general);

        var status = $('trStagedStatus');
        if (!state.staged.length) status.textContent = 'Stage moves above; nothing changes until you commit.';
        else if (!state.preview) status.textContent = 'Checking the staged moves…';
        else if (state.preview.valid) status.textContent = 'Every deck is legal after these moves.';
        else status.textContent = 'These moves cannot be committed yet. Fix the items marked above.';
        $('trStagedCount').textContent = state.staged.length + (state.staged.length === 1 ? ' move' : ' moves');
    }

    function renderCommit() {
        var btn = $('trCommit');
        if (!btn) return;
        btn.disabled = !canCommit();
        btn.textContent = 'Commit trade' + (state.staged.length ? ' (' + state.staged.length + ')' : '');
        $('trDiscard').disabled = state.busy || !state.staged.length;
    }

    // -- wiring ----------------------------------------------------------------------

    function wire() {
        $('trOpen').addEventListener('click', function () {
            if (state.picked.length >= 2) openTrade(state.picked);
        });
        $('trCommit').addEventListener('click', commit);
        $('trDiscard').addEventListener('click', discardStaged);
        $('trCollectionFilter').addEventListener('input', function (e) {
            state.filter = e.target.value;
            renderCollection();
        });
        $('trChangeDecks').addEventListener('click', function () {
            $('trLayout').hidden = true;
            state.base = null;
            history.replaceState(null, '', '/trade');
            say('');
            renderPicker();
        });
        renderCommit();
        loadDecks();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', wire);
    } else {
        wire();
    }
})();
