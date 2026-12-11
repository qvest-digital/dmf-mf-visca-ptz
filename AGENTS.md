# visca-ptz

Flask/SocketIO controller for a VISCA PTZ camera, with an Automatic mode that
follows faces. `README.md` describes setup, settings and the HTTP API.

## What was sent to the camera

The camera does not answer VISCA-over-IP traffic, so the only record of a
command is the app's own log: the last 10000 commands sent, newest last, each
with a UTC time to the millisecond, the sequence number and the hex bytes. It
lives in the process and is gone after a restart.

A caller inside the pod reads it without signing in, from `kubectl exec` or a
debug container:

``` bash
kubectl -n <namespace> exec deploy/<name> -- python3 -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/api/log').read().decode())"
```

The port is `LISTEN_PORT`, 8080 in the chart. Anyone else signs in first.

A script that sends to the camera on a socket of its own with higher sequence
numbers than the app's makes the camera ignore the app until it is restarted
(it resends a control reset when it connects). Run such a script right after a
restart, with the app idle, numbering from 2.
