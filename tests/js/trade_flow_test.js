// DOM flow for the /trade page: loads the rendered page, stages moves through the
// real controller, and checks preview gating, removal, commit and escaping.
// Run by tests/test_deck_trade_ui.py with fixtures taken from the real API.
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const [modelPath, controllerPath, htmlPath, fixturesPath] = process.argv.slice(2);
const fx = JSON.parse(fs.readFileSync(fixturesPath, 'utf8'));
const html = fs.readFileSync(htmlPath, 'utf8');
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const key = (moves) => moves.map((m) => `${m.card}|${m.from}|${m.to}|${m.qty}`).join(';');

const dom = new JSDOM(html, { url: 'http://localhost/trade?decks=archidekt%3A1,archidekt%3A2', runScripts: 'outside-only', pretendToBeVisual: true });
const win = dom.window;
const calls = [];
win.fetch = (url, opts) => {
    const method = (opts && opts.method) || 'GET';
    calls.push({ url, method });
    let status = 200;
    let body;
    if (url.startsWith('/api/decks')) body = fx.decks;
    else if (url.startsWith('/api/trades/workspace')) body = fx.workspace;
    else if (url.startsWith('/api/trades/preview')) {
        body = fx.previews[key(JSON.parse(opts.body).moves)];
    } else if (url.startsWith('/api/trades/commit')) {
        body = fx.commit;
    }
    if (!body) { status = 500; body = { success: false, error: 'no fixture for ' + url }; }
    return Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body) });
};
win.eval(fs.readFileSync(modelPath, 'utf8'));
win.eval(fs.readFileSync(controllerPath, 'utf8'));

const $ = (sel) => win.document.querySelector(sel);
const $$ = (sel) => Array.from(win.document.querySelectorAll(sel));
// Find a Send button by its row (card name) inside a deck column (index).
const rowOf = (card, deckIndex) => {
    const column = $$('.tr-deck')[deckIndex];
    const row = Array.from(column.querySelectorAll('li.tr-row')).find((li) => textOf(li.querySelector('.tr-name')) === card);
    assert.ok(row, `no row for ${card} in deck column ${deckIndex}`);
    return row;
};
const sendButton = (card, deckIndex) => rowOf(card, deckIndex).querySelector('button');
const textOf = (node) => (node ? node.textContent : '');

(async () => {
    await wait(300); // decks load, then the URL's two decks open the trade
    assert.strictEqual($('#trLayout').hidden, false, 'trade layout shows once the workspace loads');
    assert.strictEqual($$('.tr-deck').length, 2, 'one column per deck in the trade');
    assert.ok(textOf($$('.tr-deck')[0].querySelector('h2')).includes('<img'), 'deck name is shown as text');
    assert.strictEqual($$('.tr-deck')[0].querySelectorAll('img').length, 0, 'deck name is not parsed as an element');
    assert.strictEqual(win.__xss, undefined, 'deck names are never parsed as markup');
    assert.strictEqual($('#trCommit').disabled, true, 'nothing staged: commit disabled');

    // A plain Send defaults to the collection; choose the other deck for a swap.
    const solRow = rowOf('Sol Ring', 0).querySelector('select');
    assert.strictEqual(solRow.value, 'collection', 'default destination is the collection');
    solRow.value = 'archidekt:2';
    // Stage A -> B (alone it leaves deck A at 99 cards: the preview must refuse it)
    sendButton('Sol Ring', 0).click();
    await wait(400);
    assert.strictEqual($$('#trStagedList li.tr-staged-row').length, 1);
    assert.strictEqual($('#trCommit').disabled, true, 'a one-sided move is not committable');
    assert.ok(textOf($('#trStagedErrors')).includes('exactly 100'), 'the size error is shown: ' + textOf($('#trStagedErrors')));

    // Add the return leg B -> A: the pair is legal and commit unlocks
    rowOf('Arcane Signet', 1).querySelector('select').value = 'archidekt:1';
    sendButton('Arcane Signet', 1).click();
    await wait(400);
    assert.strictEqual($$('#trStagedList li.tr-staged-row').length, 2);
    assert.strictEqual($('#trCommit').disabled, false, 'legal pair unlocks commit');
    assert.ok(textOf($('#trStagedStatus')).includes('legal'), 'status says every deck is legal');
    assert.ok(textOf($('#trCommit')).includes('(2)'));
    assert.strictEqual(calls.filter((c) => c.url.startsWith('/api/trades/preview')).length >= 2, true, 'each change is previewed');
    assert.strictEqual(calls.some((c) => c.url.startsWith('/api/trades/commit')), false, 'staging never commits');

    // Discard leaves nothing behind and no commit request
    $('#trDiscard').click();
    await wait(50);
    assert.strictEqual($$('#trStagedList li.tr-staged-row').length, 0);
    assert.strictEqual(calls.some((c) => c.url.startsWith('/api/trades/commit')), false);

    // Re-stage the pair and commit
    rowOf('Sol Ring', 0).querySelector('select').value = 'archidekt:2';
    sendButton('Sol Ring', 0).click();
    await wait(300);
    rowOf('Arcane Signet', 1).querySelector('select').value = 'archidekt:1';
    rowOf('Arcane Signet', 1).querySelector('select').value = 'archidekt:1';
    sendButton('Arcane Signet', 1).click();
    await wait(400);
    $('#trCommit').click();
    await wait(400);
    assert.ok(calls.some((c) => c.method === 'POST' && c.url === '/api/trades/commit'), 'commit posts once');
    assert.ok(textOf($('#trMsg')).includes('Trade applied: 2 moves'), 'success message: ' + textOf($('#trMsg')));
    assert.strictEqual($$('#trStagedList li.tr-staged-row').length, 0, 'staged moves cleared after commit');

    console.log('deck_trade_ui: flow checks passed');
})().catch((err) => {
    console.error(err && err.stack || err);
    process.exit(1);
});
