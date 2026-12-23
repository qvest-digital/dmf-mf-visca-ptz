import socket
import unittest
from unittest import mock

import app

app.store.path = None


def reply(payload, seq=1):
    return b'\x01\x11' + len(payload).to_bytes(2, 'big') + seq.to_bytes(4, 'big') + payload


PAN_TILT = bytes.fromhex('90 50 01 06 01 04 0f 0f 0d 0a ff')   # pan 0x1614, tilt -38
ZOOM = bytes.fromhex('90 50 03 09 0b 09 ff')                       # zoom 0x39B9


class Parsing(unittest.TestCase):
    def test_a_position_answer_gives_pan_and_tilt_signed(self):
        self.assertEqual(app.parse_position(PAN_TILT), {'pan': 0x1614, 'tilt': -38})

    def test_a_zoom_answer_gives_the_zoom_position(self):
        self.assertEqual(app.parse_position(ZOOM), {'zoom': 0x39B9})

    def test_an_acknowledgement_is_no_position(self):
        self.assertIsNone(app.parse_position(bytes.fromhex('90 41 ff')))
        self.assertIsNone(app.parse_position(b''))

    def test_a_datagram_is_split_into_type_sequence_and_payload(self):
        self.assertEqual(app.parse_sony(reply(ZOOM, seq=7)), (0x0111, 7, ZOOM))

    def test_a_cut_off_datagram_is_refused(self):
        self.assertIsNone(app.parse_sony(reply(ZOOM)[:-2]))
        self.assertIsNone(app.parse_sony(b'\x01\x11'))


class Link(unittest.TestCase):
    """The camera is a socket that answers from another port than the one it
    listens on, as a Sony camera does, and a third one stands for that port."""

    def setUp(self):
        patches = [mock.patch.object(app, 'FEEDBACK', True), mock.patch.object(app, 'POLL_EVERY', 0.02)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.camera = self.udp()
        self.answering = self.udp()          # where its answers come from
        self.reply_port = self.udp()         # the port a keep-open datagram goes to
        patcher = mock.patch.object(app, 'REPLY_PORT', self.reply_port.getsockname()[1])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ptz = app.ViscaController()
        self.addCleanup(self.close)
        self.ptz.connect_sony_udp('127.0.0.1', self.camera.getsockname()[1], 0)

    def udp(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(('127.0.0.1', 0))
        s.settimeout(0.5)
        self.addCleanup(s.close)
        return s

    def close(self):
        link, self.ptz.sock = self.ptz.sock, None   # as disconnect() lets go of it
        if link:
            link.close()
        app.socketio.sleep(0.1)   # the reader and the asker end before the next test opens sockets

    def wait_for(self, condition, seconds=1.0):
        for _ in range(int(seconds / 0.01)):
            if condition():
                return True
            app.socketio.sleep(0.01)
        return condition()

    def test_the_controller_asks_for_pan_tilt_and_zoom(self):
        inquiries = set()
        for _ in range(6):
            data, _ = self.camera.recvfrom(64)
            if data[:2] == b'\x01\x10':
                inquiries.add(data[8:])
        self.assertEqual(inquiries, {bytes.fromhex('81 09 06 12 ff'), bytes.fromhex('81 09 04 47 ff')})

    def test_an_answer_from_another_port_than_the_one_commands_go_to_is_taken_in(self):
        _, mine = self.camera.recvfrom(64)
        self.answering.sendto(reply(PAN_TILT), mine)
        self.answering.sendto(reply(ZOOM), mine)
        self.assertTrue(self.wait_for(lambda: self.ptz.position['zoom'] is not None))
        self.assertEqual({k: self.ptz.position[k] for k in ('pan', 'tilt', 'zoom')},
                         {'pan': 0x1614, 'tilt': -38, 'zoom': 0x39B9})
        self.assertIsNotNone(self.ptz.position['pan_at'])

    def test_a_datagram_that_is_no_answer_changes_nothing(self):
        _, mine = self.camera.recvfrom(64)
        self.answering.sendto(b'junk', mine)
        self.answering.sendto(reply(bytes.fromhex('90 41 ff')), mine)
        app.socketio.sleep(0.1)
        self.assertEqual(self.ptz.replies, 0)

    def test_a_datagram_goes_to_the_reply_port_to_keep_the_way_back_open(self):
        data, source = self.reply_port.recvfrom(64)
        self.assertEqual(data, b'\x00')
        # It comes from the port the answers go to.
        self.assertEqual(source[1], self.ptz.sock.getsockname()[1])

    def test_inquiries_are_not_in_the_command_log(self):
        app.command_log.clear()
        app.socketio.sleep(0.15)
        self.assertEqual(list(app.command_log), [])

    def test_a_camera_that_stays_silent_is_logged_once(self):
        with mock.patch.object(app, 'SILENT_AFTER', 0.05), self.assertLogs('follow', 'INFO') as logged:
            app.socketio.sleep(0.3)
        silent = [line for line in logged.output if 'does not answer' in line]
        self.assertEqual(len(silent), 1)

    def test_the_first_answer_is_logged(self):
        _, mine = self.camera.recvfrom(64)
        with self.assertLogs('follow', 'INFO') as logged:
            self.answering.sendto(reply(PAN_TILT), mine)
            self.wait_for(lambda: self.ptz.replies)
        self.assertIn('the camera answers', logged.output[0])

    def test_nothing_is_asked_while_a_nudge_is_timed(self):
        self.camera.recvfrom(64)
        with mock.patch.object(app.follower, 'nudge', object()):
            app.socketio.sleep(0.2)       # what was under way arrives
            self.camera.setblocking(False)
            with self.assertRaises(BlockingIOError):
                while True:
                    self.camera.recvfrom(64)
            app.socketio.sleep(0.2)
            with self.assertRaises(BlockingIOError):
                self.camera.recvfrom(64)
        app.socketio.sleep(0.2)
        self.camera.recvfrom(64)          # and asked again after it

    def test_closing_the_link_ends_the_reading_and_the_asking(self):
        running, start = [], app.socketio.start_background_task

        def run(task, *args):
            running.append(task.__name__)
            task(*args)
            running.remove(task.__name__)

        with mock.patch.object(app.socketio, 'start_background_task', side_effect=lambda *a: start(run, *a)):
            self.ptz.connect_sony_udp('127.0.0.1', self.camera.getsockname()[1], 0)
        app.socketio.sleep(0.1)
        self.assertEqual(sorted(running), ['_poll_position', '_read_replies'])
        self.close()
        self.wait_for(lambda: not running, 2.0)
        self.assertEqual(running, [])


if __name__ == '__main__':
    unittest.main()
