import os
import socket
import tempfile
import unittest

import app
import follow
from follow import Detection, Face

app.store.path = None


def face_at(cx, h=0.18, eye=0.38):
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
        self.client = app.app.test_client()
        self.packets()  # the connect reset

    def tearDown(self):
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
        pan = [p for p in self.packets() if p[1:4] == bytes.fromhex('01 06 01')]
        self.assertEqual(pan[-1][6:8], b'\x02\x03')  # right, tilt still
        self.assertLessEqual(pan[-1][4], 8)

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
        def step(now):
            self.f.disable()
            return follow.Drive(zoom=-1, zoom_speed=5), 'following', None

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


class Persistence(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        app.store.path = os.path.join(self.dir.name, 'settings.json')
        self.addCleanup(setattr, app.store, 'path', None)
        os.environ.pop('FACE_EVENTS_URL', None)
        app.ptz = app.ViscaController()
        app.follower = app.Follower()

    def test_settings_survive_a_restart_but_following_does_not(self):
        sio = app.socketio.test_client(app.app)
        os.environ.pop('VISCA_HOST', None)
        sio.emit('config_change', {'pan_speed': 7, 'tilt_speed': 8, 'zoom_speed': 2, 'ir_disable': True})
        sio.emit('camera_settings', {'invert_pan': True})
        sio.emit('connect_camera', {'mode': 'tcp', 'ip': '10.1.2.3', 'port': 5678})
        sio.emit('follow_set', {'max_pan': 2, 'mode': 'all', 'shot': 'full', 'url': 'http://f/events', 'key': 'abc'})
        app.follower.enabled = True
        app.persist()
        data = app.store.load()
        self.assertEqual(data['manual'], {'pan_speed': 7, 'tilt_speed': 8, 'zoom_speed': 2, 'ir_disable': True})
        self.assertEqual(data['connection']['ip'], '10.1.2.3')
        self.assertTrue(data['camera']['invert_pan'])
        self.assertEqual((data['follow']['max_pan'], data['follow']['mode'], data['follow']['shot'],
                          data['follow']['url'], data['follow']['key']), (2, 'all', 'full', 'http://f/events', 'abc'))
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


if __name__ == '__main__':
    unittest.main()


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
