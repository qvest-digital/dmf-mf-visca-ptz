import json
import math
import unittest
import unittest.mock

import follow
from follow import Detection, Face, Settings, Tracker


def face(ident, cx, cy, h, eye=None, confidence=0.9):
    # A face box is about 0.8 as wide as it is high in pixels, so in fractions
    # of a 16:9 picture it is 0.8 * h * 9 / 16 wide.
    return Face(ident, confidence, cx, cy, cy - 0.12 * h if eye is None else eye, 0.8 * h * 9 / 16, h)


def seen(tracker, faces, now):
    tracker.observe(Detection(faces, 20, now))


def ways(drive):
    """The directions a drive nudges the camera in."""
    return {axis: direction for axis, (direction, _, _) in drive.nudge.items()}


def settled(shot='waist_shot'):
    """A face of the wanted size, on the eye line, at the shot's horizontal position."""
    _, h, eye_line, x = follow.SHOTS[shot]
    return face(1, x, eye_line + 0.12 * h, h, eye=eye_line)


class SettingsTest(unittest.TestCase):
    def test_defaults_are_calm_but_stay_with_a_walking_person(self):
        s = Settings()
        self.assertEqual((s.max_pan, s.max_tilt, s.max_zoom), (5, 4, 2))

    def test_a_value_out_of_bounds_changes_nothing(self):
        s = Settings()
        with self.assertRaises(ValueError):
            s.update({'max_pan': 7, 'max_tilt': 99})
        self.assertEqual(s.max_pan, 5)

    def test_a_shot_of_the_former_table_is_refused_so_a_saved_one_cannot_change_its_framing_silently(self):
        for former in ('extreme_close_up', 'close_up', 'medium_close_up', 'medium', 'medium_long',
                       'full', 'wide', 'extreme_wide', 'full_shot', 'extreme_long'):
            with self.assertRaises(ValueError, msg=former):
                Settings().update({'shot': former})

    def test_values_are_checked(self):
        s = Settings()
        for bad in ({'mode': 'some'}, {'shot': 'huge'}, {'delay': 'x'}, {'delay': float('nan')},
                    {'max_pan': True}, {'min_confidence': 0}, {'dead_zone': 31}):
            with self.assertRaises(ValueError, msg=bad):
                s.update(bad)

    def test_numbers_may_come_as_strings(self):
        s = Settings()
        s.update({'max_pan': '4', 'delay': '2.5'})
        self.assertEqual((s.max_pan, s.delay), (4, 2.5))


class StreamParsing(unittest.TestCase):
    def test_events_join_data_lines_and_skip_comments(self):
        lines = [': keepalive', 'event: faces', 'data: {"a":', 'data:  1}', '', 'data: x', '', '']
        self.assertEqual(list(follow.read_events(lines)),
                         [('faces', '{"a":\n 1}'), ('message', 'x')])

    def test_detection_in_fractions_of_the_picture(self):
        data = {'version': 1, 'width': 1920, 'height': 1080, 'latencyMs': 23, 'faces': [
            {'id': 7, 'confidence': 0.93, 'box': {'x': 864, 'y': 300, 'width': 192, 'height': 216},
             'landmarks': {'rightEye': {'x': 960, 'y': 350}, 'leftEye': {'x': 1056, 'y': 360}}}]}
        d = follow.parse_detection(data, 5.0)
        f = d.faces[0]
        self.assertAlmostEqual(f.cx, 0.5)
        self.assertAlmostEqual(f.h, 0.2)
        self.assertAlmostEqual(f.eye_y, 355 / 1080)
        self.assertEqual((d.latency_ms, d.received), (23, 5.0))

    def test_without_landmarks_the_eyes_are_placed_in_the_box(self):
        data = {'version': 1, 'width': 100, 'height': 100, 'faces': [
            {'id': 1, 'confidence': 1, 'box': {'x': 0, 'y': 10, 'width': 20, 'height': 20}}]}
        self.assertAlmostEqual(follow.parse_detection(data, 0).faces[0].eye_y, 0.10 + 0.38 * 0.2)

    def test_a_number_that_is_not_finite_is_refused(self):
        for bad in ('NaN', 'Infinity', '-Infinity'):
            data = {'version': 1, 'width': 100, 'height': 100, 'faces': [
                {'id': 1, 'confidence': 1, 'box': {'x': float(bad), 'y': 10, 'width': 20, 'height': 20}}]}
            with self.assertRaises(ValueError, msg=bad):
                follow.parse_detection(data, 0)
        eyes = {'version': 1, 'width': 100, 'height': 100, 'faces': [
            {'id': 1, 'confidence': 1, 'box': {'x': 1, 'y': 10, 'width': 20, 'height': 20},
             'landmarks': {'rightEye': {'x': 1, 'y': float('nan')}, 'leftEye': {'x': 1, 'y': 1}}}]}
        with self.assertRaises(ValueError):
            follow.parse_detection(eyes, 0)

    def test_a_latency_that_is_not_a_finite_nonnegative_number_is_refused(self):
        # step() adds the latency to the lag, so a bad one would raise there
        # on every tick instead of being treated as an unreadable event.
        for bad in ('bad', float('nan'), float('inf'), -1, {}, [1]):
            with self.assertRaises((ValueError, TypeError), msg=repr(bad)):
                follow.parse_detection({'version': 1, 'width': 1, 'height': 1, 'faces': [], 'latencyMs': bad}, 0)
        data = {'version': 1, 'width': 1, 'height': 1, 'faces': []}
        self.assertIsNone(follow.parse_detection(data, 0).latency_ms)
        self.assertEqual(follow.parse_detection(dict(data, latencyMs=12), 0).latency_ms, 12)

    def test_another_version_is_refused(self):
        with self.assertRaises(ValueError):
            follow.parse_detection({'version': 2, 'width': 1, 'height': 1, 'faces': []}, 0)


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.s = Settings()
        self.s.update({'delay': 1.0, 'max_pan': 10, 'max_tilt': 10, 'max_zoom': 4})
        self.t = Tracker(self.s)

    def run_for(self, faces, start, seconds, step=0.1):
        out = None
        now = start
        while now <= start + seconds + 1e-9:
            seen(self.t, faces, now)
            out = self.t.step(now)
            now += step
        return out

    def first_move(self, faces, start, seconds, step=0.1):
        """The first drive that moves the camera, or the last idle one, with its state."""
        out = None
        now = start
        while now <= start + seconds + 1e-9:
            seen(self.t, faces, now)
            out = self.t.step(now)
            if not out[0].idle():
                break
            now += step
        return out

    def test_a_framed_face_is_left_alone(self):
        drive, state, _ = self.run_for([settled()], 0, 3)
        self.assertTrue(drive.idle())
        self.assertEqual(state, 'in_position')

    def off_by(self, dx, dy, aspect):
        """The state of a tracker that sees a settled face dx and dy of a picture
        width and height away from the goal, in a frame of the given shape."""
        _, h, eye_line, x = follow.SHOTS['waist_shot']
        t = Tracker(self.s)
        states = []
        for k in range(20):
            now = k * 0.1
            t.observe(Detection([face(1, x + dx, eye_line + 0.12 * h + dy, h, eye=eye_line + dy)], 20, now, aspect))
            states.append(t.step(now)[1])
        return 'moving' if 'moving' in states else states[-1]

    def test_the_dead_zone_is_as_wide_in_pixels_across_as_up_and_down(self):
        # 4 % of the width is more than 5 % of the height in a 16:9 picture.
        self.assertEqual(self.off_by(0.04, 0, 16 / 9), 'moving')
        self.assertEqual(self.off_by(0, 0.04, 16 / 9), 'in_position')
        # The other way round in a portrait picture.
        self.assertEqual(self.off_by(0, 0.04, 9 / 16), 'moving')
        self.assertEqual(self.off_by(0.04, 0, 9 / 16), 'in_position')
        self.assertEqual(self.off_by(0.04, 0, 1.0), 'in_position')
        self.assertEqual(self.off_by(0, 0.04, 1.0), 'in_position')

    def zoom_state(self, size_error, dead_zone):
        """The state of a tracker that sees a face size_error too big, in a settled picture."""
        self.s.update({'dead_zone': dead_zone, 'max_zoom': 4})
        _, h, eye_line, x = follow.SHOTS['waist_shot']
        t = Tracker(self.s)
        state, first = None, {}
        for k in range(20):
            now = k * 0.1
            hh = h * (1 + size_error)
            t.observe(Detection([face(1, x, eye_line + 0.12 * hh, hh, eye=eye_line)], 20, now))
            drive, state, _ = t.step(now)
            first = first or ways(drive)
        return state, first.get('zoom', 0)

    def test_the_dead_zone_is_also_the_size_error_the_zoom_leaves_alone(self):
        self.assertEqual(self.zoom_state(0.03, 5), ('in_position', 0))
        self.assertEqual(self.zoom_state(0.09, 5), ('moving', -1))
        self.assertEqual(self.zoom_state(-0.09, 5), ('moving', 1))
        # A wider setting leaves the same error alone.
        self.assertEqual(self.zoom_state(0.09, 15), ('in_position', 0))

    def test_the_dead_zone_is_a_circle_not_a_square(self):
        # Inside the square of 5 % on each axis, outside the circle of 5 %.
        self.assertEqual(self.off_by(0.04, 0.04, 1.0), 'moving')
        self.assertEqual(self.off_by(0.049, 0, 1.0), 'in_position')
        self.assertEqual(self.off_by(0.03, 0.03, 1.0), 'in_position')

    def test_an_axis_that_is_close_in_is_not_driven_while_the_other_one_closes(self):
        _, h, eye_line, x = follow.SHOTS['waist_shot']
        t = Tracker(self.s)
        for k in range(20):
            now = k * 0.1
            t.observe(Detection([face(1, x + 0.002, eye_line + 0.12 * h + 0.3, h, eye=eye_line + 0.3)], 20, now))
            drive, state, _ = t.step(now)
            if not drive.idle():
                break
        self.assertEqual((state, ways(drive)), ('moving', {'tilt': 1}))

    def test_a_frame_shape_that_overflows_is_refused(self):
        for width, height in ((1e-200, 1e200), (1e200, 1e-200)):
            event = {'version': 1, 'width': width, 'height': height, 'faces': []}
            with self.assertRaises(ValueError, msg=(width, height)):
                follow.parse_detection(event, 0)

    def test_the_view_carries_the_frame_shape_for_drawing_the_dead_zone(self):
        t = Tracker(self.s)
        t.observe(Detection([settled()], 20, 0, 16 / 9))
        self.assertAlmostEqual(t.view()['aspect'], 16 / 9)

    def test_the_frame_shape_is_read_from_the_event(self):
        event = {'version': 1, 'width': 1920, 'height': 1080, 'faces': [
            {'id': 1, 'confidence': 1, 'box': {'x': 10, 'y': 10, 'width': 10, 'height': 10}}]}
        self.assertAlmostEqual(follow.parse_detection(event, 0).aspect, 16 / 9)

    def test_nothing_moves_before_the_delay_has_passed(self):
        drive, state, wait = self.run_for([face(1, 0.8, 0.5, 0.18)], 0, 0.5)
        self.assertTrue(drive.idle())
        self.assertEqual(state, 'waiting')
        self.assertGreater(wait, 0.3)

    def test_nothing_moving_means_every_axis_waits(self):
        self.s.update({'delay': 3.0})
        seen(self.t, [face(1, 0.8, 0.5, 0.05, eye=0.38)], 0)
        self.assertEqual(self.t.step(0.1)[1], 'waiting')

    def test_a_face_that_returns_before_the_delay_never_moves_the_camera(self):
        away, home = [face(1, 0.8, 0.5, 0.18)], [settled()]
        for k in range(5):
            self.run_for(away, k * 1.6, 0.6)
            drive, state, _ = self.run_for(home, k * 1.6 + 0.7, 0.8)
            self.assertTrue(drive.idle())

    def test_pan_follows_the_face_after_the_delay_and_never_beyond_the_maximum(self):
        drive, state, _ = self.first_move([face(1, 0.95, 0.5, 0.18)], 0, 1.5)
        self.assertEqual(state, 'moving')
        self.assertEqual(ways(drive)['pan'], 1)
        self.assertLessEqual(drive.nudge['pan'][1], 10)
        self.t = Tracker(self.s)
        drive, _, _ = self.first_move([face(1, 0.05, 0.5, 0.18)], 10, 1.5)
        self.assertEqual(ways(drive)['pan'], -1)

    def test_speed_eases_down_close_to_the_target(self):
        side = follow.COUNTS_PER_SIDE
        far, near = (Studio(pan=share * side, height=0.25, zoom=0, max_pan=10).run(1).sent[0][1] for share in (0.6, 0.1))
        self.assertEqual(far.pan_speed, 10)
        self.assertLess(near.pan_speed, 10)

    def test_a_shot_places_the_face_at_its_horizontal_position(self):
        shots = dict(follow.SHOTS, left_third=('Left third', 0.25, 0.25, 0.30))
        with unittest.mock.patch.dict(follow.SHOTS, shots):
            self.s.update({'shot': 'left_third'})
            self.assertEqual(self.t.goal()['x'], 0.30)
            # A face in the middle is right of the wanted place: the camera pans right.
            drive, state, _ = self.first_move([settled('waist_shot')], 0, 1.5)
            self.assertEqual((state, ways(drive)), ('moving', {'pan': 1}))
            # A face at the wanted place stays put.
            self.t = Tracker(self.s)
            drive, state, _ = self.run_for([settled('left_third')], 0, 3)
            self.assertEqual((state, ways(drive)), ('in_position', {}))

    def test_every_shot_names_a_horizontal_position_inside_the_picture(self):
        for key, (label, h, eye_line, x) in follow.SHOTS.items():
            self.assertTrue(0 < x < 1, key)
            self.assertTrue(label.strip(), key)

    def test_a_face_below_the_eye_line_tilts_down(self):
        _, h, line, _ = follow.SHOTS['waist_shot']
        drive, _, _ = self.first_move([face(1, 0.5, 0.8, h, eye=line + 0.3)], 0, 1.5)
        self.assertEqual(ways(drive), {'tilt': 1})

    def zoomed(self, faces, start):
        return ways(self.first_move(faces, start, 1.5)[0])

    def test_zoom_speed_zero_still_zooms_and_off_does_not(self):
        small = [face(1, 0.5, 0.28, 0.18, eye=0.25)]
        self.s.update({'max_zoom': 0})
        drive = self.first_move(small, 0, 1.5)[0]
        self.assertEqual((ways(drive), drive.nudge['zoom'][1]), ({'zoom': 1}, 1))
        self.s.update({'max_zoom': -1})
        self.t = Tracker(self.s)
        self.assertEqual(self.zoomed(small, 10), {})
        self.assertRaises(ValueError, self.s.update, {'max_zoom': -2})

    def test_a_big_face_is_zoomed_out_before_it_is_placed_and_a_small_one_placed_first(self):
        self.assertEqual(self.zoomed([face(1, 0.7, 0.4, 0.5, eye=0.25)], 0), {'zoom': -1})
        self.t = Tracker(self.s)
        self.assertEqual(self.zoomed([face(1, 0.7, 0.28, 0.18, eye=0.25)], 10), {'pan': 1})

    def test_the_shot_size_decides_how_big_the_face_should_be(self):
        self.assertEqual(self.zoomed([settled('waist_shot')], 0), {})
        # The same face, put on the other shot's eye line, is too small for it.
        self.s.update({'shot': 'head_and_shoulders'})
        _, h, eye_line, x = follow.SHOTS['head_and_shoulders']
        self.t = Tracker(self.s)
        self.assertEqual(self.zoomed([face(1, x, eye_line + 0.03, 0.25, eye=eye_line)], 10), {'zoom': 1})

    def test_no_face_or_a_stale_detection_stops_the_camera(self):
        self.run_for([face(1, 0.95, 0.5, 0.18)], 0, 1.5)
        seen(self.t, [], 2.0)
        self.assertEqual(self.t.step(2.0)[1:], ('no_face', None))
        self.assertTrue(self.t.step(2.0)[0].idle())
        self.run_for([face(1, 0.95, 0.5, 0.18)], 5, 1.5)
        self.assertEqual(self.t.step(5 + 1.5 + follow.STALE + 0.1)[1], 'no_face')

    def test_faces_below_the_minimum_confidence_do_not_count(self):
        self.s.update({'min_confidence': 0.8})
        _, state, _ = self.run_for([face(1, 0.95, 0.5, 0.18, confidence=0.5)], 0, 2)
        self.assertEqual(state, 'no_face')

    def test_biggest_mode_follows_the_biggest_and_keeps_it_unless_clearly_beaten(self):
        a, b = face(1, 0.2, 0.5, 0.18, eye=0.38), face(2, 0.8, 0.5, 0.17, eye=0.38)
        seen(self.t, [a, b], 0)
        self.assertEqual(self.t.followed, 1)
        b2 = face(2, 0.8, 0.5, 0.19, eye=0.38)
        seen(self.t, [a, b2], 0.1)
        self.assertEqual(self.t.followed, 1)
        b3 = face(2, 0.8, 0.5, 0.30, eye=0.38)
        seen(self.t, [a, b3], 0.2)
        self.assertEqual(self.t.followed, 2)

    def test_all_mode_centres_the_group_and_zooms_out_to_fit_it(self):
        self.s.update({'mode': 'all', 'shot': 'head_and_shoulders'})
        faces = [face(1, 0.02, 0.5, 0.3, eye=0.38), face(2, 0.98, 0.5, 0.3, eye=0.38)]
        # Two close-ups cannot fit side by side, so it zooms out although a
        # single face of this size asks to zoom in.
        self.assertEqual(self.zoomed(faces, 0), {'zoom': -1})
        self.t = Tracker(self.s)
        self.assertEqual(self.zoomed([face(1, 0.5, 0.43, 0.3, eye=0.4)], 10), {'zoom': 1})

    def test_all_mode_keeps_faces_in_the_picture_when_the_eye_line_is_not_centred(self):
        # The average eye line is put on the shot's eye line, so a group that
        # is spread vertically needs the room above and below that line, not
        # a share of the picture around its middle.
        import math
        self.s.update({'mode': 'all', 'shot': 'waist_shot'})
        faces = [face(1, 0.3, 0.075 + 0.12 * 0.18, 0.18, eye=0.075), face(2, 0.7, 0.885 + 0.12 * 0.18, 0.18, eye=0.885)]
        seen(self.t, faces, 0)
        factor = math.exp(self.t.seen[2])
        avg_eye = (0.075 + 0.885) / 2
        eye_line = follow.SHOTS['waist_shot'][2]
        for f in faces:
            top = eye_line + factor * (f.top - avg_eye)
            bottom = eye_line + factor * (f.bottom - avg_eye)
            self.assertGreaterEqual(top, 0)
            self.assertLessEqual(bottom, 1)

    def test_all_mode_keeps_faces_in_the_picture_when_the_shot_is_off_centre(self):
        import math
        shots = dict(follow.SHOTS, left_third=('Left third', 0.40, 0.25, 0.25))
        with unittest.mock.patch.dict(follow.SHOTS, shots):
            self.s.update({'mode': 'all', 'shot': 'left_third'})
            faces = [face(1, 0.3, 0.5, 0.18, eye=0.45), face(2, 0.7, 0.5, 0.18, eye=0.45)]
            seen(self.t, faces, 0)
            factor = math.exp(self.t.seen[2])
            x = (min(f.left for f in faces) + max(f.right for f in faces)) / 2
            for f in faces:
                self.assertGreaterEqual(0.25 + factor * (f.left - x), 0)
                self.assertLessEqual(0.25 + factor * (f.right - x), 1)

    def test_inverting_is_not_the_trackers_business(self):
        self.assertFalse(hasattr(self.s, 'invert_pan'))


class FakeResponse:
    def __init__(self, status, lines):
        self.status_code, self.lines = status, lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_lines(self, decode_unicode=False):
        return iter(self.lines)


class StreamReading(unittest.TestCase):
    EVENT = json.dumps({'version': 1, 'width': 100, 'height': 100, 'faces': [
        {'id': 1, 'confidence': 1, 'box': {'x': 10, 'y': 10, 'width': 10, 'height': 10}}]})

    def read(self, responses, key='', stops_after=1):
        calls, got, states = [], [], []

        def get(url, **kw):
            calls.append(kw['headers'])
            return responses[min(len(calls), len(responses)) - 1]

        sleeps = []

        def sleep(s):
            sleeps.append(s)

        follow.stream_events('http://x/events', key, lambda: len(calls) >= stops_after and bool(sleeps) or len(calls) > stops_after,
                             got.append, lambda s, d: states.append((s, d)), get, sleep=sleep)
        return calls, got, states, sleeps

    def test_faces_events_become_detections_and_the_key_is_sent_as_bearer(self):
        ok = FakeResponse(200, [': hi', 'event: faces', 'data: ' + self.EVENT, '', 'event: other', 'data: 1', ''])
        calls, got, states, _ = self.read([ok], key='secret')
        self.assertEqual(calls[0]['Authorization'], 'Bearer secret')
        self.assertEqual(len(got), 1)
        self.assertIn(('connected', ''), states)

    def test_no_key_sends_no_authorization(self):
        calls, *_ = self.read([FakeResponse(200, [])])
        self.assertNotIn('Authorization', calls[0])

    def test_a_refused_key_is_reported_and_retried_after_a_pause(self):
        _, got, states, sleeps = self.read([FakeResponse(401, [])])
        self.assertEqual(got, [])
        self.assertIn('key refused', states[-1][1])
        self.assertEqual(sleeps, [1.0])

    def test_an_unreadable_event_is_reported_and_the_stream_goes_on(self):
        bad = FakeResponse(200, ['event: faces', 'data: {nope', '', 'event: faces', 'data: ' + self.EVENT, ''])
        _, got, states, _ = self.read([bad])
        self.assertEqual(len(got), 1)
        self.assertTrue(any(s == 'error' and 'unreadable' in d for s, d in states))

    def test_a_stream_that_only_sends_keepalives_can_still_be_stopped(self):
        consumed = []

        def keepalives():
            for _ in range(100):
                consumed.append(1)
                yield ': ka'

        follow.stream_events('http://x/events', '', lambda: len(consumed) >= 3, lambda d: None, lambda s, d: None,
                             lambda url, **kw: FakeResponse(200, keepalives()), sleep=lambda s: None)
        self.assertLess(len(consumed), 10)

    def test_a_good_event_after_an_unreadable_one_restores_the_connected_state(self):
        mixed = FakeResponse(200, ['event: faces', 'data: {nope', '', 'event: faces', 'data: ' + self.EVENT, ''])
        _, _, states, _ = self.read([mixed])
        errors = [i for i, (s, d) in enumerate(states) if s == 'error' and 'unreadable' in d]
        self.assertTrue(errors)
        self.assertEqual(states[errors[0] + 1], ('connected', ''))


class Lens(unittest.TestCase):
    def test_the_table_is_met_and_digital_zoom_goes_on_from_it(self):
        for zoom, times in ((0, 1), (0x2628, 4), (0x3A0A, 15), (0x4000, 30)):
            self.assertAlmostEqual(math.exp(follow.ln_magnification(zoom)), times, places=6)
        # Twelve times more at the end of digital zoom, within the table's rounding.
        self.assertAlmostEqual(math.exp(follow.ln_magnification(follow.ZOOM_MAX)) / 30, 12, delta=0.3)

    def test_the_position_of_a_magnification_is_the_way_back(self):
        for zoom in range(0, follow.ZOOM_MAX, 777):
            self.assertAlmostEqual(follow.zoom_position(follow.ln_magnification(zoom)), zoom, delta=1)
        self.assertEqual(follow.zoom_position(-1), 0)
        self.assertEqual(follow.zoom_position(99), follow.ZOOM_MAX)

    def test_the_room_for_a_zoom_is_what_the_box_edges_leave(self):
        free = 0.5 - follow.EDGE_MARGIN
        self.assertAlmostEqual(follow.room_for((0.4, 0.4, 0.6, 0.6)), free / 0.1)
        self.assertAlmostEqual(follow.room_for((0.1, 0.4, 0.6, 0.6)), free / 0.4)


class Studio:
    """A camera and a face in the world. The face sits at a pan and tilt
    count, height is what it fills of the picture at magnification 1, and the
    picture shows both DELAY seconds late. The camera's own counts per side may
    differ from the ones follow.py assumes, by the factor counts."""

    DELAY = 0.3
    PAN_SPEED = 1.0       # how much faster it is than follow.py assumes
    ZOOM_SPEED = 1.0
    LENS_OFF = 0.0        # ln the lens is off by at the most between its ends

    def __init__(self, pan=0.0, tilt=0.0, height=0.02, zoom=9000.0, counts=1.0, shot='waist_shot', top=follow.ZOOM_MAX, **settings):
        self.face = [pan, tilt]
        self.height, self.counts, self.top = height, counts, top
        self.camera = {'pan': 0.0, 'tilt': 0.0, 'zoom': float(zoom)}
        self.target = dict(self.camera)
        self.speeds = {'pan': 1, 'tilt': 1}
        self.zooming = (0, 0)      # (direction, speed) while going by position
        self.pulse = {}            # axis: (direction, speed, end)
        self.walk = (0.0, 0.0)     # counts per second
        s = Settings()
        s.update(dict({'delay': 0.0, 'max_pan': 6, 'max_tilt': 6, 'max_zoom': 5, 'shot': shot}, **settings))
        self.tracker = Tracker(s)
        self.now, self.past, self.sent, self.lost = 100.0, [], [], 0
        self.state = None

    def side(self, zoom):
        return follow.COUNTS_PER_SIDE * self.counts / math.exp(self.ln(zoom))

    def ln(self, zoom):
        return follow.ln_magnification(zoom) + self.LENS_OFF * math.sin(math.pi * min(zoom / 0x4000, 1.0))

    def rate(self, axis, fast):
        """Counts per second at a speed."""
        if axis == 'zoom':
            return follow.ZOOM_RATE * max(1, fast - 1) * self.ZOOM_SPEED
        return (follow.PAN_RATE + follow.PAN_RATE_STEP * fast) * self.PAN_SPEED

    def picture(self):
        """Middle, eye line and height of the face, in fractions of a 16:9 picture."""
        camera, (pan, tilt) = next((p for p in reversed(self.past) if p[0] <= self.now - self.DELAY), self.past[0])[1:]
        side = self.side(camera['zoom'])
        return (0.5 + (pan - camera['pan']) / side * 9 / 16, 0.5 - (tilt - camera['tilt']) / side,
                self.height * math.exp(self.ln(camera['zoom'])))

    def run(self, seconds, by_position=True, blink=None):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now += 0.1
            for i in range(2):
                self.face[i] += self.walk[i] * 0.1
            self._move(by_position)
            self.past.append((self.now, dict(self.camera), tuple(self.face)))
            x, y, h = self.picture()
            inside = 0 < x < 1 and 0 < y < 1
            self.lost += not inside
            faces = [face(1, x, y + 0.12 * h, h, eye=y)] if inside and not (blink and blink(len(self.past))) else []
            self.tracker.observe(Detection(faces, 0, self.now, 16 / 9))
            position = dict({k: round(v) for k, v in self.camera.items()}, at=self.now) if by_position else None
            drive, self.state, _ = self.tracker.step(self.now, position, by_position)
            self._take(drive, by_position)
        return self

    def _move(self, by_position):
        for axis in ('pan', 'tilt'):
            if by_position:
                most = self.rate(axis, self.speeds[axis]) * 0.1
                self.camera[axis] += max(-most, min(most, self.target[axis] - self.camera[axis]))
            else:
                self.camera[axis] += self._nudged(axis)
        direction, fast = self.zooming
        self.camera['zoom'] += direction * self.rate('zoom', fast) * 0.1 if by_position else self._nudged('zoom')
        self.camera['zoom'] = max(0.0, min(float(self.top), self.camera['zoom']))

    def _take(self, drive, by_position):
        if by_position:
            if drive.to is not None:
                self.target['pan'], self.target['tilt'] = drive.to
                self.speeds = {'pan': drive.pan_speed, 'tilt': drive.tilt_speed}
                self.sent.append((self.now, drive))
            self.zooming = drive.zoom
            return
        if drive.nudge:
            self.pulse = {axis: (direction * (-1 if axis == 'tilt' else 1), fast, self.now + seconds)
                          for axis, (direction, fast, seconds) in drive.nudge.items()}
            self.sent.append((self.now, drive))

    def _nudged(self, axis):
        """Counts an axis went in the last tenth of a second."""
        direction, fast, until = self.pulse.get(axis, (0, 0, 0.0))
        return direction * self.rate(axis, fast) * min(0.1, max(0.0, until - (self.now - 0.1)))

    def off(self):
        """How far the face is from its mark, in shorter sides, and its size error."""
        _, want, eye_line, goal_x = follow.SHOTS[self.tracker.s.shot]
        x, y, h = self.picture()
        return math.hypot((x - goal_x) * 16 / 9, y - eye_line), math.log(want / h)


class ByPosition(unittest.TestCase):
    def framed(self, studio, tolerance=0.06):
        distance, size = studio.off()
        self.assertLess(distance, tolerance)
        self.assertLess(abs(size), tolerance)
        self.assertEqual(studio.state, 'in_position')

    def test_one_move_frames_the_face_and_nothing_is_corrected_after_it(self):
        # With a lens that is not quite the one assumed either: the target
        # follows the picture while the camera still moves.
        for pan, tilt, height, zoom in ((60, -40, 0.05, 9000), (0, 0, 0.03, 6000), (0, 0, 0.05, 1000)):
            for lens_off in (-0.12, 0.0, 0.12):
                studio = Studio(pan=pan, tilt=tilt, height=height, zoom=zoom)
                studio.LENS_OFF, starts, still, paused = lens_off, 0, 10, 10
                while studio.now < 120:
                    before = dict(studio.camera)
                    studio.run(0.1)
                    still = still + 1 if studio.camera == before else 0
                    starts += still == 0 and paused >= 5
                    paused = still
                with self.subTest(zoom=zoom, lens_off=lens_off):
                    self.framed(studio)
                    self.assertEqual(starts, 1)
                    self.assertEqual(studio.lost, 0)

    def test_a_zoom_in_from_the_side_is_one_move_of_pan_and_tilt(self):
        # They go to where the face belongs at the end of the zoom, not at the
        # end of what there is room for yet.
        for pan in (600, -500):
            studio = Studio(pan=pan, tilt=150, height=0.03, zoom=1500, max_pan=5, max_tilt=4).run(30)
            self.framed(studio)
            self.assertEqual(len(studio.sent), 1, pan)

    def test_a_fast_tilt_does_not_take_the_face_out_of_the_picture_before_the_zoom_is_out(self):
        studio = Studio(pan=60, tilt=-40, height=0.05, zoom=12000, shot='medium_long_shot', max_pan=20, max_tilt=20)
        self.framed(studio.run(20))
        self.assertEqual(studio.lost, 0)

    def test_a_small_face_off_to_the_side_is_zoomed_in_on_without_leaving_the_picture(self):
        studio = Studio(pan=900, tilt=300, height=0.02, zoom=0).run(60)
        self.framed(studio)
        self.assertEqual(studio.lost, 0)

    def test_it_settles_at_every_zoom_with_a_camera_that_differs_from_the_model(self):
        for counts in (0.75, 1.3):
            for zoom in (0, 5000, 10000, 15000, 22000):
                times = math.exp(follow.ln_magnification(zoom))
                side = follow.COUNTS_PER_SIDE / times
                studio = Studio(pan=0.4 * side, tilt=0.2 * side, height=0.2 / times, zoom=zoom, counts=counts).run(40)
                with self.subTest(counts=counts, zoom=zoom):
                    self.framed(studio)
                    self.assertEqual(studio.lost, 0)

    def test_a_face_that_moves_during_a_move_does_not_spoil_the_next_ones(self):
        studio = Studio(pan=300, height=0.05, zoom=11000)
        for k in range(12):
            studio.walk = ((25.0, -25.0)[k % 2], 0.0)
            studio.run(1.5)
        studio.walk = (0.0, 0.0)
        before = len(studio.sent)
        studio.run(12)
        self.framed(studio)
        self.assertLessEqual(len(studio.sent) - before, 3)

    def test_a_long_move_is_aimed_anew_when_the_face_walks_on(self):
        studio = Studio(pan=900, height=0.25, zoom=0, max_pan=1)
        studio.run(3)
        studio.walk = (-150.0, 0.0)
        studio.run(12)         # the face is now on the other side
        studio.walk = (0.0, 0.0)
        self.assertGreater(len(studio.sent), 1)
        self.assertLess(studio.target['pan'], 0)

    def test_pan_and_tilt_end_together_at_speeds_within_the_limits(self):
        drive = Studio(pan=800, tilt=200, height=0.25, zoom=0, max_pan=8, max_tilt=8).run(3).sent[0][1]
        ways = [abs(v) for v in drive.to]
        self.assertAlmostEqual(ways[0] / drive.pan_speed, ways[1] / drive.tilt_speed, delta=0.35 * ways[0] / drive.pan_speed)
        self.assertLessEqual(max(drive.pan_speed, drive.tilt_speed), 8)

    def test_a_face_dropped_now_and_then_is_still_framed(self):
        self.framed(Studio(pan=300, tilt=-60, height=0.05, zoom=8000).run(40, blink=lambda k: k % 7 == 0))

    def test_a_camera_without_digital_zoom_is_not_asked_beyond_its_end_for_ever(self):
        studio = Studio(height=0.004, zoom=15000, top=0x4000, pan=5).run(30)
        self.assertEqual(studio.state, 'in_position')
        self.assertLess(studio.off()[0], 0.06)

    def test_one_zoom_that_does_not_begin_is_not_taken_for_the_end(self):
        studio = Studio(height=0.02, zoom=9000)
        studio.ZOOM_SPEED = 0.0
        studio.run(1.5)
        studio.ZOOM_SPEED = Studio.ZOOM_SPEED
        self.framed(studio.run(40))

    def test_a_move_that_ends_without_a_zoom_under_way_says_nothing_about_its_end(self):
        # A size that varies raises the target of a zoom that is over.
        move, here = follow.ByPosition(), {'pan': 0, 'tilt': 0, 'zoom': 5000}
        move.start, move.target = here, dict(here, zoom=5200)
        for _ in range(3):
            move._check_top(here)
        self.assertEqual(move.top, follow.ZOOM_MAX)
        move.going = {'zoom': 1}
        move._check_top(here)
        move.going = {}
        move._check_top(dict(here, zoom=5200))   # one that arrived in between
        move.going = {'zoom': 1}
        move._check_top(here)
        self.assertEqual(move.top, follow.ZOOM_MAX)
        move._check_top(here)
        self.assertEqual(move.top, 5000)

    def test_the_zoom_runs_at_one_speed_and_only_slows_down_at_the_end(self):
        studio, speeds = Studio(pan=100, height=0.05, zoom=11000, shot='knee_shot', max_pan=2), []
        while studio.now < 130:
            speeds.append(studio.run(0.1).zooming)
        self.assertEqual({direction for direction, _ in speeds}, {0, -1})
        run = [fast for direction, fast in speeds if direction]
        self.assertEqual(run, sorted(run, reverse=True))
        self.assertLess(run[-1], run[0])
        self.assertEqual(speeds[-1], (0, 0))
        self.framed(studio)

    def test_pan_and_zoom_end_at_about_the_same_time(self):
        # A slow zoom out with a short pan, a short zoom in with a slow pan.
        for pan, height, zoom, zoom_top, pan_top in ((60, 0.05, 9000, 0, 20), (450, 0.08, 1000, 7, 1)):
            studio = Studio(pan=pan, height=height, zoom=zoom, shot='knee_shot', max_zoom=zoom_top, max_pan=pan_top)
            ends = {}
            while studio.now < 160:
                before = dict(studio.camera)
                studio.run(0.1)
                ends.update({axis: studio.now for axis in ('pan', 'tilt', 'zoom') if studio.camera[axis] != before[axis]})
            with self.subTest(pan=pan):
                self.assertAlmostEqual(max(ends['pan'], ends['tilt']), ends['zoom'], delta=0.25 * (max(ends.values()) - 100))

    def test_a_zoom_goes_on_to_its_end_and_stops_when_the_face_is_lost(self):
        studio = Studio(pan=0, height=0.05, zoom=11000, shot='knee_shot').run(1)
        self.assertEqual(studio.zooming[0], -1)
        goal = studio.tracker.by_position.target['zoom']
        self.assertGreater(studio.camera['zoom'] - goal, 500)
        studio.run(30, blink=lambda k: True)
        self.assertEqual(studio.zooming, (0, 0))
        self.assertAlmostEqual(studio.camera['zoom'], goal, delta=50)

    def test_the_zoom_never_runs_faster_than_allowed(self):
        for height in range(20, 120):
            studio = Studio(height=height / 1000, zoom=9000, max_zoom=1).run(1)
            self.assertLessEqual(studio.tracker.by_position.speeds['zoom'], 2, height)

    def test_zoom_off_leaves_the_zoom_alone(self):
        studio = Studio(pan=200, height=0.02, zoom=5000, max_zoom=-1).run(20)
        self.assertEqual(studio.camera['zoom'], 5000)
        self.assertLess(studio.off()[0], 0.06)
        self.assertEqual(studio.state, 'in_position')

    def test_a_camera_that_does_not_answer_for_a_moment_has_not_arrived(self):
        move = follow.ByPosition()
        move.going = {'pan': 1}
        move.target, move.sent, move.start = {'pan': 700, 'tilt': 0, 'zoom': 0}, 0.0, {'pan': 0, 'tilt': 0, 'zoom': 0}
        for tenth in range(12):
            move.note(tenth / 10, {'pan': 15 * tenth, 'tilt': 0, 'zoom': 0, 'at': tenth / 10})
        for tenth in range(12, 20):
            move.note(tenth / 10, {'pan': 165, 'tilt': 0, 'zoom': 0, 'at': 1.1})
        self.assertIsNotNone(move.target)

    def test_the_page_is_told_which_way_the_camera_goes(self):
        studio = Studio(pan=400, tilt=-100, height=0.12, zoom=0, max_pan=1).run(1.5)
        self.assertEqual(studio.tracker.going(), {'pan': 1, 'tilt': 1, 'zoom': 1})
        studio.run(40)
        self.assertEqual(studio.tracker.going(), {})

    def test_a_shot_beyond_the_end_of_the_zoom_is_told(self):
        wide = Studio(height=0.4, zoom=3000)
        limits = set()
        while wide.camera['zoom'] > 200:
            limits.add(wide.run(0.1).tracker.by_position.limit)
        self.assertEqual(limits, {0})     # not before the end is reached
        self.assertEqual(wide.run(10).tracker.by_position.limit, -1)
        self.assertEqual(wide.state, 'in_position')
        wide.height = 0.25                # a step back, and the shot fits
        self.assertEqual(wide.run(10).tracker.by_position.limit, 0)
        wide.height = 0.4
        self.assertEqual(wide.run(10).tracker.by_position.limit, -1)
        self.assertEqual(wide.run(3, blink=lambda k: True).tracker.by_position.limit, 0)
        self.assertEqual(Studio(height=0.4, zoom=0, max_zoom=-1).run(5).tracker.by_position.limit, 0)
        self.assertEqual(Studio(height=0.0005, zoom=follow.ZOOM_MAX).run(5).tracker.by_position.limit, 1)

    def test_a_pan_at_its_end_does_not_keep_the_zoom_from_beginning(self):
        studio = Studio(pan=200, height=0.055, zoom=9000)
        rate, studio.rate = studio.rate, lambda axis, fast: 0.0 if axis == 'pan' else rate(axis, fast)
        studio.run(30)
        self.assertLess(abs(studio.off()[1]), 0.06)
        self.assertEqual(studio.tracker.by_position.top, follow.ZOOM_MAX)

    def test_a_head_that_turns_does_not_make_the_zoom_restless_during_a_chase(self):
        height = 0.25 / math.exp(follow.ln_magnification(3000))
        studio, zooming = Studio(height=height, zoom=3000, max_pan=1).run(5), 0
        studio.walk = (60.0, 0.0)
        studio.run(2)
        for tenth in range(200):
            studio.height = height * (1 + 0.09 * math.sin(tenth / 8))
            zooming += studio.run(0.1).zooming != (0, 0)
        self.assertEqual(studio.state, 'moving')
        self.assertEqual(zooming, 0)

    def test_the_size_is_kept_while_the_camera_chases_a_walking_face(self):
        studio = Studio(height=0.25 / math.exp(follow.ln_magnification(3000)), zoom=3000, max_pan=1).run(5)
        studio.walk = (60.0, 0.0)
        for _ in range(300):
            studio.height *= 1.002
            studio.run(0.1)
        self.assertLess(abs(studio.off()[1]), 0.3)

    def test_nothing_moves_without_a_fresh_position(self):
        t = Tracker(Settings())
        seen(t, [face(1, 0.9, 0.5, 0.2)], 10.0)
        self.assertEqual(t.step(10.0, None, True)[1], 'no_position')
        old = {'pan': 0, 'tilt': 0, 'zoom': 0, 'at': 10.0 - follow.POSITION_STALE - 0.1}
        self.assertEqual(t.step(10.0, old, True)[1], 'no_position')


class ByTime(unittest.TestCase):
    """The same studio, with nothing said about where the camera is."""

    def framed(self, studio, tolerance=0.06):
        distance, size = studio.off()
        self.assertLess(distance, tolerance)
        self.assertLess(abs(size), tolerance)

    def test_a_face_is_framed_at_any_zoom_without_leaving_the_picture(self):
        for zoom in (0, 5000, 10000, 15000):
            times = math.exp(follow.ln_magnification(zoom))
            side = follow.COUNTS_PER_SIDE / times
            studio = Studio(pan=0.4 * side, tilt=0.2 * side, height=0.25 / times, zoom=zoom).run(60, False)
            with self.subTest(zoom=zoom):
                self.framed(studio)
                self.assertEqual(studio.lost, 0)

    def test_another_shot_is_reached_in_and_out(self):
        studio = Studio(height=0.05, zoom=9000, pan=60).run(60, False)
        for shot in ('head_and_shoulders', 'medium_long_shot', 'medium_close_shot_left'):
            studio.tracker.s.update({'shot': shot})
            studio.run(90, False)
            with self.subTest(shot=shot):
                self.framed(studio)
                self.assertEqual(studio.lost, 0)

    def test_a_camera_at_its_widest_still_pans_and_tilts(self):
        studio = Studio(pan=600, tilt=200, height=0.35, zoom=0, shot='knee_shot').run(60, False)
        self.assertLess(studio.off()[0], 0.06)

    def test_a_zoom_changes_how_far_a_nudge_is_taken_to_go(self):
        studio = Studio(pan=250, height=0.02, zoom=8000).run(60, False)
        # Zoomed in since: the measured rate is the one at the zoom as it is now.
        now = studio.rate('pan', 1) / studio.side(studio.camera['zoom'])
        rates = studio.tracker.by_time.rate
        self.assertAlmostEqual(rates['pan'] / now, 1.0, delta=0.35)
        before = dict(rates)
        studio.tracker.by_time.nudge, studio.tracker.by_time.scale = {'zoom': (0.7, 1.0)}, 0.0
        studio.tracker.by_time._learn({'zoom': 0.0}, math.log(2))
        self.assertAlmostEqual(rates['pan'], 2 * before['pan'])

    def test_a_far_face_is_reached_in_a_few_long_nudges(self):
        for zoom, most in ((0, 6), (9768, 5)):
            studio = Studio(pan=0.7 * follow.COUNTS_PER_SIDE / math.exp(follow.ln_magnification(zoom)),
                            height=0.25 / math.exp(follow.ln_magnification(zoom)), zoom=zoom).run(40, False)
            with self.subTest(zoom=zoom):
                self.framed(studio)
                self.assertLessEqual(len(studio.sent), most)

    def test_pan_and_tilt_never_run_together_with_a_zoom(self):
        studio = Studio(pan=250, height=0.02, zoom=8000).run(60, False)
        self.framed(studio)
        kinds = {'zoom' if 'zoom' in d.nudge else 'place' for _, d in studio.sent}
        self.assertEqual(kinds, {'zoom', 'place'})
        self.assertFalse(any('zoom' in d.nudge and len(d.nudge) > 1 for _, d in studio.sent))

    def test_a_face_that_paces_is_framed_again_once_it_stands(self):
        studio = Studio(height=0.05, zoom=11000)
        for k in range(12):
            studio.walk = ((25.0, -25.0)[k % 2], 0.0)
            studio.run(1.5, False)
        studio.walk = (0.0, 0.0)
        self.framed(studio.run(30, False))

    def test_a_face_dropped_now_and_then_is_still_framed(self):
        self.framed(Studio(pan=200, height=0.05, zoom=9000).run(60, False, blink=lambda k: k % 7 == 0))

    def test_the_end_of_the_range_does_not_make_the_later_nudges_long(self):
        studio = Studio(pan=60, height=0.05, zoom=11000)
        studio.PAN_SPEED = 0.0
        studio.run(60, False)
        self.assertGreaterEqual(min(studio.tracker.by_time.rate.values()), follow.RATE_MIN)
        # The face is now on the other side and the camera is free again.
        studio.PAN_SPEED = Studio.PAN_SPEED
        studio.face[0] = -60.0
        studio.lost = 0
        studio.run(40, False)
        self.framed(studio)
        self.assertEqual(studio.lost, 0)

    def test_a_zoom_that_was_at_its_widest_does_not_leap_in(self):
        # Too close at the widest zoom for a while, then a step back.
        for seconds in (5, 10, 15, 20, 25, 30, 40):
            for top in (1, 7):
                studio = Studio(height=0.4, zoom=0, max_zoom=top).run(seconds, False)
                studio.height = 0.12
                studio.run(90, False)
                with self.subTest(seconds=seconds, top=top):
                    self.framed(studio)
                    self.assertEqual(studio.lost, 0)


class LostFace(unittest.TestCase):
    """Where a face was last seen says on which side of the picture it went."""

    def setUp(self):
        self.t = Tracker(Settings())

    def see(self, faces, now):
        self.t.observe(Detection(faces, 20, now, 16 / 9))

    def test_a_face_that_vanishes_is_logged_once_with_where_it_was_last_seen(self):
        edge = face(1, 0.04, 0.3, 0.2)
        self.see([edge], 0.0)
        with self.assertLogs('follow', 'INFO') as logged:
            self.see([], 0.1)
            self.see([], 0.2)
        self.assertEqual(len(logged.output), 1)
        self.assertIn('face lost: no face in the detection', logged.output[0])
        self.assertIn('left -0.01 top 0.20 right 0.09 bottom 0.40, height 0.200', logged.output[0])

    def test_a_stream_gone_quiet_is_logged_once_too(self):
        self.see([face(1, 0.5, 0.3, 0.2)], 0.0)
        with self.assertLogs('follow', 'INFO') as logged:
            self.t.step(0.5)
            self.t.step(follow.STALE + 0.5)
            self.t.step(follow.STALE + 0.6)
        self.assertEqual(len(logged.output), 1)
        self.assertIn('no detection for', logged.output[0])

    def test_a_face_that_is_seen_again_can_be_lost_again(self):
        self.see([face(1, 0.5, 0.3, 0.2)], 0.0)
        with self.assertLogs('follow', 'INFO') as logged:
            self.see([], 0.1)
            self.see([face(1, 0.5, 0.3, 0.2)], 0.2)
            self.see([], 0.3)
        self.assertEqual(len(logged.output), 2)
