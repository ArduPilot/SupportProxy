// Log list column sorting (webadmin/static/table-sort.js), run in a VM
// with a minimal fake document.
// Usage: node table_sort_test.cjs
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const src = fs.readFileSync(path.resolve(__dirname, '../../webadmin/static/table-sort.js'), 'utf8');

function cell(text, value) {
  return {
    textContent: text,
    getAttribute: n => (n === 'data-sort-value' && value !== undefined ? String(value) : null),
  };
}

// The server's rendering: files in server (natural) order, the name cell
// carrying its rank. Columns: session, type, size, mtime, actions.
function makeTable(files, doc) {
  const table = {dataset: {sortStore: 'log-sessions'}};
  const ths = ['number', 'text', 'number', 'number', null].map((sort, i) => {
    const th = {
      cellIndex: i, dataset: sort ? {sort} : {}, attrs: {},
      setAttribute(n, v) { this.attrs[n] = v; },
      removeAttribute(n) { delete this.attrs[n]; },
      closest: () => table,
    };
    th.button = sort ? {
      parentElement: th,
      closest: sel => (sel.includes('button') ? th.button : table),
      focus() { doc.activeElement = this; },
    } : null;
    th.querySelector = () => th.button;
    return th;
  });
  const tbody = {
    rows: files.map((f, i) => ({
      name: f[0], dataset: {},
      cells: [cell(f[0], i), cell(f[1]), cell(f[2] + ' bytes', f[2]), cell('t', f[3]), cell('')],
    })),
    appendChild(r) {
      this.rows.splice(this.rows.indexOf(r), 1);
      this.rows.push(r);
    },
  };
  Object.assign(table, {tHead: {rows: [{cells: ths}]}, tBodies: [tbody], ths});
  return table;
}

function makePage(files, storage = new Map(), {brokenStorage = false} = {}) {
  const listeners = {};
  const doc = {
    activeElement: null,
    addEventListener: (n, f) => (listeners[n] ??= []).push(f),
  };
  doc.body = {};
  let table = makeTable(files, doc);
  doc.querySelectorAll = () => [table];
  const ctx = {
    Intl, JSON,
    document: doc,
    sessionStorage: brokenStorage ? {
      getItem() { throw new Error('denied'); },
      setItem() { throw new Error('denied'); },
    } : {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, v),
    },
  };
  vm.runInNewContext(src, ctx);
  const fire = (n, ev) => (listeners[n] || []).forEach(f => f(ev));
  return {
    names: () => table.tBodies[0].rows.map(r => r.name),
    click: col => { table.ths[col].button.focus(); fire('click', {target: table.ths[col].button}); },
    blur: () => { doc.activeElement = doc.body; },
    aria: () => table.ths.map(th => th.attrs['aria-sort'] || '-'),
    // what auto-refresh.js does: replace the table, focus falls to body
    refresh: () => {
      fire('pagebeforeupdate');
      table = makeTable(files, doc);
      doc.activeElement = doc.body;
      fire('pageupdate');
    },
    focusedCol: () => table.ths.findIndex(th => th.button && doc.activeElement === th.button),
    storage,
  };
}

// server order: natural, with the original before its same-second "-2"
const files = [
  ['2026_12_03_08:11:22.v1.ts', 'ts', 100, 50],
  ['2026_12_03_08:11:22-2.v1.ts', 'ts', 'x', 55],
  ['session1.tlog', 'tlog', 900, 30],
  ['session2.bin', 'bin', 50, 10],
  ['session9.tlog', 'tlog', 1000, 20],
  ['session10.tlog', 'tlog', 100, 40],
  ['session11.bin', 'bin', 7000, 60],
];
const server = files.map(f => f[0]);

{
  const p = makePage(files);
  // type: equal types keep server order, in both directions
  p.click(1);
  assert.deepEqual(p.names(), ['session2.bin', 'session11.bin', 'session1.tlog', 'session9.tlog',
                               'session10.tlog', '2026_12_03_08:11:22.v1.ts', '2026_12_03_08:11:22-2.v1.ts']);
  assert.deepEqual(p.aria(), ['-', 'ascending', '-', '-', '-']);
  p.click(1);
  assert.deepEqual(p.names(), ['2026_12_03_08:11:22.v1.ts', '2026_12_03_08:11:22-2.v1.ts', 'session1.tlog',
                               'session9.tlog', 'session10.tlog', 'session2.bin', 'session11.bin']);
  assert.deepEqual(p.aria(), ['-', 'descending', '-', '-', '-']);

  // size is numeric ("100" < "50" as text), ties keep server order, and a
  // value that is not a number goes last in both directions
  p.click(2);
  assert.deepEqual(p.names(), ['session2.bin', '2026_12_03_08:11:22.v1.ts', 'session10.tlog',
                               'session1.tlog', 'session9.tlog', 'session11.bin', '2026_12_03_08:11:22-2.v1.ts']);
  p.click(2);
  assert.deepEqual(p.names(), ['session11.bin', 'session9.tlog', 'session1.tlog', '2026_12_03_08:11:22.v1.ts',
                               'session10.tlog', 'session2.bin', '2026_12_03_08:11:22-2.v1.ts']);

  // name follows the server's rank: session10 after session9, the
  // original before its "-2"
  p.click(0);
  assert.deepEqual(p.names(), server);
  p.click(0);
  assert.deepEqual(p.names(), server.slice().reverse());

  // modified time is numeric
  p.click(3);
  assert.deepEqual(p.names(), ['session2.bin', 'session9.tlog', 'session1.tlog', 'session10.tlog',
                               '2026_12_03_08:11:22.v1.ts', '2026_12_03_08:11:22-2.v1.ts', 'session11.bin']);

  // the auto-refresh replaces the table: order and focus are restored
  const before = p.names();
  p.refresh();
  assert.deepEqual(p.names(), before);
  assert.deepEqual(p.aria(), ['-', '-', '-', 'ascending', '-']);
  assert.equal(p.focusedCol(), 3);

  // a header the user has left is not refocused
  p.blur();
  p.refresh();
  assert.equal(p.focusedCol(), -1);

  // and a fresh page load in the same tab keeps it too
  const q = makePage(files, p.storage);
  assert.deepEqual(q.names(), before);
}

{
  // without storage the direction still toggles, and survives a refresh
  const p = makePage(files, undefined, {brokenStorage: true});
  p.click(3);
  p.click(3);
  assert.deepEqual(p.aria(), ['-', '-', '-', 'descending', '-']);
  p.refresh();
  assert.deepEqual(p.aria(), ['-', '-', '-', 'descending', '-']);
}

{
  // storage that reads but won't write: this page's choice still wins
  const store = new Map([['sort:log-sessions', JSON.stringify({col: 3, dir: 1})]]);
  const p = makePage(files, store);
  store.set = () => { throw new Error('quota'); };
  p.click(3);
  assert.deepEqual(p.aria(), ['-', '-', '-', 'descending', '-']);
  p.refresh();
  assert.deepEqual(p.aria(), ['-', '-', '-', 'descending', '-']);
}

{
  // corrupt storage is ignored
  const p = makePage(files, new Map([['sort:log-sessions', '{bad']]));
  assert.deepEqual(p.names(), server);
}

console.log('table sort tests passed');
