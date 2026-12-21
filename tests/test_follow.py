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


def settled(shot='waist_shot'):
    """A face of the wanted size, on the eye line, at the shot's horizontal position."""
    _, h, eye_line, x = follow.SHOTS[shot]
    return face(1, x, eye_line + 0.12 * h, h, eye=eye_line)


class SettingsTest(unittest.TestCase):
    def test_defaults_are_the_slowest_the_camera_goes(self):
        s = Settings()
        self.assertEqual((s.max_pan, s.max_tilt, s.max_zoom), (1, 1, 1))

    def test_a_value_out_of_bounds_changes_nothing(self):
        s = Settings()
        with self.assertRaises(ValueError):
            s.update({'max_pan': 5, 'max_tilt': 99})
        self.assertEqual(s.max_pan, 1)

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

    def test_the_speed_eases_alike_across_and_up_and_down_in_any_frame_shape(self):
        _, h, eye_line, x = follow.SHOTS['waist_shot']

        def speeds(dx, dy, aspect):
            t = Tracker(self.s)
            self.s.update({'max_pan': 20, 'max_tilt': 20})
            for k in range(20):
                now = k * 0.1
                t.observe(Detection([face(1, x + dx, eye_line + 0.12 * h + dy, h, eye=eye_line + dy)], 20, now, aspect))
                drive, _, _ = t.step(now)
                if not drive.idle():
                    break
            return drive.pan_speed, drive.tilt_speed

        # The same distance in pixels, 0.4 shorter sides, either way, in a wide and a tall frame.
        self.assertGreater(speeds(0.4 * 9 / 16, 0, 16 / 9)[0], 1)
        self.assertEqual(speeds(0.4 * 9 / 16, 0, 16 / 9)[0], speeds(0, 0.4, 16 / 9)[1])
        self.assertEqual(speeds(0.4, 0, 9 / 16)[0], speeds(0, 0.4 * 9 / 16, 9 / 16)[1])

    def zoom_state(self, size_error, dead_zone):
        """The state of a tracker that sees a face size_error too big, in a settled picture."""
        self.s.update({'dead_zone': dead_zone, 'max_zoom': 4})
        _, h, eye_line, x = follow.SHOTS['waist_shot']
        t = Tracker(self.s)
        state, drive = None, None
        for k in range(20):
            now = k * 0.1
            hh = h * (1 + size_error)
            t.observe(Detection([face(1, x, eye_line + 0.12 * hh, hh, eye=eye_line)], 20, now))
            drive, state, _ = t.step(now)
        return state, drive.zoom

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
        self.assertEqual((state, drive.pan, drive.tilt), ('moving', 0, 1))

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

    def test_a_moving_axis_spares_the_others_the_wait(self):
        # Small and off to the side: zoom and pan both need to move.
        face_ = [face(1, 0.8, 0.5, 0.18, eye=0.38)]
        self.s.update({'delay': 3.0})
        # Only the zoom error starts first when the pan is within tolerance.
        seen(self.t, [face(1, 0.5, 0.4, 0.18, eye=0.38)], 0)
        self.t.zoom.moving = True
        seen(self.t, face_, 0.1)
        drive, state, _ = self.t.step(0.1)
        self.assertEqual((state, drive.pan, drive.zoom), ('moving', 1, 1))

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
        self.assertEqual(drive.pan, 1)
        self.assertLessEqual(drive.pan_speed, 10)
        self.t = Tracker(self.s)
        drive, _, _ = self.first_move([face(1, 0.05, 0.5, 0.18)], 10, 1.5)
        self.assertEqual(drive.pan, -1)

    def test_speed_eases_down_close_to_the_target(self):
        far = self.first_move([face(1, 0.95, 0.5, 0.18)], 0, 1.5)[0]
        self.t = Tracker(self.s)
        near = self.first_move([face(1, 0.5 + 0.08, 0.5, 0.18)], 0, 3)[0]
        self.assertLess(near.pan_speed, far.pan_speed)
        self.assertGreaterEqual(near.pan_speed, 1)

    def test_a_shot_places_the_face_at_its_horizontal_position(self):
        shots = dict(follow.SHOTS, left_third=('Left third', 0.25, 0.25, 0.30))
        with unittest.mock.patch.dict(follow.SHOTS, shots):
            self.s.update({'shot': 'left_third'})
            self.assertEqual(self.t.goal()['x'], 0.30)
            # A face in the middle is right of the wanted place: the camera pans right.
            drive, state, _ = self.first_move([settled('waist_shot')], 0, 1.5)
            self.assertEqual((state, drive.pan), ('moving', 1))
            # A face at the wanted place stays put.
            self.t = Tracker(self.s)
            drive, state, _ = self.run_for([settled('left_third')], 0, 3)
            self.assertEqual((state, drive.pan), ('in_position', 0))

    def test_every_shot_names_a_horizontal_position_inside_the_picture(self):
        for key, (label, h, eye_line, x) in follow.SHOTS.items():
            self.assertTrue(0 < x < 1, key)
            self.assertTrue(label.strip(), key)

    def test_a_face_below_the_eye_line_tilts_down(self):
        _, h, line, _ = follow.SHOTS['waist_shot']
        drive, _, _ = self.first_move([face(1, 0.5, 0.8, h, eye=line + 0.3)], 0, 1.5)
        self.assertEqual(drive.tilt, 1)

    def test_zoom_speed_zero_still_zooms_and_off_does_not(self):
        small = [face(1, 0.5, 0.4, 0.18, eye=0.38)]
        self.s.update({'max_zoom': 0})
        drive = self.run_for(small, 0, 1.5)[0]
        self.assertEqual((drive.zoom, drive.zoom_speed), (1, 0))
        self.s.update({'max_zoom': -1})
        self.assertEqual(self.run_for(small, 10, 1.5)[0].zoom, 0)
        self.assertRaises(ValueError, self.s.update, {'max_zoom': -2})

    def test_a_small_face_zooms_in_and_a_big_one_out(self):
        self.assertEqual(self.run_for([face(1, 0.5, 0.4, 0.18, eye=0.38)], 0, 1.5)[0].zoom, 1)
        self.assertEqual(Tracker(self.s) and self.run_for([face(1, 0.5, 0.4, 0.5, eye=0.38)], 10, 1.5)[0].zoom, -1)

    def test_the_shot_size_decides_how_big_the_face_should_be(self):
        f = [settled('waist_shot')]
        self.s.update({'shot': 'waist_shot'})
        self.assertEqual(self.run_for(f, 0, 1.5)[0].zoom, 0)
        # The same face, put on the other shot's eye line, is too small for it.
        self.s.update({'shot': 'head_and_shoulders'})
        _, h, eye_line, x = follow.SHOTS['head_and_shoulders']
        placed = [face(1, x, eye_line + 0.03, 0.25, eye=eye_line)]
        self.assertEqual(self.run_for(placed, 10, 1.5)[0].zoom, 1)

    @unittest.mock.patch.object(follow, 'STOP_BELOW', 0.5)
    def test_movement_continues_until_inside_half_the_dead_zone(self):
        self.run_for([face(1, 0.9, 0.5, 0.18)], 0, 1.5)
        # 3 % off is inside the 5 % dead zone, but not inside half of it.
        drive, state, _ = self.run_for([face(1, 0.53 + 0.0, 0.5, 0.18, eye=0.38)], 5, 0.3)
        self.assertEqual(state, 'moving')
        drive, state, _ = self.run_for([face(1, 0.51, 0.5, 0.18, eye=0.38)], 6, 2)
        self.assertEqual(drive.pan, 0)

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
        drive, _, _ = self.run_for(faces, 0, 1.5)
        # Two close-ups cannot fit side by side, so it zooms out although a
        # single face of this size asks to zoom in.
        self.assertEqual(drive.zoom, -1)
        self.assertEqual(drive.pan, 0)
        self.assertEqual(self.run_for([face(1, 0.5, 0.5, 0.3, eye=0.38)], 10, 1.5)[0].zoom, 1)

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


if __name__ == '__main__':
    unittest.main()


class EarlyStop(unittest.TestCase):
    def stop_error(self, lag, rate=0.2):
        """The error at which a move that closes in at rate per second ends."""
        axis = follow.Axis()
        error, now = 0.2, 0.0
        axis.update(error, 0.06, 0.0, now, lag)
        while axis.update(error, 0.06, 0.0, now, lag):
            now += 0.1
            error -= rate * 0.1
        return error

    def test_a_closing_camera_is_stopped_before_the_dead_zone_is_reached(self):
        # The error shows a move late, so the camera has gone on by the time
        # a stop at half the dead zone has been seen.
        self.assertAlmostEqual(self.stop_error(0), 0.03, delta=0.021)
        self.assertGreater(self.stop_error(0.6), self.stop_error(0))

    def test_the_stop_comes_earlier_the_faster_the_camera_closes_in(self):
        self.assertGreater(self.stop_error(0.6, 0.3), self.stop_error(0.6, 0.1))

    def test_a_move_that_just_left_the_dead_zone_still_runs_a_step(self):
        axis = follow.Axis()
        axis.update(0.07, 0.06, 0.0, 0.0, 5.0)
        self.assertTrue(axis.update(0.07, 0.06, 0.0, 0.1, 5.0))

    def test_a_move_never_ends_at_an_error_that_starts_one(self):
        # With a far too long lag the stop is as early as it gets; the error
        # it ends at must still be one the axis would leave alone.
        axis = follow.Axis()
        error, now = 0.5, 0.0
        axis.update(error, 0.15, 0.0, now, 30.0)
        while axis.update(error, 0.15, 0.0, now, 30.0):
            now += 0.1
            error -= 0.05
        self.assertLessEqual(error, 0.15)

    def test_zoom_keeps_going_while_pan_pulses_come_and_go(self):
        s = Settings()
        s.update({'delay': 0.0, 'max_pan': 10, 'max_zoom': 4})
        t = Tracker(s)
        pulses = 0
        for k in range(40):
            now = k * 0.1
            # The face closes in on both targets, never crossing either.
            x, h = 0.7 - 0.005 * k, 0.15 + 0.002 * k
            t.observe(Detection([face(1, x, 0.4, h, eye=0.38)], 16, now))
            drive, state, _ = t.step(now)
            pulses += bool(drive.pan_for)
            if k > 2:
                self.assertEqual((drive.zoom, state), (1, 'moving'), f"tick {k}")
        self.assertGreaterEqual(pulses, 1)

    def test_the_detector_latency_is_part_of_the_lag_of_the_zoom(self):
        s = Settings()
        s.update({'delay': 0.0, 'max_zoom': 4})
        _, want_h, eye_line, x = follow.SHOTS[s.shot]
        slow, quick = Tracker(s), Tracker(s)
        stops = []
        for t, latency in ((slow, 800), (quick, 0)):
            error, now = 0.4, 0.0
            while True:
                h = want_h * math.exp(-error)
                t.observe(Detection([face(1, x, eye_line + 0.12 * h, h, eye=eye_line)], latency, now))
                if not t.step(now)[0].zoom and now > 0.2:
                    break
                error, now = error - 0.002, now + 0.1
            stops.append(error)
        self.assertGreater(stops[0], stops[1])


class EdgeHold(unittest.TestCase):
    """A zoom in multiplies how far a face is from the middle of the picture,
    so it is held while that would put the face out of it."""

    def setUp(self):
        self.s = Settings()
        self.s.update({'delay': 0.0, 'max_zoom': 4, 'max_tilt': 10, 'max_pan': 10})
        _, self.h, self.eye_line, self.goal_x = follow.SHOTS[self.s.shot]

    def run_for(self, faces, ticks=15):
        t = Tracker(self.s)
        out = []
        for k in range(ticks):
            now = k * 0.1
            for _ in range(5):
                t.observe(Detection(faces, 20, now, 16 / 9))
            out.append(t.step(now)[0])
        return t, out

    def test_the_box_has_to_fit_after_the_zoom_less_a_margin(self):
        self.assertTrue(follow.fits_after((0.4, 0.4, 0.6, 0.6), 2.0))
        self.assertFalse(follow.fits_after((0.4, 0.4, 0.6, 0.6), 5.0))
        self.assertFalse(follow.fits_after((0.1, 0.4, 0.6, 0.6), 1.25), 'a left edge at 0.1 reaches -0.0')
        # Too close to a side by less than the margin.
        edge = 1 - follow.EDGE_MARGIN
        self.assertTrue(follow.fits_after((0.4, 0.4, edge, 0.6), 1.0))
        self.assertFalse(follow.fits_after((0.4, 0.4, edge + 0.01, 0.6), 1.0))

    def test_a_small_face_high_in_the_picture_is_not_zoomed_in_on(self):
        # Too small by a factor of 2, and so high that a zoom of EDGE_AHEAD
        # would put its top out of the picture: only the tilt works.
        h = self.h / 2
        high = [face(1, self.goal_x, 0.10 + 0.12 * h, h, eye=0.10)]
        _, drives = self.run_for(high)
        self.assertEqual({d.zoom for d in drives}, {0})
        self.assertTrue(any(d.tilt_for for d in drives))

    def test_the_same_face_on_its_eye_line_is_zoomed_in_on(self):
        h = self.h / 2
        placed = [face(1, self.goal_x, self.eye_line + 0.12 * h, h, eye=self.eye_line)]
        _, drives = self.run_for(placed)
        self.assertEqual(drives[-1].zoom, 1)

    def test_a_zoom_in_that_is_running_stops_when_the_face_nears_the_edge(self):
        h = self.h / 2
        t, drives = self.run_for([face(1, self.goal_x, self.eye_line + 0.12 * h, h, eye=self.eye_line)])
        self.assertEqual(drives[-1].zoom, 1)
        high = [face(1, self.goal_x, 0.10 + 0.12 * h, h, eye=0.10)]
        for k in range(15, 20):
            for _ in range(5):
                t.observe(Detection(high, 20, k * 0.1, 16 / 9))
            drive = t.step(k * 0.1)[0]
        self.assertEqual(drive.zoom, 0)
        self.assertFalse(t.zoom.moving)

    def test_a_zoom_out_is_never_held(self):
        big = [face(1, self.goal_x, 0.12, self.h * 2, eye=0.1)]
        _, drives = self.run_for(big)
        self.assertEqual(drives[-1].zoom, -1)

    def test_the_zoom_goes_on_at_once_when_the_face_is_back_in(self):
        h = self.h / 2
        t, _ = self.run_for([face(1, self.goal_x, 0.10 + 0.12 * h, h, eye=0.10)], 5)
        self.s.update({'delay': 5.0})
        placed = [face(1, self.goal_x, self.eye_line + 0.12 * h, h, eye=self.eye_line)]
        for _ in range(5):
            t.observe(Detection(placed, 20, 0.6, 16 / 9))
        self.assertEqual(t.step(0.6)[0].zoom, 1)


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


class Pulses(unittest.TestCase):
    """Pan and tilt run in timed pulses, because the picture shows a move too
    late to stop one at the goal."""

    def setUp(self):
        self.s = Settings()
        self.s.update({'delay': 1.0, 'max_pan': 10, 'max_tilt': 10, 'max_zoom': -1})
        _, self.h, self.eye_line, self.goal_x = follow.SHOTS[self.s.shot]
        self.scale = 1.0    # of the wanted face size

    def see(self, t, ux, now, uy=0.0):
        """A face ux and uy shorter sides away from the goal, in a 16:9 picture."""
        x = self.goal_x + ux * 9 / 16
        eye = self.eye_line + uy
        h = self.h * self.scale
        t.observe(Detection([face(1, x, eye + 0.12 * h, h, eye=eye)], 20, now, 16 / 9))

    def settle(self, t, ux, start, drive, steps=14):
        """Steps through the seconds after a pulse with the picture at ux, as
        the loop does every 0.1 s, and returns the time it is believed again."""
        now = start
        for _ in range(steps):
            now = round(now + 0.1, 3)
            for _ in range(10):   # the stream delivers many detections to a tick
                self.see(t, ux, now)
            again, state, _ = t.step(now)
            if again.pan_for or again.tilt_for or not t.place.busy(now):
                return now   # the next pulse starts as soon as the settling ends
            self.assertEqual((again.pan, again.tilt), (0, 0))
        self.fail('never settled')

    def first_pulse(self, ux, uy=0.0):
        t = Tracker(self.s)
        for k in range(30):
            now = k * 0.1
            self.see(t, ux, now, uy)
            drive, _, _ = t.step(now)
            if drive.pan_for or drive.tilt_for:
                return t, drive, now
        self.fail('no pulse')

    def closed_loop(self, rate, ux=0.4):
        """Errors before each pulse of a camera that moves the picture rate
        shorter sides per second and speed unit, at once."""
        t = Tracker(self.s)
        before = []
        for k in range(400):
            now = k * 0.1
            self.see(t, ux, now)
            drive, _, _ = t.step(now)
            if drive.pan_for:
                before.append(ux)
                ux -= drive.pan * rate * drive.pan_speed * drive.pan_for
        return before, ux

    def test_a_pulse_covers_a_little_less_than_the_distance_at_the_assumed_rate(self):
        for error in (0.4, 0.2):
            _, drive, _ = self.first_pulse(error)
            covered = drive.pan_for * drive.pan_speed * follow.RATE_PRIOR
            self.assertAlmostEqual(covered, follow.PULSE_GAIN * error, places=2)
            self.assertEqual((drive.tilt, drive.tilt_for), (0, None))

    def test_a_higher_speed_never_makes_a_pulse_too_short_to_time(self):
        self.s.update({'max_pan': 24})
        _, drive, _ = self.first_pulse(0.6)
        self.assertGreater(drive.pan_speed, 1)
        self.assertGreaterEqual(drive.pan_for, follow.TARGET_PULSE * 0.9)

    def test_nothing_is_judged_while_the_pulse_settles(self):
        t, drive, start = self.first_pulse(0.4)
        over = start + drive.pan_for + follow.SETTLE
        for now in (start + 0.1, over - 0.05):
            self.see(t, 0.4, now)
            again, state, _ = t.step(now)
            self.assertEqual((again.idle(), state), (True, 'moving'), now)
        # Then the delay runs again before the next pulse.
        ready = self.settle(t, 0.4, over - 0.05, drive)
        self.see(t, 0.4, ready)
        self.assertEqual(t.step(ready)[1], 'waiting')
        self.see(t, 0.4, ready + self.s.delay + 0.01)
        self.assertTrue(t.step(ready + self.s.delay + 0.01)[0].pan_for)

    def test_a_picture_that_still_moves_is_not_believed_yet(self):
        t, drive, start = self.first_pulse(0.4)
        # The picture keeps going for a second after the stop, far later than the usual settling.
        now, ux = start, 0.4
        while now < start + drive.pan_for + 1.0:
            now = round(now + 0.1, 3)
            ux -= 0.03
            self.see(t, ux, now)
            self.assertEqual(t.step(now)[1], 'moving', now)
        # Standing still it is believed after a moment, and at the latest after SETTLE_MAX.
        ready = self.settle(t, ux, now, drive)
        self.assertLessEqual(ready, now + 0.5)
        self.assertLessEqual(ready, start + drive.pan_for + follow.SETTLE_MAX + 0.1)

    def test_a_picture_that_never_stands_still_is_believed_after_the_longest_settling(self):
        t, drive, start = self.first_pulse(0.4)
        now, ux = start, 0.4
        while t.place.busy(now) and now < start + 5:
            now = round(now + 0.1, 3)
            ux -= 0.03
            self.see(t, ux, now)
            t.step(now)
        self.assertLessEqual(now, start + drive.pan_for + follow.SETTLE_MAX + 0.15)

    def test_a_camera_slower_than_assumed_is_approached_without_going_past(self):
        before, after = self.closed_loop(0.3)
        self.assertLessEqual(abs(after), 0.05)
        self.assertLessEqual(len(before), 4)
        self.assertTrue(all(u > 0 for u in before), before)
        self.assertGreater(after, -0.05)

    def test_a_camera_faster_than_assumed_ends_inside_the_dead_zone(self):
        before, after = self.closed_loop(0.9)
        self.assertLessEqual(abs(after), 0.05)
        self.assertLessEqual(len(before), 4)

    def test_the_rate_is_what_the_picture_went_per_speed_and_second(self):
        t, drive, start = self.first_pulse(0.4)
        went = 0.3 * drive.pan_speed * drive.pan_for
        self.settle(t, 0.4 - went, start, drive)
        self.assertLess(t.place.rate['pan'], follow.RATE_PRIOR)
        self.assertGreater(t.place.rate['pan'], 0.3)

    def test_a_face_that_went_the_other_way_teaches_nothing(self):
        t, drive, start = self.first_pulse(0.4)
        self.settle(t, 0.6, start, drive)
        self.assertEqual(t.place.rate['pan'], follow.RATE_PRIOR)

    def test_one_measurement_moves_the_rate_by_at_most_a_factor(self):
        t, drive, start = self.first_pulse(0.4)
        self.settle(t, -5.0, start, drive)   # the picture "went" far more than a pulse can
        self.assertLessEqual(t.place.rate['pan'], follow.RATE_PRIOR * (1 + follow.RATE_SMOOTHING * (follow.RATE_STEP - 1)) + 1e-9)

    def test_a_correction_outside_a_tiny_dead_zone_still_gets_the_shortest_pulse(self):
        self.s.update({'dead_zone': 1})
        _, drive, _ = self.first_pulse(0.02)
        self.assertEqual(drive.pan, 1)
        self.assertEqual(drive.pan_for, follow.MIN_PULSE)

    def pulse_with_zoom(self, true_rate, k, ux=0.4, dead_zone=5.0):
        """Learns from one pulse of a camera whose pan moves the picture
        true_rate shorter sides per speed unit and second while a zoom made the
        faces k times as big. Returns the rate learned for pan."""
        self.s.update({'max_zoom': 4, 'dead_zone': dead_zone})
        self.scale = 1.0
        t, drive, start = self.first_pulse(ux)
        went = drive.pan * true_rate * drive.pan_speed * drive.pan_for
        # The zoom scales the picture about its middle, the pan then moves it.
        x0 = self.goal_x + ux * 9 / 16
        x2 = 0.5 + (x0 - 0.5) * k - went * 9 / 16
        self.scale = k
        self.see = lambda t, ux_, now, uy=0.0, x=x2: t.observe(
            Detection([face(1, x, self.eye_line + 0.12 * self.h * k, self.h * k, eye=self.eye_line)], 20, now, 16 / 9))
        try:
            self.settle(t, 0.0, start, drive)
        finally:
            del self.see
        return t.place.rate['pan']

    def test_the_rate_is_learned_while_a_zoom_runs_as_if_it_had_not(self):
        without = self.pulse_with_zoom(0.5, 1.0)
        for k in (1.15, 1.5):
            self.assertAlmostEqual(self.pulse_with_zoom(0.5, k), without, places=2, msg=f"zoom {k}")
        self.assertLess(without, follow.RATE_PRIOR)

    def test_a_zoom_out_is_taken_out_too(self):
        self.assertAlmostEqual(self.pulse_with_zoom(0.5, 0.8), self.pulse_with_zoom(0.5, 1.0), places=2)

    def learned(self, went, rounds=1, before=0.9, seconds=1.0):
        """A Pulser after `rounds` pulses of `seconds` that each moved the
        picture `went` shorter sides, as the learning sees them."""
        p = follow.Pulser()
        for k in range(rounds):
            p.sent = (({'pan': before, 'tilt': 0.0}, {'scale': 0.0}), {'pan': (1, 1, seconds)})
            p.until = p.least = 0.0
            p.learn(10.0 * (k + 1), {'pan': before - went}, {'scale': 0.0})
        return p

    def test_a_pulse_that_barely_moved_the_picture_teaches_nothing(self):
        # A camera at the end of its range, or held, moves 0.05 of the 0.7 it should.
        self.assertEqual(self.learned(0.05, rounds=10).rate['pan'], follow.RATE_PRIOR)

    def test_a_pulse_that_moved_it_less_than_asked_but_not_barely_is_learned_from(self):
        self.assertLess(self.learned(0.3).rate['pan'], follow.RATE_PRIOR)

    def test_a_run_of_fast_measurements_cannot_take_the_rate_above_its_ceiling(self):
        self.assertLessEqual(self.learned(2.0, rounds=40, before=2.5).rate['pan'], follow.RATE_CEIL)

    def test_a_pulse_is_never_longer_than_the_most_allowed_however_low_the_rate(self):
        p = follow.Pulser()
        p.rate['pan'] = 0.1
        plan = p.plan(0.0, {'pan': 0.9, 'tilt': 0.0}, {'scale': 0.0}, {'pan': 1, 'tilt': 1}, 0.05, lambda e, top: 1)
        self.assertEqual(plan['pan'][2], follow.MAX_PULSE)

    def test_the_rate_does_not_depend_on_how_big_the_face_is(self):
        p = follow.Pulser()
        seconds = [p.plan(0.0, {'pan': 0.4, 'tilt': 0.0}, {'scale': math.log(h)}, {'pan': 1, 'tilt': 1}, 0.05,
                          lambda e, top: 1)['pan'][2] for h in (0.05, 0.2, 0.5)]
        self.assertEqual(len(set(seconds)), 1)

    def test_a_pulse_too_small_to_tell_from_the_zoom_teaches_nothing(self):
        before = self.pulse_with_zoom(0.5, 1.0, ux=0.04, dead_zone=1.0)
        self.assertNotEqual(before, follow.RATE_PRIOR, 'without a zoom even a small pulse teaches')
        self.assertEqual(self.pulse_with_zoom(0.5, 1.5, ux=0.04, dead_zone=1.0), follow.RATE_PRIOR)

    def test_a_face_that_takes_over_during_a_pulse_teaches_nothing(self):
        t, drive, start = self.first_pulse(0.4)
        # A face twice the size appears and is followed instead.
        x = self.goal_x
        t.observe(Detection([face(1, x, 0.5, self.h), face(2, x, 0.5, self.h * 2)], 20, start + 0.05, 16 / 9))
        self.settle(t, 0.4 - 0.3 * drive.pan_speed * drive.pan_for, start, drive)
        self.assertEqual(t.place.rate['pan'], follow.RATE_PRIOR)

    def test_a_face_that_joins_the_followed_ones_during_a_pulse_teaches_nothing(self):
        self.s.update({'mode': 'all'})
        t, drive, start = self.first_pulse(0.4)
        x = self.goal_x
        t.observe(Detection([face(1, x, 0.5, self.h), face(2, x + 0.3, 0.5, self.h)], 20, start + 0.05, 16 / 9))
        self.settle(t, 0.4 - 0.3 * drive.pan_speed * drive.pan_for, start, drive)
        self.assertEqual(t.place.rate['pan'], follow.RATE_PRIOR)

    def test_pulses_and_what_was_learned_are_logged(self):
        with self.assertLogs('follow', 'INFO') as logged:
            t, drive, start = self.first_pulse(0.4)
            self.settle(t, 0.4 - 0.3 * drive.pan_speed * drive.pan_for, start, drive)
        text = '\n'.join(logged.output)
        self.assertIn('pulse: pan +1', text)
        self.assertIn('settled: pan 0.400 ->', text)
        self.assertIn('rate 0.700 ->', text)

    def test_tilt_pulses_for_its_own_error(self):
        _, drive, _ = self.first_pulse(0.0, 0.3)
        self.assertEqual((drive.pan, drive.tilt), (0, 1))
        self.assertTrue(drive.tilt_for)



class ClosedLoop(unittest.TestCase):
    """The camera is a position that goes to a target at a fixed speed, the
    picture a face at a fixed place in the world seen PICTURE_DELAY late."""

    PICTURE_DELAY = 0.3
    SPEED = 400.0        # counts per second the camera moves at

    def run_loop(self, k, sign=1, face=(900, -600), start=(0, 0), seconds=40.0, dead_zone=5.0, drop=None):
        """k counts span a face's height of 0.25 of the picture; sign flips the
        camera's counting. Returns the tracker, the errors seen and the commands sent."""
        s = Settings()
        s.update({'dead_zone': dead_zone, 'delay': 0.0, 'max_pan': 12, 'max_tilt': 12, 'max_zoom': -1})
        s.shot = 'waist_shot'
        t = Tracker(s)
        height = 0.25
        per_side = k / height * sign          # counts per picture side, signed
        pos = list(map(float, start))
        target = list(pos)
        history, steps, errors = [], [], []
        now = 100.0
        while now < 100.0 + seconds:
            now += 0.1
            for i in range(2):
                gap = target[i] - pos[i]
                pos[i] += max(-self.SPEED * 0.1, min(self.SPEED * 0.1, gap))
            history.append((now, tuple(pos)))
            seen = [p for tm, p in history if tm <= now - self.PICTURE_DELAY]
            at = seen[-1] if seen else tuple(pos)
            # Camera counts up to the right for pan and up for tilt, times sign.
            ex = (face[0] - at[0]) / per_side
            ey = (face[1] - at[1]) / -per_side
            errors.append((ex, ey))
            if drop is not None and drop(len(errors)):
                t.observe(Detection([], 20, now))     # the detector lost the face for a frame
            else:
                t.observe(Detection([Face(1, 0.99, 0.5 + ex, 0.25 + ey, 0.25 + ey, 0.25, 0.25)], 20, now))
            drive, state, wait = t.step(now, {'pan': round(pos[0]), 'tilt': round(pos[1]), 'at': now}, True)
            if drive.to is not None:
                target = list(drive.to)
                steps.append((now, drive.to))
        return t, errors, steps

    def test_it_reaches_the_goal_whatever_the_scale_and_the_direction_of_counting(self):
        for k in (40, 150, 600):
            for sign in (1, -1):
                with self.subTest(k=k, sign=sign):
                    _, errors, _ = self.run_loop(k, sign)
                    self.assertLess(math.hypot(*errors[-1]), 0.05, errors[-1])

    def test_it_does_not_go_past_the_goal_once_the_scale_is_known(self):
        _, errors, steps = self.run_loop(300)
        # After the first two steps the scale is learned: the error stays on one side.
        later = [e for e in errors[len(errors) // 2:]]
        self.assertLess(max(abs(e[0]) for e in later), 0.08)

    def test_the_first_step_is_a_probe_of_a_fixed_size(self):
        _, _, steps = self.run_loop(300)
        _, first = steps[0]
        self.assertEqual(abs(first[0]), follow.PROBE_COUNTS)

    def test_a_probe_too_small_to_show_in_the_picture_is_doubled_until_it_does(self):
        t, errors, steps = self.run_loop(4000)
        sizes = [abs(to[0] - prev[0]) for (_, prev), (_, to) in zip([(0, (0, 0))] + steps, steps)][:3]
        self.assertEqual(sizes[:2], [follow.PROBE_COUNTS, follow.PROBE_COUNTS * 2])
        self.assertLess(math.hypot(*errors[-1]), 0.05)

    def test_the_scale_is_learned_with_its_sign(self):
        t, _, _ = self.run_loop(300, sign=-1)
        self.assertLess(t.aim.k['pan'], 0)
        self.assertAlmostEqual(abs(t.aim.k['pan']), 300, delta=60)

    def test_a_face_the_detector_drops_now_and_then_does_not_lose_the_step(self):
        # One frame in three has no face, as a detector at its confidence limit gives.
        t, errors, _ = self.run_loop(300, drop=lambda i: i % 3 == 0)
        self.assertIsNotNone(t.aim.k['pan'])
        self.assertLess(math.hypot(*errors[-1]), 0.05)

    def test_a_step_is_forgotten_when_no_face_comes_back(self):
        t = Tracker(Settings())
        t.observe(Detection([Face(1, 0.99, 0.9, 0.5, 0.5, 0.25, 0.25)], 20, 100.0))
        t.step(100.0, {'pan': 0, 'tilt': 0, 'at': 100.0}, True)
        t.step(101.0, {'pan': 0, 'tilt': 0, 'at': 101.0}, True)
        self.assertIsNotNone(t.aim.move)
        t.observe(Detection([Face(1, 0.99, 0.9, 0.5, 0.5, 0.25, 0.25)], 20, 100.0 + follow.STEP_STALE + 1))
        t.step(100.0 + follow.STEP_STALE + 1, {'pan': 0, 'tilt': 0, 'at': 100.0 + follow.STEP_STALE + 1}, True)
        self.assertNotEqual(t.aim.move and t.aim.move['at'], 100.0)

    def test_nothing_moves_without_the_cameras_position(self):
        t = Tracker(Settings())
        t.observe(Detection([Face(1, 0.99, 0.9, 0.5, 0.5, 0.25, 0.25)], 20, 100.0))
        drive, state, _ = t.step(100.0, None, True)
        self.assertEqual(state, 'no_position')
        self.assertTrue(drive.idle() and drive.to is None)
        drive, state, _ = t.step(100.0, {'pan': 0, 'tilt': 0, 'at': 90.0}, True)
        self.assertEqual(state, 'no_position')

    def test_no_new_step_starts_while_the_camera_is_still_going(self):
        t, _, steps = self.run_loop(300, seconds=3.0)
        times = [tm for tm, _ in steps]
        self.assertTrue(all(b - a >= follow.PICTURE_LAG for a, b in zip(times, times[1:])), times)


class ClosedZoom(unittest.TestCase):
    """The camera's zoom is a position that goes to a target at a fixed speed;
    a face of fixed size in the world looks exp(c * position) times as big, and
    the picture shows it PICTURE_DELAY late. The face is on its mark, so only
    the zoom has anything to do."""

    PICTURE_DELAY = 0.3
    SPEED = 1500.0       # counts per second

    def run_loop(self, c, start=3000.0, h0=0.04, seconds=40.0, dead_zone=3.0, drop=None, stall=None):
        """stall is (position, seconds): the camera stands still that long when its zoom first passes the position."""
        s = Settings()
        s.update({'dead_zone': dead_zone, 'delay': 0.0, 'max_zoom': 1})
        s.shot = 'waist_shot'
        t = Tracker(s)
        zoom = target = start
        history, sizes, steps = [], [], []
        stall_until = 0.0
        now = 100.0
        while now < 100.0 + seconds:
            now += 0.1
            before = zoom
            if stall is None or now >= stall_until:
                zoom += max(-self.SPEED * 0.1, min(self.SPEED * 0.1, target - zoom))
            if stall is not None and stall_until == 0.0 and (before - stall[0]) * (zoom - stall[0]) <= 0 and before != zoom:
                stall_until = now + stall[1]
            history.append((now, zoom))
            shown = [z for tm, z in history if tm <= now - self.PICTURE_DELAY]
            h = h0 * math.exp(c * ((shown[-1] if shown else zoom) - start))
            sizes.append(math.log(0.25 / h))
            if drop is not None and drop(len(sizes)):
                t.observe(Detection([], 20, now))
            else:
                t.observe(Detection([Face(1, 0.99, 0.5, 0.25 + 0.12 * h, 0.25, 0.8 * h, h)], 20, now))
            position = {'pan': 0, 'tilt': 0, 'at': now, 'zoom': round(zoom), 'zoom_at': now}
            drive, state, wait = t.step(now, position, True)
            if drive.zoom_to is not None:
                target = drive.zoom_to
                steps.append((now, round(zoom), drive.zoom_to))
        return t, sizes, steps

    def test_a_face_too_small_is_zoomed_in_to_the_shot_whatever_the_scale(self):
        for c in (1.5e-4, 4e-4, 1.2e-3):
            with self.subTest(c=c):
                _, sizes, _ = self.run_loop(c)
                self.assertLess(abs(sizes[-1]), 0.05, sizes[-1])

    def test_a_face_too_big_is_zoomed_out(self):
        _, sizes, steps = self.run_loop(4e-4, start=9000.0, h0=0.6)
        self.assertLess(abs(sizes[-1]), 0.05, sizes[-1])
        self.assertLess(steps[0][2], steps[0][1])

    def test_the_scale_is_learned(self):
        t, _, _ = self.run_loop(4e-4)
        self.assertAlmostEqual(t.zoomer.c, 4e-4, delta=1e-4)

    def test_a_step_in_does_not_zoom_further_than_a_face_box_can_take(self):
        t, _, steps = self.run_loop(4e-4)
        learned = steps[2:]
        self.assertTrue(learned)
        for _, now, to in learned:
            self.assertLessEqual((to - now) * 4e-4, math.log(follow.EDGE_AHEAD) * 1.3)

    def test_it_does_not_go_past_the_goal_once_the_scale_is_known(self):
        _, sizes, _ = self.run_loop(4e-4)
        self.assertLess(min(sizes[len(sizes) // 2:]), 0.05)
        self.assertGreater(min(sizes[len(sizes) // 2:]), -0.05)

    def test_a_probe_too_small_to_show_is_doubled(self):
        t, sizes, steps = self.run_loop(2e-5, seconds=60.0)
        self.assertEqual(abs(steps[1][2] - steps[1][1]), follow.ZOOM_PROBE * 2)

    def test_a_face_the_detector_drops_now_and_then_does_not_lose_the_step(self):
        t, sizes, _ = self.run_loop(4e-4, drop=lambda i: i % 3 == 0)
        self.assertIsNotNone(t.zoomer.c)
        self.assertLess(abs(sizes[-1]), 0.05)

    def test_nothing_zooms_without_the_cameras_zoom_position(self):
        s = Settings()
        s.update({'delay': 0.0, 'max_zoom': 1})
        t = Tracker(s)
        for now in (1.0, 1.1, 1.2):
            t.observe(Detection([Face(1, 0.99, 0.5, 0.26, 0.25, 0.03, 0.04)], 20, now))
            drive, _, _ = t.step(now, {'pan': 0, 'tilt': 0, 'at': now, 'zoom': None, 'zoom_at': None}, True)
            self.assertIsNone(drive.zoom_to)
            self.assertEqual(drive.zoom, 0)

    def test_a_face_at_the_edge_is_still_zoomed_in_by_a_small_step(self):
        s = Settings()
        s.update({'delay': 0.0, 'max_zoom': 1})
        s.shot = 'medium_long_shot'
        t = Tracker(s)
        zoom_to = None
        for now in (1.0, 1.1):
            # A small face on its mark near the top of the picture: only the zoom is left.
            t.observe(Detection([Face(1, 0.99, 0.5, 0.15 + 0.12 * 0.04, 0.15, 0.03, 0.04)], 20, now))
            drive, _, _ = t.step(now, {'pan': 0, 'tilt': 0, 'at': now, 'zoom': 3000, 'zoom_at': now}, True)
            zoom_to = drive.zoom_to if drive.zoom_to is not None else zoom_to
        self.assertEqual(zoom_to, 3000 + follow.ZOOM_PROBE)
        # Once the scale is known the step is the least the edge rule leaves.
        t.zoomer.reset()
        t.zoomer.c = 4e-4
        target = t.zoomer.plan(2.0, 0.7, 0.0, 3000, math.log(follow.MIN_ZOOM_FACTOR))
        self.assertEqual(target, 3000 + round(follow.STEP_GAIN * math.log(follow.MIN_ZOOM_FACTOR) / 4e-4))

    def test_the_room_for_a_zoom_is_what_the_box_edges_leave(self):
        self.assertAlmostEqual(follow.room_for((0.4, 0.4, 0.6, 0.6)), (0.5 - follow.EDGE_MARGIN) / 0.1)
        self.assertLess(follow.room_for((0.4, 0.05, 0.6, 0.6)), 1.1)

    def test_a_camera_that_pauses_mid_range_is_not_taken_for_one_that_ends_there(self):
        t, sizes, steps = self.run_loop(4e-4, start=12000.0, h0=0.5, stall=(11000.0, 1.6))
        self.assertLess(abs(sizes[-1]), 0.05, sizes[-1])
        # A face too big is never zoomed in on, as a wrongly taken end of range would make a step do.
        self.assertTrue(all(to <= now for _, now, to in steps[:4]), steps[:4])
        self.assertIsNone(t.zoomer.end[-1])

    def test_a_camera_that_zooms_no_further_is_not_asked_to(self):
        # The camera stops at 9000 whatever it is told.
        t = Tracker(Settings())
        z = t.zoomer
        z.move = {'at': 0.0, 'arrived': 1.0, 'scale': 0.0, 'size': 1.0, 'position': 8500, 'target': 9500}
        self.assertFalse(z.judge(3.0, 0.0, 9000))
        self.assertIsNone(z.end[1], "one short stop is not the end of the range")
        self.assertIsNotNone(z.plan(3.5, 1.0, 0.0, 9000, 0.2))
        z.move = {'at': 3.5, 'arrived': 4.0, 'scale': 0.0, 'size': 1.0, 'position': 9000, 'target': 9600}
        self.assertFalse(z.judge(6.0, 0.0, 9002))
        self.assertEqual(z.end[1], 9002)
        self.assertIsNone(z.plan(7.0, 1.0, 0.0, 9002, 0.2))
        self.assertIsNotNone(z.plan(7.0, -1.0, 0.0, 9002, 0.2))

    def test_pan_and_zoom_take_turns_and_a_zoom_out_goes_first(self):
        def first_drive(face_h, face_cx):
            s = Settings()
            s.update({'delay': 0.0, 'max_zoom': 1})
            s.shot = 'waist_shot'
            t = Tracker(s)
            for now in (1.0, 1.1):
                t.observe(Detection([Face(1, 0.99, face_cx, 0.25 + 0.12 * face_h, 0.25, 0.8 * face_h, face_h)], 20, now))
                drive, state, _ = t.step(now, {'pan': 0, 'tilt': 0, 'at': now, 'zoom': 3000, 'zoom_at': now}, True)
                if drive.to is not None or drive.zoom_to is not None:
                    return t, drive
            self.fail("nothing moved")
        # Too small and off to the side: the face is placed first, the zoom waits.
        t, drive = first_drive(0.1, 0.9)
        self.assertIsNotNone(drive.to)
        self.assertIsNone(drive.zoom_to)
        t.step(1.2, {'pan': 0, 'tilt': 0, 'at': 1.2, 'zoom': 3000, 'zoom_at': 1.2}, True)
        self.assertIsNone(t.step(1.3, {'pan': 0, 'tilt': 0, 'at': 1.3, 'zoom': 3000, 'zoom_at': 1.3}, True)[0].zoom_to)
        # Too big and off to the side: the zoom out goes first.
        _, drive = first_drive(0.6, 0.9)
        self.assertIsNotNone(drive.zoom_to)
        self.assertIsNone(drive.to)

    def test_a_zoom_out_step_is_limited_like_a_zoom_in(self):
        t = Tracker(Settings())
        t.zoomer.c = 0.2e-3
        target = t.zoomer.plan(1.0, -1.5, 0.0, 9000, 0.2)
        self.assertEqual(9000 - target, round(follow.STEP_GAIN * math.log(follow.EDGE_AHEAD) / 0.2e-3))

    def test_zoom_off_zooms_nothing(self):
        s = Settings()
        s.update({'delay': 0.0, 'max_zoom': -1})
        t = Tracker(s)
        for now in (1.0, 1.1, 1.2):
            t.observe(Detection([Face(1, 0.99, 0.5, 0.26, 0.25, 0.03, 0.04)], 20, now))
            drive, _, _ = t.step(now, {'pan': 0, 'tilt': 0, 'at': now, 'zoom': 3000, 'zoom_at': now}, True)
            self.assertIsNone(drive.zoom_to)


class ClosedPanAndZoom(unittest.TestCase):
    """A camera that pans and zooms at once, each at its own speed. A face sits
    PAN_AT counts off to the side in the world; how far it is from the middle of
    the picture is that distance over the counts a picture side spans, which is
    K counts per face height over the face's height, and the face's height
    grows with the zoom."""

    K = 300.0
    PICTURE_DELAY = 0.3

    def run_loop(self, pan_at=900.0, c=4e-4, h0=0.04, seconds=60.0, shot='waist_shot', then=None):
        """then is (seconds, pan_at, size factor): the face moves to another place and size once that long has passed."""
        s = Settings()
        s.update({'delay': 0.0, 'max_pan': 12, 'max_tilt': 12, 'max_zoom': 1})
        s.shot = shot
        want_h, eye_line, goal_x = follow.SHOTS[shot][1:]
        t = Tracker(s)
        pan = ptarget = 0.0
        zoom = ztarget = 3000.0
        history, away, steps = [], [], []
        now = 100.0
        while now < 100.0 + seconds:
            now += 0.1
            pan += max(-40.0, min(40.0, ptarget - pan))
            zoom += max(-150.0, min(150.0, ztarget - zoom))
            history.append((now, pan, zoom))
            shown = [h for h in history if h[0] <= now - self.PICTURE_DELAY]
            _, spn, szm = shown[-1] if shown else history[-1]
            if then is not None and now - 100.0 > then[0]:
                pan_at, h0, then = then[1], h0 * then[2], None
            h = h0 * math.exp(c * (szm - 3000.0))
            x = goal_x + (pan_at - spn) * h / self.K
            outside = not 0.03 < x < 0.97
            away.append(outside)
            if outside:
                t.observe(Detection([], 20, now))
            else:
                t.observe(Detection([Face(1, 0.99, x, eye_line + 0.12 * h, eye_line, 0.8 * h, h)], 20, now))
            position = {'pan': round(pan), 'tilt': 0, 'at': now, 'zoom': round(zoom), 'zoom_at': now}
            drive, state, wait = t.step(now, position, True)
            if drive.to is not None:
                steps.append(('pan', now, abs(ztarget - zoom) > 50))
                ptarget = drive.to[0]
            if drive.zoom_to is not None:
                steps.append(('zoom', now, abs(ptarget - pan) > 5))
                ztarget = drive.zoom_to
        return t, x - goal_x, math.log(want_h / h), away, steps

    def test_a_small_face_off_to_the_side_ends_on_its_mark_without_leaving_the_picture(self):
        _, ex, size, away, _ = self.run_loop()
        self.assertFalse(any(away))
        self.assertLess(abs(ex), 0.05)
        self.assertLess(abs(size), 0.05)

    def test_once_the_scales_are_known_pan_and_zoom_run_at_the_same_time(self):
        # Once settled the face steps back and to the side: pan and zoom both have work.
        t, _, size, away, steps = self.run_loop(seconds=90.0, then=(45.0, 1100.0, 0.5))
        self.assertFalse(any(away))
        self.assertLess(abs(size), 0.05)
        self.assertIsNotNone(t.zoomer.c)
        self.assertIsNotNone(t.aim.k['pan'])
        # A pan step planned while a zoom is on its way, or the other way round.
        self.assertTrue(any(together for _, _, together in steps), steps)

    def test_a_big_zoom_out_with_the_face_off_to_the_side_does_not_lose_the_face(self):
        _, ex, size, away, _ = self.run_loop(pan_at=120.0, h0=0.5, shot='knee_shot')
        self.assertFalse(any(away))
        self.assertLess(abs(ex), 0.05)
        self.assertLess(abs(size), 0.05)


class AimerWithAZoomOnItsWay(unittest.TestCase):
    def scene(self, x=0.6, goal_x=0.25, height=0.1):
        return {'x': x, 'eye_y': 0.5, 'scale': math.log(height), 'goal_x': goal_x, 'goal_y': 0.5, 'aspect': 1.0}

    def aimer(self):
        a = follow.Aimer()
        a.k = {'pan': 300.0, 'tilt': -300.0}
        return a

    def test_a_step_is_sized_for_the_picture_the_zoom_will_make(self):
        # The goal is off the middle, so a zoom about the middle moves it: counts to go change.
        scene = self.scene()
        errors = {'pan': 0.35, 'tilt': 0.0}
        position = {'pan': 0, 'tilt': 0}
        plain = self.aimer().plan(0.0, errors, scene, position, {'pan': 12, 'tilt': 12}, 0.03, lambda e, t: 1)
        coming = self.aimer().plan(0.0, errors, scene, position, {'pan': 12, 'tilt': 12}, 0.03, lambda e, t: 1,
                                   zoomed=math.log(2))
        # After a zoom of 2 the face is 0.45 off the goal, and a picture side holds half as many counts per face height.
        self.assertEqual(plain['pan'][0], round(follow.STEP_GAIN * 0.35 * 300 / 0.1))
        self.assertEqual(coming['pan'][0], round(follow.STEP_GAIN * 0.45 * 300 / 0.2))

    def test_a_step_is_not_judged_while_a_zoom_still_changes_the_picture(self):
        a = self.aimer()
        errors = {'pan': 0.35, 'tilt': 0.0}
        scene = self.scene()
        a.plan(0.0, errors, scene, {'pan': 0, 'tilt': 0}, {'pan': 12, 'tilt': 12}, 0.03, lambda e, t: 1)
        position = {'pan': a.move['target']['pan'], 'tilt': 0}
        self.assertTrue(a.judge(1.0, errors, scene, position))       # arrived, the picture lagging
        self.assertTrue(a.judge(3.0, errors, scene, position, waiting=True))
        self.assertIsNotNone(a.move)
        self.assertFalse(a.judge(3.0, errors, scene, position))
        self.assertIsNone(a.move)
