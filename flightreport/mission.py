"""The mission, from the transfers seen in a tlog or a waypoint file."""
import math

MISSION_TYPE_MISSION = 0
MAV_CMD_NAV_RETURN_TO_LAUNCH = 20
# commands whose lat/lon is a place the vehicle flies to
NAV_COMMANDS = frozenset((16, 17, 18, 19, 21, 22, 30, 31, 82, 84, 85, 189))


def _item(seq, command, frame, x, y, z, params):
    # a place that is not a number is no place: 0, 0 is not drawn
    if not all(math.isfinite(v) for v in (x, y, z)):
        x = y = z = 0.0
    return {'seq': seq, 'command': command, 'frame': frame,
            'lat': x, 'lon': y, 'alt': z, 'params': list(params)}


class MissionCollector:
    """Keeps the newest complete, acknowledged mission transfer seen
    going to or from the vehicle. version counts the missions found."""

    def __init__(self):
        self.items = None
        self.version = 0
        self._count = None
        self._pending = {}

    def handle(self, msg):
        name = msg.get_type()
        if getattr(msg, 'mission_type', MISSION_TYPE_MISSION) != MISSION_TYPE_MISSION:
            return
        if name == 'MISSION_COUNT':
            self._count = msg.count
            self._pending = {}
        elif name in ('MISSION_ITEM_INT', 'MISSION_ITEM'):
            if msg.current in (2, 3):
                return          # a guided target, not part of the mission
            if self._count is None or msg.seq >= self._count:
                return
            if name == 'MISSION_ITEM_INT':
                lat, lon = msg.x * 1.0e-7, msg.y * 1.0e-7
            else:
                lat, lon = msg.x, msg.y
            self._pending[msg.seq] = _item(
                msg.seq, msg.command, msg.frame, lat, lon, msg.z,
                (msg.param1, msg.param2, msg.param3, msg.param4))
        elif name == 'MISSION_ACK':
            # a transfer counts once the receiving end has accepted it
            if (msg.type == 0 and self._count is not None
                    and len(self._pending) == self._count):
                self.items = [self._pending[i] for i in range(self._count)]
                self.version += 1
            self._count = None
            self._pending = {}


def parse_waypoint_file(text):
    """Items of a 'QGC WPL 110' waypoint file"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith('QGC WPL'):
        raise ValueError('not a waypoint file')
    items = []
    for ln in lines[1:]:
        f = ln.split()
        if len(f) < 11:
            raise ValueError('bad waypoint line')
        if not all(math.isfinite(float(v)) for v in f[8:11]) or not (
                -90 <= float(f[8]) <= 90 and -180 <= float(f[9]) <= 180):
            raise ValueError('bad waypoint position')
        items.append(_item(int(f[0]), int(f[3]), int(f[2]),
                           float(f[8]), float(f[9]), float(f[10]),
                           [float(v) for v in f[4:8]]))
    if len(items) > 5000:
        raise ValueError('too many waypoints')
    return items


def route(items):
    """The mission as map points: [{seq, lat, lon, alt, command}], with
    home first and a return to launch drawn back to it."""
    if not items:
        return []
    out = []
    home = items[0]
    for item in items:
        if item['command'] == MAV_CMD_NAV_RETURN_TO_LAUNCH:
            if home['lat'] or home['lon']:
                out.append(dict(seq=item['seq'], lat=home['lat'], lon=home['lon'],
                                alt=home['alt'], command=item['command']))
            continue
        if item['command'] not in NAV_COMMANDS:
            continue
        if not item['lat'] and not item['lon']:
            continue
        out.append(dict(seq=item['seq'], lat=item['lat'], lon=item['lon'],
                        alt=item['alt'], command=item['command']))
    return out
