import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import app

app.FEEDBACK = False   # no inquiries to the fake camera unless a test asks for them
app.store.path = None  # the tests keep no settings file


class SonyUdpTarget(unittest.TestCase):
    """A camera stand-in: a UDP socket playing the Sony VISCA-over-IP peer."""

    def setUp(self):
        self.camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.camera.bind(('127.0.0.1', 0))
        self.camera.settimeout(1)
        self.env = dict(os.environ)
        os.environ.update({
            'VISCA_HOST': '127.0.0.1',
            'VISCA_PORT': str(self.camera.getsockname()[1]),
            'VISCA_LOCAL_PORT': '0',
        })
        os.environ.pop('VISCA_PROTOCOL', None)
        app.ptz = app.ViscaController()
        self.client = app.app.test_client()

    def tearDown(self):
        if app.ptz.sock:
            app.ptz.sock.close()
        self.camera.close()
        os.environ.clear()
        os.environ.update(self.env)

    def recv(self):
        return self.camera.recv(64)

    def test_command_connects_to_configured_camera_first(self):
        # No UI and no explicit connect: a bare API call is enough.
        r = self.client.post('/api/command', json={'cmd': 'move_left'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.recv(), b'\x02\x00\x00\x01\x00\x00\x00\x00\x01')
        # Pan left at the default speed of 10 % (3 of 24 and 2 of 20), header
        # type 0x0100, length 9, sequence 1.
        self.assertEqual(self.recv(), bytes.fromhex('0100 0009 00000001 8101 0601 0302 0103 ff'))

    def speeds_after(self, percent):
        sio = app.socketio.test_client(app.app)
        sio.emit('config_change', {'pan_speed': percent, 'tilt_speed': percent, 'zoom_speed': 4})
        self.client.post('/api/command', json={'cmd': 'move_left'})
        packet = None
        self.camera.settimeout(0.2)
        try:
            while True:
                packet = self.camera.recv(64)
        except socket.timeout:
            pass
        return tuple(packet[12:14])

    def test_speeds_are_a_share_of_the_camera_maximum(self):
        # The page's sliders are percentages. Pan tops out at 24 and tilt at
        # 20, and a value in between is neither full speed nor clamped.
        for percent, speeds in ((1, (1, 1)), (10, (3, 2)), (50, (12, 10)), (100, (24, 20)), (500, (24, 20))):
            with self.subTest(percent=percent):
                self.assertEqual(self.speeds_after(percent), speeds)

    def test_sequence_numbers_increase(self):
        self.client.post('/api/command', json={'cmd': 'zoom_stop'})
        self.client.post('/api/command', json={'cmd': 'stop'})
        self.recv()
        self.assertEqual(self.recv()[4:8], (1).to_bytes(4, 'big'))
        self.assertEqual(self.recv()[4:8], (2).to_bytes(4, 'big'))

    def test_status_reports_locked_target(self):
        port = self.camera.getsockname()[1]
        body = self.client.post('/api/connect').get_json()
        self.assertTrue(body['connected'])
        self.assertTrue(body['locked'])
        self.assertEqual(body['target'], {'mode': 'sony_udp', 'ip': '127.0.0.1', 'port': port})

    def test_socket_connect_binds_to_camera(self):
        sio = app.socketio.test_client(app.app)
        events = {e['name']: e['args'][0] for e in sio.get_received()}
        self.assertTrue(events['connection_status']['success'])
        self.assertTrue(events['camera_config']['locked'])
        self.assertEqual(self.recv(), b'\x02\x00\x00\x01\x00\x00\x00\x00\x01')

    def test_ui_cannot_retarget_a_bound_controller(self):
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        other.bind(('127.0.0.1', 0))
        other.settimeout(0.3)
        self.addCleanup(other.close)
        sio = app.socketio.test_client(app.app)
        self.recv()
        sio.emit('connect_camera', {'mode': 'sony_udp', 'ip': '127.0.0.1', 'port': other.getsockname()[1]})
        self.client.post('/api/command', json={'cmd': 'stop'})
        with self.assertRaises(socket.timeout):
            other.recv(64)
        # The bound camera got the command instead.
        self.assertEqual(self.recv(), b'\x02\x00\x00\x01\x00\x00\x00\x00\x01')
        self.assertEqual(self.recv()[8:], bytes.fromhex('8101 0601 0000 0303 ff'))

    def test_explicit_connect_resets_the_sequence(self):
        # A camera that rebooted expects sequence 1 again; a reconnect is the
        # way to tell it, and must not be skipped because a socket is open.
        self.client.post('/api/command', json={'cmd': 'stop'})
        self.client.post('/api/connect')
        self.client.post('/api/command', json={'cmd': 'stop'})
        packets = [self.recv() for _ in range(4)]
        self.assertEqual(packets[2], b'\x02\x00\x00\x01\x00\x00\x00\x00\x01')
        self.assertEqual(packets[3][4:8], (1).to_bytes(4, 'big'))

    def test_unknown_suffix_and_bad_values_are_rejected(self):
        for body in ({'cmd': 'move_sideways'}, {'cmd': 'iris_set', 'val': 'x'}, {'cmd': 'iris_set', 'val': 70000}):
            self.assertEqual(self.client.post('/api/command', json=body).status_code, 400, body)

    def test_unknown_command_is_rejected(self):
        r = self.client.post('/api/command', json={'cmd': 'self_destruct'})
        self.assertEqual(r.status_code, 400)

    def test_unknown_protocol_fails_loudly(self):
        os.environ['VISCA_PROTOCOL'] = 'carrier-pigeon'
        with self.assertRaises(ValueError):
            app.configured_target()


class TcpTarget(unittest.TestCase):
    def setUp(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(('127.0.0.1', 0))
        self.server.listen(1)
        self.server.settimeout(1)
        self.env = dict(os.environ)
        os.environ.update({
            'VISCA_HOST': '127.0.0.1',
            'VISCA_PROTOCOL': 'tcp',
            'VISCA_PORT': str(self.server.getsockname()[1]),
        })
        app.ptz = app.ViscaController()

    def tearDown(self):
        if app.ptz.sock:
            app.ptz.sock.close()
        self.server.close()
        os.environ.clear()
        os.environ.update(self.env)

    def test_tcp_sends_plain_visca(self):
        r = app.app.test_client().post('/api/command', json={'cmd': 'stop'})
        self.assertEqual(r.status_code, 200)
        conn, _ = self.server.accept()
        conn.settimeout(1)
        self.addCleanup(conn.close)
        data = b''
        while not data.endswith(bytes.fromhex('8101 0601 0000 0303 ff')):
            data += conn.recv(64)
        # Address set and IF_Clear go first, no Sony header anywhere.
        self.assertTrue(data.startswith(bytes.fromhex('883001ff')))


class FailedConnect(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        os.environ.pop('VISCA_HOST', None)
        app.ptz = app.ViscaController()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)

    def test_a_failed_connect_leaves_nothing_connected(self):
        camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        camera.bind(('127.0.0.1', 0))
        self.addCleanup(camera.close)
        app.ptz.connect_sony_udp('127.0.0.1', camera.getsockname()[1], 0)
        # Nothing listens on this port of the loopback.
        closed = socket.socket(); closed.bind(('127.0.0.1', 0)); port = closed.getsockname()[1]; closed.close()
        ok, _ = app.ptz.connect_tcp('127.0.0.1', port)
        self.assertFalse(ok)
        self.assertIsNone(app.ptz.connection_type)
        self.assertFalse(app.status()['connected'])


class Unbound(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        os.environ.pop('VISCA_HOST', None)
        app.ptz = app.ViscaController()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)

    def test_only_a_host_name_or_an_ipv4_address_is_a_host(self):
        for good in ('127.0.0.1', '192.168.1.28', 'localhost', 'camera-1.studio.local', 'cam_1.studio.local', 'a', '0.0.0.0'):
            self.assertTrue(app.valid_host(good), good)
        for bad in ('', ' ', 'http://127.0.0.1', '127.0.0.1:5678', '999.1.1.1', '1.2.3', '1.2.3.4.5', '01.2.3.4',
                    'a b', '-x.local', 'x-.local', 'a..b', 'cam/1', 'x' * 64 + '.local', 'a.' * 130 + 'a', None, 7):
            self.assertFalse(app.valid_host(bad), bad)

    def test_a_bad_host_is_refused_without_connecting(self):
        sio = app.socketio.test_client(app.app)
        for host in ('', 'http://127.0.0.1', '127.0.0.1:5678', '999.1.1.1'):
            sio.get_received()
            sio.emit('connect_camera', {'mode': 'sony_udp', 'ip': host, 'port': 52381})
            status = [e['args'][0] for e in sio.get_received() if e['name'] == 'connection_status'][-1]
            self.assertFalse(status['success'], host)
            self.assertIn('host name or an IPv4', status['msg'])
            self.assertIsNone(app.ptz.connection_type)

    def test_a_refused_target_is_not_saved(self):
        before = dict(app.connection)
        sio = app.socketio.test_client(app.app)
        for data in ({'mode': 'tcp', 'ip': 'http://1.2.3.4', 'port': 5678},
                     {'mode': 'tcp', 'ip': '1.2.3.4', 'port': 0},
                     {'mode': 'sony_udp', 'port': 5678},
                     {'mode': 'serial', 'port': 'COM3', 'baud': 'fast'},
                     {'mode': 'serial', 'baud': '9600'}):
            sio.get_received()
            sio.emit('connect_camera', data)
            status = [e['args'][0] for e in sio.get_received() if e['name'] == 'connection_status'][-1]
            self.assertFalse(status['success'], data)
            self.assertEqual(app.connection, before, data)

    def test_a_port_out_of_range_is_refused_without_connecting(self):
        sio = app.socketio.test_client(app.app)
        for port in (0, 65536, -1, 'abc', ''):
            sio.get_received()
            sio.emit('connect_camera', {'mode': 'tcp', 'ip': '127.0.0.1', 'port': port})
            status = [e['args'][0] for e in sio.get_received() if e['name'] == 'connection_status'][-1]
            self.assertFalse(status['success'], port)
            self.assertIn('1 to 65535', status['msg'])
            self.assertIsNone(app.ptz.connection_type)

    def test_without_camera_command_reports_disconnected(self):
        r = app.app.test_client().post('/api/command', json={'cmd': 'stop'})
        self.assertEqual(r.status_code, 502)


class PageFields(unittest.TestCase):
    def test_no_field_is_a_password_field_so_the_password_manager_stays_out(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertNotIn('type="password"', page)
        key = page[page.index('id="auto-key"') - 60:page.index('id="auto-key"') + 220]
        self.assertIn('class="masked"', key)
        self.assertIn('data-1p-ignore', key)


class AutomaticPanelLayout(unittest.TestCase):
    def test_every_setting_slider_sends_its_value_while_it_is_dragged(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        for name in ('max_pan', 'max_tilt', 'max_zoom', 'delay', 'dead_zone', 'min_confidence'):
            self.assertIn(f'id="auto-{name}" oninput="followLive(this)"', page)
        self.assertNotIn('oninput="followLabel(this)"', page)

    def test_a_value_sent_for_good_cancels_the_one_still_waiting(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertRegex(page, r'(?s)function followSetting\(name, value\) \{\s*clearTimeout\(liveTimers\[name\]\);\s*delete liveTimers\[name\];')

    def test_a_slider_knob_runs_the_whole_track_without_padding_or_border(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertRegex(page, r'(?s)input\[type="range"\] \{[^}]*margin: 0;\s*padding: 0;\s*border: 0;')

    def test_the_dead_zone_circle_follows_the_slider_while_it_is_dragged(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('id="auto-dead_zone" oninput="followLive(this)"', page)
        self.assertIn("if (name === 'dead_zone' && lastView) drawView(lastView);", page)
        self.assertIn("const dead = +document.getElementById('auto-dead_zone').value / 100;", page)

    def test_the_dead_zone_is_drawn_as_a_circle_around_the_goal(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('g.ellipse(W * goal.x, H * goal.y, W * dead / Math.max(v.aspect, 1), H * dead / Math.max(1 / v.aspect, 1)', page)

    def test_every_dropdown_leaves_room_right_of_its_arrow(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertRegex(page, r'(?s)\n        select \{[^}]*appearance: none;[^}]*padding-right: 40px;')
        self.assertNotRegex(page, r'<select[^>]*padding: 5px;')

    def test_the_stream_row_stacks_on_a_narrow_screen(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('class="auto-row stream"', page)
        self.assertRegex(page, r'(?s)@media \(max-width: 600px\) \{\s*\.auto-row\.stream \{ flex-wrap: wrap; \}\s*\.auto-row\.stream #auto-url \{ flex: 1 1 100%; \}')

    def test_the_steering_point_is_a_ring_with_a_crosshair_and_not_a_filled_dot(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        marker = page[page.index('if (v.seen) {'):page.index('What the camera is doing now')]
        self.assertIn('g.arc(sx, sy, 8, 0, 7); g.stroke();', marker)
        self.assertIn('g.moveTo(sx - 14, sy); g.lineTo(sx + 14, sy);', marker)
        self.assertIn('g.moveTo(sx, sy - 14); g.lineTo(sx, sy + 14);', marker)
        self.assertNotIn('g.fill()', marker)

    def test_the_preview_has_the_pixels_the_screen_shows_for_it(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('c.clientWidth * ratio', page)

    def test_the_stream_sits_above_the_full_width_preview_and_the_speeds_left_of_the_rest(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        order = [page.index(f'id="{name}"') for name in
                 ('auto-url', 'auto-key', 'auto-connect', 'auto-follow', 'auto-view', 'auto-mode', 'auto-shot',
                  'auto-max_pan', 'auto-max_tilt', 'auto-max_zoom',
                  'auto-delay', 'auto-dead_zone', 'auto-min_confidence')]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('auto-grid', page, 'the preview shares no row with the controls')
        panel = page[page.index('id="auto-panel"'):]
        self.assertEqual(panel.count('class="auto-sliders"'), 1)
        self.assertEqual(panel[panel.index('class="auto-sliders"'):].count('<div>\n'), 2, 'two slider columns')


    def test_the_stream_button_is_inactive_while_following(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('connect.disabled = pending || follow.enabled;', page)


class DefaultSpeeds(unittest.TestCase):
    def test_a_start_without_a_settings_file_uses_ten_percent_and_zoom_three(self):
        # Startup applies the saved or default values to the controller, so a
        # fresh process is the thing to look at.
        with tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ, SETTINGS_FILE=os.path.join(folder, 'none.json'))
            for name in ('VISCA_HOST', 'FACE_EVENTS_URL', 'OIDC_ISSUER'):
                env.pop(name, None)
            out = subprocess.run(
                [sys.executable, '-c',
                 'import app; m = app.manual; p = app.ptz; '
                 'print(m["pan_speed"], m["tilt_speed"], m["zoom_speed"], p.pan_speed, p.tilt_speed, p.zoom_speed)'],
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                env=env, capture_output=True, text=True, timeout=60, check=True).stdout
        self.assertEqual(out.split()[-6:], ['10', '10', '3', '3', '2', '3'])

    def test_the_page_offers_the_same_defaults(self):
        page = app.app.test_client().get('/').get_data(as_text=True)
        for slider, value in (('speed-pan', 10), ('speed-tilt', 10), ('speed-zoom', 3)):
            self.assertRegex(page, rf'value="{value}" id="{slider}"')


if __name__ == '__main__':
    unittest.main()


class CommandLog(unittest.TestCase):
    def setUp(self):
        app.command_log.clear()
        self.camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.camera.bind(('127.0.0.1', 0))
        self.addCleanup(self.camera.close)
        self.ptz = app.ViscaController()
        self.addCleanup(lambda: self.ptz.sock and self.ptz.sock.close())
        self.ptz.connect_sony_udp('127.0.0.1', self.camera.getsockname()[1], 0)

    def test_every_command_is_logged_with_time_and_sequence_number(self):
        self.ptz.zoom('tele', 1)
        self.ptz.zoom('stop', 0)
        first, second = app.command_log
        stamp, origin, seq, number, packet = first.split(' ', 4)
        self.assertRegex(stamp, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00$')
        self.assertEqual((origin, seq, number, packet), ('manual', 'seq', '1', '81 01 04 07 21 ff'))
        self.assertTrue(second.endswith('seq 2 81 01 04 07 00 ff'))

    def test_a_command_of_the_follower_is_tagged_auto_and_the_tag_does_not_stick(self):
        with self.ptz.sent_by('auto'):
            self.ptz.zoom('tele', 1)
        self.ptz.zoom('stop', 0)
        self.assertEqual([line.split(' ')[1] for line in app.command_log], ['auto', 'manual'])

    def test_the_tag_is_restored_when_sending_fails(self):
        with self.assertRaises(RuntimeError):
            with self.ptz.sent_by('auto'):
                raise RuntimeError
        self.assertEqual(self.ptz.origin, 'manual')

    def test_a_serial_or_tcp_line_has_the_tag_and_no_sequence_number(self):
        self.ptz.connection_type = 'tcp'
        self.ptz.sock = mock.Mock()
        self.ptz.zoom('stop', 0)
        self.assertTrue(app.command_log[-1].split(' ', 1)[1].startswith('manual 81 01 04 07 00 ff'))

    @mock.patch.object(app, 'PACKET_GAP', 0)   # ten thousand packets would otherwise take minutes
    def test_the_log_keeps_only_the_newest_lines(self):
        for _ in range(app.LOG_LINES + 5):
            self.ptz.zoom('stop', 0)
        self.assertEqual(len(app.command_log), app.LOG_LINES)
        self.assertTrue(app.command_log[-1].split(' ')[3] == str(app.LOG_LINES + 5))

    def test_the_log_is_served_as_text(self):
        self.ptz.zoom('tele', 1)
        r = app.app.test_client().get('/api/log')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, 'text/plain')
        self.assertIn('81 01 04 07 21 ff', r.get_data(as_text=True))

    def test_a_caller_outside_the_pod_has_to_sign_in_and_one_inside_does_not(self):
        class Signin:
            def current(self):
                return None
        with mock.patch.object(app, 'auth', Signin()):
            client = app.app.test_client()
            self.assertEqual(client.get('/api/log', environ_overrides={'REMOTE_ADDR': '10.1.2.3'}).status_code, 401)
            self.assertEqual(client.get('/api/log', environ_overrides={'REMOTE_ADDR': '127.0.0.1'}).status_code, 200)
