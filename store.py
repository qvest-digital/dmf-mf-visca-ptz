"""The controller's settings, kept in one JSON file so they survive a restart."""
import json
import os
import tempfile


class Store:
    """path None keeps nothing. A file that cannot be read is reported and
    treated as empty; one that cannot be written is reported and the
    controller carries on with what it has in memory."""

    def __init__(self, path):
        self.path = path

    def load(self):
        if not self.path or not os.path.exists(self.path):
            return {}
        try:
            with open(self.path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
            return data
        except (OSError, ValueError) as e:
            print(f"settings file {self.path} not read, starting with defaults: {e}")
            return {}

    def save(self, data):
        """Writes through a temporary file, so a crash leaves the old file or
        the new one. The file holds the stream key, so only its owner reads it."""
        if not self.path:
            return True
        try:
            directory = os.path.dirname(os.path.abspath(self.path))
            fd, tmp = tempfile.mkstemp(dir=directory, prefix='.settings-')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump(data, f, indent=2, sort_keys=True)
                os.replace(tmp, self.path)
            except BaseException:
                os.unlink(tmp)
                raise
            return True
        except OSError as e:
            print(f"settings not saved to {self.path}: {e}")
            return False
