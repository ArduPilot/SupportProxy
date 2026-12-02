/*
  Click-to-sort columns for <table class="sortable">.

  Each sortable <th> has data-sort naming its comparison:
    text     case-insensitive text
    number   numeric; cells that are not numbers go last either way
  A cell's data-sort-value, when present, is what is compared;
  otherwise its text. The log list compares raw values this way: bytes
  for size, epoch seconds for modified time, and for the name the
  server's own natural-order rank, so the browser cannot disagree with
  the server about how session10 or a same-second "-2" file sorts.

  The sort is stable: rows that compare equal keep the server's order,
  in either direction, so sorting by type leaves each type's files in
  name order. Clicking the sorted column again reverses it.

  The page auto-refreshes by replacing <main>, so the chosen column is
  kept (in sessionStorage, keyed by data-sort-store, and in memory in
  case storage is unavailable) and re-applied on each 'pageupdate',
  along with keyboard focus if a header had it when the refresh began. It also carries over between
  dates.
 */
(function () {
    'use strict';

    var collator = new Intl.Collator(undefined, { sensitivity: 'base' });

    var TYPES = {
        text: {
            missing: function () { return false; },
            compare: function (a, b) { return collator.compare(a, b); },
        },
        number: {
            missing: function (v) { return isNaN(parseFloat(v)); },
            compare: function (a, b) { return parseFloat(a) - parseFloat(b); },
        },
    };

    var memory = {};          // store key -> {col, dir}
    var focused = null;       // {store, col} of a focused header button

    function cellValue(row, col) {
        var cell = row.cells[col];
        if (!cell) {
            return '';
        }
        var v = cell.getAttribute('data-sort-value');
        return v !== null ? v : cell.textContent.trim();
    }

    // Data rows only: the "(none)" placeholder spans every column.
    function dataRows(tbody) {
        return Array.prototype.filter.call(tbody.rows, function (r) {
            return r.cells.length > 1;
        });
    }

    function sortTable(table, col, dir) {
        var ths = table.tHead.rows[0].cells;
        var type = TYPES[ths[col] && ths[col].dataset.sort];
        var tbody = table.tBodies[0];
        if (!type || !tbody) {
            return;
        }
        var rows = dataRows(tbody);
        // server order is the tie-break, kept on the row across re-sorts
        rows.forEach(function (r, i) {
            if (r.dataset.serverOrder === undefined) {
                r.dataset.serverOrder = i;
            }
        });
        var keyed = rows.map(function (r) {
            var key = cellValue(r, col);
            return { row: r, key: key, missing: type.missing(key),
                     order: +r.dataset.serverOrder };
        });
        keyed.sort(function (a, b) {
            if (a.missing !== b.missing) {
                return a.missing ? 1 : -1;
            }
            var c = a.missing ? 0 : dir * type.compare(a.key, b.key);
            return c || a.order - b.order;
        });
        keyed.forEach(function (k) { tbody.appendChild(k.row); });

        for (var i = 0; i < ths.length; i++) {
            if (i === col) {
                ths[i].setAttribute('aria-sort', dir > 0 ? 'ascending' : 'descending');
            } else {
                ths[i].removeAttribute('aria-sort');
            }
        }
    }

    function load(store) {
        // this page's own choice wins over storage that may not have taken it
        if (memory[store]) {
            return memory[store];
        }
        try {
            var s = JSON.parse(sessionStorage.getItem('sort:' + store) || 'null');
            if (s && typeof s.col === 'number' && (s.dir === 1 || s.dir === -1)) {
                return s;
            }
        } catch (e) {
            // storage unavailable or corrupt: no saved order
        }
        return null;
    }

    function save(store, state) {
        memory[store] = state;
        try {
            sessionStorage.setItem('sort:' + store, JSON.stringify(state));
        } catch (e) {
            // storage unavailable: memory keeps it for this page
        }
    }

    function headerButton(table, col) {
        var th = table.tHead.rows[0].cells[col];
        return th && th.querySelector('button');
    }

    function setup() {
        var tables = document.querySelectorAll('table.sortable');
        for (var t = 0; t < tables.length; t++) {
            var table = tables[t];
            if (!table.tHead) {
                continue;
            }
            var store = table.dataset.sortStore;
            var state = load(store);
            if (state) {
                sortTable(table, state.col, state.dir);
            }
            // the refresh replaced the focused button: focus its successor
            if (focused && focused.store === store
                    && (!document.activeElement || document.activeElement === document.body)) {
                var b = headerButton(table, focused.col);
                if (b) {
                    b.focus({ preventScroll: true });   // the user may have scrolled away
                }
            }
        }
    }

    function sortButton(el) {
        return el && el.closest ? el.closest('table.sortable th[data-sort] button') : null;
    }

    document.addEventListener('click', function (ev) {
        var button = sortButton(ev.target);
        if (!button) {
            return;
        }
        var th = button.parentElement;
        var table = th.closest('table');
        var store = table.dataset.sortStore;
        var col = th.cellIndex;
        var state = load(store);
        var dir = state && state.col === col ? -state.dir : 1;
        sortTable(table, col, dir);
        save(store, { col: col, dir: dir });
    });

    // auto-refresh.js fires this just before it replaces <main>
    document.addEventListener('pagebeforeupdate', function () {
        var button = sortButton(document.activeElement);
        focused = button ? { store: button.closest('table').dataset.sortStore,
                             col: button.parentElement.cellIndex } : null;
    });

    // loaded with defer, so the document is already parsed
    setup();
    document.addEventListener('pageupdate', setup);
})();
