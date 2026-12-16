"""Automatic framing: a PTZ camera that follows the faces of a face-detect
event stream (Server-Sent Events, GET /events).

Nothing here touches the camera or Flask. Tracker turns detections into drive
decisions; read_events turns the stream into detections. app.py joins them.
"""
import json
import math
import time

# Shot sizes by field size. Each is the height of a face box as a fraction of
# the picture height, where the eye line sits from the top of the picture, and
# where the middle of the face sits from the left of the picture.
# The face box of the detector spans roughly brow to chin, so the figures are
# approximations of the usual framings and meant to be tuned on the camera.
SHOTS = {
    'head_shot':                ('Head shot / Close-up',                            0.80, 0.40, 0.50),
    'head_and_shoulders':       ('Head and shoulders',                              0.60, 0.40, 0.50),
    'medium_close_shot':        ('Medium close shot',                               0.45, 0.35, 0.50),
    'medium_close_shot_left':   ('Medium close shot - left - \u2b05\ufe0e',         0.45, 0.35, 0.25),
    'medium_close_shot_right':  ('Medium close shot - right - \u2b95',              0.45, 0.35, 0.75),
    'waist_shot':               ('Waist shot',                                      0.25, 0.25, 0.50),
    'waist_shot_left':          ('Waist shot - left - \u2b05\ufe0e',                0.25, 0.25, 0.25),
    'waist_shot_right':         ('Waist shot - right - \u2b95',                     0.25, 0.25, 0.75),
    'knee_shot':                ('Knee shot / Cowboy shot',                         0.15, 0.20, 0.50),
    'knee_shot_left':           ('Knee shot / Cowboy shot - left - \u2b05\ufe0e',   0.15, 0.20, 0.25),
    'knee_shot_right':          ('Knee shot / Cowboy shot - right - \u2b95',        0.15, 0.20, 0.75),
    'medium_long_shot':         ('Medium Long Shot',                                0.10, 0.15, 0.50),
    'long':                     ('Long shot / Wide shot',                           0.08, 0.25, 0.50),
}
MODES = {'biggest': 'Biggest face', 'all': 'All faces'}

# Where the eyes sit inside a face box, from its top, when a face has no landmarks.
EYE_IN_BOX = 0.38
# A new face takes over from the followed one only when this much bigger.
SWITCH_RATIO = 1.3
# Share of the picture all faces have to fit into when following all of them.
FIT = 0.85
# Weight of the newest detection in the smoothed target.
SMOOTHING = 0.4
# Share of the dead zone's radius an axis has to be off by to be driven while
# the camera moves towards the goal.
AXIS_SHARE = 0.25
# Position error, as a share of the picture's shorter side, at which the full maximum speed
# is used; below it the speed falls in proportion, so the camera eases in.
PAN_FULL_SPEED_AT = 0.25
ZOOM_FULL_SPEED_AT = 0.7
# Seconds from a command to its effect showing in the error, besides the
# detector's own latency: smoothing, the stream and the camera's reaction.
LAG = 0.8
# Weight of the newest sample in the measured closing rate of an error.
CLOSING_SMOOTHING = 0.3
# The highest an early stop may end a move, as a share of the dead zone. A
# move ends below the error that starts one, or it would end where it can
# start again at once, and the axis would stop and restart over and over.
STOP_BELOW = 0.9
# A detection older than this, in seconds, no longer counts as a face seen.
STALE = 1.0


class Settings:
    """Operator settings with their bounds. update() takes a dict of any of
    them and raises ValueError, changing nothing, when one is not allowed."""

    FIELDS = {
        # The slowest the camera goes by default: it is not meant to move
        # while it is live, so more speed is a deliberate choice.
        'max_pan':        (int, 1, 24, 1),
        'max_tilt':       (int, 1, 20, 1),
        'max_zoom':       (int, -1, 7, 1),  # -1: zoom off
        'delay':          (float, 0.0, 10.0, 1.0),
        'dead_zone':      (float, 1.0, 30.0, 5.0),
        'min_confidence': (float, 0.1, 1.0, 0.6),
    }

    def __init__(self):
        self.mode = 'biggest'
        self.shot = 'waist_shot'
        for name, (_, _, _, default) in self.FIELDS.items():
            setattr(self, name, default)

    def update(self, data):
        changes = {}
        if 'mode' in data:
            if data['mode'] not in MODES:
                raise ValueError(f"mode must be one of {', '.join(MODES)}")
            changes['mode'] = data['mode']
        if 'shot' in data:
            if data['shot'] not in SHOTS:
                raise ValueError(f"shot must be one of {', '.join(SHOTS)}")
            changes['shot'] = data['shot']
        for name, (kind, low, high, _) in self.FIELDS.items():
            if name not in data:
                continue
            value = data[name]
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError(f"{name} must be a number")
            try:
                value = float(value)
            except ValueError:
                raise ValueError(f"{name} must be a number")
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{name} must be between {low:g} and {high:g}")
            changes[name] = kind(round(value)) if kind is int else value
        for name, value in changes.items():
            setattr(self, name, value)

    def as_dict(self):
        out = {'mode': self.mode, 'shot': self.shot}
        out.update({name: getattr(self, name) for name in self.FIELDS})
        return out


class Face:
    """One face in fractions of the picture: centre x, eye line y, box size."""

    def __init__(self, ident, confidence, cx, cy, eye_y, w, h):
        self.id, self.confidence = ident, confidence
        self.cx, self.cy, self.eye_y, self.w, self.h = cx, cy, eye_y, w, h

    @property
    def left(self):
        return self.cx - self.w / 2

    @property
    def right(self):
        return self.cx + self.w / 2

    @property
    def top(self):
        return self.cy - self.h / 2

    @property
    def bottom(self):
        return self.cy + self.h / 2


class Detection:
    """aspect is the frame's width over its height; a square frame by default."""

    def __init__(self, faces, latency_ms, received, aspect=1.0):
        self.faces, self.latency_ms, self.received, self.aspect = faces, latency_ms, received, aspect


def number(value):
    """value as a float; ValueError for NaN and infinity, which would steer the
    camera as if they were real positions."""
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{value!r} is not a finite number")
    return out


def parse_detection(data, received):
    """The faces event of the stream as a Detection. Raises ValueError for
    anything that is not version 1 or holds a number that is not finite."""
    if data.get('version') != 1:
        raise ValueError(f"unsupported stream version {data.get('version')!r}")
    width, height = number(data['width']), number(data['height'])
    if width <= 0 or height <= 0:
        raise ValueError("picture size is not positive")
    aspect = width / height
    if not 1e-6 < aspect < 1e6:
        raise ValueError("picture shape is out of range")
    faces = []
    for f in data['faces']:
        box = f['box']
        w, h = number(box['width']) / width, number(box['height']) / height
        if w <= 0 or h <= 0:
            continue
        x, y = number(box['x']) / width, number(box['y']) / height
        marks = f.get('landmarks') or {}
        if 'rightEye' in marks and 'leftEye' in marks:
            eye_y = (number(marks['rightEye']['y']) + number(marks['leftEye']['y'])) / 2 / height
        else:
            eye_y = y + EYE_IN_BOX * h
        faces.append(Face(f.get('id'), number(f['confidence']), x + w / 2, y + h / 2, eye_y, w, h))
    latency = data.get('latencyMs')
    if latency is not None:
        latency = number(latency)
        if latency < 0:
            raise ValueError("latency is negative")
    return Detection(faces, latency, received, aspect)


def read_events(lines):
    """Yields (event, data) for every event of a Server-Sent Events stream
    given as decoded lines. Comment lines are skipped; the lines of one data
    field are joined with a line feed."""
    event, data = 'message', []
    for line in lines:
        if line is None:
            continue
        if line == '':
            if data:
                yield event, '\n'.join(data)
            event, data = 'message', []
        elif line.startswith(':'):
            continue
        else:
            name, _, value = line.partition(':')
            value = value[1:] if value.startswith(' ') else value
            if name == 'event':
                event = value
            elif name == 'data':
                data.append(value)


class Drive:
    """What the camera should do now: directions are -1, 0 or 1 in picture
    terms (pan right and tilt down are positive, tele is positive)."""

    def __init__(self, pan=0, tilt=0, zoom=0, pan_speed=1, tilt_speed=1, zoom_speed=0):
        self.pan, self.tilt, self.zoom = pan, tilt, zoom
        self.pan_speed = pan_speed if pan else 1
        self.tilt_speed = tilt_speed if tilt else 1
        self.zoom_speed = zoom_speed if zoom else 0

    def key(self):
        return (self.pan, self.tilt, self.zoom, self.pan_speed, self.tilt_speed, self.zoom_speed)

    def idle(self):
        return not (self.pan or self.tilt or self.zoom)


class Axis:
    """Starts moving only once an error has stayed above the dead zone for the
    delay, and keeps moving until it is inside half of it, so a camera that
    settles does not twitch and a face that steps aside is not chased."""

    def __init__(self):
        self.since = None
        self.moving = False
        self.last = None      # (error size, time) of the previous update while moving
        self.closing = 0.0    # smoothed rate at which the error shrinks, per second

    def reset(self):
        self.since, self.moving, self.last, self.closing = None, False, None, 0.0

    def update(self, error, tolerance, delay, now, lag=0.0):
        """lag is the seconds between the camera moving and the error showing
        it. A camera that is closing in is already that far ahead of what the
        error says, so the stop comes early by the distance it covers in that
        time, never so early that the move ends where it began."""
        size = abs(error)
        if self.moving:
            if self.last is not None and now > self.last[1]:
                rate = (self.last[0] - size) / (now - self.last[1])
                self.closing += CLOSING_SMOOTHING * (rate - self.closing)
            self.last = (size, now)
            if size < min(tolerance / 2 + max(0.0, self.closing) * lag, tolerance * STOP_BELOW):
                self.reset()
        elif size > tolerance:
            if self.since is None:
                self.since = now
            if now - self.since >= delay:
                self.moving = True
                self.last, self.closing = (size, now), 0.0
        else:
            self.since = None
        return self.moving

    def waiting(self, delay, now):
        return None if self.since is None or self.moving else max(0.0, delay - (now - self.since))


class Tracker:
    """observe() takes detections as they arrive, step() answers what the
    camera should do at this moment. Neither sends anything."""

    def __init__(self, settings):
        self.s = settings
        self.place, self.zoom = Axis(), Axis()    # place: pan and tilt together
        self.aspect = 1.0
        self.followed = None
        self.seen = None      # smoothed (x, eye_y, ln size factor) and its time
        self.faces = []
        self.latency_ms = None
        self.received = None
        self.chosen = ()

    def reset(self):
        for axis in (self.place, self.zoom):
            axis.reset()
        self.followed, self.seen, self.faces, self.chosen = None, None, [], ()

    def _choose(self, faces):
        if self.s.mode == 'all':
            return faces
        biggest = max(faces, key=lambda f: f.h)
        current = next((f for f in faces if f.id is not None and f.id == self.followed), None)
        if current is not None and biggest.h <= current.h * SWITCH_RATIO:
            return [current]
        self.followed = biggest.id
        return [biggest]

    def observe(self, detection):
        self.latency_ms = detection.latency_ms
        self.received = detection.received
        self.faces = detection.faces
        self.aspect = detection.aspect
        faces = [f for f in detection.faces if f.confidence >= self.s.min_confidence]
        if not faces:
            self.chosen = ()
            self.seen = None
            return
        chosen = self._choose(faces)
        self.chosen = tuple(id(f) for f in chosen)
        _, want_h, eye_line, goal_x = SHOTS[self.s.shot]
        x = (min(f.left for f in chosen) + max(f.right for f in chosen)) / 2
        eye_y = sum(f.eye_y for f in chosen) / len(chosen)
        factor = want_h / (sum(f.h for f in chosen) / len(chosen))
        if len(chosen) > 1:
            # Pan puts the middle of the group on the shot's position and tilt
            # puts the average eye line on the shot's eye line, so the zoom is
            # bounded by the room on each side of that point.
            margin = (1 - FIT) / 2
            left = x - min(f.left for f in chosen)
            right = max(f.right for f in chosen) - x
            above = eye_y - min(f.top for f in chosen)
            below = max(f.bottom for f in chosen) - eye_y
            factor = min(factor, (goal_x - margin) / max(left, 1e-6), (1 - margin - goal_x) / max(right, 1e-6),
                         (eye_line - margin) / max(above, 1e-6),
                         (1 - margin - eye_line) / max(below, 1e-6))
        size = math.log(factor)
        if self.seen is None:
            self.seen = (x, eye_y, size)
        else:
            a = SMOOTHING
            px, py, pz = self.seen
            self.seen = (px + a * (x - px), py + a * (eye_y - py), pz + a * (size - pz))

    def goal(self):
        _, height, eye_line, x = SHOTS[self.s.shot]
        return {'x': x, 'y': eye_line, 'h': height}

    def step(self, now):
        """Returns (Drive, state, wait): state is no_face, waiting, moving or
        in_position, and wait the seconds left before a pending move starts."""
        s = self.s
        if self.seen is None or self.received is None or now - self.received > STALE:
            self.place.reset(), self.zoom.reset()
            return Drive(), 'no_face', None
        x, eye_y, size = self.seen
        goal = self.goal()
        ex = x - goal['x']
        ey = eye_y - goal['y']
        # The dead zone is a circle around the goal with a radius of a share of
        # the shorter side of the picture, so it is as wide in pixels on every
        # side whatever the frame's shape: errors are measured in shorter sides.
        ux, uy = ex * max(self.aspect, 1.0), ey * max(1.0 / self.aspect, 1.0)
        distance = math.hypot(ux, uy)
        # The same setting is the size error left alone: ln of the size ratio
        # is close to the share a face is too big or too small by.
        tolerance = s.dead_zone / 100
        lag = LAG + (self.latency_ms or 0) / 1000
        # The wait keeps a camera at rest from chasing a face that steps
        # aside. With an axis already moving the camera follows, and the
        # others do not wait again: zooming shifts the picture, and a pan
        # that waited a second each time would only nudge in between.
        delay = 0.0 if any(a.moving for a in (self.place, self.zoom)) else s.delay
        moving = self.place.update(distance, tolerance, delay, now, lag)
        # Outside the circle both axes work towards it, but an axis that is
        # already close in leaves its error alone instead of nudging at speed 1.
        pan = moving and abs(ux) > tolerance * AXIS_SHARE
        tilt = moving and abs(uy) > tolerance * AXIS_SHARE
        if s.max_zoom < 0:
            self.zoom.reset()
            zoom = False
        else:
            zoom = self.zoom.update(size, tolerance, delay, now, lag)

        def speed(error, top, full):
            return max(1, math.ceil(top * min(1.0, abs(error) / full)))

        drive = Drive()
        if pan:
            drive.pan = 1 if ex > 0 else -1
            drive.pan_speed = min(s.max_pan, speed(ux, s.max_pan, PAN_FULL_SPEED_AT))
        if tilt:
            drive.tilt = 1 if ey > 0 else -1
            drive.tilt_speed = min(s.max_tilt, speed(uy, s.max_tilt, PAN_FULL_SPEED_AT))
        if zoom:
            drive.zoom = 1 if size > 0 else -1
            drive.zoom_speed = min(s.max_zoom, speed(size, s.max_zoom, ZOOM_FULL_SPEED_AT))
        drive = Drive(drive.pan, drive.tilt, drive.zoom, drive.pan_speed, drive.tilt_speed, drive.zoom_speed)
        if pan or tilt or zoom:
            return drive, 'moving', None
        waits = [w for w in (a.waiting(s.delay, now) for a in (self.place, self.zoom)) if w is not None]
        if waits:
            return drive, 'waiting', min(waits)
        return drive, 'in_position', None

    def view(self):
        """What the page draws: faces and the followed ones, in picture fractions."""
        return {
            'faces': [{'id': f.id, 'x': f.left, 'y': f.top, 'w': f.w, 'h': f.h, 'eye_y': f.eye_y,
                       'confidence': f.confidence, 'followed': id(f) in self.chosen}
                      for f in self.faces],
            'seen': None if self.seen is None else {'x': self.seen[0], 'y': self.seen[1], 'size': self.seen[2]},
            'goal': self.goal(),
            'aspect': self.aspect,
            'latency_ms': self.latency_ms,
        }


def stream_events(url, key, should_stop, on_detection, on_status, get, sleep=time.sleep, clock=time.monotonic):
    """Reads the event stream at url until should_stop() says so, handing every
    faces event to on_detection(Detection) and the connection's state to
    on_status(state, detail). Reconnects with a growing pause; get is
    requests.get, so a test can bring its own."""
    headers = {'Accept': 'text/event-stream'}
    if key:
        headers['Authorization'] = f'Bearer {key}'
    pause = 1.0
    while not should_stop():
        on_status('connecting', '')
        try:
            with get(url, headers=headers, stream=True, timeout=(5, 25)) as response:
                if response.status_code != 200:
                    raise OSError(f"HTTP {response.status_code}" + (" (key refused)" if response.status_code == 401 else ""))
                on_status('connected', '')
                pause = 1.0

                def lines():
                    # Checked on every line, keepalive comments included, as a
                    # stream that only sends those never yields an event.
                    for line in response.iter_lines(decode_unicode=True):
                        if should_stop():
                            return
                        yield line

                unreadable = False
                for event, data in read_events(lines()):
                    if event != 'faces':
                        continue
                    try:
                        on_detection(parse_detection(json.loads(data), clock()))
                    except (ValueError, KeyError, TypeError) as e:
                        unreadable = True
                        on_status('error', f"unreadable event: {e}")
                    else:
                        if unreadable:
                            on_status('connected', '')
                            unreadable = False
                if should_stop():
                    return
            detail = 'stream ended'
        except Exception as e:
            detail = str(e) or type(e).__name__
        if should_stop():
            return
        on_status('error', detail)
        sleep(pause)
        pause = min(pause * 2, 5.0)
