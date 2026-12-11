import os
import socket
import time
import unittest
from unittest import mock

import app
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


if __name__ == '__main__':
    unittest.main()


class CameraReplies(unittest.TestCase):
    def reply(self, seq, payload, kind=b'\x01\x11'):
        return kind + len(payload).to_bytes(2, 'big') + seq.to_bytes(4, 'big') + payload

    def test_replies_are_told_apart(self):
        self.assertEqual(app.describe_reply(self.reply(7, bytes.fromhex('9041ff'))), (7, 'ack, socket 1', False))
        self.assertEqual(app.describe_reply(self.reply(7, bytes.fromhex('9052ff'))), (7, 'completion, socket 2', False))
        self.assertEqual(app.describe_reply(self.reply(8, bytes.fromhex('906002ff'))), (8, 'error syntax, socket 0', True))
        self.assertEqual(app.describe_reply(self.reply(9, bytes.fromhex('906103ff'))), (9, 'error command buffer full, socket 1', True))
        self.assertEqual(app.describe_reply(self.reply(1, b'\x01', kind=b'\x02\x01')), (1, 'control ack', False))
        self.assertTrue(app.describe_reply(b'\x01')[2])
        self.assertTrue(app.describe_reply(self.reply(3, b'\x90'))[2], 'one payload byte is no reply')

    def test_a_camera_error_is_logged_with_the_sequence_number_of_the_command(self):
        camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        camera.bind(('127.0.0.1', 0))
        camera.settimeout(1)
        self.addCleanup(camera.close)
        ptz = app.ViscaController()
        self.addCleanup(lambda: ptz.sock and ptz.sock.close())
        with mock.patch('builtins.print') as log:
            ptz.connect_sony_udp('127.0.0.1', camera.getsockname()[1], 0)
            camera.recv(64)
            ptz.zoom('tele', 1)
            data, source = camera.recvfrom(64)
            seq = int.from_bytes(data[4:8], 'big')
            camera.sendto(self.reply(seq, bytes.fromhex('9041ff')), source)
            camera.sendto(self.reply(seq, bytes.fromhex('906003ff')), source)
            for _ in range(50):
                if any('RX' in str(c) for c in log.call_args_list):
                    break
                time.sleep(0.05)
        lines = [c.args[0] for c in log.call_args_list]
        self.assertIn(f"RX seq {seq}: error command buffer full, socket 0", lines)
        self.assertFalse(any('ack' in line for line in lines), 'acks are logged only on request')
