import os
import socket
import tempfile
import time
import unittest
import unittest.mock

import app

app.FEEDBACK = False   # no inquiries to the fake camera unless a test asks for them
import follow
from follow import Detection, Face

app.store.path = None


def face_at(cx, h=None, eye=None):
    """A face at column cx, by default of the wanted size and on the eye line
    of the default shot."""
    _, want_h, want_eye, _ = follow.SHOTS[follow.Settings().shot]
    h, eye = want_h if h is None else h, want_eye if eye is None else eye
    return Face(1, 0.9, cx, eye + 0.12 * h, eye, 0.8 * h * 9 / 16, h)


class FollowingTheCamera(unittest.TestCase):
    """The glue between the tracker and a camera, which is a UDP socket here."""

    def setUp(self):
        self.camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.camera.bind(('127.0.0.1', 0))
        self.camera.settimeout(0.3)
        self.env = dict(os.environ)
        os.environ.update({'VISCA_HOST': '127.0.0.1', 'VISCA_PORT': str(self.camera.getsockname()[1]),
                           'VISCA_LOCAL_PORT': '0'})
        os.environ.pop('VISCA_PROTOCOL', None)
        os.environ.pop('FACE_EVENTS_URL', None)
        app.ptz = app.ViscaController()
        app.ensure_connected()
        self.f = app.Follower()
        app.follower = self.f
        self.f.settings.update({'max_pan': 8, 'delay': 1.0})
        self.f.stream_on, self.f.stream_state, self.f.enabled = True, 'connected', True
        self.f.by_position = False   # as after the first tick, which halts the camera
        self.client = app.app.test_client()
        self.packets()  # the connect reset

    def tearDown(self):
        self.f.enabled = self.f.stream_on = False    # its loop may still run
        if app.ptz.sock:
            app.ptz.sock.close()
        self.camera.close()
        os.environ.clear()
        os.environ.update(self.env)

    def packets(self):
        out = []
        try:
            while True:
                out.append(self.camera.recv(64)[8:])
        except socket.timeout:
            return out

    def see(self, cx, now, **kw):
        self.f.tracker.observe(Detection([face_at(cx, **kw)], 10, now))

    def test_the_camera_pans_towards_a_face_that_stays_off_centre(self):
        for now in (0.0, 0.5):
            self.see(0.9, now)
            self.f.tick(now)
        # Inside the delay the camera is only told to stand still.
        self.assertEqual({p for p in self.packets() if p[1:4] == bytes.fromhex('01 06 01')},
                         {bytes.fromhex('8101 0601 0101 0303 ff')})
        self.see(0.9, 1.2)
        self.f.tick(1.2)
        app.socketio.sleep(1.0)
        pan = [p for p in self.packets() if p[1:4] == bytes.fromhex('01 06 01')]
        self.assertEqual(pan[0][6:8], b'\x02\x03')  # right, tilt still
        self.assertLessEqual(pan[0][4], 8)
        self.assertEqual(pan[-1][6:8], b'\x03\x03')  # the nudge is over and stopped by us

    def report(self, now, **position):
        """The camera saying where it is, with FEEDBACK on."""
        if not app.FEEDBACK:
            patcher = unittest.mock.patch.object(app, 'FEEDBACK', True)
            patcher.start()
            self.addCleanup(patcher.stop)
            app.ptz.position.update(pan=0, tilt=0, zoom=0x2628)
        app.ptz.position.update(position, pan_at=now, zoom_at=now)

    def go(self, *times, cx=0.9, **face):
        for now in times:
            self.see(cx, now, **face)
            self.report(now)
            self.f.tick(now)

    @staticmethod
    def number(nibbles):
        value = sum(n << (4 * (3 - i)) for i, n in enumerate(nibbles))
        return value - 0x10000 if value >= 0x8000 else value

    def test_a_camera_that_reports_its_position_is_sent_to_one_by_the_lens(self):
        self.go(0.0, 0.5, 1.2)
        absolute = [p for p in self.packets() if p[1:4] == bytes.fromhex('01 06 02')]
        self.assertEqual(len(absolute), 1)
        # 81 01 06 02 VV WW then four nibbles of pan and four of tilt. At four
        # times the picture is a quarter of the counts wide; the frame is square.
        self.assertEqual(self.number(absolute[0][6:10]), round(0.4 * follow.COUNTS_PER_SIDE / 4))
        self.assertEqual(self.number(absolute[0][10:14]), 0)

    def test_an_inverted_axis_is_sent_to_the_other_side(self):
        app.ptz.invert_pan = True
        self.go(0.0)
        self.report(0.1, pan=100)
        self.assertEqual(self.f.position()['pan'], -100)
        self.report(0.1, pan=0)
        self.go(0.5, 1.2)
        absolute = [p for p in self.packets() if p[1:4] == bytes.fromhex('01 06 02')]
        self.assertEqual(self.number(absolute[0][6:10]), -round(0.4 * follow.COUNTS_PER_SIDE / 4))

    def test_pan_and_zoom_are_sent_in_the_same_tick(self):
        self.f.settings.update({'delay': 0.0})
        self.go(0.0, cx=0.6, h=0.1)
        kinds = [p[1:4] for p in self.packets()][-2:]
        self.assertEqual(kinds, [bytes.fromhex('01 06 02'), bytes.fromhex('01 04 07')])

    def test_a_zoom_is_told_again_and_stopped_at_its_place(self):
        zoom = lambda: [p for p in self.packets() if p[1:4] == bytes.fromhex('01 04 07')]
        self.f.settings.update({'delay': 0.0, 'max_zoom': 1})
        self.go(0.0, 0.1, 0.6, cx=0.5, h=0.1)
        tele = bytes.fromhex('8101 0407 21 ff')
        self.assertEqual(zoom()[-2:], [tele, tele])
        self.see(0.5, 0.8)
        self.report(0.8, zoom=self.f.tracker.by_position.target['zoom'])
        self.f.tick(0.8)
        self.assertEqual(zoom(), [bytes.fromhex('8101 0407 00 ff')])

    def test_a_zoom_ends_when_it_is_switched_off(self):
        self.f.settings.update({'delay': 0.0, 'max_zoom': 1})
        self.go(0.0, 0.1, cx=0.5, h=0.1)
        self.packets()
        self.f.settings.update({'max_zoom': -1})
        self.go(0.2, 1.0, 2.0, cx=0.5, h=0.1)
        self.assertEqual([p for p in self.packets() if p[1:3] == bytes.fromhex('01 04')], [bytes.fromhex('8101 0407 00 ff')] * 2)

    def test_a_zoom_stopped_with_the_stream_does_not_go_on_when_it_is_back(self):
        self.f.settings.update({'delay': 0.0, 'max_zoom': 1})
        self.go(0.0, 0.1, cx=0.5, h=0.1)
        self.f.stream_state = 'error'
        self.go(0.2, cx=0.5, h=0.1)
        self.f.stream_state = 'connected'
        self.packets()
        self.f.tracker.observe(Detection([], 10, 0.3))
        self.report(0.3)
        self.f.tick(0.3)
        self.assertNotIn(bytes.fromhex('8101 0407 21 ff'), self.packets())

    def test_nothing_cuts_a_move_to_a_position_short(self):
        self.go(0.0, 0.5, 1.2)
        self.packets()
        self.go(2.0)
        self.f.tracker.observe(Detection([], 10, 2.1))
        self.report(2.1)
        self.f.tick(2.1)
        self.assertEqual(self.f.state, 'no_face')
        self.assertEqual([p for p in self.packets() if p[1:3] != bytes.fromhex('01 04')], [])

    def test_a_camera_that_falls_silent_is_not_moved(self):
        self.go(0.0)
        self.packets()
        for now in (1.5, 2.5, 3.5):
            self.see(0.9, now)
            self.f.tick(now)
        self.assertEqual(self.f.state, 'no_position')
        self.assertEqual({p for p in self.packets()}, {bytes.fromhex('8101 0407 00 ff')})

    def test_a_camera_that_never_said_where_it_is_is_followed_by_time(self):
        self.report(0.0, pan=None, tilt=None, zoom=None)
        for now in (0.0, 1.2):
            self.see(0.9, now)
            self.f.tick(now)
        self.assertIn('pan', self.f.drive.nudge)

    def test_a_new_stream_stops_a_nudge_the_tracker_has_forgotten(self):
        self.f._send(follow.Drive(nudge={'zoom': (-1, 1, 2.0)}), 0.0)
        self.f.tracker.reset()
        with unittest.mock.patch.object(app.socketio, 'start_background_task'):
            self.f._start_stream()
        self.packets()
        self.f.tick(0.1)
        self.assertIn(bytes.fromhex('8101 0407 00 ff'), self.packets())
        self.assertIsNone(self.f.nudge)

    def test_the_page_knows_before_following_that_the_camera_gives_no_position(self):
        self.f.enabled = False
        self.assertTrue(self.f.snapshot()['lacks_position'])
        self.report(0.0)
        self.assertFalse(self.f.snapshot()['lacks_position'])
        app.ptz.disconnect()
        self.assertFalse(self.f.snapshot()['lacks_position'])

    def test_the_page_is_told_when_the_camera_begins_to_report_its_position(self):
        self.f.enabled = self.f.stream_on = False
        self.assertEqual([self.f.news(), self.f.news()], [True, False])
        self.report(0.0)
        self.assertEqual([self.f.news(), self.f.news()], [True, False])
        self.f.stream_on = True
        self.assertTrue(self.f.news())

    def test_a_camera_that_begins_to_report_its_position_is_halted_and_goes_by_it(self):
        for now in (0.0, 0.5, 1.2):
            self.see(0.9, now)
            self.f.tick(now)
        self.assertIn('pan', self.f.drive.nudge)
        self.packets()
        self.go(1.3)
        self.assertFalse(self.f.snapshot()['lacks_position'])
        self.assertIsNone(self.f.nudge)
        self.assertIn(bytes.fromhex('8101 0601 0000 0303 ff'), self.packets())
        self.go(1.4, 2.5)
        self.assertIsNotNone(self.f.tracker.by_position.target)

    def moves(self):
        return [p[4:8] for p in self.packets() if p[1:4] == bytes.fromhex('01 06 01')]

    def test_a_nudge_is_stopped_by_the_app_after_its_time_without_holding_the_loop(self):
        drive = follow.Drive(nudge={'pan': (1, 2, 0.2), 'tilt': (-1, 1, 0.1)})
        started = time.monotonic()
        self.f._send(drive, 0.0)
        self.assertLess(time.monotonic() - started, 0.1, 'the send returns at once')
        app.socketio.sleep(0.4)
        # The stop is sent once more, as one the camera did not heed leaves it moving.
        self.assertEqual(self.moves(), [bytes.fromhex('02 01 02 01'), bytes.fromhex('02 01 02 03'),
                                        bytes.fromhex('02 01 03 03'), bytes.fromhex('02 01 03 03')])

    def test_a_stream_that_fails_ends_the_nudge_under_way(self):
        self.f._send(follow.Drive(nudge={'zoom': (1, 2, 3.0)}), 0.0)
        self.packets()
        self.f.stream_state = 'error'
        self.f.tick(0.1)
        self.assertIsNone(self.f.nudge)
        self.assertIn(bytes.fromhex('8101 0407 00 ff'), self.packets())

    def test_switching_zoom_off_ends_a_zoom_under_way_and_leaves_a_pan_alone(self):
        for axis, ends in (('zoom', True), ('pan', False)):
            self.f.settings.update({'max_zoom': 2})
            self.f._send(follow.Drive(nudge={axis: (1, 2, 3.0)}), 0.0)
            self.f.settings.update({'max_zoom': -1})
            self.packets()
            self.f.tick(0.1)
            self.assertEqual(self.f.nudge is None, ends)
            self.assertEqual(bytes.fromhex('8101 0407 00 ff') in self.packets(), ends)

    def test_a_lost_face_stops_the_camera_at_once_not_at_the_next_refresh(self):
        self.f.state, self.f.held_at = 'moving', 0.5
        self.f.tick(0.6)   # no face in the tracker
        self.assertEqual(self.f.state, 'no_face')
        self.assertEqual(self.moves(), [bytes.fromhex('01 01 03 03')])
        self.f.tick(0.7)
        self.assertEqual(self.moves(), [], 'and not again until the refresh')

    def test_packets_to_the_camera_keep_a_gap_it_can_heed(self):
        app.ptz.zoom('stop', 0)
        for _ in range(3):
            app.ptz.move('stop')
        times = [t for t in (line.split(' ')[0] for line in app.command_log)][-4:]
        import datetime
        stamps = [datetime.datetime.fromisoformat(t).timestamp() for t in times]
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertGreaterEqual(min(gaps), app.PACKET_GAP - 0.005)

    def test_the_log_tells_the_follower_from_a_person_at_the_controls(self):
        app.command_log.clear()
        self.f._send(follow.Drive(nudge={'pan': (1, 2, 0.1)}), 0.0)
        app.socketio.sleep(0.3)   # the stop of the nudge comes from a background task
        self.f.halt()
        app.ptz.move('left')
        origins = [line.split(' ')[1] for line in app.command_log]
        self.assertEqual(origins[-1], 'manual')
        self.assertEqual(set(origins[:-1]), {'auto'})
        self.assertGreaterEqual(len(origins), 4)

    def test_following_ending_cancels_the_stop_of_a_nudge_in_flight(self):
        self.f._send(follow.Drive(nudge={'pan': (1, 2, 0.2)}), 0.0)
        self.f.disable('stopped by hand')
        halted = self.moves()
        self.assertEqual(halted[0], bytes.fromhex('02 01 02 03'))
        app.socketio.sleep(0.4)
        self.assertEqual(self.moves(), [], 'no stop of the nudge after the halt')

    def test_a_nudge_in_flight_is_not_cut_short_by_the_refresh_of_an_idle_drive(self):
        self.f._send(follow.Drive(nudge={'pan': (1, 2, 2.0)}), 0.0)
        self.f._send(follow.Drive(), 1.5)   # more than REFRESH later, the nudge still runs
        self.assertEqual(self.moves(), [bytes.fromhex('02 01 02 03')])
        self.f.disable('stopped by hand')

    def test_nothing_is_resent_until_it_changes_or_a_second_has_passed(self):
        self.see(0.5, 0)
        self.f.tick(0.0)
        first = len(self.packets())
        self.see(0.5, 0.2)
        self.f.tick(0.2)
        self.assertEqual(self.packets(), [])
        self.see(0.5, 1.1)
        self.f.tick(1.1)
        self.assertGreater(len(self.packets()), 0)
        self.assertGreater(first, 0)

    def test_a_zoom_nudge_is_stopped_after_its_time(self):
        zoom = lambda: [p for p in self.packets() if p[1:4] == bytes.fromhex('01 04 07')]
        self.f._send(follow.Drive(nudge={'zoom': (-1, 3, 0.1)}), 0.0)
        app.socketio.sleep(0.4)
        # Speeds of a nudge count from 1, the camera's zoom speeds from 0.
        self.assertEqual(zoom(), [bytes.fromhex('8101 0407 32 ff')] + [bytes.fromhex('8101 0407 00 ff')] * 2)

    def test_with_zoom_off_the_cameras_zoom_is_left_alone(self):
        self.f.settings.update({'max_zoom': -1})
        for now in (0.0, 1.5, 3.0):
            self.see(0.5, now, h=0.1)
            self.f.tick(now)
        self.assertEqual([p for p in self.packets() if p[1:3] == bytes.fromhex('01 04')], [])

    def test_the_cameras_inversion_turns_the_direction_around(self):
        app.ptz.invert_pan = True
        for now in (0.0, 1.2):
            self.see(0.9, now)
            self.f.tick(now)
        pan = [p for p in self.packets() if p[1:4] == bytes.fromhex('01 06 01') and p[6] != 3]
        self.assertEqual(pan[-1][6], 0x01)

    def test_without_the_stream_the_camera_is_held(self):
        self.f.stream_state = 'error'
        self.see(0.9, 0)
        self.f.tick(5.0)
        self.assertEqual(self.f.state, 'no_stream')
        self.assertEqual(self.packets()[0], bytes.fromhex('8101 0601 0101 0303 ff'))

    def test_manual_moves_are_refused_while_following_and_stop_ends_it(self):
        r = self.client.post('/api/command', json={'cmd': 'move_left'})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.packets(), [])
        r = self.client.post('/api/command', json={'cmd': 'stop'})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.f.enabled)
        self.assertGreaterEqual(len([p for p in self.packets() if p == bytes.fromhex('8101 0601 0000 0303 ff')]), 2)

    def test_disabling_stops_pan_tilt_and_zoom(self):
        self.f.disable()
        sent = self.packets()
        self.assertIn(bytes.fromhex('8101 0601 0000 0303 ff'), sent)
        self.assertIn(bytes.fromhex('8101 0407 00 ff'), sent)


    def test_a_tick_that_races_with_stopping_does_not_start_the_camera_again(self):
        # The loop computes its drive outside the lock. If following is
        # switched off in between, the stale drive must not reach the camera,
        # or a zoom started after the stop packets would never end.
        def step(now, *a):
            self.f.disable()
            return follow.Drive(nudge={'zoom': (-1, 5, 1.0)}), 'following', None

        self.f.tracker.step = step
        self.f.tick(0.0)
        zoom = [p for p in self.packets() if p[1:4] == bytes.fromhex('01 04 07')]
        self.assertEqual(zoom[-1], bytes.fromhex('8101 0407 00 ff'))


class Applying(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        os.environ.pop('FACE_EVENTS_URL', None)
        os.environ.pop('VISCA_HOST', None)
        app.ptz = app.ViscaController()
        self.f = app.Follower()
        app.follower = self.f

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)

    def test_following_needs_a_stream_and_a_camera(self):
        with self.assertRaises(ValueError):
            self.f.apply({'enabled': True})
        self.f.stream_on = True
        with self.assertRaises(ValueError):
            self.f.apply({'enabled': True})
        self.assertFalse(self.f.enabled)

    def test_a_bad_value_changes_nothing(self):
        before = self.f.settings.as_dict()
        for bad in ({'max_pan': 99}, {'url': 'ftp://x'}, {'stream': 'yes'}, {'stream': True}):
            with self.assertRaises(ValueError, msg=bad):
                self.f.apply(dict(bad, mode='all'))
        self.assertEqual(self.f.settings.as_dict(), before)

    def test_a_deployment_can_fix_the_stream(self):
        os.environ['FACE_EVENTS_URL'] = 'http://faces:8081/events'
        os.environ['FACE_EVENTS_KEY'] = 'k'
        f = app.Follower()
        f.apply({'url': 'http://elsewhere/events', 'key': 'other', 'max_pan': 3})
        self.assertEqual((f.url, f.key, f.settings.max_pan), ('http://faces:8081/events', 'k', 3))
        self.assertNotIn('url', f.saved())
        self.assertNotIn('"k"', repr(f.snapshot()))

    def test_a_key_of_the_deployment_is_not_saved_when_the_page_sets_the_stream(self):
        os.environ.pop('FACE_EVENTS_URL', None)
        os.environ['FACE_EVENTS_KEY'] = 'from-the-environment'
        f = app.Follower()
        f.apply({'url': 'http://faces:8081/events'})
        self.assertEqual(f.key, '')
        self.assertNotIn('from-the-environment', repr(f.saved()))
        f.apply({'key': 'typed'})
        self.assertEqual(f.saved()['key'], 'typed')


class Persistence(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        app.store.path = os.path.join(self.dir.name, 'settings.json')
        self.addCleanup(setattr, app.store, 'path', None)
        os.environ.pop('FACE_EVENTS_URL', None)
        app.ptz = app.ViscaController()
        app.follower = app.Follower()
        self.addCleanup(setattr, app.follower, 'enabled', False)    # its loop goes on

    def test_settings_survive_a_restart_but_following_does_not(self):
        sio = app.socketio.test_client(app.app)
        os.environ.pop('VISCA_HOST', None)
        sio.emit('config_change', {'pan_speed': 7, 'tilt_speed': 8, 'zoom_speed': 2, 'ir_disable': True})
        sio.emit('camera_settings', {'invert_pan': True})
        sio.emit('connect_camera', {'mode': 'tcp', 'ip': '10.1.2.3', 'port': 5678})
        sio.emit('follow_set', {'max_pan': 2, 'mode': 'all', 'shot': 'knee_shot', 'url': 'http://f/events', 'key': 'abc'})
        app.follower.enabled = True
        app.persist()
        data = app.store.load()
        self.assertEqual(data['manual'], {'pan_speed': 7, 'tilt_speed': 8, 'zoom_speed': 2, 'ir_disable': True})
        self.assertEqual(data['connection']['ip'], '10.1.2.3')
        self.assertTrue(data['camera']['invert_pan'])
        self.assertEqual((data['follow']['max_pan'], data['follow']['mode'], data['follow']['shot'],
                          data['follow']['url'], data['follow']['key']), (2, 'all', 'knee_shot', 'http://f/events', 'abc'))
        self.assertNotIn('enabled', data['follow'])
        self.assertEqual(oct(os.stat(app.store.path).st_mode & 0o777), '0o600')
        restarted = app.Follower()
        restarted.load(data['follow'])
        self.assertEqual((restarted.settings.max_pan, restarted.settings.mode, restarted.url, restarted.key),
                         (2, 'all', 'http://f/events', 'abc'))
        self.assertFalse(restarted.enabled)

    def test_an_unreadable_file_means_defaults(self):
        with open(app.store.path, 'w') as f:
            f.write('{nope')
        self.assertEqual(app.store.load(), {})




class Disconnecting(unittest.TestCase):
    """The page's Disconnect button: the camera is stopped, then let go."""

    def setUp(self):
        self.camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.camera.bind(('127.0.0.1', 0))
        self.camera.settimeout(0.3)
        self.env = dict(os.environ)
        for name in ('VISCA_HOST', 'VISCA_PORT', 'VISCA_PROTOCOL', 'FACE_EVENTS_URL'):
            os.environ.pop(name, None)
        os.environ['VISCA_LOCAL_PORT'] = '0'
        app.ptz = app.ViscaController()
        app.follower = app.Follower()
        self.sio = app.socketio.test_client(app.app)
        self.sio.get_received()

    def tearDown(self):
        app.ptz.disconnect()
        self.camera.close()
        os.environ.clear()
        os.environ.update(self.env)

    def received(self, name):
        return [e['args'][0] for e in self.sio.get_received() if e['name'] == name]

    def connect(self):
        self.sio.emit('connect_camera', {'mode': 'sony_udp', 'ip': '127.0.0.1',
                                         'port': self.camera.getsockname()[1]})
        self.assertTrue(self.received('camera_config')[-1]['connected'])
        self.camera.recv(64)  # the sequence reset

    def test_the_camera_is_stopped_and_the_link_is_closed(self):
        self.connect()
        self.sio.emit('disconnect_camera')
        config = self.received('camera_config')[-1]
        self.assertFalse(config['connected'])
        self.assertIsNone(app.ptz.sock)
        sent = [self.camera.recv(64)[8:] for _ in range(2)]
        self.assertEqual(sent, [bytes.fromhex('8101 0601 0000 0303 ff'), bytes.fromhex('8101 0407 00 ff')])
        r = app.app.test_client().post('/api/command', json={'cmd': 'move_left'})
        self.assertEqual(r.status_code, 502)

    def test_following_ends_with_the_connection(self):
        self.connect()
        app.follower.enabled = True
        self.sio.emit('disconnect_camera')
        self.assertFalse(app.follower.enabled)

    def test_a_camera_fixed_by_the_deployment_stays_connected(self):
        os.environ.update({'VISCA_HOST': '127.0.0.1', 'VISCA_PORT': str(self.camera.getsockname()[1])})
        self.sio.emit('connect_camera', {'mode': 'sony_udp', 'ip': '127.0.0.1', 'port': 1})
        self.sio.get_received()
        self.sio.emit('disconnect_camera')
        self.assertTrue(self.received('camera_config')[-1]['connected'])

    def test_every_open_page_learns_of_a_connection_and_a_disconnect(self):
        other = app.socketio.test_client(app.app)
        other.get_received()
        self.connect()
        seen = [e['args'][0]['connected'] for e in other.get_received() if e['name'] == 'camera_config']
        self.assertEqual(seen, [True])
        self.sio.emit('disconnect_camera')
        seen = [e['args'][0]['connected'] for e in other.get_received() if e['name'] == 'camera_config']
        self.assertEqual(seen, [False])

    def test_a_refused_connection_still_answers_with_the_link_state(self):
        # The button waits for this answer; without it it would stay disabled.
        self.sio.emit('connect_camera', {'mode': 'tcp', 'ip': 'http://x', 'port': 5678})
        self.assertFalse(self.received('camera_config')[-1]['connected'])


class FixedInversion(unittest.TestCase):
    """VISCA_INVERT_PAN and VISCA_INVERT_TILT: the deployment turns an axis
    around and the page cannot turn it back."""

    def setUp(self):
        self.env = dict(os.environ)
        self.camera = dict(app.camera)
        self.ptz = app.ptz
        app.ptz = app.ViscaController()

    def tearDown(self):
        app.ptz = self.ptz
        app.camera.clear()
        app.camera.update(self.camera)
        os.environ.clear()
        os.environ.update(self.env)

    def test_the_environment_wins_over_the_page_and_the_saved_value(self):
        os.environ['VISCA_INVERT_PAN'] = 'true'
        app.camera.update(invert_pan=False, invert_tilt=False)
        app.apply_inversion()
        self.assertTrue(app.ptz.invert_pan)
        self.assertFalse(app.ptz.invert_tilt)
        sio = app.socketio.test_client(app.app)
        sio.get_received()
        sio.emit('camera_settings', {'invert_pan': False, 'invert_tilt': True})
        self.assertTrue(app.ptz.invert_pan)
        self.assertTrue(app.ptz.invert_tilt)  # not fixed, so the page decides
        shown = [e['args'][0] for e in sio.get_received() if e['name'] == 'saved_settings'][-1]
        self.assertEqual(shown['camera'], {'invert_pan': True, 'invert_tilt': True})
        self.assertEqual(shown['camera_fixed'], ['invert_pan'])

    def test_a_value_that_is_no_flag_is_refused(self):
        os.environ['VISCA_INVERT_TILT'] = 'sideways'
        with self.assertRaises(ValueError):
            app.fixed_inversion()


class ReviewedBehaviour(unittest.TestCase):
    def setUp(self):
        self.camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.camera.bind(('127.0.0.1', 0))
        self.camera.settimeout(0.3)
        self.env = dict(os.environ)
        for name in ('VISCA_HOST', 'VISCA_PORT', 'VISCA_PROTOCOL', 'FACE_EVENTS_URL'):
            os.environ.pop(name, None)
        os.environ['VISCA_LOCAL_PORT'] = '0'
        app.ptz = app.ViscaController()
        app.follower = app.Follower()
        self.client = app.app.test_client()
        self.sio = app.socketio.test_client(app.app)
        self.sio.get_received()

    def tearDown(self):
        app.follower.disable()
        self.gone()
        self.camera.close()
        os.environ.clear()
        os.environ.update(self.env)

    def gone(self):
        for link in (app.ptz.sock, app.ptz.ser):
            if link:
                link.close()
        app.ptz.sock = app.ptz.ser = None
        app.ptz._reset()

    def connect(self):
        self.sio.emit('connect_camera', {'mode': 'sony_udp', 'ip': '127.0.0.1',
                                         'port': self.camera.getsockname()[1]})
        self.camera.recv(64)

    def packets(self):
        out = []
        try:
            while True:
                out.append(self.camera.recv(64)[8:])
        except socket.timeout:
            return out

    def follow(self):
        app.follower.stream_on, app.follower.stream_state, app.follower.enabled = True, 'connected', True
        self.packets()

    def test_disconnecting_the_stream_ends_following_instead_of_being_refused(self):
        self.connect()
        self.follow()
        app.follower.apply({'stream': False})
        self.assertFalse(app.follower.enabled)
        self.assertFalse(app.follower.stream_on)
        with self.assertRaises(ValueError):
            app.follower.apply({'stream': False, 'enabled': True})

    def test_stop_ends_following_even_when_the_camera_is_gone(self):
        self.connect()
        self.follow()
        self.gone()
        self.client.post('/api/command', json={'cmd': 'stop'})
        self.assertFalse(app.follower.enabled)

    def test_switching_the_camera_stops_the_old_one_and_ends_following(self):
        self.connect()
        self.follow()
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        other.bind(('127.0.0.1', 0))
        self.addCleanup(other.close)
        self.sio.emit('connect_camera', {'mode': 'sony_udp', 'ip': '127.0.0.1', 'port': other.getsockname()[1]})
        self.assertFalse(app.follower.enabled)
        sent = self.packets()
        self.assertIn(bytes.fromhex('8101 0407 00 ff'), sent)
        self.assertIn(bytes.fromhex('8101 0601 0000 0303 ff'), sent)

    def test_a_saved_ir_choice_is_applied_after_a_tcp_connection_turned_it_off(self):
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        self.addCleanup(server.close)
        app.manual['ir_disable'] = False
        self.sio.emit('connect_camera', {'mode': 'tcp', 'ip': '127.0.0.1', 'port': server.getsockname()[1]})
        conn, _ = server.accept()
        self.addCleanup(conn.close)
        conn.settimeout(1)
        data = b''
        try:
            while True:
                chunk = conn.recv(256)
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pass
        # Start-up switches IR control off, the saved choice follows it.
        self.assertTrue(data.endswith(bytes.fromhex('8101 0609 02 ff')), data.hex())


if __name__ == '__main__':
    unittest.main()
