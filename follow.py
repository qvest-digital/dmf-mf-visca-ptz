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
# Pan and tilt move in timed pulses: a move command, a wait, a stop command.
# The picture shows a move a fraction of a second late and the slowest speed
# already carries it further than a dead zone is wide, so a move that waits
# for the picture to say stop goes past the goal every time.
# Shorter sides of the picture that one unit of pan or tilt speed covers per
# second, before a pulse has measured it; deliberately high, so that the first
# pulse falls short of the goal.
RATE_PRIOR = 0.7
# Share of the distance to the goal that a pulse covers; the next pulse takes
# up the rest, so a rate that is a little off does not end beyond the goal.
PULSE_GAIN = 0.85
# Seconds after a pulse before the error is believed again at the earliest,
# and at the latest: the stream and the camera's stop trail the stop command
# by a time that is not known, so the picture has to stand still as well.
SETTLE = 0.4
SETTLE_MAX = 1.5
# The picture stands still when the error changed by less than this, in
# shorter sides, over STILL_FOR seconds.
STILL = 0.008
STILL_FOR = 0.2
# The shortest pulse sent, which a correction still outside the dead zone gets
# however small it is, and the shortest one a higher speed may make.
MIN_PULSE = 0.03
TARGET_PULSE = 0.15
MAX_PULSE = 1.0
# Weight of a measured rate in the estimate, and how far one measurement may
# move it, as a factor.
RATE_SMOOTHING = 0.5
RATE_STEP = 2.0
# A pulse that moved the picture by less than this share of what it should
# have teaches nothing: the camera is at the end of its range, or something
# holds it, and a rate learned from that makes every later pulse far too long.
LEARN_MIN_SHARE = 0.25
# The rate is kept below this, so that no run of odd measurements makes a
# pulse more than a few times too short.
RATE_CEIL = RATE_PRIOR * 4
# A zoom moves the picture too, which a measured rate has to be freed of: the
# measurement is noisy by about the zoom's own size, so while a zoom ran, only
# a pulse that should move the picture by this much, in shorter sides, teaches
# anything, and a zoom smaller than ZOOM_NEGLIGIBLE, as a ln of the size ratio,
# is not corrected for at all.
LEARN_MIN_MOVE = 0.05
ZOOM_NEGLIGIBLE = 0.02
# A zoom in carries a face away from the middle of the picture faster than a
# tilt can follow, so it is held while a zoom of this factor, the most it may
# get ahead of the pan and tilt by, would put the face box out of the picture,
# less EDGE_MARGIN as a share of it on every side. A smaller zoom still to do
# is the factor instead.
EDGE_AHEAD = 1.25
EDGE_MARGIN = 0.02
# With the camera's position read back a zoom in is never held: a step is only
# kept to the factor the face box has room for, and never below this, as the
# pan and tilt follow it in and a face already on its mark has to zoom anyway.
MIN_ZOOM_FACTOR = 1.05
# A detection older than this, in seconds, no longer counts as a face seen.
STALE = 1.0
# With the camera's position read back, pan and tilt go to an absolute position
# computed from where the picture shows the face, one step at a time: the camera
# ends its own move, so nothing is timed. A step is judged once the camera has
# stopped and the picture has had PICTURE_LAG seconds to show it.
# How far an axis goes, in the camera's position units, before it is known how
# far one picture side is: the direction of the camera's counting is learned
# from what it does to the picture.
PROBE_COUNTS = 12
# A probe too small to show in the picture doubles for the next one, this many times at the most.
PROBE_DOUBLINGS = 7
# Share of the distance to the goal a step covers.
STEP_GAIN = 0.85
# A move has arrived within this many counts of its target, or when the position
# changed by fewer than STATIONARY counts over STATIONARY_FOR seconds, and is
# given up on after MOVE_MAX seconds.
ARRIVED = 4
STATIONARY = 3
STATIONARY_FOR = 0.3
MOVE_MAX = 6.0
PICTURE_LAG = 0.8
# One measurement of the counts per picture side may change the estimate by this
# factor, with this weight; below the smallest move and picture change it teaches nothing.
SCALE_STEP = 3.0
SCALE_SMOOTHING = 0.5
# Zoom goes by position the same way. Its first step is a probe of this many
# counts towards the goal, doubled like a pan probe while too small to show; a
# zoom move has arrived within ZOOM_ARRIVED counts; a step teaches nothing
# below LEARN_MIN_ZOOM counts of movement or LEARN_MIN_SIZE of ln face height,
# and goes to no position beyond ZOOM_MAX, the most any Sony camera takes; where a
# camera ends sooner, a step that stops short of its target says so.
ZOOM_PROBE = 300
ZOOM_ARRIVED = 10
LEARN_MIN_ZOOM = 20
LEARN_MIN_SIZE = 0.02
ZOOM_MAX = 0x7AC0
LEARN_MIN_COUNTS = 5
LEARN_MIN_ERROR = 0.04
# The camera's position is read this old at the most, in seconds.
POSITION_STALE = 1.0
# A step not judged within this many seconds, for want of a face, is forgotten.
STEP_STALE = 10.0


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


def speed(error, top, full):
    """A speed unit of at most top, in proportion to the error up to full, so
    the camera eases in."""
    return max(1, math.ceil(top * min(1.0, abs(error) / full)))


class Drive:
    """What the camera should do now: directions are -1, 0 or 1 in picture
    terms (pan right and tilt down are positive, tele is positive)."""

    def __init__(self, pan=0, tilt=0, zoom=0, pan_speed=1, tilt_speed=1, zoom_speed=0, pan_for=None, tilt_for=None,
                 to=None, zoom_to=None):
        self.pan, self.tilt, self.zoom = pan, tilt, zoom
        # The zoom position to go to, in the camera's units, instead of a zoom move.
        self.zoom_to = zoom_to
        # Seconds a pan or tilt runs before it is stopped; None is until told otherwise.
        self.pan_for, self.tilt_for = pan_for, tilt_for
        # (pan, tilt) position to go to, in the camera's units, instead of a move.
        self.to = to
        self.pan_speed = pan_speed if pan else 1
        self.tilt_speed = tilt_speed if tilt else 1
        self.zoom_speed = zoom_speed if zoom else 0

    def key(self):
        return (self.pan, self.tilt, self.zoom, self.pan_speed, self.tilt_speed, self.zoom_speed,
                self.pan_for, self.tilt_for, self.to, self.zoom_to)

    def idle(self):
        return not (self.pan or self.tilt or self.zoom or self.zoom_to is not None)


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


def zoomed_errors(scene, zoomed):
    """The errors a picture would show after a zoom alone changed the size of
    what it shows by ln zoomed: a zoom scales everything about the middle of
    the frame. scene holds the position, the goal and the frame's aspect."""
    k = math.exp(zoomed)
    x = 0.5 + (scene['x'] - 0.5) * k
    y = 0.5 + (scene['eye_y'] - 0.5) * k
    return {'pan': (x - scene['goal_x']) * max(scene['aspect'], 1.0),
            'tilt': (y - scene['goal_y']) * max(1.0 / scene['aspect'], 1.0)}


def room_for(extent):
    """The largest factor a zoom about the middle of the frame can make a box
    (left, top, right, bottom, in fractions of the picture) bigger by and keep
    it inside, less EDGE_MARGIN."""
    return min((0.5 - EDGE_MARGIN) / max(abs(edge - 0.5), 1e-6) for edge in extent)


def fits_after(extent, factor):
    """True when a box (left, top, right, bottom, in fractions of the picture)
    is still inside it, less EDGE_MARGIN, once a zoom has made it factor times
    as big about the middle of the frame."""
    return all(EDGE_MARGIN <= 0.5 + (edge - 0.5) * factor <= 1 - EDGE_MARGIN for edge in extent)


class Pulser:
    """Plans the pan and tilt pulses. A pulse starts once the distance from
    the goal has stayed above the dead zone for the delay, runs for as long as
    the camera needs to cover the distance at its measured rate, and is
    followed by a settling time in which nothing is judged. The rate is
    measured from how far the picture went, so a camera or a zoom that moves
    it faster or slower is learned within a pulse or two."""

    def __init__(self):
        self.since = None
        self.busy_until = None
        self.sent = None      # (picture before, {axis: (direction, speed, seconds)}) of the pulse settling
        self.least = self.until = None    # the earliest and the latest time the settling ends
        self.trail = []       # (time, errors) while settling
        self.disturbed = False   # something else moved the picture while it settled
        self.rate = {'pan': RATE_PRIOR, 'tilt': RATE_PRIOR}

    def reset(self):
        self.since, self.busy_until, self.sent, self.least, self.until, self.trail = None, None, None, None, None, []
        self.disturbed = False

    def busy(self, now):
        return self.busy_until is not None and now < self.busy_until

    def disturb(self):
        """Something other than the pulse moves the picture while it settles
        and cannot be told from it: another face changes the error at once.
        What the picture went is then not the pulse's doing and teaches
        nothing. A zoom is not this, as its share is known and taken out."""
        if self.sent is not None:
            self.disturbed = True

    def settling(self, now, errors):
        """True while the picture is not believed yet after a pulse: for
        SETTLE at least, then while it still moves. It stands still when the
        error changed by less than STILL over STILL_FOR seconds, and is
        believed anyway after SETTLE_MAX."""
        self.trail = [(t, e) for t, e in self.trail + [(now, errors)] if now - t <= STILL_FOR + 0.1]
        if now < self.least:
            return True
        old = [(t, e) for t, e in self.trail if now - t >= STILL_FOR]
        if now >= self.until or (old and all(abs(old[-1][1][a] - errors[a]) < STILL for a in errors)):
            self.busy_until = now
            return False
        self.busy_until = now + 0.05
        return True

    def learn(self, now, errors, scene):
        """errors is {axis: error} once the settling is over: the distance the
        picture went towards the goal, over the speed and time it ran for.
        scene is the picture now, as scene_at() takes it; where a zoom went in
        the meantime, the error it alone would have left is the one the
        pulse's distance is measured from."""
        if self.sent is None:
            return
        if self.settling(now, errors):
            return
        (before, scene_before), plan = self.sent
        self.sent, self.trail = None, []
        if self.disturbed:
            log.info("settled, rates kept: another face moved the picture as well")
            return
        zoomed = scene['scale'] - scene_before['scale']
        if abs(zoomed) > ZOOM_NEGLIGIBLE:
            before = zoomed_errors(scene_before, zoomed)
        for axis, (direction, speed, seconds) in plan.items():
            went = direction * (before[axis] - errors[axis])
            if abs(zoomed) > ZOOM_NEGLIGIBLE and self.rate[axis] * speed * seconds < LEARN_MIN_MOVE:
                log.info("settled, %s rate kept: too small a pulse to tell from the zoom", axis)
                continue
            if went <= 0:
                # It did not come closer, or the face moved: nothing to learn.
                log.info("settled: %s %.3f -> %.3f, did not come closer, rate stays %.3f",
                         axis, before[axis], errors[axis], self.rate[axis])
                continue
            old = self.rate[axis]
            if went < LEARN_MIN_SHARE * old * seconds * speed:
                log.info("settled: %s %.3f -> %.3f, barely moved, rate stays %.3f",
                         axis, before[axis], errors[axis], old)
                continue
            measured = went / (seconds * speed)
            measured = min(max(measured, old / RATE_STEP), old * RATE_STEP)
            self.rate[axis] = min(old + RATE_SMOOTHING * (measured - old), RATE_CEIL)
            log.info("settled: %s %.3f -> %.3f, rate %.3f -> %.3f per speed unit and second",
                     axis, before[axis], errors[axis], old, self.rate[axis])

    def update(self, distance, tolerance, delay, now):
        """True when a pulse should start now."""
        if self.busy(now):
            return False
        if distance <= tolerance:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        return now - self.since >= delay

    def plan(self, now, errors, scene, tops, tolerance, speed_for):
        """Starts a pulse towards the goal on every axis that is far enough
        off; returns {axis: (direction, speed, seconds)}."""
        plan = {}
        for axis, error in errors.items():
            if abs(error) <= tolerance * AXIS_SHARE:
                continue
            rate = self.rate[axis]
            need = PULSE_GAIN * abs(error)
            # More speed only while the pulse stays long enough to time.
            speed = max(1, min(speed_for(error, tops[axis]), int(need / (rate * TARGET_PULSE))))
            seconds = need / (rate * speed)
            plan[axis] = (1 if error > 0 else -1, speed, min(max(seconds, MIN_PULSE), MAX_PULSE))
        self.since = None
        if plan:
            for axis, (direction, speed, seconds) in plan.items():
                log.info("pulse: %s %+d, speed %d for %.3f s, error %.3f, rate %.3f",
                         axis, direction, speed, seconds, errors[axis], self.rate[axis])
            self.sent, self.disturbed = ((dict(errors), scene), plan), False
            seconds = max(sec for _, _, sec in plan.values())
            self.busy_until = self.least = now + seconds + SETTLE
            self.until, self.trail = now + seconds + SETTLE_MAX, []
        return plan

    def waiting(self, delay, now):
        return None if self.since is None or self.busy(now) else max(0.0, delay - (now - self.since))


class Aimer:
    """Pan and tilt by the camera's own position. A step goes to the absolute
    position the picture says the face is at: the position now, plus the error
    times the counts per picture side. That scale is the counts a face's height
    spans (k) over the face's height in the picture, as a face is the same size
    whatever the zoom; it is learned from what each step did to the picture,
    sign included. The camera ends the move itself, so there is nothing to time
    and nothing to overshoot but the scale, which the next step corrects."""

    def __init__(self):
        self.k = {'pan': None, 'tilt': None}   # counts a face's height spans, signed
        self.sign = {'pan': 1, 'tilt': -1}     # the guess for the first step: pan right and tilt up count up
        self.probe = {'pan': PROBE_COUNTS, 'tilt': PROBE_COUNTS}
        self.move = None       # the step in progress
        self.since = None
        self.trail = []        # (time, pan, tilt) while a step runs, to see the camera stand still
        self.disturbed = False

    def reset(self):
        self.move, self.since, self.trail, self.disturbed = None, None, [], False

    def disturb(self):
        if self.move is not None:
            self.disturbed = True

    def busy(self, now):
        return self.move is not None

    def stopped(self, now, position):
        """True once the position has changed by less than STATIONARY over STATIONARY_FOR."""
        self.trail = [(t, p, q) for t, p, q in self.trail + [(now, position['pan'], position['tilt'])]
                      if now - t <= STATIONARY_FOR + 0.2]
        old = [(t, p, q) for t, p, q in self.trail if now - t >= STATIONARY_FOR]
        return bool(old) and all(abs(old[-1][1] - p) < STATIONARY and abs(old[-1][2] - q) < STATIONARY
                                 for _, p, q in self.trail)

    def judge(self, now, errors, scene, position, waiting=False):
        """Learns from the step in progress once it is over; True while it is not.
        waiting holds the judgment, as a zoom is still changing the picture."""
        move = self.move
        if move is None:
            return False
        if now - move['at'] > STEP_STALE:
            log.info("step dropped: no judgment within %.0f s", STEP_STALE)
            self.move, self.trail = None, []
            return False
        target = move['target']
        arrived = all(abs(position[a] - target[a]) <= ARRIVED for a in target) or self.stopped(now, position)
        if move['arrived'] is None and (arrived or now - move['at'] > MOVE_MAX):
            move['arrived'] = now
        if move['arrived'] is None or now - move['arrived'] < PICTURE_LAG or waiting:
            return True
        self.move, self.trail = None, []
        if self.disturbed:
            log.info("step judged, scale kept: another face moved the picture as well")
            return False
        zoomed = scene['scale'] - move['scene']['scale']
        before = zoomed_errors(move['scene'], zoomed) if abs(zoomed) > ZOOM_NEGLIGIBLE else move['errors']
        for axis in target:
            went = position[axis] - move['position'][axis]
            changed = errors[axis] - before[axis]
            if abs(went) < LEARN_MIN_COUNTS or abs(changed) < LEARN_MIN_ERROR:
                log.info("step judged: %s went %+d counts, picture %+.3f, too little to learn from", axis, went, changed)
                if self.k[axis] is None and abs(self.probe[axis]) < PROBE_COUNTS * 2 ** PROBE_DOUBLINGS:
                    self.probe[axis] *= 2
                continue
            # A move of +went counts changes the error by -went / counts per picture side.
            height = math.exp((scene['scale'] + move['scene']['scale']) / 2)
            measured = -went / changed * height
            old = self.k[axis]
            if old is None:
                self.k[axis] = measured
            elif measured * old < 0:
                log.info("step judged: %s moved the picture the other way, scale kept", axis)
                continue
            else:
                low, high = sorted((abs(old) / SCALE_STEP, abs(old) * SCALE_STEP))
                size = min(max(abs(measured), low), high)
                self.k[axis] = math.copysign(abs(old) + SCALE_SMOOTHING * (size - abs(old)), old)
            log.info("step judged: %s went %+d counts, error %.3f -> %.3f, counts per face height %s -> %.0f",
                     axis, went, before[axis], errors[axis], "unknown" if old is None else f"{old:.0f}", self.k[axis])
        return False

    def update(self, distance, tolerance, delay, now):
        """True when a step should start now."""
        if self.move is not None:
            return False
        if distance <= tolerance:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        return now - self.since >= delay

    def probing(self, errors, tolerance):
        """True when a step now would have to probe an axis for its scale."""
        return any(abs(error) > tolerance * AXIS_SHARE and self.k[axis] is None for axis, error in errors.items())

    def plan(self, now, errors, scene, position, tops, tolerance, speed_for, zoomed=0.0):
        """Starts a step on every axis that is far enough off; returns
        {axis: (target position, speed)}. zoomed is the ln of the factor a zoom
        still on its way will make the picture bigger by: the step is sized for
        the picture as it will be by the time the camera gets there."""
        plan = {}
        height = math.exp(scene['scale'])
        now_errors = errors
        if abs(zoomed) > ZOOM_NEGLIGIBLE:
            errors = zoomed_errors(scene, zoomed)
            height *= math.exp(zoomed)
        for axis, error in errors.items():
            if abs(error) <= tolerance * AXIS_SHARE:
                continue
            if self.k[axis] is None:
                delta = self.sign[axis] * (1 if error > 0 else -1) * self.probe[axis]
            else:
                delta = STEP_GAIN * error * self.k[axis] / height
            target = min(max(position[axis] + round(delta), -0x7FFF), 0x7FFF)
            plan[axis] = (target, speed_for(error, tops[axis]))
        self.since = None
        if plan:
            for axis, (target, speed) in plan.items():
                log.info("step: %s from %d to %d at speed %d, error %.3f, counts per face height %s",
                         axis, position[axis], target, speed, errors[axis],
                         "unknown" if self.k[axis] is None else f"{self.k[axis]:.0f}")
            self.move = {'at': now, 'arrived': None, 'errors': dict(now_errors), 'scene': scene,
                         'position': {a: position[a] for a in errors}, 'target': {a: t for a, (t, _) in plan.items()},
                         'probing': any(self.k[a] is None for a in plan)}
            self.trail, self.disturbed = [], False
        return plan


class Zoomer:
    """Zoom by the camera's own position, the way Aimer does pan and tilt. A
    step goes to the absolute zoom position the face's size asks for: the
    position now plus the ln of the size still to change over c, the ln of the
    face's height that one count of zoom changes it by. c is learned from what
    each step did to the picture, and differs along the range, so it is
    smoothed and every measurement may move it only so far. The camera ends
    the move at its own speed, so a face can no longer be zoomed past."""

    def __init__(self):
        self.c = None
        self.probe = ZOOM_PROBE
        self.move = None
        self.since = None
        self.trail = []        # (time, zoom) while a step runs, to see the camera stand still
        self.disturbed = False
        self.end = {1: None, -1: None}     # where the camera stopped short twice going each way: the end of its range
        self.short = {1: None, -1: None}   # where it stopped short once

    def reset(self):
        self.move, self.since, self.trail, self.disturbed = None, None, [], False

    def disturb(self):
        if self.move is not None:
            self.disturbed = True

    def busy(self):
        return self.move is not None

    def expected(self, zoom):
        """The ln of the factor the step in progress still makes the picture bigger by."""
        if self.move is None or self.c is None:
            return 0.0
        return self.c * (self.move['target'] - zoom)

    def stopped(self, now, zoom):
        self.trail = [(t, z) for t, z in self.trail + [(now, zoom)] if now - t <= STATIONARY_FOR + 0.2]
        old = [(t, z) for t, z in self.trail if now - t >= STATIONARY_FOR]
        return bool(old) and all(abs(old[-1][1] - z) < STATIONARY for _, z in self.trail)

    def judge(self, now, scale, zoom):
        """Learns from the step in progress once it is over; True while it is not."""
        move = self.move
        if move is None:
            return False
        if now - move['at'] > STEP_STALE:
            log.info("zoom step dropped: no judgment within %.0f s", STEP_STALE)
            self.move, self.trail = None, []
            return False
        arrived = abs(zoom - move['target']) <= ZOOM_ARRIVED or self.stopped(now, zoom)
        if move['arrived'] is None and (arrived or now - move['at'] > MOVE_MAX):
            move['arrived'] = now
        if move['arrived'] is None or now - move['arrived'] < PICTURE_LAG:
            return True
        self.move, self.trail = None, []
        direction = 1 if move['target'] > move['position'] else -1
        if abs(zoom - move['target']) > 2 * ZOOM_ARRIVED and (zoom - move['target']) * direction < 0:
            # One step that stops short may only be the camera pausing or a late
            # answer; the same place twice is the end of its range.
            before = self.short[direction]
            if before is not None and abs(before - zoom) <= 3 * ZOOM_ARRIVED:
                if self.end[direction] is None:
                    log.info("zoom stopped at %d short of %d twice: the end of the camera's zoom", zoom, move['target'])
                self.end[direction] = zoom
            else:
                log.info("zoom step stopped at %d short of %d, not yet taken as the end of the camera's zoom",
                         zoom, move['target'])
            self.short[direction] = zoom
        else:
            self.short[direction] = None
            if self.end[direction] is not None and (zoom - self.end[direction]) * direction > ZOOM_ARRIVED:
                self.end[direction] = None
        if self.disturbed:
            log.info("zoom step judged, scale kept: another face moved the picture as well")
            return False
        went = zoom - move['position']
        changed = scale - move['scale']
        if abs(went) < LEARN_MIN_ZOOM or abs(changed) < LEARN_MIN_SIZE:
            log.info("zoom step judged: went %+d counts, face height ln %+.3f, too little to learn from", went, changed)
            if self.c is None and self.probe < ZOOM_PROBE * 2 ** PROBE_DOUBLINGS:
                self.probe *= 2
            return False
        measured = changed / went
        old = self.c
        if measured <= 0:
            log.info("zoom step judged: the face got smaller going %+d counts, scale kept", went)
            return False
        if old is None:
            self.c = measured
        else:
            low, high = old / SCALE_STEP, old * SCALE_STEP
            self.c = old + SCALE_SMOOTHING * (min(max(measured, low), high) - old)
        log.info("zoom step judged: went %+d counts, size error %.3f -> %.3f, ln face height per 1000 counts %s -> %.3f",
                 went, move['size'], move['size'] - changed, "unknown" if old is None else f"{old * 1000:.3f}",
                 self.c * 1000)
        return False

    def update(self, size, tolerance, delay, now):
        """True when a step should start now."""
        if self.move is not None:
            return False
        if abs(size) <= tolerance:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        return now - self.since >= delay

    def plan(self, now, size, scale, zoom, ahead):
        """Starts a step of at most ahead, the ln of the factor a zoom in may make; returns the zoom
        position to go to, None when there is nowhere to go."""
        self.since = None
        want = STEP_GAIN * (min(size, ahead) if size > 0 else max(size, -math.log(EDGE_AHEAD)))
        delta = round(want / self.c) if self.c is not None else (self.probe if size > 0 else -self.probe)
        target = min(max(zoom + delta, 0), ZOOM_MAX)
        direction = 1 if delta > 0 else -1
        if self.end[direction] is not None:
            target = min(target, self.end[direction]) if direction > 0 else max(target, self.end[direction])
        if abs(target - zoom) <= ZOOM_ARRIVED:
            return None
        log.info("zoom step: from %d to %d, size error %.3f, room for %.2f, ln face height per 1000 counts %s",
                 zoom, target, size, math.exp(ahead), "unknown" if self.c is None else f"{self.c * 1000:.3f}")
        self.move = {'at': now, 'arrived': None, 'scale': scale, 'size': size, 'position': zoom, 'target': target,
                     'probing': self.c is None}
        self.trail, self.disturbed = [], False
        return target


class Tracker:
    """observe() takes detections as they arrive, step() answers what the
    camera should do at this moment. Neither sends anything."""

    def __init__(self, settings):
        self.s = settings
        self.place, self.zoom = Pulser(), Axis()    # place: pan and tilt together
        self.aim = Aimer()
        self.zoomer = Zoomer()
        self.aspect = 1.0
        self.followed = None
        self.seen = None      # smoothed (x, eye_y, ln size factor) and its time
        self.scale = None     # smoothed ln of the followed faces' height, what a zoom changes
        self.extent = None    # box around the followed faces, (left, top, right, bottom)
        self.held = False     # a zoom in was held last step, as the face would leave the picture
        self.faces = []
        self.latency_ms = None
        self.received = None
        self.chosen = ()
        self.ids = None       # the ids of the followed faces, to see one join or leave
        self.last_box = None  # where the followed faces were last seen, for the log of a loss

    def reset(self):
        for axis in (self.place, self.zoom, self.aim, self.zoomer):
            axis.reset()
        self.followed, self.seen, self.faces, self.chosen, self.ids = None, None, [], (), None
        self.scale = self.extent = self.last_box = None
        self.held = False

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
            self.seen = self.ids = self.scale = self.extent = None
            return
        chosen = self._choose(faces)
        self.chosen = tuple(id(f) for f in chosen)
        # A face that joins or leaves the followed ones moves the error at
        # once, which is no work of a pulse.
        ids = frozenset(f.id for f in chosen)
        if self.ids is not None and ids != self.ids:
            self.place.disturb()
            self.aim.disturb()
            self.zoomer.disturb()
        self.ids = ids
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
        scale = math.log(sum(f.h for f in chosen) / len(chosen))
        self.extent = (min(f.left for f in chosen), min(f.top for f in chosen),
                       max(f.right for f in chosen), max(f.bottom for f in chosen))
        self.last_box = (self.extent, sum(f.h for f in chosen) / len(chosen))
        if self.seen is None:
            self.seen = (x, eye_y, size)
            self.scale = scale
        else:
            a = SMOOTHING
            px, py, pz = self.seen
            self.seen = (px + a * (x - px), py + a * (eye_y - py), pz + a * (size - pz))
            self.scale += a * (scale - self.scale)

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

    def scene(self):
        """The picture as the pulses measure a zoom's share of it."""
        goal = self.goal()
        return {'x': self.seen[0], 'eye_y': self.seen[1], 'scale': self.scale,
                'goal_x': goal['x'], 'goal_y': goal['y'], 'aspect': self.aspect}

    def step(self, now, position=None, closed_loop=False):
        """Returns (Drive, state, wait): state is no_face, no_position,
        waiting, moving or in_position, and wait the seconds left before a
        pending move starts. With closed_loop pan and tilt go by position, the
        camera's own {'pan', 'tilt', 'at'}, and nothing moves without one."""
        s = self.s
        if self.seen is None or self.received is None or now - self.received > STALE:
            if self.seen is not None and self.received is not None:
                self._lost(f"no detection for {now - self.received:.1f} s")
            # A step to a position goes on and is judged when the face is back:
            # the detector drops a face for a frame now and then.
            self.place.reset(), self.zoom.reset()
            return Drive(), 'no_face', None
        if closed_loop and (position is None or now - position['at'] > POSITION_STALE):
            self.place.reset(), self.zoom.reset(), self.aim.reset(), self.zoomer.reset()
            return Drive(), 'no_position', None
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
        delay = 0.0 if self.zoom.moving else s.delay
        errors = {'pan': ux, 'tilt': uy}
        tops = {'pan': s.max_pan, 'tilt': s.max_tilt}
        # Outside the circle both axes work towards it, but an axis that is
        # already close in leaves its error alone instead of nudging at speed 1.
        plan, to = {}, None
        zoom_ok = (closed_loop and s.max_zoom >= 0 and position.get('zoom') is not None
                   and now - (position.get('zoom_at') or 0) <= POSITION_STALE)
        zoom_busy = zoom_ok and self.zoomer.judge(now, self.scale, position['zoom'])
        # A zoom in multiplies how far the face is from the middle, so with the
        # timed pulses it is held while it would put the face out of the
        # picture. Going by position it is only kept to the room there is.
        hold = not closed_loop and size > 0 and not fits_after(self.extent, min(math.exp(size), EDGE_AHEAD))
        ahead = math.log(min(max(room_for(self.extent), MIN_ZOOM_FACTOR), EDGE_AHEAD))
        zoom_to = None
        if closed_loop:
            placing = self.aim.judge(now, errors, self.scene(), position, waiting=zoom_busy)
            aim_wants = not placing and self.aim.update(distance, tolerance, delay, now)
            zoom_wants = zoom_ok and self.zoomer.update(size, tolerance, delay, now) and not zoom_busy
            # Zoom and pan and tilt run together, the pan and tilt steps sized for
            # the picture as the zoom will leave it. A step that has to learn its
            # scale runs alone, as the other one moves the picture it learns from;
            # of two such at once a zoom out goes first, as it only brings the face
            # towards the middle.
            aim_probes = aim_wants and self.aim.probing(errors, tolerance)
            zoom_probes = zoom_wants and self.zoomer.c is None
            if zoom_busy and self.zoomer.move['probing']:
                aim_wants = False
            if placing and self.aim.move['probing']:
                zoom_wants = False
            if zoom_busy and aim_probes:
                aim_wants = False
            if placing and zoom_probes:
                zoom_wants = False
            if aim_wants and zoom_wants and (aim_probes or zoom_probes):
                if size < 0:
                    aim_wants = False
                else:
                    zoom_wants = False
            if not zoom_ok:
                self.zoomer.reset()
            elif zoom_wants:
                zoom_to = self.zoomer.plan(now, size, self.scale, position['zoom'], ahead)
                zoom_busy = zoom_to is not None
            if aim_wants:
                coming = self.zoomer.expected(position['zoom']) if zoom_busy else 0.0
                plan = self.aim.plan(now, errors, self.scene(), position, tops, tolerance,
                                     lambda error, top: speed(error, top, PAN_FULL_SPEED_AT), coming)
                # An axis that is near keeps where it is.
                if plan:
                    to = (plan['pan'][0] if 'pan' in plan else position['pan'],
                          plan['tilt'][0] if 'tilt' in plan else position['tilt'])
        else:
            self.place.learn(now, errors, self.scene())
            placing = self.place.busy(now)
            if self.place.update(distance, tolerance, delay, now):
                plan = self.place.plan(now, errors, self.scene(), tops, tolerance,
                                       lambda error, top: speed(error, top, PAN_FULL_SPEED_AT))
        zoom = False
        quick = 0.0 if placing or plan or self.held else delay
        if closed_loop:
            pass
        elif s.max_zoom < 0:
            self.zoom.reset()
        elif hold:
            self.zoom.reset()
        else:
            zoom = self.zoom.update(size, tolerance, quick, now, lag)
        if hold != self.held:
            if hold:
                left, top, right, bottom = self.extent
                log.info("zoom held: a zoom of %.2f would take the face box (left %.2f top %.2f right %.2f "
                         "bottom %.2f) out of the picture, size error %.3f", min(math.exp(size), EDGE_AHEAD),
                         left, top, right, bottom, size)
            else:
                log.info("zoom released: the face box fits a zoom again")
        self.held = hold

        drive = Drive()
        if to is not None:
            drive.to = to
            drive.pan_speed = plan['pan'][1] if 'pan' in plan else 1
            drive.tilt_speed = plan['tilt'][1] if 'tilt' in plan else 1
        elif 'pan' in plan:
            drive.pan, drive.pan_speed, drive.pan_for = plan['pan']
        if to is None and 'tilt' in plan:
            drive.tilt, drive.tilt_speed, drive.tilt_for = plan['tilt']
        if zoom:
            drive.zoom = 1 if size > 0 else -1
            drive.zoom_speed = min(s.max_zoom, speed(size, s.max_zoom, ZOOM_FULL_SPEED_AT))
        drive = Drive(drive.pan, drive.tilt, drive.zoom, drive.pan_speed, drive.tilt_speed, drive.zoom_speed,
                      drive.pan_for, drive.tilt_for, drive.to, zoom_to)
        if placing or plan or zoom or zoom_busy:
            return drive, 'moving', None
        waits = [w for w in (a.waiting(s.delay, now) for a in (self.place, self.zoom)) if w is not None]
        if closed_loop and self.aim.since is not None:
            waits.append(max(0.0, delay - (now - self.aim.since)))
        if closed_loop and self.zoomer.since is not None:
            waits.append(max(0.0, quick - (now - self.zoomer.since)))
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
