/*
  Rewrite every <time datetime="..."> on the page so its visible text
  shows the timestamp in the viewer's chosen time zone.

  The server emits ISO 8601 UTC in the datetime attribute and a UTC
  fallback string as the element's textContent — viewers without JS
  see UTC. With JS the default is the browser's local time.
 */
(function () {
    'use strict';

    var formatter;
    var zone = '';
    var storageKey = 'supportproxy.timeZone';

    function setZone(value) {
        zone = value;
        formatter = zone ? new Intl.DateTimeFormat('en-GB', {
            timeZone: zone, hourCycle: 'h23', year: 'numeric',
            month: '2-digit', day: '2-digit', hour: '2-digit',
            minute: '2-digit', second: '2-digit'
        }) : null;
    }

    function setupPicker(picker) {
        if (Intl.supportedValuesOf) {
            Intl.supportedValuesOf('timeZone').forEach(function (name) {
                if (name !== 'UTC') {
                    picker.add(new Option(name, name));
                }
            });
        }
        var saved;
        try {
            saved = localStorage.getItem(storageKey);
        } catch (e) {} // Storage may be disabled.
        picker.value = saved || '';
        // An unavailable saved zone leaves the select with no option.
        if (picker.selectedIndex < 0) {
            picker.value = '';
        }
        setZone(picker.value);
        picker.addEventListener('change', function () {
            setZone(picker.value);
            try {
                localStorage.setItem(storageKey, zone);
            } catch (e) {}
            rewrite();
        });
        picker.parentElement.hidden = false;
    }

    function pad(n) {
        return n < 10 ? '0' + n : '' + n;
    }

    // Match the server's "YYYY-MM-DD HH:MM:SS" so the rewritten text
    // has the same width as the no-JS fallback. Without that, full-page
    // refreshes flash a reflowed column when JS replaces the UTC text
    // with toLocaleString output of a different length.
    function fmt(d) {
        if (formatter) {
            var p = {};
            formatter.formatToParts(d).forEach(function (part) {
                p[part.type] = part.value;
            });
            return p.year + '-' + p.month + '-' + p.day + ' ' +
                   p.hour + ':' + p.minute + ':' + p.second;
        }
        return d.getFullYear() + '-' +
               pad(d.getMonth() + 1) + '-' +
               pad(d.getDate()) + ' ' +
               pad(d.getHours()) + ':' +
               pad(d.getMinutes()) + ':' +
               pad(d.getSeconds());
    }

    function rewrite() {
        var nodes = document.querySelectorAll('time[datetime]');
        var picker = document.getElementById('time-zone');
        if (nodes.length && picker && picker.parentElement.hidden &&
            typeof Intl !== 'undefined' && Intl.DateTimeFormat &&
            Intl.DateTimeFormat.prototype.formatToParts) {
            setupPicker(picker);
        }
        for (var i = 0; i < nodes.length; i++) {
            var t = nodes[i];
            if (t.dataset.localtimeApplied === zone) {
                continue;
            }
            var d = new Date(t.getAttribute('datetime'));
            if (isNaN(d.getTime())) {
                continue;
            }
            t.dataset.localtimeApplied = zone;
            t.textContent = fmt(d);
            // The datetime attr already carries UTC; expose it in the
            // tooltip so hovering over a row tells the viewer where
            // the time came from.
            if (!t.title) {
                t.title = t.getAttribute('datetime') + ' (UTC)';
            }
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', rewrite);
    } else {
        rewrite();
    }
    // auto-refresh.js swaps <main> in-place; rerun after each swap so
    // newly-injected <time> elements get the localtime treatment too.
    document.addEventListener('pageupdate', rewrite);
})();
