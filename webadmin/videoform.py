"""Shared glue between the video form fields and a KeyEntry.

The owner and admin edit routes present the same video settings (the
admin form only lifts the owner caps), so the populate and apply logic
lives here rather than being written twice.
"""
import errno
import socket

import keydb_lib

from .forms import OWNER_MAX_VIDEO_QUOTA_MB

# Per-slot form field prefixes -> the bit they map to.
_SLOT_FIELDS = (
    ('video_srt_%d', keydb_lib.VIDEO_SLOT_SRT),
    ('video_rawtcp_%d', keydb_lib.VIDEO_SLOT_RAW_TCP),
    ('video_sessok_%d', keydb_lib.VIDEO_SLOT_SESSION_OK),
    ('video_openpub_%d', keydb_lib.VIDEO_SLOT_OPEN_PUB),
)


def _populate_alloc(form, ke, db):
    form.video_port_count.data = ke.video_port_count()
    # Suggest a port for every slot, not just the ones in use, so raising
    # the count reveals a filled-in field instead of a blank one to
    # research a free port for. Slots past the count are not saved (see
    # apply), so an unused suggestion costs nothing.
    if db is not None:
        ports = keydb_lib.suggest_video_ports(
            db, ke, keydb_lib.MAX_VIDEO_PORTS, keep=ke.video_ports,
            avoid=_port_held)
    else:
        ports = list(ke.video_ports[:keydb_lib.MAX_VIDEO_PORTS])
    for slot in range(keydb_lib.MAX_VIDEO_PORTS):
        getattr(form, 'video_port_%d' % (slot + 1)).data = ports[slot] or None
    form.video_quota_mb.data = ke.video_quota_mb


def populate(form, ke, db=None):
    """Fill the video fields of `form` from `ke` (GET path).

    `db` enables suggesting the next free port for unallocated slots.
    """
    form.video_enabled.data = ke.video_enabled()
    form.video_audio.data = bool(
        keydb_lib.video_entry_opts(ke.video_flags) & keydb_lib.VIDEO_OPT_AUDIO)
    form.video_grace_s.data = ke.video_mav_grace_s

    for slot in range(keydb_lib.MAX_VIDEO_PORTS):
        opts = ke.slot_opts(slot)
        for name_fmt, bit in _SLOT_FIELDS:
            getattr(form, name_fmt % (slot + 1)).data = bool(opts & bit)
        getattr(form, 'video_rtmp_%d' % (slot + 1)).data = ke.rtmp_path(slot)
        getattr(form, 'video_record_%d' % (slot + 1)).data = _record_mode(opts)

    _populate_alloc(form, ke, db)

    # Password fields are never populated -- blank means "keep current".


def fill_unsubmitted(form, ke, db):
    """After a POST that failed validation: give the allocation fields the
    POST did not carry their stored values, so a form from before owners
    had them does not come back blank and release the ports when it is
    resubmitted. Submitted values are left as typed."""
    alloc = [form.video_port_count, form.video_quota_mb] + [
        getattr(form, 'video_port_%d' % (i + 1))
        for i in range(keydb_lib.MAX_VIDEO_PORTS)]
    if not any(f.raw_data for f in alloc):
        _populate_alloc(form, ke, db)


_REC_BITS = keydb_lib.VIDEO_SLOT_RECORD | keydb_lib.VIDEO_SLOT_REC_ARMED


def _record_mode(opts):
    if not opts & keydb_lib.VIDEO_SLOT_RECORD:
        return 'never'
    return 'armed' if opts & keydb_lib.VIDEO_SLOT_REC_ARMED else 'always'


def _record_bits(value):
    if value == 'armed':
        return _REC_BITS
    if value == 'always':
        return keydb_lib.VIDEO_SLOT_RECORD
    return 0


def _recording(ke):
    return {s for s in range(keydb_lib.MAX_VIDEO_PORTS)
            if ke.slot_opts(s) & keydb_lib.VIDEO_SLOT_RECORD}


def _port_held(port):
    """True if something on this host already binds `port` on TCP or UDP.
    The database only knows proxy ports, not other services."""
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        s = socket.socket(socket.AF_INET, kind)
        try:
            if kind == socket.SOCK_STREAM:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('0.0.0.0', port))
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                return True
        finally:
            s.close()
    return False


def apply(form, ke, db, admin=False):
    """Apply the video fields of `form` onto `ke` (POST path).

    Returns an error string to flash, or None on success. `ke` is
    mutated in place; the caller stores it. `admin` lifts the rule that
    a newly chosen port must come from the video range, and the cap on
    the disk budget.
    """
    was_video = ke.video_enabled()
    was_recording = _recording(ke)
    if form.video_enabled.data:
        ke.flags |= keydb_lib.FLAG_VIDEO
    else:
        ke.flags &= ~keydb_lib.FLAG_VIDEO

    opts = keydb_lib.video_entry_opts(ke.video_flags)
    if form.video_audio.data:
        opts |= keydb_lib.VIDEO_OPT_AUDIO
    else:
        opts &= ~keydb_lib.VIDEO_OPT_AUDIO
    ke.video_flags = keydb_lib.video_set_entry_opts(ke.video_flags, opts)

    for slot in range(keydb_lib.MAX_VIDEO_PORTS):
        slot_opts = ke.slot_opts(slot)
        for name_fmt, bit in _SLOT_FIELDS:
            if getattr(form, name_fmt % (slot + 1)).data:
                slot_opts |= bit
            else:
                slot_opts &= ~bit
        slot_opts = (slot_opts & ~_REC_BITS) | _record_bits(
            getattr(form, 'video_record_%d' % (slot + 1)).data)
        ke.set_slot_opts(slot, slot_opts)
        try:
            ke.set_rtmp_path(
                slot, getattr(form, 'video_rtmp_%d' % (slot + 1)).data or '')
        except keydb_lib.CLIError as e:
            return 'Slot %d RTMP path: %s' % (slot + 1, e)

    ke.video_mav_grace_s = int(form.video_grace_s.data or 0)

    # Ports. Validate against the whole DB before storing.
    #
    # Only touched while video is enabled. The page suggests a port for
    # every slot, so writing them unconditionally would allocate ports
    # to an entry that has video off just because someone saved an
    # unrelated field on the same form.
    port_fields = [form.video_port_count] + [
        getattr(form, 'video_port_%d' % (i + 1))
        for i in range(keydb_lib.MAX_VIDEO_PORTS)]
    # A form rendered before owners had port fields carries none; saving
    # it must not release the ports an admin allocated.
    if form.video_enabled.data and any(f.raw_data for f in port_fields):
        # A submission that carries no count at all predates the
        # selector; take every slot rather than silently dropping slot 2
        # and 3 onto the field's default of 1.
        count = keydb_lib.MAX_VIDEO_PORTS
        if form.video_port_count.raw_data:
            count = int(form.video_port_count.data or 1)
        wanted = [getattr(form, 'video_port_%d' % (i + 1)).data or 0
                  if i < count else 0
                  for i in range(keydb_lib.MAX_VIDEO_PORTS)]
        # Owners keep whatever they already hold, but a new port must sit
        # in the video range, clear of the MAVLink port blocks, and must
        # not be held by another service on this host.
        if not admin:
            for p in wanted:
                if not p or p in ke.video_ports:
                    continue
                if p < keydb_lib.VIDEO_PORT_BASE:
                    return ('Video port %d: choose a port of %d or above.'
                            % (p, keydb_lib.VIDEO_PORT_BASE))
                if _port_held(p):
                    return ('Video port %d is in use on this server.' % p)
        try:
            ke.video_ports = keydb_lib.validate_video_ports(db, ke, wanted)
        except keydb_lib.CLIError as e:
            return str(e)
    quota = form.video_quota_mb.data
    if quota is None:
        # blank keeps an owner's budget; for an admin it means the default
        quota = 0 if admin else ke.video_quota_mb
    if (not admin and quota != ke.video_quota_mb
            and (quota == 0 or quota > OWNER_MAX_VIDEO_QUOTA_MB)):
        return ('Video disk budget: choose 1 to %d MB, or ask an admin '
                'for more.' % OWNER_MAX_VIDEO_QUOTA_MB)
    ke.video_quota_mb = quota
    # Turning video or recording on starts from a bounded budget and
    # retention rather than the server default and keep-forever.
    if ke.video_enabled() and (not was_video
                               or _recording(ke) - was_recording):
        keydb_lib.seed_video_defaults(ke)

    # Passwords: blank keeps the current value, the paired checkbox clears
    # it. Setting and clearing at once is a contradiction, so reject it
    # rather than silently picking one.
    for field, clear_field, setter, label in (
            (form.video_viewer_pass, form.video_viewer_pass_clear,
             ke.set_video_viewer_pass, 'viewer'),
            (form.video_publish_pass, form.video_publish_pass_clear,
             ke.set_video_publish_pass, 'publish')):
        if field.data and clear_field.data:
            return ('Cannot both set and clear the video %s password.' % label)
        if clear_field.data:
            setter('')
        elif field.data:
            setter(field.data)

    return None
