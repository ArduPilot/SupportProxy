"""Settings. The service runs in the proxy's working directory, beside
keys.tdb and logs/, and keeps its own files in flightreport/ there."""
import json
import os

DEFAULTS = {
    # where the public report tree is written, and its URL
    'public_root': 'flightreport/public',
    'public_url': '',
    # viewers the report links to
    'splat_viewer': 'https://plot.ardupilot.org/splat/',
    'video_viewer': 'https://plot.ardupilot.org/video/',
    # the SupportProxy web UI, for links to an entry's logs
    'webadmin_url': '',
    'listen_host': '127.0.0.1',
    'listen_port': 8081,
    'behind_proxy': True,
    'title': 'Flight reports',
    # raw thermal image; a recording's own field of view replaces this one
    'thermal_width': 640,
    'thermal_height': 512,
    'thermal_hfov_deg': 24.2,
    # the camera's model name as its web page gives it (e.g. "MT11"): each
    # splat job then also fits the gimbal's trim. Empty: no trim.
    'camera_model': '',
    # terrain tiles for placing hotspots (see scripts/flightreport_terrain.py)
    'terrain_dir': 'flightreport/terrain',
    # stop monitoring after this long with no telemetry
    'idle_stop_s': 1800,
    # stop copying video to the public tree below this much free space
    'public_min_free_mb': 20000,
    # GPU servers: [{"name", "ssh", "port", "priority"}]; "command" can replace "ssh"
    'hosts': [],
    # satellite with labels; the fallback is used if these tiles fail
    'map_tiles': 'https://mt{s}.google.com/vt/lyrs=y&x={x}&y={y}&z={z}',
    'map_subdomains': '0123',
    'map_attribution': 'Imagery &copy; Google',
    'map_tiles_fallback': ('https://server.arcgisonline.com/ArcGIS/rest/services/'
                           'World_Imagery/MapServer/tile/{z}/{y}/{x}'),
    'map_attribution_fallback': 'Imagery &copy; Esri and its data providers',
}

# per-flight settings and their defaults
FLIGHT_DEFAULTS = {
    'threshold_c': 0.0,
    'orbit_modes': ['GUIDED', 'CIRCLE'],
    'end_modes': ['AUTO', 'RTL', 'QRTL', 'SMART_RTL', 'AUTO_RTL'],
    'orbit_min_s': 60.0,
    'orbit_min_sweep_deg': 180.0,
    'auto_splat': True,
    'publish_video': True,
    'listed': True,
}
# a change to one of these changes what a flight's log gives
REPLAY_SETTINGS = ('threshold_c', 'orbit_modes', 'end_modes', 'orbit_min_s',
                   'orbit_min_sweep_deg')


def replay_settings(settings):
    return {k: settings.get(k) for k in REPLAY_SETTINGS}


def replay_pending(flight):
    summary = flight['summary']
    attempted = summary.get('unavailable_settings', summary.get('settings'))
    return attempted is not None and attempted != replay_settings(flight['settings'])


class Config:
    def __init__(self, base=None):
        self.base = os.path.abspath(base or os.environ.get('FLIGHTREPORT_BASE', '.'))
        self.data_dir = os.path.join(self.base, 'flightreport')
        self.keydb_path = os.path.join(self.base, 'keys.tdb')
        self.logs_dir = os.path.join(self.base, 'logs')
        self.values = dict(DEFAULTS)
        path = os.path.join(self.data_dir, 'flightreport.json')
        if os.path.exists(path):
            with open(path) as f:
                loaded = json.load(f)
            unknown = set(loaded) - set(DEFAULTS)
            if unknown:
                raise ValueError('unknown settings in %s: %s'
                                 % (path, ', '.join(sorted(unknown))))
            self.values.update(loaded)

    def __getitem__(self, key):
        return self.values[key]

    @property
    def db_path(self):
        return os.path.join(self.data_dir, 'state.db')

    @property
    def work_dir(self):
        return os.path.join(self.data_dir, 'work')

    @property
    def public_root(self):
        return os.path.join(self.base, self.values['public_root'])

    @property
    def terrain_dir(self):
        return os.path.join(self.base, self.values['terrain_dir'])

    def entry_dir(self, port2):
        return os.path.join(self.logs_dir, str(int(port2)))

    def ssh_key(self):
        return os.path.join(self.data_dir, 'ssh', 'id_ed25519')

    def known_hosts(self):
        return os.path.join(self.data_dir, 'ssh', 'known_hosts')
