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
  `(Drive, state, wait)`), `ByPosition` and `ByTime` (the two ways to move the
  camera), `parse_detection` and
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
3. `Follower.goes_by_position` picks the way: by position when the camera is a
   Sony over UDP that has reported one on this link, by time otherwise
   (`VISCA_FEEDBACK=0` tries that on a camera that does report). A change halts
   the camera and forgets the moves.
   `_send_to` sends positions, `_send` nudges. A send that reaches nobody
   raises `OSError` and `disable()`s following.

`ByPosition` learns nothing. `ln_magnification` turns the zoom position into the
magnification (`LENS`, Sony's table for the 30x lens, then digital zoom), and
the picture's shorter side spans `COUNTS_PER_SIDE / magnification` counts, for
pan and tilt alike. `_aim` adds the face's place in the picture to the position
the picture was taken at (`trail`, `PICTURE_LAG` ago) and subtracts where the
shot wants it at the magnification after the zoom. Every move and its errors go
to the pod log ("go:"), which is where to read whether the constants fit.

`ByTime` nudges one thing at a time, a zoom out first, a zoom in last, and
judges the picture `NUDGE_SETTLE` after the stop. `rate` is how far one unit of
speed moves the picture per second, per axis, changed by at most `RATE_STEP` per
nudge. A background task (`_end_nudge`) sends the stop, which `halt()` cancels.

Decisions that look odd and are deliberate:

- No stop and no repeat is sent for pan and tilt while going by position: the
  camera ends such a move itself, and either would cut it short. A face lost does not stop it.
- A scale learned from the picture is not used by position: a person who moves
  during a move is taken for the camera, and a scale gone wrong makes steps too
  small to correct it.
- `COUNTS_PER_SIDE` depends on the zoom alone. Counts per face height would
  depend on how far away and how big the person is as well.
- The zoom is not sent to a position: VISCA zoom direct has no speed and jumps.
  It runs at a speed (`ByPosition.zoom`) until the reported position is there,
  slower at the end, and is told again every `ZOOM_REFRESH`, stops included, as
  a lost stop would leave it running.
- The speeds of a move are chosen for all three to end together, from `PAN_RATE`
  and `ZOOM_RATE`. Pan and tilt must not be there before a zoom out, as the place
  they go to is in the picture only after it; where their lowest speed is too
  fast for that they start later (`_release`). A zoom in that takes less time
  than they do starts later (`zoom_held`).
- The target follows the picture during a move: the zoom's on every step, which
  costs no command, that of pan and tilt once `REAIM` of the dead zone off. A
  model error is gone by the end that way instead of being corrected after the
  camera has stopped, which looks like a hiccup. A zoom under way never
  turns around, and one only begins during a move when the size is off by
  `REZOOM`, as a turning head would make it start and stop all the time.
- `ZOOM_MAX` is the end of digital zoom. A camera with that off ends sooner,
  which two zooms in a row that do not begin tell; one may be a lost packet.
- By time, nothing waits for the picture to say stop: it shows a move and its
  stop late, and near the tele end a zoom stopped that way swung around the
  goal for ever.
- A Sony packet waits until `PACKET_GAP` after the one before (in `_send_raw`),
  and the stop of a nudge is sent twice (`STOP_AGAIN`): a stop that followed
  another packet closer than that did not take effect. Between nudges the
  camera is told to stand still every `REFRESH`.
- The distance is measured in shorter sides of the frame
  (`Detection.aspect`), so the dead zone is a circle in pixels for any frame
  shape. The same setting is the tolerance of the zoom, on ln of the size ratio.
- No face, or a detection older than `STALE` (1 s), starts nothing new.
- `max_zoom` -1 means zoom off: the camera's zoom is left alone.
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
`operator`. The page is fed over the socket alone, so it sends `keepalive` every
4 minutes; the check renews the session and keeps the issuer's idle time from
ending a page that is only watched. `keepalive` takes no role, as a viewer's
session needs it too.

## Tests

From the repository root, in a venv with `pip install -r requirements.txt`:

``` bash
python -m unittest discover -s tests
```

`test_follow.py` is pure; `test_app.py`, `test_app_follow.py` and
`test_feedback.py` use a local UDP socket as the camera; `test_auth.py` starts `tests/issuer.py`, a fake OIDC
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

The app's own log is the record of what was sent: the last 25000 commands sent, newest last, each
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
