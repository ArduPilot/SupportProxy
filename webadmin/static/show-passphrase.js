/*
  "Show" button for an entry's passphrase on the admin edit page.

  The passphrase is fetched only when asked for, so it is not in the
  page source or the browser's cache. Without JavaScript the form still
  works and shows the JSON reply. It is cleared when the page is left,
  so going back does not show it again from the browser's page cache.
 */
(function () {
    'use strict';

    document.addEventListener('submit', async function (ev) {
        var form = ev.target;
        if (!form.matches || !form.matches('form.show-passphrase')) {
            return;
        }
        ev.preventDefault();
        var button = form.querySelector('button');
        button.disabled = true;
        try {
            var r = await fetch(form.action, {
                method: 'POST',
                body: new FormData(form),
                credentials: 'same-origin',
                cache: 'no-store',
            });
            if (!r.ok) {
                throw new Error('HTTP ' + r.status);
            }
            var data = await r.json();
            var out = document.createElement('input');
            out.type = 'text';
            out.readOnly = true;
            out.className = 'shown-passphrase';
            out.value = data.passphrase;
            form.replaceWith(out);
            out.focus();
            out.select();
        } catch (e) {
            button.disabled = false;
            button.textContent = 'Show (failed, retry)';
        }
    });

    window.addEventListener('pagehide', function () {
        var shown = document.querySelectorAll('input.shown-passphrase');
        for (var i = 0; i < shown.length; i++) {
            var note = document.createElement('span');
            note.textContent = 'hidden; reload the page to show it again';
            shown[i].value = '';
            shown[i].replaceWith(note);
        }
    });
})();
