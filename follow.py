"""Automatic framing: a PTZ camera that follows the faces of a face-detect
event stream (Server-Sent Events, GET /events).

Nothing here touches the camera or Flask. Tracker turns detections into drive
decisions; read_events turns the stream into detections. app.py joins them.
"""
import json
import logging
import math
import time

log = logging.getLogger('follow')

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
# Share of the dead zone's radius an axis has to be off by to be nudged while
# the other one is.
AXIS_SHARE = 0.25
# Position error, as a share of the picture's shorter side, at which the full maximum speed
# is used; below it the speed falls in proportion, so the camera eases in.
PAN_FULL_SPEED_AT = 0.25
# Share of the picture kept free on every side of the face box when a zoom in
# is sized: it carries a face away from the middle.
EDGE_MARGIN = 0.05
# A detection older than this, in seconds, no longer counts as a face seen.
STALE = 1.0

# The lens of a Sony 30x camera, for going by the position it reports: zoom
# position and magnification, from Sony's table, and measured up to 4. In
# between, the ln of the magnification is interpolated.
LENS = ((0x0000, 1.0), (4500, 1.7), (7500, 2.8), (0x2628, 4.0), (0x3A0A, 15.0), (0x4000, 30.0))
# Digital zoom goes on from the end of the lens up to this position.
ZOOM_MAX = 0x7AC0
# Pan or tilt counts the shorter side of the picture spans at magnification 1,
# measured on the camera; at magnification m it spans this over m.
COUNTS_PER_SIDE = 2150
# Counts per second the camera pans and tilts at speed 0, were there one, and
# more with every unit; and zooms with every unit of the camera's own zoom
# speed, whose 0 is as fast as its 1. Measured on the camera at every zoom, and
# only used to have all three end together.
PAN_RATE, PAN_RATE_STEP = 30, 25
ZOOM_RATE = 260
# Seconds before the end of a zoom from which it slows down.
ZOOM_EASE = 0.5
# Seconds the picture trails the reported position by, besides the detector's latency.
PICTURE_LAG = 0.3
# Seconds after the camera has stopped before the picture is believed to stand still.
SETTLE = 0.8
# The camera has arrived within this many counts of its target, or stands
# still when the position changed by less over STILL_FOR seconds; a move is
# given START seconds to begin.
ARRIVED = 4
ZOOM_ARRIVED = 25
STILL_FOR = 0.5
START = 1.0
# The target of pan and tilt follows the picture during a move once it is this
# share of the dead zone off, and at most once in REAIM_EVERY seconds.
REAIM = 0.75
REAIM_EVERY = 1.0
# A zoom begins during a move only for a size this far off, in ln: a head that
# turns changes its size a little all the time, and a zoom that answers to that
# while the camera follows a walking person never comes to rest.
REZOOM = 0.15
# The least a zoom in step enlarges the picture by, room or not: a face that
# is on its mark near an edge still has to be zoomed in on.
MIN_ZOOM_FACTOR = 1.05
# The camera's position is read this old at the most, in seconds.
POSITION_STALE = 1.0

# Without a position the camera is nudged: it pans and tilts, or zooms, for a
# time, stops, and the picture is judged NUDGE_SETTLE seconds later. A move
# that waited for the picture to say stop would go past the goal, as the
# picture shows the move and its stop late.
NUDGE_SETTLE = 0.7
MIN_NUDGE = 0.05
MAX_NUDGE = 4.0
# A nudge not judged this many seconds after, for want of a face, is forgotten.
NUDGE_FORGOTTEN = 3.0
# Share of the distance to the goal a nudge is timed for.
NUDGE_GAIN = 0.85
# How far one unit of speed moves the picture per second, in shorter sides, or
# ln of the size for a zoom: the first guess, high so that the first nudge
# falls short, and the bounds. One nudge changes the guess by RATE_STEP at the
# most, as the face may have moved too.
RATE_FIRST = {'pan': 0.7, 'tilt': 0.7, 'zoom': 0.1}
RATE_MIN = 0.01
RATE_MAX = 3.0
RATE_STEP = 4.0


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
        self.use_position = True   # go by the position the camera reports, where it does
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
        if 'use_position' in data:
            if not isinstance(data['use_position'], bool):
                raise ValueError("use_position must be true or false")
            changes['use_position'] = data['use_position']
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
        out = {'mode': self.mode, 'shot': self.shot, 'use_position': self.use_position}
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


def speed(error, top, full):
    """A speed unit of at most top, in proportion to the error up to full, so
    the camera eases in."""
    return max(1, math.ceil(top * min(1.0, abs(error) / full)))


class Drive:
    """What the camera should do now: go to a position, be nudged, or, when
    idle, nothing. Zoom speeds count from 1."""

    def __init__(self, to=None, pan_speed=1, tilt_speed=1, nudge=None):
        # (pan, tilt) position to go to, in the camera's units.
        self.to = to
        self.pan_speed, self.tilt_speed = pan_speed, tilt_speed
        # (direction, speed) the zoom runs at until told otherwise.
        self.zoom = (0, 0)
        # {'pan', 'tilt' or 'zoom': (direction, speed, seconds)}, direction 1
        # or -1 in picture terms: right, down and tele are positive.
        self.nudge = nudge or {}

    def idle(self):
        return self.to is None and not self.nudge


def ln_magnification(zoom):
    """ln of the magnification at a zoom position."""
    if zoom > LENS[-1][0]:
        # Digital zoom crops the picture in proportion to 0x8000 - position.
        return math.log(LENS[-1][1] * 0x4000 / (0x8000 - min(zoom, ZOOM_MAX)))
    for (low, m0), (high, m1) in zip(LENS, LENS[1:]):
        if zoom <= high:
            share = max(0.0, (zoom - low) / (high - low))
            return math.log(m0) + share * math.log(m1 / m0)


def zoom_position(ln_m):
    """The zoom position with this ln of the magnification, kept to the camera's range."""
    low, high = 0, ZOOM_MAX
    while low < high:
        middle = (low + high) // 2
        if ln_magnification(middle) < ln_m:
            low = middle + 1
        else:
            high = middle
    return low


def room_for(extent):
    """The largest factor a zoom about the middle of the frame can make a box
    (left, top, right, bottom, in fractions of the picture) bigger by and keep
    it inside, less EDGE_MARGIN."""
    return min((0.5 - EDGE_MARGIN) / max(abs(edge - 0.5), 1e-6) for edge in extent)


class View:
    """What the picture says at one moment: x and y are how far the face is
    from the middle, goal_x and goal_y how far it should be, all in shorter
    sides of the picture, so they are alike in pixels for any frame shape.
    size is ln of the factor the face has to grow by, scale the ln of its
    height, extent the box around it, at when the detector got the picture."""

    def __init__(self, x, y, goal_x, goal_y, size, scale, extent, at):
        self.x, self.y, self.goal_x, self.goal_y = x, y, goal_x, goal_y
        self.size, self.scale, self.extent, self.at = size, scale, extent, at
        self.pan, self.tilt = x - goal_x, y - goal_y      # the errors
        self.distance = math.hypot(self.pan, self.tilt)


class ByPosition:
    """Drives a camera that reports its position. The lens says how many
    counts the picture spans at a zoom, so one look at the picture gives the
    pan, tilt and zoom to go to, and the camera goes to all three at once. It
    ends pan and tilt itself; the zoom runs at a speed and is stopped here, as
    a zoom sent to a position jumps there. The target follows the picture until
    the end, so that nothing is left to correct once the camera stands still.
    Positions count up to the right and upwards."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.since = None      # when the error left the dead zone
        self.trail = []        # (time, position) as reported, as far back as the picture trails
        self.going = {}        # axis: direction of the move under way, as in Drive.nudge
        self.speeds = {}       # axis: its speed
        self.held = None       # its pan and tilt, not sent yet
        self.limit = 0         # 1 or -1 when the shot takes more tele or wide than there is
        self.zoom_held = False # whether its zoom has not begun yet
        self.target = None     # the position gone to, None at rest
        self.sent = None       # when pan and tilt last got a new one
        self.begun = 0.0       # when the move began
        self.start = None      # the position it began at
        self.zoom_way = 0      # the direction of its zoom, 0 for none
        self.rested = None     # when the camera was last seen to arrive
        self.top = ZOOM_MAX    # the furthest the zoom goes
        self.stuck = 0         # zoom moves in a row that did not begin

    def pause(self):
        """The face is gone: a move goes on, a wait starts again."""
        self.since, self.limit = None, 0

    def note(self, now, position):
        """Takes the camera's position, on every step, face or not."""
        if self.trail and position['at'] - self.trail[-1][0] > POSITION_STALE:
            self.trail = []    # where it was before a gap says nothing about now
        if not self.trail or position['at'] > self.trail[-1][0]:
            self.trail.append((position['at'], position))
        while now - self.trail[0][0] > 5.0:
            self.trail.pop(0)
        for axis, direction in list(self.going.items()):
            left = (self.target[axis] - position[axis]) * (-direction if axis == 'tilt' else direction)
            if left <= (ZOOM_ARRIVED if axis == 'zoom' else ARRIVED):
                del self.going[axis]
                log.info("%s there after %.1f s at %d", axis, now - self.begun, position[axis])
        if self.target is not None and self._stopped(now, position):
            self._check_top(position)
            self.target, self.rested, self.going, self.held = None, now, {}, None

    def zoom(self, position):
        """The (direction, speed) the zoom should run at now, slower at the end."""
        if 'zoom' not in self.going:
            return 0, 0
        pan_tilt, zoom = self._left(position)
        self.zoom_held = self.zoom_held and pan_tilt > zoom
        if self.zoom_held:
            return 0, 0
        left = abs(self.target['zoom'] - position['zoom'])
        return self.going['zoom'], min(self.speeds['zoom'], 1 + math.ceil(left / (ZOOM_RATE * ZOOM_EASE)))

    def _left(self, position):
        """The seconds pan and tilt still take, and the zoom."""
        way = {k: abs(self.target[k] - position[k]) for k in self.speeds}
        return (max(way[k] / (PAN_RATE + PAN_RATE_STEP * self.speeds[k]) for k in ('pan', 'tilt')),
                way['zoom'] / (ZOOM_RATE * max(1, self.speeds['zoom'] - 1)))

    def _stopped(self, now, position):
        if not self.going:
            return True
        if now - self.sent < START:
            return False
        recent = [p for t, p in self.trail if now - t <= STILL_FOR]
        # A camera that stops answering for a moment has not stopped moving.
        still = len(recent) > 2 and all(max(p[k] for p in recent) - min(p[k] for p in recent) < near
                    for k, near in (('pan', ARRIVED), ('tilt', ARRIVED), ('zoom', ZOOM_ARRIVED)))
        if still and self.zoom_held:
            # Pan or tilt is at its end: the zoom has waited for nothing.
            self.zoom_held, self.sent = False, now
            return False
        return still

    def _check_top(self, position):
        """A camera whose digital zoom is off ends sooner than ZOOM_MAX: two
        zooms in a row that do not begin say so, as one may be a lost packet."""
        if self.target['zoom'] <= self.start['zoom'] + ZOOM_ARRIVED:
            return
        if position['zoom'] - self.start['zoom'] > ZOOM_ARRIVED:
            self.stuck = 0
            return
        self.stuck += 1
        if self.stuck >= 2:
            self.top = position['zoom']
            log.info("the zoom goes no further than %d", self.top)

    def _aim(self, view, seen, zooming):
        """The position that puts the face on its mark, given the position the
        picture was taken at. Pan and tilt are those for the end of the zoom,
        the zoom itself goes only as far as there is room for the face."""
        ln_m = ln_after = ln_magnification(seen['zoom'])
        zoom = seen['zoom']
        if zooming:
            most = math.log(max(room_for(view.extent), MIN_ZOOM_FACTOR))
            zoom = min(zoom_position(ln_m + min(view.size, most)), self.top)
            ln_after = ln_magnification(min(zoom_position(ln_m + view.size), self.top))
        side, side_after = COUNTS_PER_SIDE / math.exp(ln_m), COUNTS_PER_SIDE / math.exp(ln_after)
        return {'pan': round(seen['pan'] + view.x * side - view.goal_x * side_after),
                'tilt': round(seen['tilt'] - view.y * side + view.goal_y * side_after),
                'zoom': zoom}

    def step(self, now, view, position, s):
        """Returns (Drive, state, wait), as Tracker.step does."""
        tolerance = s.dead_zone / 100
        at = view.at - PICTURE_LAG
        seen = next((p for t, p in reversed(self.trail) if t <= at), self.trail[0][1])
        wrong = s.max_zoom >= 0 and abs(view.size) > tolerance
        self.limit = 1 if wrong and view.size > 0 and position['zoom'] >= self.top - ZOOM_ARRIVED else \
            -1 if wrong and view.size < 0 and position['zoom'] <= ZOOM_ARRIVED else 0
        if self.target is not None:
            # What is left to zoom from where the camera is now.
            rest = view.size + ln_magnification(seen['zoom']) - ln_magnification(position['zoom'])
            rezoom = abs(rest) > max(REZOOM, tolerance) and s.max_zoom >= 0 and not self.limit
            if rezoom and 'zoom' not in self.going:
                self.zoom_way = 1 if rest > 0 else -1
            zooming = self.zoom_way != 0
            aim = self._aim(view, seen, zooming)
            after = ln_magnification(aim['zoom'])
            if zooming:
                # A zoom under way only goes on the way it began: its end is
                # as near as the picture can tell by the time it gets there.
                self.target['zoom'] = aim['zoom']
                left = (after - ln_magnification(position['zoom'])) * self.zoom_way
                if rezoom and 'zoom' not in self.going and left > REAIM * tolerance:
                    self.going['zoom'] = self.zoom_way
            off = math.hypot(aim['pan'] - self.target['pan'], aim['tilt'] - self.target['tilt'])
            if now - self.sent >= REAIM_EVERY and off > REAIM * tolerance * COUNTS_PER_SIDE / math.exp(after):
                self._go(now, aim, view, seen, position, s)
            return self._release(position), 'moving', None
        if self.rested is not None and now - self.rested < SETTLE:
            return Drive(), 'moving', None
        zooming = wrong and not self.limit
        if view.distance <= tolerance and not zooming:
            self.since = None
            return Drive(), 'in_position', None
        if self.since is None:
            self.since = now
        if now - self.since < s.delay:
            return Drive(), 'waiting', s.delay - (now - self.since)
        aim = self._aim(view, seen, zooming)
        self.begun, self.start = now, position
        self.zoom_way = (1 if view.size > 0 else -1) if zooming else 0
        # A zoom in may wait for pan and tilt, which gives it room. Zooming out
        # they wait for it, as the place they go to is in the picture only then.
        self.zoom_held = self.zoom_way == 1
        self._go(now, aim, view, seen, position, s)
        return self._release(position), 'moving', None

    def _go(self, now, aim, view, seen, position, s):
        ln_m = ln_magnification(seen['zoom'])
        side = COUNTS_PER_SIDE / math.exp(ln_m)
        way = {k: abs(aim[k] - position[k]) for k in ('pan', 'tilt')}
        tops = {'pan': s.max_pan, 'tilt': s.max_tilt}
        # All the zoom there is to do, even if there is no room for it yet.
        zoom_way = abs(zoom_position(ln_m + view.size) - position['zoom']) if self.zoom_way else 0
        # All three take as long as the slowest, so that they end together.
        takes = max([zoom_way / (ZOOM_RATE * max(1, s.max_zoom)), 0.1]
                    + [way[k] / (PAN_RATE + PAN_RATE_STEP * speed(way[k] / side, tops[k], PAN_FULL_SPEED_AT))
                       for k in way])
        self.speeds = {k: max(1, min(tops[k], round((way[k] / takes - PAN_RATE) / PAN_RATE_STEP))) for k in way}
        self.speeds['zoom'] = 1 + min(max(s.max_zoom, 0), math.ceil(zoom_way / (ZOOM_RATE * takes) - 1e-6))
        log.info("go: pan %d to %d, tilt %d to %d, zoom %d to %d at speed %d/%d/%d; off by %.3f/%.3f, size %.3f",
                 position['pan'], aim['pan'], position['tilt'], aim['tilt'], position['zoom'], aim['zoom'],
                 self.speeds['pan'], self.speeds['tilt'], self.speeds['zoom'], view.pan, view.tilt, view.size)
        self.target, self.sent, self.since = aim, now, None
        # Counts go up upwards, directions downwards.
        for axis in ('pan', 'tilt'):
            self.going.pop(axis, None)
            if way[axis] > ARRIVED:
                self.going[axis] = 1 if (aim[axis] > position[axis]) == (axis == 'pan') else -1
        if (aim['zoom'] - position['zoom']) * self.zoom_way > ZOOM_ARRIVED:
            self.going['zoom'] = self.zoom_way
        self.held = Drive(to=(aim['pan'], aim['tilt']), pan_speed=self.speeds['pan'], tilt_speed=self.speeds['tilt'])

    def _release(self, position):
        """The pan and tilt of a move, once it is time for them."""
        pan_tilt, zoom = self._left(position)
        if self.held is None or self.going.get('zoom') == -1 and zoom > pan_tilt:
            return Drive()
        drive, self.held = self.held, None
        return drive


class ByTime:
    """The backup for a camera that does not say where it is. One nudge at a
    time, of pan and tilt or of the zoom, timed by how fast the last ones
    moved the picture. A zoom out goes first, as it brings the face towards
    the middle, then takes turns with pan and tilt, as the camera may be at
    its widest; a zoom in goes last."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.since = None      # when the error left the dead zone
        self.until = None      # when the picture is believed again
        self.nudge = {}        # axis: (error before, speed * seconds) of the nudge being settled
        self.going = {}        # axis: direction of the nudge being settled
        self.scale = None      # ln of the face's height before it
        self.zoomed = False    # the last nudge was one of the zoom
        self.rate = dict(RATE_FIRST)

    def pause(self):
        """The face is gone: a wait starts again. A nudge ends itself and is
        judged when the face is back: the detector drops one for a frame now
        and then."""
        self.since = None

    def _learn(self, errors, scale):
        for axis, (before, run) in self.nudge.items():
            went = (before - errors[axis]) * (1 if before > 0 else -1)
            old = self.rate[axis]
            rate = min(max(went / run, old / RATE_STEP), old * RATE_STEP, RATE_MAX)
            # That slow means at the end of the range, which says nothing about the speed.
            self.rate[axis] = rate if rate >= RATE_MIN else RATE_FIRST[axis]
            log.info("nudge: %s went %.3f of %.3f, rate %.3f to %.3f", axis, went, abs(before), old, self.rate[axis])
        if 'zoom' in self.nudge:
            # What the picture shows spans less or more of the world now.
            for axis in ('pan', 'tilt'):
                self.rate[axis] = min(max(self.rate[axis] * math.exp(scale - self.scale), RATE_MIN), RATE_MAX)

    def step(self, now, view, s):
        """Returns (Drive, state, wait), as Tracker.step does."""
        tolerance = s.dead_zone / 100
        errors = {'pan': view.pan, 'tilt': view.tilt, 'zoom': view.size}
        if self.until is not None:
            if now < self.until:
                return Drive(), 'moving', None
            if now - self.until < NUDGE_FORGOTTEN:
                self._learn(errors, view.scale)
            self.until, self.nudge, self.going = None, {}, {}
        room = math.log(room_for(view.extent))
        off = view.distance > tolerance
        zooms = s.max_zoom >= 0 and abs(view.size) > tolerance and (view.size < 0 or room > 0)
        if not off and not zooms:
            self.since = None
            return Drive(), 'in_position', None
        if self.since is None:
            self.since = now
        if now - self.since < s.delay:
            return Drive(), 'waiting', s.delay - (now - self.since)
        self.scale = view.scale
        self.zoomed = zooms and (not off or view.size < 0 and not self.zoomed)
        if self.zoomed:
            self._time('zoom', view.size, min(abs(view.size), room) if view.size > 0 else -view.size, s.max_zoom + 1)
        else:
            for axis, top in (('pan', s.max_pan), ('tilt', s.max_tilt)):
                # An axis that is already close in is left alone.
                if abs(errors[axis]) > AXIS_SHARE * tolerance:
                    self._time(axis, errors[axis], abs(errors[axis]), top)
        self.going = {axis: 1 if before > 0 else -1 for axis, (before, _, _) in self.nudge.items()}
        nudge = {axis: (self.going[axis], fast, seconds) for axis, (_, fast, seconds) in self.nudge.items()}
        self.nudge = {axis: (before, fast * seconds) for axis, (before, fast, seconds) in self.nudge.items()}
        self.until = now + max(seconds for _, _, seconds in nudge.values()) + NUDGE_SETTLE
        return Drive(nudge=nudge), 'moving', None

    def _time(self, axis, error, way, top):
        """Times a nudge that covers most of the way, at the lowest speed that
        does it in about a second."""
        seconds = NUDGE_GAIN * way / self.rate[axis]
        fast = max(1, min(top, math.ceil(seconds)))
        self.nudge[axis] = (error, fast, min(max(seconds / fast, MIN_NUDGE), MAX_NUDGE))


class Tracker:
    """observe() takes detections as they arrive, step() answers what the
    camera should do at this moment. Neither sends anything."""

    def __init__(self, settings):
        self.s = settings
        self.by_position, self.by_time = ByPosition(), ByTime()
        self.aspect = 1.0
        self.followed = None
        self.seen = None      # smoothed (x, eye_y, ln size factor)
        self.scale = None     # smoothed ln of the followed faces' height
        self.seen_at = None   # when, on average, the pictures behind them were taken
        self.extent = None    # box around the followed faces, (left, top, right, bottom)
        self.faces = []
        self.latency_ms = None
        self.received = None
        self.chosen = ()
        self.last_box = None  # where the followed faces were last seen, for the log of a loss

    def reset(self):
        self.reset_moves()
        self.followed, self.seen, self.faces, self.chosen = None, None, [], ()
        self.scale = self.extent = self.last_box = None

    def reset_moves(self):
        """Forgets what the camera was doing, but not the faces."""
        self.by_position.reset(), self.by_time.reset()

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
            self._lost(f"no face in the detection ({len(detection.faces)} below the confidence)")
            self.seen = self.scale = self.extent = None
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
        at = detection.received - (detection.latency_ms or 0) / 1000
        scale = math.log(sum(f.h for f in chosen) / len(chosen))
        self.extent = (min(f.left for f in chosen), min(f.top for f in chosen),
                       max(f.right for f in chosen), max(f.bottom for f in chosen))
        self.last_box = (self.extent, sum(f.h for f in chosen) / len(chosen))
        if self.seen is None:
            self.seen = (x, eye_y, size)
            self.scale, self.seen_at = scale, at
        else:
            a = SMOOTHING
            px, py, pz = self.seen
            self.seen = (px + a * (x - px), py + a * (eye_y - py), pz + a * (size - pz))
            self.scale += a * (scale - self.scale)
            self.seen_at += a * (at - self.seen_at)    # smoothed, it is older too

    def goal(self):
        _, height, eye_line, x = SHOTS[self.s.shot]
        return {'x': x, 'y': eye_line, 'h': height}

    def _lost(self, why):
        """Logs once where the followed faces were last seen, which says on
        which side of the picture a face went and how big it was."""
        if self.last_box is None:
            return
        (left, top, right, bottom), height = self.last_box
        self.last_box = None
        log.info("face lost: %s; last seen left %.2f top %.2f right %.2f bottom %.2f, height %.3f",
                 why, left, top, right, bottom, height)

    def step(self, now, position=None, by_position=False):
        """Returns (Drive, state, wait): state is no_face, no_position,
        waiting, moving or in_position, and wait the seconds left before a
        pending move starts. by_position goes by the camera's own {'pan',
        'tilt', 'zoom', 'at'}, and nothing moves without one."""
        if by_position:
            if position is None or now - position['at'] > POSITION_STALE:
                self.by_position.reset()
                return Drive(), 'no_position', None
            self.by_position.note(now, position)
        drive, state, wait = self._decide(now, position, by_position)
        if by_position and self.s.max_zoom >= 0:
            drive.zoom = self.by_position.zoom(position)
        return drive, state, wait

    def _decide(self, now, position, by_position):
        if self.seen is None or self.received is None or now - self.received > STALE:
            if self.seen is not None and self.received is not None:
                self._lost(f"no detection for {now - self.received:.1f} s")
            self.by_position.pause(), self.by_time.pause()
            return Drive(), 'no_face', None
        x, eye_y, size = self.seen
        goal = self.goal()
        wide, tall = max(self.aspect, 1.0), max(1.0 / self.aspect, 1.0)
        view = View((x - 0.5) * wide, (eye_y - 0.5) * tall, (goal['x'] - 0.5) * wide, (goal['y'] - 0.5) * tall,
                    size, self.scale, self.extent, self.seen_at)
        if by_position:
            return self.by_position.step(now, view, position, self.s)
        return self.by_time.step(now, view, self.s)

    def going(self):
        """{axis: direction} of what the camera is doing now."""
        return {**self.by_position.going, **self.by_time.going}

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
