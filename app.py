# Before anything else imports socket or time: unpatched, a blocking connect
# or sleep stalls the event loop and with it every client and /healthz.
import eventlet
eventlet.monkey_patch()

import collections
import contextlib
import datetime
import functools
import ipaddress
import logging
import math
import os
import re
import socket
import serial
import threading
import time
from urllib.parse import urlparse
import requests
from flask import Flask, abort, jsonify, redirect, render_template, request
from flask_socketio import ConnectionRefusedError, SocketIO, disconnect, emit

import auth as signin
import follow
from store import Store

# The moves and nudges of the follower, to the pod's log.
logging.getLogger('follow').setLevel(logging.INFO)
logging.getLogger('follow').addHandler(logging.StreamHandler())
log = logging.getLogger('follow')

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or os.urandom(32).hex()

def use(sign_in):
    """Puts sign_in in front of the page, the socket and the API; None
    leaves the controller open to whoever reaches it."""
    global auth
    auth = sign_in
    secure = auth is not None and auth.secure
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=secure)
    if auth is not None:
        print(f"sign-in on: issuer {auth.issuer}, client {auth.client_id}")


use(signin.from_env(os.environ))
# Same origin unless listed: any page a browser has open could otherwise drive
# the camera through it.
_origins = [o.strip() for o in os.environ.get('CORS_ALLOWED_ORIGINS', '').split(',') if o.strip()]
socketio = SocketIO(app, async_mode='eventlet', cors_allowed_origins=_origins or None)

PAN_MAX, TILT_MAX = 24, 20


def from_percent(percent, top):
    """The VISCA speed, 1 to top, for a share of the camera's top speed in
    percent. Anything above 100 % is 100 %."""
    percent = max(1, min(100, int(percent)))
    return max(1, math.ceil(percent * top / 100))


# The last commands sent to the camera, newest last, kept in memory only:
# what was sent when is what explains a camera that did not move.
LOG_LINES = 25000
# Seconds between two packets to a Sony camera. A stop that follows another
# packet closer than this has been seen not to take effect: the camera went on
# moving until the next stop, a second later, and the face left the picture.
PACKET_GAP = 0.05
# A Sony camera answers from its port 65000 to port 52381 of the sender's
# address, not to the port the command came from. Behind NAT a reply is let
# through only when the pod has sent to that port before, from the port the
# reply goes to: the connection tracking then takes it for an answer. The
# port was read off a capture of an SRG-300H; VISCA_REPLY_PORT sets another.
REPLY_PORT = int(os.environ.get('VISCA_REPLY_PORT') or 65000)
# Seconds between the position inquiries, and between the datagrams that keep
# the reply path open (UDP tracking entries expire within 30 s unanswered).
POLL_EVERY = 0.1
PUNCH_EVERY = 10.0
# Seconds without a reply after which the camera is said not to answer.
SILENT_AFTER = 3.0
# With VISCA_FEEDBACK=0 the controller neither asks the camera where it is nor
# listens for what it sends back.
FEEDBACK = os.environ.get('VISCA_FEEDBACK', '1') != '0'


def parse_sony(data):
    """Reads a Sony VISCA over IP datagram: (payload type, sequence number,
    VISCA payload), or None when it is not one."""
    if len(data) < 8:
        return None
    kind = int.from_bytes(data[0:2], 'big')
    length = int.from_bytes(data[2:4], 'big')
    payload = data[8:8 + length]
    if len(payload) != length:
        return None
    return kind, int.from_bytes(data[4:8], 'big'), payload


def _signed(nibbles):
    value = 0
    for n in nibbles:
        value = (value << 4) | (n & 0x0F)
    return value - 0x10000 if value >= 0x8000 else value


def parse_position(payload):
    """The answer to an inquiry: {'pan', 'tilt'} for 90 50 followed by four
    nibbles each, {'zoom'} for four nibbles alone, None for anything else."""
    if len(payload) == 11 and payload[:2] == b'\x90\x50' and payload[-1] == 0xFF:
        return {'pan': _signed(payload[2:6]), 'tilt': _signed(payload[6:10])}
    if len(payload) == 7 and payload[:2] == b'\x90\x50' and payload[-1] == 0xFF:
        return {'zoom': _signed(payload[2:6]) & 0xFFFF}
    return None
command_log = collections.deque(maxlen=LOG_LINES)


class ViscaController:
    def __init__(self):
        self.connection_type = None 
        self.ser = None
        self.sock = None
        self.peer = None
        self.seq = 0
        self.target = None
        self.sent = 0
        self.address = 1 
        # The camera is not meant to move while live: start slow.
        self.pan_speed = from_percent(10, PAN_MAX)
        self.tilt_speed = from_percent(10, TILT_MAX)
        self.zoom_speed = 0x03
        # A camera mounted upside down or mirrored moves against the picture;
        # these turn pan and tilt around for every caller.
        self.invert_pan = False
        self.invert_tilt = False
        # Who is sending, as the log shows it: a person at the controls or the
        # follower. Changed only with the camera lock held.
        self.origin = 'manual'
        self.last_packet = 0.0   # when the last Sony packet went out, to keep the camera's gap
        # Where the camera says it is: pan, tilt and zoom in its own units, with
        # the time each was read.
        self.position = {'pan': None, 'tilt': None, 'zoom': None, 'pan_at': None, 'zoom_at': None}
        self.replies = 0         # datagrams of the camera that were understood
        self.reply_at = None

    @contextlib.contextmanager
    def sent_by(self, origin):
        before, self.origin = self.origin, origin
        try:
            yield
        finally:
            self.origin = before

    def _to_nibbles(self, val):
        # Converte un intero in 4 nibbles VISCA (es. 50 -> 0x32 -> 00 00 03 02)
        val = int(val)
        if not 0 <= val <= 0xFFFF:
            raise ValueError(f"{val} does not fit four VISCA nibbles")
        hex_str = f"{val:04x}" 
        return bytes([int(c, 16) for c in hex_str])

    def _send_raw(self, packet, kind=b'\x01\x00', logged=True):
        if self.connection_type == 'sony_udp':
            wait = self.last_packet + PACKET_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        try:
            if self.connection_type == 'serial' and self.ser:
                self.ser.write(packet)
            elif self.connection_type == 'tcp' and self.sock:
                self.sock.send(packet)
            elif self.connection_type == 'sony_udp' and self.sock:
                # Sony VISCA over IP: payload type 0x0100 (VISCA command),
                # payload length and a sequence number ahead of the VISCA bytes.
                self.seq = (self.seq + 1) & 0xFFFFFFFF
                header = kind + len(packet).to_bytes(2, 'big') + self.seq.to_bytes(4, 'big')
                self.sock.sendto(header + packet, self.peer)
            else:
                return False
            if logged:
                self._log(packet)
                self.sent += 1
            self.last_packet = time.monotonic()
            return True
        except Exception as e:
            print(f"TX Raw Error: {e}")
            if self.connection_type == 'tcp':
                # The link is gone: the next ensure_connected() reopens it.
                self.connection_type = None
            return False

    def _log(self, packet):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds')
        seq = f" seq {self.seq}" if self.connection_type == 'sony_udp' else ''
        command_log.append(f"{now} {self.origin}{seq} {packet.hex(' ')}")

    def send_visca(self, payload):
        header = bytes([0x80 + self.address])
        terminator = b'\xFF'
        full_packet = header + payload + terminator
        return self._send_raw(full_packet)

    def init_camera(self):
        """Sequenza di avvio obbligatoria per Cisco PrecisionHD"""
        # 1. Address Set (Fondamentale, altrimenti ignora i comandi)
        self._send_raw(b'\x88\x30\x01\xFF')
        time.sleep(0.1)
        # 2. IF_Clear (Svuota buffer)
        self._send_raw(b'\x88\x01\x00\x01\xFF')
        time.sleep(0.1)
        # 3. Disabilita IR per evitare latenza sul brandeggio
        self.ir_control(True)

    def _reset(self):
        self.connection_type = None
        self.target = None

    def disconnect(self):
        """Stops the camera, then lets go of the link."""
        if self.connection_type is not None:
            self.move('stop')
            self.zoom('stop')
        for link in (self.ser, self.sock):
            if link:
                link.close()
        self.ser = self.sock = None
        self._reset()

    def connect_serial(self, port, baudrate=9600):
        self._reset()
        try:
            if self.sock: self.sock.close()
            self.ser = serial.Serial(port, baudrate, timeout=0.1)
            self.connection_type = 'serial'
            self.target = {'mode': 'serial', 'port': port, 'baud': int(baudrate)}
            self.init_camera()
            return True, f"Connected Serial: {port} @ {baudrate}"
        except Exception as e:
            return False, str(e)

    def connect_sony_udp(self, ip, port=52381, local_port=52381):
        self._reset()
        try:
            if self.ser: self.ser.close()
            if self.sock: self.sock.close()
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # The camera answers on UDP 52381 whatever the sender's source
            # port, which is why this one is bound there.
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(('0.0.0.0', int(local_port)))
            # Not connected: a connected socket takes datagrams only from the
            # port it sends to, and the camera answers from another one.
            self.peer = (socket.gethostbyname(ip), int(port))
            self.seq = 0
            self.replies, self.reply_at = 0, None
            self.position = {'pan': None, 'tilt': None, 'zoom': None, 'pan_at': None, 'zoom_at': None}
            # Control command RESET: the camera expects sequence numbers from 1 again.
            self.sock.sendto(b'\x02\x00\x00\x01\x00\x00\x00\x00\x01', self.peer)
            self.connection_type = 'sony_udp'
            self.target = {'mode': 'sony_udp', 'ip': ip, 'port': int(port)}
            if FEEDBACK:
                socketio.start_background_task(self._read_replies, self.sock)
                socketio.start_background_task(self._poll_position, self.sock)
            return True, f"Connected Sony VISCA over IP: {ip}:{port}"
        except Exception as e:
            return False, str(e)

    def _read_replies(self, sock):
        """Takes in what the camera sends back, from whichever port, until
        this socket is closed or replaced."""
        sock.settimeout(1.0)   # closing it does not wake a read that waits
        while self.sock is sock and sock.fileno() >= 0:
            try:
                data, source = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except (OSError, EOFError):
                return
            if source[0] != self.peer[0]:
                continue
            frame = parse_sony(data)
            if frame is None:
                continue
            position = parse_position(frame[2])
            if position is None:
                continue
            now = time.monotonic()
            if self.replies == 0:
                log.info("the camera answers: %s", position)
            self.replies += 1
            self.reply_at = now
            self.position.update(position)
            if 'pan' in position:
                self.position['pan_at'] = now
            else:
                self.position['zoom_at'] = now

    def _poll_position(self, sock):
        """Asks for pan, tilt and zoom, and keeps the way back for the answers
        open, for as long as this socket is the camera's link."""
        started = punched = time.monotonic()
        warned = False
        self._punch(sock)
        while self.sock is sock and sock.fileno() >= 0:
            now = time.monotonic()
            if now - punched >= PUNCH_EVERY:
                self._punch(sock)
                punched = now
            silent = now - (self.reply_at or started) > SILENT_AFTER
            if silent and not warned:
                log.info("the camera does not answer: no reply for %.0f s", SILENT_AFTER)
            warned = silent
            try:
                with lock:
                    # A nudge is timed, and the gap after an inquiry would
                    # delay its stop.
                    if self.sock is sock and self.connection_type == 'sony_udp' and follower.nudge is None:
                        self._send_raw(b'\x81\x09\x06\x12\xff', kind=b'\x01\x10', logged=False)
                        self._send_raw(b'\x81\x09\x04\x47\xff', kind=b'\x01\x10', logged=False)
            except OSError:
                pass
            socketio.sleep(POLL_EVERY)

    def _punch(self, sock):
        """A datagram from the port the answers go to, to the port they come
        from, so that tracking along the way lets them in."""
        try:
            sock.sendto(b'\x00', (self.peer[0], REPLY_PORT))
        except OSError:
            pass

    def connect_tcp(self, ip, port=5678):
        self._reset()
        try:
            if self.ser: self.ser.close()
            if self.sock: self.sock.close()
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.settimeout(0.5)
            self.sock.connect((ip, int(port)))
            self.connection_type = 'tcp'
            self.target = {'mode': 'tcp', 'ip': ip, 'port': int(port)}
            self.init_camera()
            return True, f"Connected TCP: {ip}:{port}"
        except Exception as e:
            return False, str(e)

    # --- CORE COMMANDS ---
    def set_speed(self, pan_percent, tilt_percent, z_speed):
        """Pan and tilt as a share of the camera's top speed, in percent;
        zoom as the VISCA speed 0 to 7."""
        self.pan_speed = from_percent(pan_percent, PAN_MAX)
        self.tilt_speed = from_percent(tilt_percent, TILT_MAX)
        self.zoom_speed = max(0, min(7, int(z_speed)))

    def _inverted(self, direction):
        if self.invert_pan:
            direction = direction.replace('left', '\0').replace('right', 'left').replace('\0', 'right')
        if self.invert_tilt:
            direction = direction.replace('up', '\0').replace('down', 'up').replace('\0', 'down')
        return direction

    def move(self, direction, p_override=None, t_override=None):
        direction = self._inverted(direction)
        p = int(p_override) if p_override is not None else self.pan_speed
        t = int(t_override) if t_override is not None else self.tilt_speed
        p = max(1, min(24, p))
        t = max(1, min(20, t))

        if direction == 'stop':       self.send_visca(b'\x01\x06\x01\x00\x00\x03\x03')
        elif direction == 'up':       self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x03\x01')
        elif direction == 'down':     self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x03\x02')
        elif direction == 'left':     self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x01\x03')
        elif direction == 'right':    self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x02\x03')
        elif direction == 'upleft':   self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x01\x01')
        elif direction == 'upright':  self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x02\x01')
        elif direction == 'downleft': self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x01\x02')
        elif direction == 'downright':self.send_visca(b'\x01\x06\x01' + bytes([p, t]) + b'\x02\x02')

    def move_raw(self, pan_dir, tilt_dir, p_override=None, t_override=None):
        if self.invert_pan: pan_dir = -pan_dir
        if self.invert_tilt: tilt_dir = -tilt_dir
        p = int(p_override) if p_override is not None else self.pan_speed
        t = int(t_override) if t_override is not None else self.tilt_speed
        p = max(1, min(24, p))
        t = max(1, min(20, t))

        def dir_byte(val):
            if val < 0: return 0x01
            elif val > 0: return 0x02
            else: return 0x03

        self.send_visca(b'\x01\x06\x01' + bytes([p, t, dir_byte(pan_dir), dir_byte(tilt_dir)]))

    def move_absolute(self, pan, tilt, pan_speed, tilt_speed):
        """Goes to a pan and tilt position, in the camera's own units, and stops
        there. An inverted axis counts the other way, as it moves the other way."""
        if self.invert_pan: pan = -pan
        if self.invert_tilt: tilt = -tilt
        p = max(1, min(24, int(pan_speed)))
        t = max(1, min(20, int(tilt_speed)))
        self.send_visca(b'\x01\x06\x02' + bytes([p, t]) + self._to_nibbles(int(pan) & 0xFFFF)
                        + self._to_nibbles(int(tilt) & 0xFFFF))

    def zoom(self, action, z_override=None):
        z = int(z_override) if z_override is not None else self.zoom_speed
        z = max(0, min(7, z))
        if action == 'tele':   self.send_visca(b'\x01\x04\x07' + bytes([0x20 + z]))
        elif action == 'wide': self.send_visca(b'\x01\x04\x07' + bytes([0x30 + z]))
        elif action == 'stop': self.send_visca(b'\x01\x04\x07\x00')

    def focus(self, action):
        if action == 'far':      self.send_visca(b'\x01\x04\x08\x20')
        elif action == 'near':   self.send_visca(b'\x01\x04\x08\x30')
        elif action == 'stop':   self.send_visca(b'\x01\x04\x08\x00')
        elif action == 'auto':   self.send_visca(b'\x01\x04\x38\x02')
        elif action == 'manual': self.send_visca(b'\x01\x04\x38\x03')

    # --- EXPOSURE & OPTICS COMMANDS ---
    def set_exposure(self, mode):
        # Cisco supporta solo 00 (Auto) e 03 (Manual)
        if mode == 'auto':   
            self.send_visca(b'\x01\x04\x39\x00')
        elif mode == 'manual': 
            self.send_visca(b'\x01\x04\x39\x03')
            # Workaround per Cisco: Inserisce valori di default sicuri per evitare lo schermo nero
            time.sleep(0.05)
            self.set_shutter_direct(10)
            time.sleep(0.05)
            self.set_iris_direct(25)
            time.sleep(0.05)
            self.set_gain_direct(15)
        
    def set_iris_direct(self, val):
        self.send_visca(b'\x01\x04\x4B' + self._to_nibbles(val))

    def set_gain_direct(self, val):
        self.send_visca(b'\x01\x04\x4C' + self._to_nibbles(val))

    def set_shutter_direct(self, val):
        self.send_visca(b'\x01\x04\x4A' + self._to_nibbles(val))

    # --- WHITE BALANCE COMMANDS ---
    def set_wb(self, mode):
        # 00 = Auto, 06 = Manual (Cisco spec)
        if mode == 'auto':   self.send_visca(b'\x01\x04\x35\x00')
        elif mode == 'manual': self.send_visca(b'\x01\x04\x35\x06')

    def set_wb_table(self, val):
        # Comando Table Direct (0x75)
        self.send_visca(b'\x01\x04\x75' + self._to_nibbles(val))

    # --- NUOVE FUNZIONI CISCO IMPLEMENTATE ---
    def set_backlight(self, state):
        if state == 'on': self.send_visca(b'\x01\x04\x33\x02')
        else:             self.send_visca(b'\x01\x04\x33\x03')

    def set_flip(self, state):
        if state == 'on': self.send_visca(b'\x01\x04\x66\x02')
        else:             self.send_visca(b'\x01\x04\x66\x03')

    def set_video_format(self, format_val):
        # Cisco Video Format Set: 8x 01 35 00 0p 00 ff
        self.send_visca(b'\x01\x35\x00' + bytes([int(format_val)]) + b'\x00')

    # --- AUX COMMANDS ---
    def call_led(self, state):
        if state == 'on':     self.send_visca(b'\x01\x33\x01\x01')
        elif state == 'off':  self.send_visca(b'\x01\x33\x01\x00')
        elif state == 'blink':self.send_visca(b'\x01\x33\x01\x02')

    def ir_control(self, disable):
        if disable: self.send_visca(b'\x01\x06\x09\x03')
        else:       self.send_visca(b'\x01\x06\x09\x02')

ptz = ViscaController()

# One camera, one sequence of packets: connecting swaps the socket and every
# Sony packet takes the next sequence number, so callers hold this throughout.
lock = threading.RLock()

# Everything an operator sets on the page is kept here, on the server, so a
# restart or another browser finds it as it was left. Whether the camera is
# following faces is deliberately not kept: it starts off every time.
store = Store(os.environ.get('SETTINGS_FILE') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'settings.json'))
saved = store.load()
# The page's raw values for the manual controls, the connection it last used
# and the camera's own quirks.
manual = {'pan_speed': 10, 'tilt_speed': 10, 'zoom_speed': 3, 'ir_disable': False}
manual.update({k: v for k, v in (saved.get('manual') or {}).items() if k in manual})
connection = {'mode': 'tcp', 'ip': '192.168.1.28', 'port': '5678', 'com': 'COM3', 'baud': '9600'}
connection.update({k: str(v) for k, v in (saved.get('connection') or {}).items() if k in connection})
camera = {'invert_pan': False, 'invert_tilt': False}
camera.update({k: v for k, v in (saved.get('camera') or {}).items() if k in camera and isinstance(v, bool)})
try:
    ptz.set_speed(manual['pan_speed'], manual['tilt_speed'], manual['zoom_speed'])
except (TypeError, ValueError) as e:
    print(f"saved speeds not used: {e}")


def fixed_inversion():
    """The directions a deployment turns around through VISCA_INVERT_PAN and
    VISCA_INVERT_TILT. An axis it names is not the page's to change."""
    out = {}
    for name in camera:
        raw = os.environ.get('VISCA_' + name.upper(), '').strip().lower()
        if not raw:
            continue
        if raw not in ('1', 'true', 'yes', 'on', '0', 'false', 'no', 'off'):
            raise ValueError(f"VISCA_{name.upper()} must be true or false, not {raw!r}")
        out[name] = raw in ('1', 'true', 'yes', 'on')
    return out


def apply_inversion():
    inverted = dict(camera, **fixed_inversion())
    ptz.invert_pan, ptz.invert_tilt = inverted['invert_pan'], inverted['invert_tilt']


apply_inversion()


def persist():
    store.save({'manual': manual, 'connection': connection, 'camera': camera, 'follow': follower.saved()})


def saved_settings():
    fixed = fixed_inversion()
    return {'manual': manual, 'connection': connection, 'camera': dict(camera, **fixed),
            'camera_fixed': sorted(fixed)}

# A deployment binds the controller to one camera through the environment.
# With VISCA_HOST set the target is fixed: the UI and the API connect to it
# and cannot point the controller anywhere else.
PROTOCOLS = {'sony-udp': 'sony_udp', 'tcp': 'tcp'}
DEFAULT_PORTS = {'sony_udp': 52381, 'tcp': 5678}


def configured_target():
    host = os.environ.get('VISCA_HOST', '').strip()
    if not host:
        return None
    protocol = os.environ.get('VISCA_PROTOCOL', 'sony-udp').strip()
    if protocol not in PROTOCOLS:
        raise ValueError(f"VISCA_PROTOCOL must be one of {', '.join(PROTOCOLS)}, not {protocol!r}")
    mode = PROTOCOLS[protocol]
    port = int(os.environ.get('VISCA_PORT') or DEFAULT_PORTS[mode])
    return {'mode': mode, 'ip': host, 'port': port}


def connect(target):
    with lock:
        if target['mode'] == 'sony_udp':
            local_port = int(os.environ.get('VISCA_LOCAL_PORT') or 52381)
            return ptz.connect_sony_udp(target['ip'], target['port'], local_port)
        if target['mode'] == 'tcp':
            ok, msg = ptz.connect_tcp(target['ip'], target['port'])
        else:
            ok, msg = ptz.connect_serial(target['port'], int(target['baud']))
        if ok:
            # The start-up sequence of these links turns IR control off.
            ptz.ir_control(manual['ir_disable'])
        return ok, msg


def ensure_connected(force=False):
    """Connects to the configured camera unless already connected to it.
    force reconnects anyway, which for Sony VISCA over IP also resets the
    camera's sequence numbering."""
    target = configured_target()
    if target is None:
        if ptz.connection_type is None:
            return False, "Disconnected"
        return True, f"Connected: {ptz.target}"
    if not force and ptz.connection_type == target['mode'] and ptz.target == target:
        return True, f"Connected: {target['ip']}:{target['port']}"
    return connect(target)


def status():
    target = configured_target()
    # For UDP, connected means a socket is open towards the camera: there is
    # no handshake, so it says nothing about whether the camera listens.
    return {
        'connected': ptz.connection_type is not None,
        'target': ptz.target,
        'configured': target,
        'locked': target is not None,
    }


COMMANDS = {
    'move_raw', 'stop', 'zoom_tele', 'zoom_wide', 'zoom_stop',
    'focus_far', 'focus_near', 'focus_stop', 'focus_auto', 'focus_manual',
    'exposure_auto', 'exposure_manual', 'iris_set', 'gain_set', 'shutter_set',
    'wb_auto', 'wb_manual', 'wb_table_set', 'backlight_on', 'backlight_off',
    'flip_on', 'flip_off', 'format_set', 'led_on', 'led_off', 'led_blink',
} | {'move_' + d for d in ('stop', 'up', 'down', 'left', 'right', 'upleft', 'upright', 'downleft', 'downright')}


def dispatch(data):
    """Sends one command. Returns the number of packets sent; raises
    ValueError for an unknown command or a value that is no number."""
    cmd = data['cmd']
    if cmd not in COMMANDS:
        raise ValueError(f"unknown cmd {cmd!r}")
    val = data.get('val', 0)
    p_spd = data.get('p_spd')
    t_spd = data.get('t_spd')
    z_spd = data.get('z_spd')
    before = ptz.sent
    try:
        if cmd == 'move_raw':
            ptz.move_raw(int(data.get('p_dir', 0)), int(data.get('t_dir', 0)), p_spd, t_spd)
        elif cmd.startswith('move_'): ptz.move(cmd.split('_')[1], p_spd, t_spd)
        elif cmd == 'stop':           ptz.move('stop')
        elif cmd.startswith('zoom_'): ptz.zoom(cmd.split('_')[1], z_spd)
        elif cmd.startswith('focus_'): ptz.focus(cmd.split('_')[1])

        elif cmd == 'exposure_auto':   ptz.set_exposure('auto')
        elif cmd == 'exposure_manual': ptz.set_exposure('manual')
        elif cmd == 'iris_set':        ptz.set_iris_direct(int(val))
        elif cmd == 'gain_set':        ptz.set_gain_direct(int(val))
        elif cmd == 'shutter_set':     ptz.set_shutter_direct(int(val))

        elif cmd == 'wb_auto':         ptz.set_wb('auto')
        elif cmd == 'wb_manual':       ptz.set_wb('manual')
        elif cmd == 'wb_table_set':    ptz.set_wb_table(int(val))

        # Nuovi controlli Cisco
        elif cmd == 'backlight_on':    ptz.set_backlight('on')
        elif cmd == 'backlight_off':   ptz.set_backlight('off')
        elif cmd == 'flip_on':         ptz.set_flip('on')
        elif cmd == 'flip_off':        ptz.set_flip('off')
        elif cmd == 'format_set':      ptz.set_video_format(int(val))

        elif cmd.startswith('led_'):   ptz.call_led(cmd.split('_')[1])
    except (TypeError, ValueError) as e:
        raise ValueError(f"{cmd}: {e}")
    return ptz.sent - before


class Follower:
    """Keeps the camera on the faces of a face-detect stream. The stream is
    read by one background task, the camera driven by a loop ten times a
    second; both only ever hold the lock briefly."""

    REFRESH = 1.0  # seconds after which a camera held still is told so again
    ZOOM_REFRESH = 0.5  # the same for a zoom
    STOP_AGAIN = 0.15  # seconds after the stop of a nudge at which it is sent once more

    def __init__(self):
        self.settings = follow.Settings()
        self.tracker = follow.Tracker(self.settings)
        # With FACE_EVENTS_URL set the stream is fixed, as VISCA_HOST fixes the camera.
        self.url = os.environ.get('FACE_EVENTS_URL', '').strip()
        self.locked = bool(self.url)
        # The key from the environment belongs to the fixed stream. Without
        # one the page's own key is the only one, so a key of the deployment
        # never lands in the settings file.
        self.key = os.environ.get('FACE_EVENTS_KEY', '') if self.locked else ''
        self.stream_on = False
        self.stream_state = 'off'
        self.stream_detail = ''
        self.generation = 0
        self.enabled = False
        self.state = 'off'
        self.wait = None
        self.error = None
        self.drive = follow.Drive()
        self.told = None           # what the page last heard of lacks_position
        self.by_position = None    # how the last tick drove the camera, None before the first
        self.nudge = None          # the nudge whose stop is pending
        self.zoom, self.zoom_at = None, 0.0   # what the zoom was last told by position, and when
        self.held_at = None        # when the camera was last told to stand still, None while it need not
        self.loop_running = False

    def load(self, data):
        keep = set(follow.Settings.FIELDS) | {'mode', 'shot'}
        try:
            self.settings.update({k: v for k, v in data.items() if k in keep})
        except ValueError as e:
            print(f"saved follow settings not used: {e}")
        if not self.locked:
            self.url, self.key = str(data.get('url') or ''), str(data.get('key') or '')

    def saved(self):
        out = self.settings.as_dict()
        if not self.locked:
            out.update(url=self.url, key=self.key)
        return out

    def apply(self, data):
        """Takes any of the settings, url, key, stream (connect or not) and
        enabled (follow or not). Raises ValueError, changing nothing, for a
        value that is not allowed."""
        with lock:
            url, key = self.url, self.key
            if not self.locked:
                if 'url' in data:
                    url = str(data['url']).strip()
                    parts = urlparse(url)
                    if url and (parts.scheme not in ('http', 'https') or not parts.netloc):
                        raise ValueError("url must be an http or https address")
                if 'key' in data:
                    key = str(data['key'])
            stream = data.get('stream', self.stream_on)
            # Letting go of the stream ends following with it.
            enabled = data.get('enabled', self.enabled and stream is not False)
            if not isinstance(stream, bool) or not isinstance(enabled, bool):
                raise ValueError("stream and enabled must be true or false")
            if stream and not url:
                raise ValueError("enter the address of the event stream")
            if enabled and not stream:
                raise ValueError("connect to the stream before following")
            if enabled and not self.enabled and not ensure_connected()[0]:
                raise ValueError("connect the camera before following")
            self.settings.update(data)
            moved = (url, key) != (self.url, self.key)
            self.url, self.key = url, key
            if stream and (not self.stream_on or moved):
                self._start_stream()
            elif not stream and self.stream_on:
                self._stop_stream()
            if enabled and not self.enabled:
                self.enabled, self.error = True, None
                self.tracker.reset()
                self.held_at = self.by_position = None
                self.ensure_loop()
            elif not enabled:
                self.disable()
            persist()

    def start_configured(self):
        """Connects a stream fixed by FACE_EVENTS_URL, as VISCA_HOST connects
        the camera, and starts following when FOLLOW_AUTO_START is set."""
        if not self.locked:
            return
        steps = [{'stream': True}]
        if os.environ.get('FOLLOW_AUTO_START', '').lower() in ('1', 'true', 'yes'):
            steps.append({'enabled': True})
        for step in steps:
            try:
                self.apply(step)
            except ValueError as e:
                print(f"not started: {e}")

    def _start_stream(self):
        self.generation += 1
        self.stream_on = True
        self.stream_state, self.stream_detail = 'connecting', ''
        self.tracker.reset()
        self.by_position = None    # the next tick halts what the tracker has forgotten
        socketio.start_background_task(self._read, self.generation, self.url, self.key)
        self.ensure_loop()

    def _stop_stream(self):
        self.generation += 1
        self.stream_on = False
        self.stream_state, self.stream_detail = 'off', ''
        self.tracker.reset()
        self.disable()

    def _read(self, generation, url, key):
        def stale():
            return generation != self.generation

        def status(state, detail):
            if not stale():
                self.stream_state, self.stream_detail = state, detail

        def detection(d):
            if not stale():
                self.tracker.observe(d)

        follow.stream_events(url, key, stale, detection, status, requests.get)

    def disable(self, reason=None):
        """Stops following and the camera with it."""
        with lock:
            was = self.enabled
            self.enabled = False
            self.state, self.wait, self.drive = 'off', None, follow.Drive()
            if reason:
                self.error = reason
            if was or reason:
                self.halt()

    def halt(self):
        with lock, ptz.sent_by('auto'):
            self.nudge = self.zoom = None   # a nudge's own stop is no longer due
            for _ in range(2):
                ptz.move('stop')
                ptz.zoom('stop')
            self.held_at = None

    def goes_by_position(self):
        """True when the camera is sent to positions, which takes one that has
        said where it is on this link: a Sony camera over UDP. Any other is
        driven by time."""
        return FEEDBACK and ptz.connection_type == 'sony_udp' \
            and None not in ptz.position.values()

    def lacks_position(self):
        """True when a camera is connected that can only be followed by time.
        It is known before following starts, as the camera is asked for its
        position from the moment it is connected."""
        return ptz.connection_type is not None and not self.goes_by_position()

    def position(self):
        """The camera's position, counting up to the right and upwards."""
        pos = ptz.position
        return {'pan': -pos['pan'] if ptz.invert_pan else pos['pan'],
                'tilt': -pos['tilt'] if ptz.invert_tilt else pos['tilt'],
                'zoom': pos['zoom'], 'at': min(pos['pan_at'], pos['zoom_at'])}

    def tick(self, now):
        if not self.enabled:
            return
        by_position = self.goes_by_position()
        if by_position != self.by_position:
            # Neither way ends a move of the other, or one made by hand.
            log.info("following goes by %s", "the camera's position" if by_position else "time")
            self.halt()
            self.tracker.reset_moves()
            self.by_position = by_position
        if self.nudge is not None and (self.stream_state != 'connected'
                                       or 'zoom' in self.nudge and self.settings.max_zoom < 0):
            # The next nudge would replace its stop, and a zoom switched off
            # is not to run on.
            self.halt()
            self.tracker.reset_moves()
        if self.stream_state != 'connected':
            drive, state, wait = follow.Drive(), 'no_stream', None
            self.tracker.reset_moves()   # or a zoom stopped now would go on later
        else:
            drive, state, wait = self.tracker.step(now, self.position() if by_position else None, by_position)
        if state == 'no_face' and self.state != 'no_face' and not by_position:
            # The face is gone, so the camera is told to stand still now, not
            # at the next refresh.
            self.held_at = None
        self.drive, self.state, self.wait = drive, state, wait
        try:
            if by_position:
                self._send_to(drive, now)
            else:
                self._send(drive, now)
        except OSError as e:
            self.disable(str(e))

    def _send_to(self, drive, now):
        """Sends pan and tilt to a position and the zoom off at a speed. The
        camera ends the first itself, and a stop or a repeat would only cut it
        short; the zoom is told again, as a lost stop would leave it running."""
        zooms = self.settings.max_zoom >= 0 or self.zoom not in (None, (0, 0))
        zoom_due = zooms and (drive.zoom != self.zoom or now - self.zoom_at >= self.ZOOM_REFRESH)
        if drive.to is None and not zoom_due:
            return
        with lock, ptz.sent_by('auto'):
            if not self.enabled:
                return  # switched off since the drive was computed
            if not ensure_connected()[0]:
                raise OSError("camera not connected")
            before = ptz.sent
            if drive.to is not None:
                ptz.move_absolute(*drive.to, drive.pan_speed, drive.tilt_speed)
            if zoom_due:
                self.zoom, self.zoom_at = drive.zoom, now
                self._run_zoom(*drive.zoom)
                if self.settings.max_zoom < 0:
                    self._run_zoom(*drive.zoom)   # not told again later, and one may be lost
            if ptz.sent == before:
                raise OSError("nothing could be sent to the camera")

    @staticmethod
    def _run_zoom(direction, fast):
        """The camera's zoom speeds count from 0."""
        ptz.zoom({1: 'tele', -1: 'wide', 0: 'stop'}[direction], max(0, fast - 1))

    def _send(self, drive, now):
        """Nudges the camera, or holds it still between nudges."""
        with lock, ptz.sent_by('auto'):
            if not self.enabled:
                return  # switched off since the drive was computed
            if not ensure_connected()[0]:
                raise OSError("camera not connected")
            before = ptz.sent
            if drive.nudge:
                self._start_nudge(drive.nudge)
                self.held_at = None
            elif self.nudge is None and (self.held_at is None or now - self.held_at >= self.REFRESH):
                ptz.move_raw(0, 0, 1, 1)
                if self.settings.max_zoom >= 0:   # with zoom off the camera's zoom is left alone
                    ptz.zoom('stop')
                self.held_at = now
            else:
                return
            if ptz.sent == before:
                raise OSError("nothing could be sent to the camera")

    def _start_nudge(self, nudge):
        """Starts the axes and leaves their stops to _end_nudge, so the loop
        goes on, a Stop is not kept waiting, and the lock is held only around
        camera writes. Called with the lock held."""
        self._run(nudge, 0.0)
        token = self.nudge = dict(nudge)   # told apart by identity
        socketio.start_background_task(self._end_nudge, token, nudge)

    def _run(self, nudge, spent):
        """Has every axis of the nudge do what it should after spent seconds."""
        going = {axis: direction if seconds > spent else 0 for axis, (direction, _, seconds) in nudge.items()}
        if 'zoom' in nudge:
            self._run_zoom(going['zoom'], nudge['zoom'][1])
        if 'pan' in nudge or 'tilt' in nudge:
            speeds = [nudge[axis][1] if axis in nudge else 1 for axis in ('pan', 'tilt')]
            ptz.move_raw(going.get('pan', 0), going.get('tilt', 0), *speeds)

    def _end_nudge(self, token, nudge):
        """Stops each axis when its time is up, the shorter one first. A nudge
        that following has ended or replaced in the meantime is left alone:
        halt() sent the stop."""
        spent = 0.0
        ends = sorted({seconds for _, _, seconds in nudge.values()})
        # The last stop is sent once more: one the camera did not heed leaves it moving.
        for end in ends + [ends[-1] + self.STOP_AGAIN]:
            socketio.sleep(end - spent)
            spent = end
            with lock, ptz.sent_by('auto'):
                if self.nudge is not token:
                    return
                self._run(nudge, spent)
        self.nudge = None

    def ensure_loop(self):
        if not self.loop_running:
            self.loop_running = True
            socketio.start_background_task(self._loop)

    def _loop(self):
        count = 0
        while True:
            socketio.sleep(0.1)
            try:
                self.tick(time.monotonic())
                count += 1
                if count % 2 == 0 and self.news():
                    socketio.emit('follow_state', self.snapshot())
            except Exception as e:
                print(f"follow loop: {e}")

    def news(self):
        """Whether the page has something new to show: always with a stream,
        otherwise when a camera came, went or began to report its position."""
        before, self.told = self.told, self.lacks_position()
        return self.stream_on or self.enabled or self.told != before

    def snapshot(self):
        return {
            'settings': self.settings.as_dict(),
            'shots': {k: v[0] for k, v in follow.SHOTS.items()},
            'modes': follow.MODES,
            'url': self.url, 'has_key': bool(self.key), 'locked': self.locked,
            'stream': {'on': self.stream_on, 'state': self.stream_state, 'detail': self.stream_detail},
            'enabled': self.enabled, 'lacks_position': self.lacks_position(),
            'state': self.state, 'wait': self.wait, 'error': self.error,
            'drive': self.tracker.going() if self.enabled else {},
            'zoom_limit': self.tracker.by_position.limit if self.enabled else 0,
            'view': self.tracker.view(),
            'position': {k: ptz.position[k] for k in ('pan', 'tilt', 'zoom')} if FEEDBACK and ptz.connection_type == 'sony_udp' else None,
        }


follower = Follower()
follower.load(saved.get('follow') or {})


def manual_refused(cmd):
    """While the camera follows faces, a manual move would fight it. Stop is
    the exception and ends following."""
    if not follower.enabled:
        return None
    if cmd in ('stop', 'move_stop'):
        follower.disable('stopped by hand')
        return None
    if cmd == 'move_raw' or cmd.startswith('move_') or cmd in ('zoom_tele', 'zoom_wide'):
        return "automatic following is on: stop it first"
    return None


def deny(code, msg):
    return jsonify({'error': msg}), code


def read_only():
    return f"read only: controlling the camera needs the {auth.operator_role} role"


def page(view):
    """Sends a browser without a session to sign in."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if auth is not None and auth.current() is None:
            return redirect('/auth/login')
        return view(*args, **kwargs)
    return wrapped


def viewer(view):
    """Answers 401 to a caller without a session."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if auth is not None and auth.current() is None:
            return deny(401, 'sign in at /auth/login')
        return view(*args, **kwargs)
    return wrapped


def operator(view):
    """Lets an operator move the camera, from the controller's own page."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if auth is not None:
            g = auth.current()
            if g is None:
                return deny(401, 'sign in at /auth/login')
            if not auth.same_origin():
                return deny(403, f"a command has to come from {auth.origin}")
            if g.role != signin.OPERATOR:
                return deny(403, read_only())
        return view(*args, **kwargs)
    return wrapped


def socket_operator():
    """Whether this socket may move the camera. A socket whose session has
    ended is told to sign in again and dropped; one of a viewer is told it
    is read only."""
    if auth is None:
        return True
    g = auth.current()
    if g is None:
        emit('auth_required')
        disconnect()
        return False
    if g.role != signin.OPERATOR:
        emit('connection_status', {'success': False, 'msg': read_only()})
        return False
    return True


@socketio.on('keepalive')
def handle_keepalive():
    """The open page's sign of life. The page is fed over the socket alone, so
    without this nothing asks for the login while it is only watched, the
    issuer's idle time runs out and the next click is a sign-in. Checking the
    session renews it once its ID token has run out."""
    if auth is not None and auth.current() is None:
        emit('auth_required')
        disconnect()


@app.route('/')
@page
def index():
    return render_template('index.html', sign_out=auth is not None)

@app.route('/healthz')
def healthz():
    return 'ok'

@app.route('/auth/login')
def auth_login():
    if auth is None:
        abort(404)
    return auth.login()

@app.route('/auth/callback')
def auth_callback():
    if auth is None:
        abort(404)
    return auth.callback()

@app.route('/auth/logout')
def auth_logout():
    if auth is None:
        abort(404)
    return auth.logout()

@app.route('/api/status')
@viewer
def api_status():
    return jsonify(status())

@app.route('/api/log')
def api_log():
    # Open to a process in the pod itself (kubectl exec, a debug container),
    # which needs no sign-in to read what the pod already holds; anyone else
    # signs in. The app is not behind a proxy fix, so remote_addr is the peer.
    if request.remote_addr not in ('127.0.0.1', '::1') and auth is not None and auth.current() is None:
        return deny(401, 'sign in at /auth/login')
    return '\n'.join(command_log) + '\n', 200, {'Content-Type': 'text/plain; charset=utf-8'}

@app.route('/api/connect', methods=['POST'])
@operator
def api_connect():
    with lock:
        follower.disable()  # the old link is stopped while it is still driven
        success, msg = ensure_connected(force=True)
        return jsonify(dict(status(), success=success, msg=msg)), (200 if success else 502)

@app.route('/api/command', methods=['POST'])
@operator
def api_command():
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('cmd'), str):
        return jsonify({'success': False, 'msg': 'body needs a "cmd" string'}), 400
    with lock:
        # First, so that Stop ends following even when the camera is gone.
        refused = manual_refused(data['cmd'])
        if refused:
            return jsonify({'success': False, 'msg': refused}), 409
        success, msg = ensure_connected()
        if not success:
            return jsonify({'success': False, 'msg': msg}), 502
        try:
            sent = dispatch(data)
        except ValueError as e:
            return jsonify({'success': False, 'msg': str(e)}), 400
    if not sent:
        return jsonify({'success': False, 'msg': 'nothing was sent to the camera'}), 502
    return jsonify({'success': True})

@app.route('/api/follow')
@viewer
def api_follow():
    return jsonify(follower.snapshot())

@app.route('/api/follow', methods=['POST'])
@operator
def api_follow_set():
    try:
        follower.apply(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(dict(follower.snapshot(), success=False, msg=str(e))), 400
    socketio.emit('follow_state', follower.snapshot())
    return jsonify(dict(follower.snapshot(), success=True))

def send_page_state():
    follower.ensure_loop()    # which tells the page when the camera begins to answer
    emit('saved_settings', saved_settings())
    emit('follow_state', follower.snapshot())

@socketio.on('connect')
def handle_socket_connect():
    if auth is not None:
        g = auth.current()
        if g is None:
            raise ConnectionRefusedError('unauthorized')
        if g.role != signin.OPERATOR:
            # A viewer sees the target but does not connect the camera.
            with lock:
                emit('camera_config', status())
            emit('connection_status', {'success': False, 'msg': read_only()})
            send_page_state()
            return
    # Every page load connects the socket, and with it the camera.
    with lock:
        success, msg = ensure_connected()
        emit('camera_config', status())
    emit('connection_status', {'success': success, 'msg': msg})
    send_page_state()

# Underscores are not valid in strict host names but common in internal DNS.
HOST_LABEL = r'[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?'
HOST = re.compile(rf'{HOST_LABEL}(\.{HOST_LABEL})*')


def valid_host(value):
    """A host name or an IPv4 address, nothing else: no scheme, no port, no
    path. Anything made of digits and dots has to be a whole IPv4 address,
    since it would otherwise pass for a host name and fail only at connect."""
    if not isinstance(value, str) or not 0 < len(value) <= 253 or not HOST.fullmatch(value):
        return False
    if re.fullmatch(r'[0-9.]+', value):
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            return False
    return True


def valid_port(value):
    try:
        return 1 <= int(value) <= 65535
    except (TypeError, ValueError):
        return False

@socketio.on('connect_camera')
def handle_connect(data):
    if not socket_operator():
        return
    with lock:
        # Following ends first: the old camera is stopped while it is still
        # the one driven, and the new one is not steered by the old picture.
        follower.disable()
        if configured_target() is not None:
            success, msg = ensure_connected(force=True)
        elif data['mode'] in ('tcp', 'sony_udp'):
            host = data.get('ip')
            host = host.strip() if isinstance(host, str) else host
            if not valid_host(host):
                success, msg = False, "Enter a host name or an IPv4 address, without http:// or a port"
            elif not valid_port(data.get('port')):
                success, msg = False, "The port has to be a number from 1 to 65535"
            else:
                # Saved only once it is known to be a target.
                connection.update(mode=data['mode'], ip=host, port=str(data['port']))
                success, msg = connect({'mode': data['mode'], 'ip': host, 'port': int(data['port'])})
                persist()
        elif not str(data.get('port') or '').strip():
            success, msg = False, "Enter the serial port"
        elif not str(data.get('baud')).isdigit():
            success, msg = False, "The baud rate has to be a number"
        else:
            connection.update(mode='serial', com=str(data['port']), baud=str(data['baud']))
            success, msg = connect({'mode': 'serial', 'port': data['port'], 'baud': int(data['baud'])})
            persist()
        # Every open page shows the link, not only the one that asked.
        socketio.emit('camera_config', status())
    emit('connection_status', {'success': success, 'msg': msg})

@socketio.on('disconnect_camera')
def handle_disconnect_camera():
    if not socket_operator():
        return
    with lock:
        if configured_target() is not None:
            # ensure_connected() would reopen it with the next command.
            success, msg = False, "this camera is fixed by the deployment"
        else:
            follower.disable()
            ptz.disconnect()
            success, msg = True, "Disconnected"
        socketio.emit('camera_config', status())
    emit('connection_status', {'success': success, 'msg': msg})

@socketio.on('ptz_command')
def handle_ptz(data):
    if not socket_operator():
        return
    with lock:
        refused = manual_refused(data.get('cmd', ''))
        if refused:
            emit('follow_error', {'msg': refused})
        elif ensure_connected()[0]:
            try:
                dispatch(data)
            except ValueError as e:
                print(f"Rejected command: {e}")

@socketio.on('config_change')
def handle_config(data):
    if not socket_operator():
        return
    with lock:
        if 'pan_speed' in data:
            ptz.set_speed(data['pan_speed'], data['tilt_speed'], data['zoom_speed'])
            manual.update(pan_speed=int(data['pan_speed']), tilt_speed=int(data['tilt_speed']), zoom_speed=int(data['zoom_speed']))
        if 'ir_disable' in data:
            ptz.ir_control(data['ir_disable'])
            manual['ir_disable'] = bool(data['ir_disable'])
        persist()

@socketio.on('camera_settings')
def handle_camera_settings(data):
    if not socket_operator():
        return
    with lock:
        fixed = fixed_inversion()
        for name in camera:
            if isinstance(data.get(name), bool) and name not in fixed:
                camera[name] = data[name]
        apply_inversion()
        follower.by_position = None    # what the tracker holds counts the other way now
        persist()
    socketio.emit('saved_settings', saved_settings())

@socketio.on('follow_set')
def handle_follow(data):
    if not socket_operator():
        return
    try:
        follower.apply(data)
    except ValueError as e:
        emit('follow_error', {'msg': str(e)})
    socketio.emit('follow_state', follower.snapshot())

if __name__ == '__main__':
    if configured_target() is not None:
        with lock:
            print(ensure_connected()[1])
    follower.start_configured()
    socketio.run(app, host=os.environ.get('LISTEN_HOST', '0.0.0.0'),
                 port=int(os.environ.get('LISTEN_PORT', '5000')),
                 debug=os.environ.get('FLASK_DEBUG') == '1')
