# visca-ptz

Flask/SocketIO controller for a VISCA PTZ camera, with an Automatic mode that
follows faces. Public repository `qvest-digital/dmf-mf-visca-ptz`. `README.md`
describes setup, environment variables, settings, the HTTP API, sign-in and the
project structure (sections "Settings", "Automatic mode", "HTTP API",
"Sign-in", "Configuration"); this file covers what those do not.

## Modules

Flat layout, no package. The Dockerfile copies `app.py auth.py follow.py
store.py` and `templates/` only.

- `follow.py` is pure: no Flask, no camera, no sockets of its own. `Settings`
  (bounds in `FIELDS`, `update()` validates everything before changing
  anything), `Tracker` (`observe()` takes detections, `step(now)` returns
  `(Drive, state, wait)`), `Axis` (per-axis hysteresis), `parse_detection` and
  `read_events` (SSE parsing), `stream_events` (reconnecting reader, takes
  `get` so tests inject their own).
- `app.py` holds all I/O. `ViscaController` writes to serial, TCP or Sony UDP.
  `Follower` owns a `Tracker`, the stream reader task and the drive loop.
  Module-level state (`ptz`, `manual`, `connection`, `camera`, `follower`,
  `store`, `auth`) is read at import from the environment and the settings
  file, so tests replace it (`app.ptz = app.ViscaController()`,
  `app.store.path = None`, `app.use(...)`).
- `auth.py` is OIDC sign-in (code flow with PKCE, state, nonce, ID token
  verified against the issuer's keys, refresh) with in-memory sessions.
- `store.py` writes the settings JSON through a temp file and `os.replace`; an
  unreadable file means defaults, an unwritable one is logged and ignored.
- `templates/index.html` is the whole front end, one file.

`app.py` does `eventlet.monkey_patch()` before any other import; keep it first,
a blocking connect or sleep would otherwise stall every client and `/healthz`.
Use `socketio.sleep` and `socketio.start_background_task`, not threads.

## Following faces

1. `follow.stream_events` reads the face-detect SSE stream in a background
   task; each `faces` event becomes a `Detection` and goes to
   `Tracker.observe`. A stream restart bumps `Follower.generation`, so a stale
   reader's callbacks are dropped.
2. `Follower._loop` ticks every 0.1 s: `Tracker.step` decides, `_send` sends,
   and every second tick a `follow_state` snapshot is emitted to all clients.
3. `_send` sends pan/tilt only when the drive changed or `REFRESH` (1 s) has
   passed, and starts a pulse, whose stop a background task sends (`_pulse`),
   skipping the refresh while one runs. Zoom is refreshed every 0.25 s while
   moving. A Sony packet waits until `PACKET_GAP` after the one before (in
   `_send_raw`): a stop that followed another packet closer than that did not
   take effect and the camera moved on until the next refresh, a second later,
   which took the face out of the picture. The stop of a pulse is sent twice
   (`STOP_AGAIN`), and a face lost has the camera stopped at once. A send that
   reaches nobody raises `OSError` and `disable()`s following.

With a Sony camera over UDP whose position is read back (`Follower.closed_loop`),
pan and tilt go by position (`Aimer`) and the pulse timing below is not used.
A step goes to `position + error * k / face height`, where `k` is the counts
a face's height spans, learned per axis, sign included, from what each step
did to the picture; the first step is a probe of `PROBE_COUNTS`, doubled while
too small to show. It is sent as an absolute move (`ViscaController.move_absolute`),
which the camera ends itself, and judged once the position has arrived or
stood still and `PICTURE_LAG` has passed. A stop must not be sent while a step
runs (`Follower._send`). Without a position nothing pans or tilts and the
state is `no_position`.

Zoom goes by position too (`Zoomer`): a step is an absolute zoom
(`ViscaController.zoom_to`, VISCA zoom direct, which has no speed, so
`max_zoom` only switches it on), learning `c`, the ln of the face's height one
count changes it by, from each step, with `ZOOM_PROBE` as the first step. A zoom
in step is limited to `EDGE_AHEAD` and to what the face box has room for
(`room_for`), never below `MIN_ZOOM_FACTOR`: it is not held, as a face on its
mark with only the zoom left has to zoom, and pan and tilt follow it in. The
step log names the room. Zoom and pan/tilt steps run together: a pan or tilt step is sized for the
picture as the zoom still on its way will leave it (`Aimer.plan`, `zoomed`), and
is judged only once the zoom is done (`waiting`), as a zoom changes the picture
a step learns its scale from. A step that has to learn a scale (`probing`) runs
alone, a zoom out first when both would; a zoom out step is limited like a zoom
in. No zoom command, stop included, is sent while a zoom
step runs; the hold of a zoom in (`fits_after`) is for the timed pulses only.

Decisions that look odd and are deliberate:

- Pan and tilt are timed pulses (`Pulser`), not a move that waits for the
  picture to say stop: the picture shows a move and its stop about 0.25 s late
  and the slowest speed 1 already moves it faster than a dead zone is wide, so
  a move stopped on the picture goes past the goal every time. The distance
  starts a pulse once it has stayed above the dead zone for `delay`; the pulse
  covers `PULSE_GAIN` of it at the measured rate (`RATE_PRIOR` until measured),
  `Follower._pulse` starts it and a background task (`_end_pulse`) sends the
  stop after the time, which `halt()` cancels, and nothing is
  judged for `SETTLE` after it, nor while the picture still moves (`STILL`
  over `STILL_FOR`), up to `SETTLE_MAX`. The rate per speed unit is learned from how far
  the picture went (`Pulser.learn`), per axis, one measurement moving it by at
  most `RATE_STEP`. A zoom scales the picture about its middle, so what it
  alone would have moved is taken out of the pulse's distance (`zoomed_errors`,
  from the smoothed ln face height, `Tracker.scale`); under `LEARN_MIN_MOVE`
  of expected movement such a pulse teaches nothing, as the zoom's noise is
  as big, and neither does one during which the ids of the followed faces
  change. A pulse that moved the picture by less than `LEARN_MIN_SHARE` of
  what it should teaches nothing either: a camera at the end of its range
  looks like one that is slow, and the rate learned from it made every later
  pulse the longest allowed (`MAX_PULSE`) and far too long once the camera
  could move again. The rate is capped at `RATE_CEIL`; it is not scaled with
  the zoom, as measured rates were the same at face heights of 0.25 and 0.44. Every pulse and every rate learned goes to the pod log (logger `follow`), and so does a face lost, once, with the box
  it was last seen in: a coordinate below 0 or above 1 is the side it left by. A higher speed is used only while the pulse stays at least
  `TARGET_PULSE` long, as the pulse is timed in the app's event loop.
- The distance is measured in shorter sides of the frame
  (`Detection.aspect`), so the dead zone is a circle in pixels for any frame
  shape. An axis within `AXIS_SHARE` of the radius is not pulsed while the
  other one closes in.
- Zoom is the continuous kind: `Axis` starts a move after `delay` and stops
  inside half the tolerance, early by `closing rate * lag` (`LAG` plus
  detector latency), never above `STOP_BELOW` of the tolerance. Its tolerance
  is the dead zone setting, on ln of the size ratio.
- A zoom in is held (`fits_after`, `EDGE_AHEAD`, `EDGE_MARGIN`) while the
  followed faces' box would leave the picture after a zoom of the smaller of
  `EDGE_AHEAD` and the factor still to do: a zoom carries a face away from the
  middle faster than a tilt follows. The zoom axis is reset, so a zoom running
  is stopped, and it starts again without the delay. A zoom out is never held.
- No face, or a detection older than `STALE` (1 s), resets all axes and drives
  nothing.
- `max_zoom` -1 means zoom off: the axis is reset and only a zoom already in
  motion is stopped, once; the camera's zoom is otherwise left alone.
- Following is never persisted and starts off. Everything else (`manual`,
  `connection`, `camera`, `follow` settings, stream url and key) goes through
  `persist()` into `SETTINGS_FILE`; the file holds the stream key.
- With `VISCA_HOST`, `FACE_EVENTS_URL` or `VISCA_INVERT_*` set, that value is
  fixed and the UI and API cannot change it.
- A manual move or zoom is refused with 409 while following; `stop` ends
  following. Connecting disables following first.
- All camera access holds `lock` (an `RLock`): connecting swaps the socket and
  every Sony packet takes the next sequence number.

## Camera protocol

`_send_raw` frames Sony VISCA over IP as payload type `0100`, payload length,
a 32-bit sequence number, then the VISCA bytes. `connect_sony_udp` sets the
sequence to 0 and sends a control RESET (`02 00 00 01 00 00 00 00 01`), after
which the camera expects numbers from 1. Serial and TCP send bare VISCA and run
`init_camera` on connect. Pan and tilt speeds are 1 to 24 and 1 to 20.

Sony UDP is the one link that reads replies. The socket is bound to 52381 and
not connected: the camera answers from its port 65000 to port 52381 of the
sender's address, and a connected socket would drop that. `_read_replies`
parses position answers into `ptz.position` (pan and tilt signed 16 bit,
zoom), `_poll_position` asks for them every `POLL_EVERY` as payload type
`0110` inquiries that are not in the command log, and every `PUNCH_EVERY` sends
a datagram from 52381 to the camera's port 65000, so that NAT tracking takes
the answers for replies to it. Whether they arrive is logged once: "the camera
answers" or "the camera does not answer". `VISCA_FEEDBACK=0` turns the asking
and listening off.

## Access control

With the OIDC variables unset, `auth` is `None` and everything is open. With
them set there are two roles: `viewer` (any signed-in user) and `operator`
(the operator role found in the role claim). Decorators in `app.py`: `page`
redirects to login, `viewer` answers 401, `operator` also requires a
same-origin request (403) and the operator role (403). Socket events check
`socket_operator()`. `/healthz` and `/auth/*` need no session; `/api/log` also
accepts a loopback peer. Every new write endpoint or socket event takes
`operator`.

## Tests

From the repository root, in a venv with `pip install -r requirements.txt`:

``` bash
python -m unittest discover -s tests
```

`test_follow.py` is pure; `test_app.py` and `test_app_follow.py` use a local UDP
socket as the camera; `test_auth.py` starts `tests/issuer.py`, a fake OIDC
provider, as a subprocess and talks to it over localhost. Sandboxes that block
local sockets or binding fail those, not the pure ones. A test must fail
without the change it covers.

## Build and release

- `build.yml` runs the unit tests on Python 3.12, builds the image, writes a
  CycloneDX SBOM, and fails on fixable HIGH or CRITICAL Trivy findings not
  accepted in `.trivyignore.yaml` (entries need a reason and an expiry). Pull
  requests build without pushing. Image `ghcr.io/qvest-digital/dmf-mf-visca-ptz`
  is tagged with the short commit SHA on every push, `latest` on `main`, and
  the version when a GitHub release is published.
- `release-please.yml` runs on `main`. `release-please-config.json` uses
  release type `simple` with prereleases (`rc`), tags `vX.Y.Z-rc.N`, and keeps
  `docs` and `test` out of the changelog. Merging its release PR publishes the
  release; never edit `CHANGELOG.md` or `.release-please-manifest.json` by hand.
- The Dockerfile runs as UID 65532 and keeps the settings file in `/data`.

## Conventions

Conventional Commits with a scope (`ui`, `image`, `follow` and so on); the PR
title becomes the changelog entry. ASCII only in code, comments, docs and
commit messages; a symbol the user is to see, such as an arrow in a shot label,
is a `\u` escape, and `tests/test_source.py` fails on any other character.
Match the existing style: docstrings state behaviour and the reason, constants
carry a comment saying what they mean.

## What was sent to the camera

The app's own log is the record of what was sent: the last 10000 commands sent, newest last, each
with a UTC time to the millisecond, its origin (`auto` for what the follower
sent, `manual` for everything else), the sequence number and the hex bytes. The
origin is `ptz.origin`, set by `ptz.sent_by('auto')` around the follower's
sends while it holds the camera lock. It lives in the process and is gone
after a restart.

A caller inside the pod reads it without signing in, from `kubectl exec` or a
debug container:

``` bash
kubectl -n <namespace> exec deploy/<name> -- python3 -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/api/log').read().decode())"
```

The port is `LISTEN_PORT`, 8080 in the chart. Anyone else signs in first.

A script that sends to the camera on a socket of its own with higher sequence
numbers than the app's makes the camera ignore the app until it is restarted
(it resends a control reset when it connects). Run such a script right after a
restart, with the app idle, numbering from 2.
