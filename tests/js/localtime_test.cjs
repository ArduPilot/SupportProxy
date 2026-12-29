// Display zone, persistence and the <main> swap in auto-refresh.js.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const src = fs.readFileSync(path.resolve(__dirname, '../../webadmin/static/localtime.js'), 'utf8');
process.env.TZ = 'America/New_York';
const value = '2026-03-08T07:00:00Z';
function time(iso) {
  return {dataset: {}, getAttribute: name => name === 'datetime' ? iso : null};
}
const listeners = {};
const options = ['', 'UTC'];
const picker = {
  parentElement: {hidden: true},
  add: option => options.push(option.value),
  addEventListener: (event, fn) => { listeners[event] = fn; },
  set value(v) { this.selectedIndex = options.indexOf(v); },
  get value() { return options[this.selectedIndex] || ''; },
};
let row;
const document = {
  getElementById: id => id === 'time-zone' ? picker : null,
  querySelectorAll: sel => sel === 'time[datetime]' && row ? [row] : [],
  addEventListener: (event, fn) => { listeners[event] = fn; },
};
let saved = 'Not/AZone';
const localStorage = {
  getItem: () => saved,
  setItem: (key, v) => { saved = v; },
};
function Option(text, value) { this.value = value; }
function load(initial = time(value)) {
  row = initial;
  picker.parentElement.hidden = true;
  options.length = 2;
  vm.runInNewContext(src, {document, localStorage, Option, Intl: {
    DateTimeFormat: Intl.DateTimeFormat,
    supportedValuesOf: () => ['America/Los_Angeles', 'UTC'],
  }});
}
load();
assert.deepEqual(options, ['', 'UTC', 'America/Los_Angeles']);
assert.equal(row.textContent, '2026-03-08 03:00:00');  // after the DST jump
assert.equal(picker.parentElement.hidden, false);
assert.equal(picker.selectedIndex, 0);
picker.value = 'UTC';
listeners.change();
assert.equal(row.textContent, '2026-03-08 07:00:00');
assert.equal(row.title, value + ' (UTC)');
assert.equal(saved, 'UTC');
row = time('2026-03-09T00:00:01Z');
listeners.pageupdate();
assert.equal(row.textContent, '2026-03-09 00:00:01');
picker.value = 'America/Los_Angeles';
listeners.change();
assert.equal(row.textContent, '2026-03-08 17:00:01');
load(null);  // the first log arrives on auto-refresh
assert.equal(picker.parentElement.hidden, true);
row = time(value);
listeners.pageupdate();
assert.equal(picker.parentElement.hidden, false);
assert.equal(picker.value, 'America/Los_Angeles');
assert.equal(row.textContent, '2026-03-07 23:00:00');
picker.value = '';
listeners.change();
assert.equal(row.textContent, '2026-03-08 03:00:00');
assert.equal(saved, '');
console.log('localtime tests passed');
