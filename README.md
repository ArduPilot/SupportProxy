# SupportProxy — MAVLink relay for behind-NAT support

> This project was previously called UDPProxy. The repo, the binary, and most file/path names have been renamed; the old GitHub URL still redirects.

This is a UDP/TCP/WebSocket Proxy for MAVLink to facilitate remote support of ArduPilot users.

For more information on using the support proxy see https://support.ardupilot.org

## Features

- Both support engineer and user can be on private networks
- Supports many users running in parallel
- Uses MAVLink2 signed connections from the support engineer
- Preserves 32-bit source and destination system IDs across
  forwarding, signing and telemetry logs
- Uses normal UDP/TCP forwarding in users GCS
- Supports both TCP and UDP, including mixed connections
- Supports WebSocket and WebSocket+SSL TCP connections for both user
  and support engineer
- supports up to 8 simultaneous connections by support engineer
- Optional video proxying alongside the MAVLink link, with recording

System IDs above 255 require peers that understand the MAVLink system-ID
extensions. Older peers cannot read these frames, including proxy diagnostics
sent with a wide vehicle ID. Before rolling back to an older proxy binary,
restore configured flight-controller system IDs to the 8-bit range; older
binaries truncate the binlog source filter, and 256 becomes the match-any value 0.

## How It Works

![SupportProxy Architecture](supportproxy-diagram.svg)

SupportProxy acts as a bridge between ArduPilot users and support engineers:

1. **User Side**: Connects their Ground Control Station to the proxy server (e.g., port 10001)
2. **Proxy Server**: Routes traffic between user and engineer ports with authentication
3. **Engineer Side**: Connects with MAVLink2 signed authentication (e.g., port 10002)

This allows both parties to be behind NAT/firewalls while maintaining
secure, authenticated connections.

Both sides can optionally use WebSocket+SSL to get a fully encrypted link.

## Video

Optional, off unless an entry has it enabled. A user points a camera at
one of their entry's video ports and any number of ground stations can
watch, with the same NAT traversal and per-entry credentials the MAVLink
side already provides. Recordings land beside the tlogs under
`logs/<port2>/<date>/` and are covered by the same retention.

Video is deliberately independent of the MAVLink session: it survives a
telemetry dropout, and with a publish password it needs no MAVLink at
all.

**Ports.** Up to five per entry, allocated by the entry's owner or an
admin from the web UI (suggested from 40001). A port an owner picks must
be 40001 or above; admins can pick any free port. Each carries one
stream, on TCP and UDP.
**These are public listening ports and must be open in the firewall.**

**Publishing.**

| Transport | Credential |
|---|---|
| MPEG-TS over UDP | none possible — see below |
| RTP/H.264 or RTP/HEVC over UDP | none possible — see below |
| RTSP | `?pw=` on the request URI |
| RTMP | `?pw=` on the stream key, e.g. `FPV?pw=secret` |

Bare RTP over UDP (`rtph264pay ! udpsink`, `rtph265pay ! udpsink`,
`ffmpeg -f rtp`) is accepted on the same port as MPEG-TS: the proxy
recognises the RTP header, works out the codec from the first NAL
units, and muxes the stream to MPEG-TS through the same ffmpeg backend
RTSP uses. Parameter sets have to be in-band, since there is no SDP
from the sender to carry them — `config-interval=1` on the GStreamer
payloaders, `-bsf:v h264_mp4toannexb` or `dump_extra` with ffmpeg.

Plain MPEG-TS over UDP has nowhere to carry a password, so it is
admitted on the MAVLink-session path only: a publisher is accepted when
a MAVLink session for the entry was seen from the same address within
the grace window. On a non-bidi entry *any* datagram latches the user
side, so a scanner between flights can become the authorised address and
the aircraft's video is then refused until the grace expires. **Entries
used for video should set `bidi_sign` or a publish password.**

A publish password normally *replaces* the MAVLink-session check rather
than adding to it — an operator sets one precisely so address matching
is not the gate. Some publishers cannot present one at all, though: a
camera speaking RTMP from its own firmware has nowhere to put it unless
its stream-key field tolerates a query, and plain UDP never does. The
per-slot **MAVLink publish** option lets one slot fall back to the
session check while the rest of the entry stays password-only:

```bash
./keydb.py videoflag 11024 0 session_ok
```

It is opt-in and per slot, so enabling it on the camera's slot does not
weaken the others. A password that *is* supplied and is wrong is still
refused — the fallback applies only when none was offered, so a typo
cannot quietly succeed on the strength of the address.

Some publishers have neither: no password and no MAVLink session through
this proxy, e.g. a camera on its own link while telemetry goes elsewhere.
The per-slot **open publish** option admits a publisher that offers no
credential with no check at all:

```bash
./keydb.py videoflag 11024 0 open_publish
```

Anyone who can reach the port can then publish to that slot, so it is
off by default. If the entry has a publish password, one that *is*
supplied and is wrong is still refused.

**Watching.** In the browser from the web UI, or outside it with the
`ffplay`/`vlc` command the page offers. H.264 plays natively. HEVC plays
natively where the browser's Media Source Extensions can decode it (Safari,
and Chrome/Edge with a hardware decoder); elsewhere, such as Chrome and
Firefox on desktop Linux, the page decodes it in software with a WebAssembly
build of FFmpeg's HEVC decoder (`webadmin/hevc/`, about 330 KB, fetched only
when needed). Software decoding is video only and CPU bound: a machine that
cannot keep up skips ahead to the next keyframe rather than falling behind,
and the page says so. The publisher must send VPS/SPS/PPS before each
keyframe (most encoders do; for x265 use `repeat-headers=1`), or a viewer
that joins mid-stream never gets a picture. Nothing here transcodes.

RTSP playback is also available on each existing video port:

```bash
ffplay -rtsp_transport tcp 'rtsp://HOST:PORT/view/v1'
vlc --rtsp-tcp 'rtsp://HOST:PORT/view/v1'
```

For Mission Planner, right-click the HUD, select **Video → Set GStreamer
Source**, and paste this pipeline as one line:

```text
rtspsrc location="rtsp://HOST:PORT/view/v1" protocols=tcp latency=100 ! application/x-rtp ! decodebin3 ! queue max-size-buffers=1 leaky=2 ! videoconvert ! video/x-raw,format=BGRA ! appsink name=outsink sync=false
```

The video page offers this pipeline with the entry's host, port and slot
already filled in. It follows Mission Planner's [live video setup](https://ardupilot.org/planner/docs/live-video.html)
with TCP transport selected for the proxy.

Use `/view/v2` on the second slot's port, and so on. If a viewer password
is set, append `?pw=YOUR_VIEWER_PASSWORD` (URL-encode special characters),
or use the player's HTTP Basic authentication support. Existing viewer
tokens (`?t=...`) also work. These are viewer credentials, independent of
the publish password or MAVLink admission.

Playback carries MPEG-TS in RTP (MP2T) over the RTSP TCP connection, so
it needs no extra firewall ports or transcoding and preserves the video
codec and any audio already present in the stream. The player must
support MP2T over RTSP and TCP transport; UDP playback is not offered.
Matroska/raw thermal streams use their existing HTTP viewer instead.
A viewer starts at a buffered keyframe, and reconnects after the
publisher restarts. The `/view/` RTSP namespace is reserved for viewing;
RTSP publishers should continue using a different path, such as `/cam`.

**Sharing with bystanders.** On the web UI's video page, pick a lifetime
(1 hour to 7 days) and press **Create & copy link** (under "Play outside the browser", at the bottom of the page). The link opens a player page
with no login and no password, for that one slot only. It is a signed,
expiring URL: nothing is stored, so a link cannot be cancelled early, and
creating a new link does not cancel earlier ones. Setting a new MAVLink signing
passphrase for the entry (the "My entry" page) ends every link at once. The web UI checks a link and trades it for a short-lived viewer
token that carries the link's expiry; the video port drops a viewer when
that expiry passes or the entry's passphrase changes, so a stream already open
ends with the link, within a few seconds (a passphrase change is noticed on the child's
5-second tick). Viewers admitted by the viewer password are not affected,
and the link-bound token is refused for RTSP playback, which is admitted
once and not re-checked.

The shared page plays over WebSocket where the browser has Media Source
Extensions (including Safari's ManagedMediaSource on iOS 17.1 and later),
with the same software fallback for HEVC, and over HLS where it has
neither. Safari will not play HEVC in HLS's MPEG-TS segments, so an HLS
failure tries the software decoder too. HLS runs several seconds behind
live: segments are cut at keyframes, at least 2 and under 6 seconds apart
(`EXT-X-TARGETDURATION` is a fixed 6), and a player starts about three
segment lengths back. The camera
needs a keyframe at least every 6 seconds for HLS to work; a longer gap is
treated as a timestamp jump. Shorter keyframe intervals shorten the delay.

HLS is cut straight from the stream already in memory, so it costs no extra
process, disk or CPU per stream. The video port serves
`/v1.m3u8` and `/v1-<launch>-<n>.ts` (`<launch>` is when the video child
started, so a restart never reuses a name) to anyone holding a viewer token or password
(a client that fetched the playlist with `?t=` gets the token appended to
each segment URI; with `?pw=` or Basic auth it must send the credential
again for each segment, and the token lasts only 60 seconds);
the web UI fetches them from `127.0.0.1` on the viewer's behalf, because the
video port only speaks TLS for WebSocket. This needs the web UI on the same
host as the proxy. The ring has to hold about 40 seconds of stream
(`SUPPORTPROXY_VIDEO_RING_BYTES`, 32 MiB by default, which suits up to
about 6.7 Mbit/s): a playlist spans three 6-second target durations
(18 s), lists only segments in the newest three quarters of the ring, and
the oldest segment it lists can overshoot that span by up to 6 s more,
with the unfinished segment on top, so 4/3 x (18 + 2 x 6) = 40 s. Set it
to at least `40 * bitrate / 8` bytes for a faster stream. With less, the
playlist is shorter than RFC 8216 allows, and the video port answers 503
until at least one complete segment fits. The ring is allocated for a slot
only while it has a publisher, and freed when the publisher leaves. HLS is not offered
for Matroska streams.

A segment request holds one of the slot's 32 viewer connections, and one
of the web UI's 4 worker threads, while it is sent. At most 3 HLS requests
are served at once across the web UI, counting public log playback too,
so a crowd cannot starve the login page; the rest get a 503 with
`Retry-After` and the player retries. These
are the real limits on concurrent bystanders, and have not been load-tested. For a large audience put a caching
reverse proxy in front of `/watch/`: segments are marked cacheable for a
minute, and everyone given the same link requests the same URLs.

**Recording.** Each slot's record option is never, when armed, or always.
"When armed" follows the vehicle's own HEARTBEAT on the entry's MAVLink
session (the autopilot component, and the entry's FC system ID when one
is set). An MPEG-TS recording starts at the latest keyframe still held in
memory, which is usually just before arming, or else at the next one; a
Matroska recording starts at the next complete cluster. Recording stops
at disarm, so each flight gets its own segments. The
last armed state is kept through a telemetry dropout, so a link lost in
flight does not stop the recording. The proxy has to see the session:
without one, a "when armed" slot never records. From the CLI it is the
`record` and `record_armed` slot flags, e.g.
`./keydb.py videoflag 11024 0 record_armed` alongside `record`.

**Disk.** Video has its own budget, separate from telemetry, so a busy
camera can never evict a user's tlogs. Set it per entry in the web UI:
turning video on starts an entry at 1 GB, owners can go up to 4 GB, and
only an admin can set more. Turning video or recording on also sets the
entry's retention to 7 days if it was "keep forever". A free-space floor
stops recording before the disk fills.

**Log rotation.** The daemon's own log is not rotated by default.
Install the supplied config once, as root:

```bash
sudo install -m 644 scripts/supportproxy.logrotate \
    /etc/logrotate.d/supportproxy
```

It uses `copytruncate`, which is required rather than preferred when the
daemon's stdout is a file systemd holds open — see the comments in that
file.

## Building

### Prerequisites

```bash
# Ubuntu/Debian
sudo apt install libtdb-dev python3-tdb python3-venv gcc g++ git libssl-dev

# Only if video is used: RTSP and RTMP ingest hand the stream to an
# ffmpeg child for demuxing. Plain MPEG-TS over UDP needs nothing extra.
sudo apt install ffmpeg
```

### Get the source

```bash
# Clone the repository
git clone --recurse-submodules https://github.com/ArduPilot/SupportProxy.git
cd SupportProxy
```

### Python Virtual Environment Setup

It's recommended to use a Python virtual environment to install pymavlink:

```bash
# Create a virtual environment
python3 -m venv --system-site-packages venv

# Activate the virtual environment
source venv/bin/activate

# Install the pinned pymavlink with 32-bit system ID support
git submodule update --init --recursive
pip install ./modules/mavlink/pymavlink
```

## Building SupportProxy

```bash
# Build everything (initializes submodules, generates headers, compiles)
make

# Or see all available options
make help
```

**Note: Remember to activate the virtual environment whenever you need to use pymavlink**

## Configuration and Usage

### Initial Setup

SupportProxy should be run on a machine with a public IP address or through an internet domain. Initialize the database once:

```bash
# Initialize the key database
./keydb.py initialise

# Or with virtual environment
source venv/bin/activate
python3 keydb.py initialise
```

### Adding Users

Add support engineer and user port pairs:

```bash
# Add a user: USER_PORT ENGINEER_PORT NAME PASSPHRASE
./keydb.py add 10001 10002 'Support1' MySecurePassPhrase

# Convention examples:
# Even ports for users, odd for engineers:
./keydb.py add 10004 10005 'Support2' AnotherPassPhrase

# Or use port offsets:
./keydb.py add 11001 21001 'Support3' ThirdPassPhrase
```

### Running the Proxy

```bash
# Start the proxy (runs in foreground)
./supportproxy

# Check if running in another terminal
pgrep supportproxy
```

### Supporting WebSocket + SSL

To support SSL encrypted links for WebSocket connections (both for
user connections and support engineer connections) you will need to
provide a fullchain.pem and privkey.pem file in the directory where
you start supportproxy. These files must be readable by supportproxy. SSL
support has been tested with Let's Encrypt certificates. Note that
when you renew your certificates you will need to update the files in
this directory, or use symlinks to the system certificates.

### Automatic Startup

#### The systemd way (recommended for production)

Two units in `systemd/` — one for the proxy daemon, one for the
web UI gunicorn — so the UI can be restarted without dropping live
engineer/user MAVLink sessions. Install once:

```bash
sudo cp systemd/supportproxy.service \
        systemd/supportproxy-webadmin.service \
        /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now supportproxy.service supportproxy-webadmin.service
```

The units assume the layout in this README (user `support`, source
at `~/SupportProxy`, data at `~/proxy`). Edit the `User=`,
`WorkingDirectory=`, and `ExecStart=` paths if your deploy differs.
Status:

```bash
systemctl status supportproxy supportproxy-webadmin
journalctl -u supportproxy -f
journalctl -u supportproxy-webadmin -f
```

Restart just the UI:

```bash
sudo systemctl restart supportproxy-webadmin
```

#### The cron way (single-host / simple deploys)

For deployments that don't use systemd, cron will respawn the
all-in-one launcher every minute:

```bash
# Edit crontab
crontab -e

# Add these lines:
*/1 * * * * $HOME/SupportProxy/start_proxy.sh
@reboot $HOME/SupportProxy/start_proxy.sh
```

The `start_proxy.sh` script will:
- Check if supportproxy is already running
- Start it if not running
- Also (re)launch the web UI gunicorn when `webui.json` has
  `mode: standalone`
- Log output to `proxy.log` and cron activity to `cron.log`

**Don't run both cron and systemd at the same time** — they'll race
on the pidof check. Remove the cron entries once the systemd units
are active.

### Monitoring

```bash
# Check proxy status
pgrep supportproxy

# View logs
tail -f proxy.log      # Proxy output (also via journalctl -u supportproxy)
tail -f cron.log       # Cron activity (cron deploys only)

# List current users
./keydb.py list

# Check active connections
netstat -ln | grep ":1000[0-9]"
```

## Docker Usage

SupportProxy can also be run using Docker for easier deployment and management.

## Building the Docker Image

```bash
git submodule update --init --recursive
docker build -f docker/Dockerfile -t ap-supportproxy .
```

### Running with Docker

```bash
# Create a volume for persistent data (keys.tdb and logs)
docker volume create supportproxy-data

# Initialize the database (first time only)
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py initialise

# Add users to the database
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py add 10001 10002 'Support1' MySecurePassPhrase

# Run the UDP proxy as deamon
docker run -d --name ap-supportproxy -v supportproxy-data:/app/data -p 10001-10100:10001-10100 ap-supportproxy
```

Adapt exposed port according to your usage.

### Managing the Database with Docker

The Docker container includes an intelligent entrypoint that automatically handles keydb.py commands:

```bash
# All keydb.py operations work directly:
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py list
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py add PORT1 PORT2 Name PassPhrase
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py remove PORT2
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py setname PORT2 NewName
docker run --rm -v supportproxy-data:/app/data -it ap-supportproxy keydb.py setpass PORT2 NewPassPhrase
```

### Viewing Logs and Monitoring

When running SupportProxy in Docker, you can monitor logs and status using these commands:

```bash
# View real-time logs from the running container
docker logs -f ap-supportproxy

# View last 100 lines of logs
docker logs --tail 100 ap-supportproxy

# View logs with timestamps
docker logs -t ap-supportproxy

# Check container status
docker ps | grep ap-supportproxy

# Check container resource usage
docker stats ap-supportproxy

# Access container shell for debugging
docker exec -it ap-supportproxy bash

# View logs inside the container (if available)
docker exec ap-supportproxy tail -f /app/data/proxy.log
```

## Database Management

### keydb.py Commands

The `keydb.py` script provides comprehensive database management:

```bash
# Initialize database (first time only)
./keydb.py initialise

# List all users and their status
./keydb.py list

# Add new user
./keydb.py add PORT1 PORT2 Name PassPhrase

# Remove user
./keydb.py remove PORT2

# Modify existing users
./keydb.py setname PORT2 NewName           # Change name
./keydb.py setpass PORT2 NewPassPhrase     # Change passphrase
./keydb.py setport1 PORT2 NewPORT1         # Change user port
./keydb.py setsysid PORT2 SYSID            # FC reboot filter: 1..4294967295; 0 clears

# Reset signing replay-protection timestamp (e.g. after clock skew)
./keydb.py resettimestamp PORT2

# Flag bits (used by the web admin UI to mark admins)
./keydb.py setflag PORT2 admin             # Grant admin to entry
./keydb.py clearflag PORT2 admin           # Revoke admin from entry
./keydb.py flags PORT2                     # Show flags currently set

# Examples:
./keydb.py add 10006 10007 'Engineering' SecurePass123
./keydb.py setname 10007 'QA Team'
./keydb.py remove 10007
```

### Database Notes

- **Automatic Port Listening**: When users are added, supportproxy automatically starts listening on new ports without restart
- **Port Conflicts**: The system prevents duplicate port assignments
- **Persistent Storage**: Database is stored in `keys.tdb` file
- **Backup**: Regularly backup the `keys.tdb` file for disaster recovery

### Security Considerations

- **Passphrase Strength**: Use strong, unique passphrases for each user
- **Port Range**: Consider using non-standard port ranges to avoid conflicts
- **Firewall**: Configure firewall rules to allow only necessary ports
- **Access Control**: Limit access to the server and keydb.py script

## Web Admin UI

The `webadmin/` directory contains a small Flask app that lets users
manage their own entry through the browser, and lets users with the
`admin` flag manage every entry. It writes to the same `keys.tdb` the
running `supportproxy` reads, so changes go live within ~5 seconds with no
proxy restart.

### Roles and login

- Anyone can log in by entering **either `port1` or `port2`** plus the
  passphrase set with `keydb.py`.
- Users with `KEY_FLAG_ADMIN` set on their entry get the admin UI (list
  all entries, edit any, grant/revoke admin, add/delete entries).
- Everyone else gets the self-service UI (rename their own entry, rotate
  their own passphrase, reset their signing timestamp).

### Log access

Each entry's edit page has a **Log access** setting:

- **Private** (the default): only the entry owner and server admins can read
  its logs.
- **Login Required**: any user with a valid SupportProxy login can browse and
  download them.
- **Public**: anyone with the `/admin/logs/<port2>/...` URL can browse and
  download them without logging in.

Shared access is read-only. Deleting individual recordings or a whole day
continues to require either the entry owner's `/me/logs/` view or a server
admin. Log responses remain non-cacheable even when the entry is Public.

### Install dependencies

```bash
source venv/bin/activate
pip install Flask Flask-WTF gunicorn
```

### Bootstrap the first admin

The web UI has no out-of-band admin; you promote an existing entry to
admin from the CLI on the server:

```bash
./keydb.py setflag 10007 admin
```

That entry can then log in to the web UI as an admin and grant the flag
to others through the web interface.

### Run standalone

```bash
# Set a stable secret so sessions survive restarts
export WEBADMIN_SECRET_KEY=$(python -c 'import secrets; print(secrets.token_hex(32))')

# Path to keys.tdb (defaults to ./keys.tdb relative to cwd)
export WEBADMIN_KEYDB_PATH=/path/to/proxy/keys.tdb

# Bind to localhost or a public address. Use --certfile/--keyfile for TLS.
gunicorn -w 2 -b 127.0.0.1:8080 webadmin.wsgi:application
```

For local HTTP-only development, also set `WEBADMIN_INSECURE_COOKIES=1`
so the session cookie is sent without the `Secure` flag. **Do not set
this in production.**

For local development from `test/` (or any directory containing a
`keys.tdb`), there's a helper that wires the env vars up for you:

```bash
cd test
../scripts/run_webui.sh                     # http://127.0.0.1:8080
WEBADMIN_PORT=9000 ../scripts/run_webui.sh
WEBADMIN_TLS=1 ../scripts/run_webui.sh      # uses fullchain.pem / privkey.pem in cwd
```

It uses `gunicorn` if available and falls back to Flask's dev server
otherwise.

### Run behind Apache (`ProxyPass`)

The intended deployment is for the web UI to listen on
`127.0.0.1:8080` and have an existing Apache vhost forward an
externally-managed URL to it. Apache terminates TLS; the app trusts
`X-Forwarded-*` headers from Apache when `WEBADMIN_BEHIND_PROXY=1`:

```apache
<VirtualHost *:443>
    ServerName  support.example.org
    SSLEngine on
    SSLCertificateFile      /etc/letsencrypt/live/support.example.org/fullchain.pem
    SSLCertificateKeyFile   /etc/letsencrypt/live/support.example.org/privkey.pem

    ProxyPreserveHost On
    ProxyPass        /admin/ http://127.0.0.1:8080/
    ProxyPassReverse /admin/ http://127.0.0.1:8080/
    RequestHeader set X-Forwarded-Prefix /admin
    RequestHeader set X-Forwarded-Proto https
</VirtualHost>
```

Required Apache modules: `mod_proxy`, `mod_proxy_http`, `mod_headers`,
`mod_ssl`. Then run gunicorn with the proxy flag set:

```bash
export WEBADMIN_BEHIND_PROXY=1
export WEBADMIN_SECRET_KEY=...
export WEBADMIN_KEYDB_PATH=/path/to/proxy/keys.tdb
gunicorn -w 2 -b 127.0.0.1:8080 webadmin.wsgi:application
```

The browser hits `https://support.example.org/admin/` and Apache forwards
to the local gunicorn. URL-building inside the app uses
`X-Forwarded-Prefix` so links resolve correctly under `/admin/`.

### Per-host customisation: `webui.json`

A `webui.json` next to `keys.tdb` (i.e. `~/proxy/webui.json` for the
default layout) is read on every web app startup. All keys are
optional:

```json
{
  "title": "ArduPilot Support Proxy",
  "mode":  "standalone",
  "host":  "127.0.0.1",
  "port":  8080
}
```

| Key | Effect |
|---|---|
| `title` | Replaces the default `SupportProxy admin` site name in the nav and `<title>` |
| `mode` | `standalone` — `start_proxy.sh` (re)spawns the web UI on the configured `host:port`. `apache` — sets `BEHIND_PROXY=1` so the app honours `X-Forwarded-*`; the launching is then someone else's job (`mod_wsgi`, a systemd unit, etc.) |
| `host` | Listen address for `mode: standalone`. Defaults to `127.0.0.1` (loopback only). Set to `0.0.0.0` to listen on every interface — only safe behind a firewall and/or a TLS terminator. |
| `port` | TCP port for `mode: standalone`. Front with TLS / a reverse proxy in production. |

When `mode: standalone`, the cron entry from "Automatic Startup" is
enough — `start_proxy.sh` checks `webui.json`, generates a stable
`~/proxy/.webadmin_secret`, and (re)launches the app on every tick if
nothing is running. If `~/proxy/fullchain.pem` and
`~/proxy/privkey.pem` are present (the same cert pair supportproxy uses
for WSS), the standalone web UI auto-serves over HTTPS using them and
keeps the session cookie's `Secure` flag set; otherwise it falls back
to plain HTTP.

### Configuration reference

All settings can be overridden via environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `WEBADMIN_SECRET_KEY` | random per process | Flask session + CSRF signing key. Set a stable value in production. |
| `WEBADMIN_KEYDB_PATH` | `keys.tdb` (cwd-relative) | Path to the TDB file. |
| `WEBADMIN_BEHIND_PROXY` | unset | Set to `1` when fronted by Apache to honour `X-Forwarded-*` headers. |
| `WEBADMIN_INSECURE_COOKIES` | unset | Set to `1` only for local HTTP dev; allows session cookie without `Secure` flag. |

## Flight Reports

`flightreport/` builds a public web page for a flight while it is flown:
a map of the mission and track, the heat sources a thermal camera finds,
and a 3D thermal model of each place the aircraft orbited. It works only
from the tlog and thermal video the proxy records for an entry, and never
connects to or sends MAVLink. See [flightreport/README.md](flightreport/README.md).

## Troubleshooting

### Common Issues

**Build Errors:**
```bash
# Missing dependencies
sudo apt install libtdb-dev python3-tdb build-essential git libssl-dev

# Submodule issues
git submodule update --init --recursive --force

# Clean rebuild
make distclean && make
```

**Runtime Issues:**
```bash
# Check if ports are in use
netstat -ln | grep ":10001"

# Check database
./keydb.py list

# Restart proxy
pkill supportproxy && ./supportproxy

# Check logs
tail -f proxy.log
```

**Permission Issues:**
```bash
# Make scripts executable
chmod +x keydb.py start_proxy.sh

# Check database permissions
ls -la keys.tdb
```

### Debug Mode

```bash
# Check system logs
journalctl -f | grep supportproxy
```

## Testing

The test suite covers UDP/TCP connection scenarios, the `keydb.py` CLI,
and the web admin UI (auth, role guards, CSRF, concurrent writes).

```bash
# Run everything (builds supportproxy, runs all three phases)
./scripts/run_tests.sh

# Run in parallel via pytest-xdist (-j N workers, each with its own
# tmpdir + port pair so they don't collide)
./scripts/run_tests.sh -j 4

# List every test without running anything
./scripts/run_tests.py --list

# Run specific tests (any pytest selector works). --no-build skips the
# make step for fast iteration.
./scripts/run_tests.py --no-build tests/webadmin/
./scripts/run_tests.py --no-build tests/test_connections.py::TestUDPConnections
./scripts/run_tests.py --no-build -j 4 tests/webadmin/test_admin.py::TestAdminEdit::test_cannot_revoke_last_admin
```

When invoked with no test selectors, the runner builds and then runs
three separate pytest invocations (connection tests, authentication
tests, webadmin tests) — they're kept separate because each phase has
different cwd / `keys.tdb` / process expectations. With selectors, it
runs one pytest invocation against exactly what you passed.

## Contributing

1. **Code Style**: Follow existing C++ and Python conventions
2. **Testing**: Run the test suite before submitting changes
3. **Documentation**: Update README for new features
4. **Compatibility**: Ensure changes work with existing databases

## License

SupportProxy is licensed under the GNU General Public License version 3 or later.

See `COPYING.txt` for full license terms.

### Lossless raw thermal (FFV1/Matroska)

Updated MT11/SITL-MT11 firmware can publish its third stream to an allocated
video port using `[support_proxy] video3_port` (MAVLink `PROXY_VID3_PORT`).
Enable video and allocate three distinct ports on the proxy entry; no database
migration or additional slot flag is required. The raw stream uses the same
publish password or permitted MAVLink-session admission as ordinary video.
The camera's `RAW_STREAM_FPS` controls transmission rate. This requires both
the camera firmware and SupportProxy Matroska updates.

Publishers use `PUT /vN.mkv?pw=...`, `Content-Type: video/x-matroska`,
`Transfer-Encoding: chunked` and `Expect: 100-continue`. An accepted publisher
receives `100 Continue` before sending the EBML header and Clusters. A wrong
or explicitly empty password fails even when session fallback is enabled.
The bounded parser accepts the APCG live profile: EBML header, unknown-sized
Segment, Info, Tracks and finite independent FFV1 Clusters (maximum 4 MiB).
HTTP chunk boundaries need not align with EBML elements. It is not a generic
upload endpoint for arbitrary Matroska layouts or inter-frame codecs.

Viewers use `http://HOST:PORT/v3.mkv` for the camera's third stream. Existing
viewer-password (`?pw=...` or HTTP Basic), short-lived viewer tokens (`?t=...`),
WebSocket and enabled raw-TCP access policies apply. Late viewers receive the
cached Matroska header followed by the newest complete Cluster and subsequent
publisher bytes. Pixels and BlockAdditional telemetry are never transcoded.
Slow viewers are disconnected independently; a publisher disconnect closes its
viewers, who must reconnect to the next session.

The slot's **record** option saves `.v3.mkv` files. Segments rotate on complete
Cluster boundaries with a repeated header, and participate in the existing
video quota and log-download listing. They do not use the MPEG-TS browser log
player. The live web page identifies active Matroska publishers and offers a
desktop viewer instead of its MPEG-TS player (reload after changing formats).

It also links each raw thermal slot to a web viewer that plays the stream
live from the video port's TLS WebSocket (`wss://HOST:PORT/`), with the flight
path on a map and seek back over what it has received. The video port needs
TLS (`fullchain.pem` and `privkey.pem`), and the viewer's
Content-Security-Policy must allow this proxy's host, so there is no link
until a viewer is configured: set `WEBADMIN_LIVE_VIEWER_URL`, or
`"live_viewer"` in `webui.json`, e.g. to
`https://plot.ardupilot.org/video-live/`. The link carries no credential:
with a viewer password set, it is entered in the viewer.

MAVProxy connected to this proxy discovers the correct URL automatically:

```text
module load camera
camera discover
camera view rawthermal
```

For standalone viewing, install a MAVProxy version with the raw thermal
reader, PyAV >= 18.1, numpy and OpenCV with GUI support, then run:

```sh
python3 scripts/view_raw_thermal.py http://HOST:PORT/v3.mkv
# Or use a MAVProxy checkout:
python3 scripts/view_raw_thermal.py --mavproxy /path/to/MAVProxy http://HOST:PORT/v3.mkv
```

Greyscale is the default. Hover for pixel temperature; Space pauses, C selects
optional palettes, S saves native little-endian uint16 pixels and frame JSON,
and Q/Escape exits. The window readout is separate from the image. A display
palette never changes the saved samples. `--headless --frames 10` validates
reception without a display. ffplay can also display the stream, but lacks the
temperature and capture-metadata handling of the thermal viewers. The existing
browser MPEG-TS player cannot decode this FFV1/16-bit stream.

Tests: `python3 -m pytest tests/test_video_matroska.py` covers authentication,
fragmentation, late joining, restart, slow viewers, malformed lengths and
recording rotation. The camera repository's `sitl/test_support_proxy.py
--raw-thermal --reconnect` additionally checks actual FFV1 pixels and telemetry.

### Combined RGB and raw thermal (two-track Matroska)

An entry that has an MPEG-TS slot (a camera's RGB stream, however it was
published) and a raw thermal slot can serve the two as one live Matroska
stream with two video tracks. A viewer asks for `/mux/A,B` on the port of
slot A, where A is the MPEG-TS slot and B the raw thermal slot, over HTTP or
WebSocket:

```text
wss://HOST:PORT_OF_SLOT_1/mux/1,3
```

The combined stream needs `ffmpeg` on the proxy host. It exists only while it
has viewers (and for 30 seconds after the last one leaves); with none, nothing
extra runs. While it does, a second sandboxed `ffmpeg` remuxes slot A's
MPEG-TS, without transcoding, into Matroska blocks. Thermal frames are copied
from the publisher's Clusters with their BlockAdditional telemetry unchanged.

- Access is by the entry's viewer password (`?pw=...`), or open viewing when
  none is set. A viewer token names one slot and is not accepted.
- One pair per entry at a time, with at most 8 viewers. While the pair has
  viewers, requests for another pair receive HTTP `409`. Over `wss://`, the
  upgrade happens first, so a refused request closes the WebSocket.
- The stream starts once both slots are publishing. Until then a WebSocket
  viewer waits; an HTTP viewer waits up to 5 seconds, then gets `503`.
- Each frame is its own Cluster. Cluster timestamps are milliseconds on the
  proxy's clock and strictly increasing; they order and pace the stream but do
  not align the two tracks exactly. Use the camera's time in each frame's
  metadata for that.
- Info carries a random SegmentUID for each run of the combined stream, so a
  reconnecting viewer can tell a continuation from a new stream.
- A viewer starts at the newest RGB keyframe. If either publisher stops, its
  track goes quiet and the other continues; when it returns with the same
  format it carries on (RGB from a keyframe). A changed format ends the
  combined stream and its viewers reconnect to a new one.
- RGB with B-pictures is not carried; the thermal track still is.
- The combined stream is not recorded. Each slot's own **record** option is
  unaffected, as are the slots' own viewers.

With a live viewer configured (`"live_viewer"`, as for raw thermal above), the
web video page links to the combined stream when the entry has a video slot
and a raw thermal slot publishing: the first of each.
