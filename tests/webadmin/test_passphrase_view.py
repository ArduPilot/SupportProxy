"""Admins viewing an entry's passphrase from keys.passphrases.tdb."""
import hashlib
import os
import re
import stat
import subprocess
import sys

import keydb_lib
import passdb_lib

from _test_helpers import (_REPO_ROOT, ALICE_PASS, ALICE_PORT1, ALICE_PORT2,
                           BOB_PASS, BOB_PORT1, BOB_PORT2, fetch_entry,
                           login_as)


def _show(client, port2):
    return client.post('/admin/%d/passphrase' % port2)


def _admin_set_alice(client, passphrase, **extra):
    data = {'name': 'alice', 'port1': ALICE_PORT1,
            'new_passphrase': passphrase, 'confirm_passphrase': passphrase,
            'submit': 'Save'}
    data.update(extra)
    return client.post('/admin/%d' % ALICE_PORT2, data=data)


def test_unrecorded_entry_says_so(client):
    # the seed entries were added straight through keydb_lib
    login_as(client, BOB_PORT1, BOB_PASS)
    resp = client.get('/admin/%d' % ALICE_PORT2)
    assert b'not recorded' in resp.data
    assert b'class="show-passphrase"' not in resp.data
    assert _show(client, ALICE_PORT2).status_code == 404


def test_admin_set_passphrase_is_viewable(client, keydb_path, caplog):
    login_as(client, BOB_PORT1, BOB_PASS)
    assert _admin_set_alice(client, 'new alice pass').status_code == 302
    page = client.get('/admin/%d' % ALICE_PORT2)
    assert b'class="show-passphrase"' in page.data
    # fetched on demand, never rendered into the page
    assert b'new alice pass' not in page.data
    resp = _show(client, ALICE_PORT2)
    assert resp.status_code == 200
    assert resp.get_json() == {'passphrase': 'new alice pass'}
    assert resp.headers['Cache-Control'] == 'no-store'
    assert 'admin %d viewed the passphrase of %d' % (BOB_PORT2, ALICE_PORT2) \
        in caplog.text
    assert 'new alice pass' not in caplog.text
    mode = os.stat(passdb_lib.path_for(keydb_path)).st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_owner_change_is_viewable(client):
    login_as(client, ALICE_PORT1, ALICE_PASS)
    resp = client.post('/me/', data={
        'name': 'alice', 'new_passphrase': 'owner chosen',
        'confirm_passphrase': 'owner chosen', 'submit': 'Save'})
    assert resp.status_code == 302
    client.post('/logout')
    login_as(client, BOB_PORT1, BOB_PASS)
    assert _show(client, ALICE_PORT2).get_json() == {
        'passphrase': 'owner chosen'}


def test_admin_add_is_viewable(client):
    login_as(client, BOB_PORT1, BOB_PASS)
    client.post('/admin/add', data={
        'port1': 15000, 'port2': 15001, 'name': 'new entry',
        'passphrase': 'added pass', 'submit': 'Add'})
    assert _show(client, 15001).get_json() == {'passphrase': 'added pass'}


def test_owner_cannot_view(client):
    login_as(client, BOB_PORT1, BOB_PASS)
    _admin_set_alice(client, 'secret one')
    client.post('/logout')
    assert login_as(client, ALICE_PORT1, 'secret one').status_code == 302
    assert client.get('/me/').status_code == 200
    resp = _show(client, ALICE_PORT2)
    assert resp.status_code in (302, 403)
    assert b'secret one' not in resp.data


def test_stale_record_is_not_shown(client, keydb_path):
    login_as(client, BOB_PORT1, BOB_PASS)
    _admin_set_alice(client, 'recorded pass')
    # changed by a path that does not record it
    db = keydb_lib.open_db(keydb_path)
    db.transaction_start()
    keydb_lib.set_pass(db, ALICE_PORT2, 'unrecorded pass')
    db.transaction_prepare_commit()
    db.transaction_commit()
    db.close()
    assert _show(client, ALICE_PORT2).status_code == 404
    assert b'not recorded' in client.get('/admin/%d' % ALICE_PORT2).data


def test_refused_save_does_not_record(client, keydb_path):
    login_as(client, BOB_PORT1, BOB_PASS)
    _admin_set_alice(client, 'first pass')
    # port1 collides with bob's, so nothing is saved
    _admin_set_alice(client, 'second pass', port1=BOB_PORT1)
    assert fetch_entry(keydb_path, ALICE_PORT2).passphrase_matches(
        'first pass')
    assert _show(client, ALICE_PORT2).get_json() == {
        'passphrase': 'first pass'}


def test_delete_forgets(client, keydb_path):
    login_as(client, BOB_PORT1, BOB_PASS)
    _admin_set_alice(client, 'doomed pass')
    client.post('/admin/%d/delete' % ALICE_PORT2)
    ke = keydb_lib.KeyEntry(ALICE_PORT2)
    ke.set_passphrase('doomed pass')
    assert passdb_lib.lookup(keydb_path, ke) is None


def test_show_needs_csrf(keydb_path):
    from webadmin import create_app
    app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': True,
                      'SESSION_COOKIE_SECURE': False,
                      'KEYDB_PATH': keydb_path, 'SECRET_KEY': 'csrftest'})
    passdb_lib.record(keydb_path, ALICE_PORT2, ALICE_PASS)
    c = app.test_client()
    page = c.get('/login').data.decode()
    token = re.search(r'name="csrf_token" type="hidden" value="([^"]+)"',
                      page).group(1)
    assert c.post('/login', data={'port': BOB_PORT1, 'passphrase': BOB_PASS,
                                  'csrf_token': token}).status_code == 302
    assert _show(c, ALICE_PORT2).status_code == 400
    # the token the Show form carries is accepted
    page = c.get('/admin/%d' % ALICE_PORT2).data.decode()
    start = page.index('class="show-passphrase"')
    form = page[start:page.index('</form>', start)]
    token = re.search(r'name="csrf_token" type="hidden" value="([^"]+)"',
                      form).group(1)
    resp = c.post('/admin/%d/passphrase' % ALICE_PORT2,
                  data={'csrf_token': token})
    assert resp.get_json() == {'passphrase': ALICE_PASS}


def test_sidecar_follows_keydb_name(tmp_path):
    assert passdb_lib.path_for(str(tmp_path / 'keys.tdb')) == \
        str(tmp_path / 'keys.passphrases.tdb')
    assert passdb_lib.path_for('other.tdb') == 'other.passphrases.tdb'


def test_copied_in_file_is_made_private(client, keydb_path):
    passdb_lib.record(keydb_path, ALICE_PORT2, ALICE_PASS)
    path = passdb_lib.path_for(keydb_path)
    os.chmod(path, 0o644)
    passdb_lib.record(keydb_path, ALICE_PORT2, ALICE_PASS)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_unreadable_db_keeps_edit_page(client, keydb_path, monkeypatch):
    def boom(*a):
        raise PermissionError(13, 'Permission denied')
    monkeypatch.setattr(passdb_lib, 'lookup', boom)
    login_as(client, BOB_PORT1, BOB_PASS)
    resp = client.get('/admin/%d' % ALICE_PORT2)
    assert resp.status_code == 200
    assert b'not recorded' in resp.data


def test_reused_port_does_not_inherit_session(client, keydb_path):
    login_as(client, ALICE_PORT1, ALICE_PASS)
    db = keydb_lib.open_db(keydb_path)
    db.transaction_start()
    keydb_lib.remove_entry(db, ALICE_PORT2)
    keydb_lib.add_entry(db, ALICE_PORT1, ALICE_PORT2, 'new admin', 'other')
    keydb_lib.set_flag(db, ALICE_PORT2, 'admin')
    db.transaction_prepare_commit()
    db.transaction_commit()
    db.close()
    assert client.get('/admin/').status_code == 403
    assert _show(client, ALICE_PORT2).status_code == 403
    with client.session_transaction() as sess:
        assert 'owner' not in sess


def test_passphrase_change_ends_other_sessions(app, client):
    other = app.test_client()
    login_as(other, ALICE_PORT1, ALICE_PASS)
    login_as(client, ALICE_PORT1, ALICE_PASS)
    client.post('/me/', data={
        'name': 'alice', 'new_passphrase': 'rotated',
        'confirm_passphrase': 'rotated', 'submit': 'Save'})
    # the session that changed it stays logged in
    assert client.get('/me/').status_code == 200
    assert other.get('/me/').status_code == 302


def test_admin_changing_own_passphrase_stays_logged_in(app, client,
                                                       keydb_path):
    other = app.test_client()
    login_as(other, BOB_PORT1, BOB_PASS)
    login_as(client, BOB_PORT1, BOB_PASS)
    client.post('/admin/%d' % BOB_PORT2, data={
        'name': 'bob_admin', 'port1': BOB_PORT1, 'is_admin': 'y',
        'new_passphrase': 'bob rotated', 'confirm_passphrase': 'bob rotated',
        'submit': 'Save'})
    assert fetch_entry(keydb_path, BOB_PORT2).passphrase_matches('bob rotated')
    assert client.get('/admin/').status_code == 200
    assert other.get('/admin/').status_code == 403


def test_save_refused_if_passphrase_changed_meanwhile(client, keydb_path,
                                                      monkeypatch):
    from webadmin import auth
    login_as(client, ALICE_PORT1, ALICE_PASS)
    # require_login passed, then the passphrase changed before the save
    monkeypatch.setattr(auth, '_refresh_role', lambda: True)
    db = keydb_lib.open_db(keydb_path)
    db.transaction_start()
    keydb_lib.set_pass(db, ALICE_PORT2, 'changed elsewhere')
    db.transaction_prepare_commit()
    db.transaction_commit()
    db.close()
    resp = client.post('/me/', data={'name': 'hijack', 'submit': 'Save'})
    assert resp.status_code == 403
    assert fetch_entry(keydb_path, ALICE_PORT2).name == 'alice'


def test_store_failure_does_not_fail_the_save(client, keydb_path,
                                              monkeypatch):
    def boom(*a):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(passdb_lib, 'record', boom)
    login_as(client, BOB_PORT1, BOB_PASS)
    resp = _admin_set_alice(client, 'still saved')
    assert resp.status_code == 302
    assert fetch_entry(keydb_path, ALICE_PORT2).passphrase_matches(
        'still saved')
    page = client.get('/admin/%d' % ALICE_PORT2).data
    assert b'passphrase store could not be updated' in page


def test_session_cookie_has_no_unkeyed_verifier(app, client):
    from webadmin import auth
    login_as(client, ALICE_PORT1, ALICE_PASS)
    with client.session_transaction() as sess:
        fp = sess['key_fp']
    ke = keydb_lib.KeyEntry(ALICE_PORT2)
    ke.set_passphrase(ALICE_PASS)
    assert fp != hashlib.sha256(b'session:' + bytes(ke.secret_key)
                                ).hexdigest()[:32]
    with app.test_request_context():
        assert fp == auth.key_fingerprint(ke)
        app.config['SECRET_KEY'] = 'another secret'
        assert fp != auth.key_fingerprint(ke)


def test_show_refused_if_demoted_meanwhile(client, keydb_path, monkeypatch):
    from webadmin import auth
    passdb_lib.record(keydb_path, ALICE_PORT2, ALICE_PASS)
    login_as(client, BOB_PORT1, BOB_PASS)
    # require_admin passed, then bob lost admin before the lookup
    real = auth._refresh_role

    def stale():
        ke = real()
        db = keydb_lib.open_db(keydb_path)
        db.transaction_start()
        keydb_lib.set_flag(db, ALICE_PORT2, 'admin')
        keydb_lib.clear_flag(db, BOB_PORT2, 'admin')
        db.transaction_prepare_commit()
        db.transaction_commit()
        db.close()
        return ke
    monkeypatch.setattr(auth, '_refresh_role', stale)
    resp = _show(client, ALICE_PORT2)
    assert resp.status_code == 403
    assert ALICE_PASS.encode() not in resp.data


def _cli(keydb_path, *args):
    subprocess.run([sys.executable, os.path.join(_REPO_ROOT, 'keydb.py'),
                    '--keydb', keydb_path] + list(args),
                   check=True, capture_output=True)


def test_cli_records_and_forgets(keydb_path):
    _cli(keydb_path, 'add', '15000', '15001', 'cli', 'cli pass')
    _cli(keydb_path, 'setpass', str(ALICE_PORT2), 'cli alice')
    assert passdb_lib.lookup(keydb_path, fetch_entry(keydb_path, 15001)) \
        == 'cli pass'
    assert passdb_lib.lookup(keydb_path,
                             fetch_entry(keydb_path, ALICE_PORT2)) \
        == 'cli alice'
    ke = fetch_entry(keydb_path, 15001)
    _cli(keydb_path, 'remove', '15001')
    assert passdb_lib.lookup(keydb_path, ke) is None
