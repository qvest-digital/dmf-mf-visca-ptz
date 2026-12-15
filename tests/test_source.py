import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class SourceIsAscii(unittest.TestCase):
    """Code, comments and strings stay ASCII; a symbol a user is to see, such
    as an arrow in a shot label, is written as a \\u escape."""

    def test_python_sources_and_the_template_hold_only_ascii(self):
        files = sorted(ROOT.glob('*.py')) + sorted((ROOT / 'tests').glob('*.py')) \
            + sorted((ROOT / 'templates').glob('*.html'))
        self.assertGreater(len(files), 5)
        for path in files:
            for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                self.assertTrue(line.isascii(), f'{path.relative_to(ROOT)}:{number} holds a character outside ASCII')

    def test_the_test_sees_a_character_outside_ascii(self):
        self.assertFalse('\u2b05'.isascii())
