# Flight reports

Builds a web page for a flight while it is being flown: a map of the
mission and track, the heat sources found by the camera, and a 3D
thermal model (a Gaussian splat) of each place the aircraft orbited.

It works from what the proxy records for an entry: the tlog, and the raw
thermal video of a camera running
[AP_CameraGimbal](https://github.com/ArduPilot/AP_CameraGimbal).

**It only reads.** No part of it connects to an entry's MAVLink ports or
sends a MAVLink message. The parts that read tlogs run with no network
at all (see the systemd units).

## What it does

- Follows the entry's tlog as it grows, across sessions.
- Records heat sources two ways:
  - objects the camera reports itself (`DATA96` type 68, see the camera's
    `docs/thermal-detection.md`);
  - the hottest point of each thermal frame above a threshold you set
    (`CAMERA_THERMAL_RANGE`), projected to the ground and grouped within
    50 m, as MAVProxy's `camera hotspot` does.
- Places each hotspot from its better readings (see **Where a hotspot is**
  below) and gives each heat source an accuracy.
- Finds orbits: time spent in `GUIDED` or `CIRCLE` (configurable) that
  turns at least half way round a point and ends by going to `AUTO` or an
  RTL mode. Moving between orbit modes at one site counts as one orbit.
- When an orbit ends, cuts that time range out of the recorded raw
  thermal video and sends it to a GPU server, which makes the splat.
- Makes up to four thermal images of each heat source, taken from
  directions at least a quarter turn apart.
  A view from 30 degrees or more above the horizon is preferred to a
  hotter one from a low angle. Up to six more, from other directions,
  are kept for the gallery: a marker's popup on the map shows a small
  image that opens it, and the arrows go through up to ten.
  The hot point is ringed: for a camera detection it is taken from the
  copy of the report in the recording's frames. The images are stored
  without loss. The page colours them, with a choice of palette. By
  default the lower part of the palette shows each image's background
  and the upper part how far above it a pixel is, so that a bright
  colour always means a heat source; the reader can set a low and a
  high temperature for all the images instead.
- Publishes a static report page and keeps it up to date.

An orbit that ended some other way (for example to `LOITER`, or with a
break in the log) is listed with a **Make splat** button instead.

## Requirements for an entry

- The `tlog` flag, and video with a recording slot that the camera
  publishes its raw thermal stream to.
- In the tlog, from the vehicle: `HEARTBEAT`, `GLOBAL_POSITION_INT`,
  `GIMBAL_DEVICE_ATTITUDE_STATUS`, and `ATTITUDE` or
  `AUTOPILOT_STATE_FOR_GIMBAL_DEVICE`. Threshold hotspots also need
  `CAMERA_THERMAL_RANGE`, and camera detections need detection enabled on
  the camera. The admin page says which of these it has not seen.

The camera's clock and the proxy's are matched from the vehicle positions
stored in each thermal frame. If they cannot be matched, no video is cut:
the job waits for an offset to be entered by hand.

## Parts

| Unit | Does | Can reach |
| --- | --- | --- |
| `supportproxy-flightreport-monitor` | reads tlogs and video, finds heat sources and orbits, cuts video | files only, no network |
| `supportproxy-flightreport-jobs` | runs splat jobs over ssh, writes the public pages | the GPU servers |
| `supportproxy-flightreport-web` | admin UI | loopback, `keys.tdb` read-only |
| `supportproxy-flightreport-terrain` | fetches terrain tiles the monitor asks for | the terrain server; writes only to `flightreport/` |

They share `flightreport/state.db` in the proxy's working directory.

## Install

On the proxy server, as the proxy's user, with the proxy's working
directory at `~/proxy`:

```bash
pip install numpy Flask Flask-WTF gunicorn       # pymavlink as for the proxy
sudo apt-get install ffmpeg                      # decodes frames for the images
mkdir -p ~/proxy/flightreport/ssh
ssh-keygen -t ed25519 -N '' -C flightreport -f ~/proxy/flightreport/ssh/id_ed25519
```

`~/proxy/flightreport/flightreport.json`:

```json
{
    "public_root": "/var/www/reports",
    "public_url": "https://example.org/reports",
    "webadmin_url": "/dashboard",
    "hosts": [
        {"name": "gpu1", "ssh": "splat@gpu1.example.org"}
    ]
}
```

The default `public_root` is below the private data directory; set it to a path
the web server can traverse, as in the example above, when serving reports directly.

The launchers use `~/SupportProxy/venv` when it exists, and otherwise use the
system Python and `~/.local/bin` for a pip-user installation.

Other settings and their defaults are in `config.py`. Then install the
four `supportproxy-flightreport-*` units from `systemd/` (edit the user and paths to suit, and add
`public_root` to `ReadWritePaths` of the jobs unit) and proxy the UI:

```nginx
location /flightreport/ {
    proxy_pass http://127.0.0.1:8081/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Prefix /flightreport;
}
location /reports/ {
    alias /var/www/reports/;
    add_header Access-Control-Allow-Origin *;    # for the splat and video viewers
}
```

The reports location must serve `.css` and `.js` with their usual types
(nginx's stock `mime.types` does): a browser ignores a stylesheet sent as
`application/octet-stream` and the page comes out unstyled.

### GPU server

Needs an NVIDIA GPU and what AP_CameraGimbal's
`tools/GaussianSplat/README.md` lists, plus Node.js. Create an account
for the jobs, copy `gpu/agent.py` and `gpu/setup_gpu_host.sh` to it and
run, as that account:

```bash
./setup_gpu_host.sh "$(cat id_ed25519.pub)"
```

This installs the splat tools and adds the service's key to
`authorized_keys` so that it can run the job agent and nothing else. Edit
`~/flightreport-agent.json` there to list the GPUs to use (`slots`),
how much work a splat is (`frame_step`, `sfm_thresholds`, and `sfm_args` and
`train_args` for other options of the splat tools: its README has timings), how far a
frame's temperature may have drifted and still be levelled and used
(`level_c`),
limits (`max_upload_mb`, `min_free_mb`, `timeout_s`) and any directory to
add to `PATH` for the tools (`path`, e.g. where `node` is).

Back on the proxy server, record the GPU server's host key:

```bash
ssh-keyscan gpu1.example.org > ~/proxy/flightreport/ssh/known_hosts
```

## Use

Log in at `/flightreport/` with the port and passphrase of a SupportProxy
entry. An admin entry can monitor any entry; any other entry only itself.

**Start a flight report** takes the camera's entry, a title, the hotspot
threshold and optionally a waypoint file for the mission. The flight's
page shows the map, what the monitor is receiving, and each orbit with
the state of its splat job. Changing the threshold or the orbit settings
reads the flight's log again, during the flight or after it. Once the
proxy has deleted any of an ended flight's log, what was found before is
kept as it is. With **Make a splat automatically** off, an orbit's video
is cut only when its splat is asked for.
The idle stop waits for the entry's tlog to go quiet, so a ground station left
connected keeps a report running until it is stopped by hand.
A report started with nothing connected also stops after `idle_stop_s` without telemetry.

An orbit with a splat job, a pending request or a manual video offset is
kept when changed orbit settings no longer find it, so its work is not lost;
it remains listed with its earlier circle and times.

A false heat source can be removed on the flight's page. It goes from the
map and the public page is rebuilt without it; **Restore** puts it back.
Changing the threshold renumbers the hotspots, so it restores them all.

Set a combine radius on the flight’s settings form to group nearby heat
sources on the report. Empty or zero leaves them separate (the default).
Up to 500 metres is allowed. A chain of neighbours within the radius
forms one source, including both camera detections and threshold hotspots.
Only sources visible on the public page take part. Each member’s reading
count weights its position in the centroid, or one if it has no count.
The combined source shows the highest temperature, total readings, time
span and member images. Remove or restore individual members on the admin
page. Changing the radius rebuilds the report without replaying the flight.

A heat source’s map popup offers **3D model** when its marker lies on or
inside an orbit circle whose latest splat job finished successfully.
The circle approximates the area the aircraft flew around. Where several
circles cover the marker, the button opens the model with the nearest
orbit centre. For a combined source, coverage is measured at its centroid.

The layers button on the map changes the map tiles: Google Hybrid,
Satellite or Terrain, ESRI Satellite, NSW Topographic or OpenStreetMap.
The choice is remembered by the browser. A report opens with the tiles
set by `map_tiles` until the reader chooses others. NSW Topographic
covers New South Wales only. Clicking the map shows that point as
`latitude, longitude` in decimal degrees, with a **Copy** button.

### Where a hotspot is

A hot point is put on the ground where its ray meets the terrain. The
camera's pointing is taken to be good to about 2 degrees, more while it
is turning. On the ground that is a few metres looking steeply down from
100 m, and over 100 m along the view when looking 12 degrees below the
horizon, so:

- a hotspot is placed by its readings from 30 degrees or more below the
  horizon, each weighted by how accurate it should be;
- shallower readings do not move it. On their own they make a **seen
  from far** marker, drawn on the flight's admin page with the ellipse
  the source should be inside. It is a place to go and look at, and is
  not on the public page. The first steep reading inside the ellipse
  turns it into a placed hotspot;
- each heat source has a **Within about** figure: the error to expect
  of a typical reading that placed it. More readings do not shrink it,
  because they share most of their pointing error. For a camera
  detection it is the camera's own figure if it sends one, else the
  same estimate from where the aircraft was.

Terrain heights come from SRTM tiles in `flightreport/terrain`
(`terrain_dir`), tied to the vehicle's own height at home. The monitor
has no network: it leaves a `NAME.wanted` file for a tile it lacks, and
`scripts/flightreport_terrain.py`, run by the
`supportproxy-flightreport-terrain` unit, fetches it from the ArduPilot
terrain server. Until a tile is there (and where it has no data) a
level plane under the aircraft is used, at the autopilot's terrain
height if it reports one, and the position is marked approximate.
Positions replayed before a missing tile arrives stay on that plane until
another replay.
Tiles can also be put there by hand.

### Camera trim

With `camera_model` set in `flightreport.json` to the camera's model name
as its web page gives it (for example `"MT11"`), each splat job also fits
the gimbal's trim and field of view from the orbit, with AP_CameraGimbal's
`telemetry_trim.py`. The flight's admin page shows the result beside the
orbit with a link to the calibration file, which is loaded on the
camera's Calibration tab. It is the total calibration, whatever the
camera had loaded during the flight. A fit that fails does not fail the
splat. See the camera's `docs/camera-calibration.md` for what makes a
good fit: one orbit in one direction gives a `caution` result.

A calibration file put on the GPU server as
`~/flightreport-calibration/CAMERA-MODEL.json` (the agent's
`calibration_dir`) is applied to the recorded camera poses before mapping,
with AP_CameraGimbal's `apply_trim.py`. Corrected poses let the mapping
get by with one round (`"sfm_thresholds": "8"`), which is several times
faster. The fit after mapping still gives the total calibration, and
recordings from a camera that already had a calibration loaded are left
as recorded. Without the file, or if it cannot be applied, the job runs
on the recorded poses.

## What is public

A published report can be read by anyone who has its address. It holds
the track, the mission, the heat sources with their images, and for each
orbit the splat and the thermal video of that orbit. The video is
published as soon as the orbit ends, with a link that opens it in the
video viewer (`video_viewer`). When camera trim is fitted, its
`calibration.json` is also stored beside the public splat.

By default the report also publishes whole video segments from every
slot of the entry. It includes each segment that overlaps an armed
period or the 30 seconds on either side. A segment can be ten minutes
long, so the report can include ground footage before arming and after
disarming. Raw thermal recordings stay in the files the proxy wrote.
The proxy's other recordings are joined by stream
into one file per ten minutes. Each has a view and a download link. The
files are copied as the flight goes, because the proxy deletes an
entry's oldest recordings to stay inside its storage limit: a report
started after the flight can only offer what is still there. A flight
takes its video's size again on the public filesystem; copying stops
when less than `public_min_free_mb` would be left. After a flight ends,
its recording files are checked until they have been unchanged for 30
seconds and every copy owed to the current destination is complete;
settled flights are not scanned on every publishing pass.
Choosing source images scans the indexed video frames for each pending source, so
large flights with many sources can make live report updates slower.
A recording's camera clock offset is found once per file, so a camera clock step
part way through a file misplaces that file's later frames.
A camera restart within 60 seconds can merge reused object IDs with earlier tracks.

Only the newest attempt with an orbit clip and the newest successful model are
kept. While another attempt runs, its earlier clip and successful model remain
available; the old model is removed when the replacement succeeds.
Superseded cut videos are removed from the work directory once they are
no longer used.
Making a splat again needs the proxy's original recording; the retained orbit clip is not
reused. A tlog carrying multiple ArduPilot vehicles is unsupported; the first autopilot
heartbeat wins.

The tlog and the splat jobs' logs are not copied; a job's log is linked
from the flight's admin page and a copy stays under `logs/` on the GPU
server. Unticking **Publish** on a flight removes its public page. Its
models, orbit videos and flight video are moved out of the public
directory and kept, since the proxy may no longer hold the recordings
they were made from; they come back when it is published again. A flight
started unpublished never has files in the public directory. Unticking
**Include whole video segments recorded around each armed period** deletes
the report's copy of the flight video.

## Tests

`tests/test_flightreport.py` runs the whole chain on a synthetic flight
with a stand-in for the splat tools; it needs no network or GPU.
