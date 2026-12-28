#!/usr/bin/env python3
"""Small self-check for term_ascii.py: python3 -I test_term_ascii.py"""

import json
import os
import signal
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import term_ascii


def screen_text(term):
    rows = []
    for y in range(term.rows):
        base = y * term.cols
        rows.append("".join(term.chars[base:base + term.cols]).rstrip())
    return "\n".join(rows).rstrip("\n")


class ParserTest(unittest.TestCase):
    def make(self, cols=20, rows=5):
        return term_ascii.Terminal(cols, rows)

    def test_text_cursor_and_scroll(self):
        term = self.make()
        term.feed(b"one\r\ntwo\r\nthree\r\nfour\r\nfive\r\nsix")
        self.assertEqual(screen_text(term), "two\nthree\nfour\nfive\nsix")

    def test_erase_line_and_display(self):
        term = self.make()
        term.feed(b"abcdef\r\nghijkl")
        term.feed(b"\x1b[1;3H\x1b[K")
        self.assertEqual(screen_text(term), "ab\nghijkl")
        term.feed(b"\x1b[2J\x1b[Hxy")
        self.assertEqual(screen_text(term), "xy")

    def test_scroll_region(self):
        term = self.make(cols=10, rows=5)
        term.feed(b"a\r\nb\r\nc\r\nd\r\ne")
        term.feed(b"\x1b[2;4r\x1b[4;1H\nX")
        self.assertEqual(screen_text(term), "a\nc\nd\nX\ne")

    def test_delete_and_insert_chars(self):
        term = self.make(cols=10, rows=2)
        term.feed(b"abcdefghij\x1b[1;3H\x1b[2P")
        self.assertEqual(screen_text(term), "abefghij")
        term.feed(b"\x1b[1;1H\x1b[2@")
        self.assertEqual(screen_text(term), "  abefghij")

    def test_sl_escape_sequences(self):
        term = self.make(cols=80, rows=24)
        term.feed(b"\x1b[?1049h\x1b[1;24r\x1b(B\x1b[m\x1b[?25l\x1b[H\x1b[2J")
        term.feed(b"\x1b[15;78H__/\x1b[16;79H|/\x1b[17;80H\\")
        term.feed(b"\x1b[15;1H\x1b[1P")
        term.feed(b"\x1b[16;78H|/-")
        lines = screen_text(term).split("\n")
        self.assertEqual(lines[14], " " * 76 + "__/")
        self.assertEqual(lines[15], " " * 77 + "|/-")
        self.assertEqual(lines[16], " " * 79 + "\\")

    def test_colours(self):
        term = self.make()
        term.feed(b"\x1b[1;31;44mA\x1b[0mB\x1b[38;5;196mC\x1b[38;2;1;2;3mD")
        self.assertEqual(term.chars[0], "A")
        self.assertEqual((term.fgs[0], term.bgs[0], term.attrs[0]), (1, 4, term_ascii.BOLD))
        self.assertEqual((term.fgs[1], term.bgs[1], term.attrs[1]), (-1, -1, 0))
        self.assertEqual(term.fgs[2], term_ascii.rgb(255, 0, 0))
        self.assertEqual(term.fgs[3], term_ascii.rgb(1, 2, 3))

    def test_alt_screen(self):
        term = self.make()
        term.feed(b"main")
        term.feed(b"\x1b[?1049halt")
        self.assertEqual(screen_text(term), "alt")
        term.feed(b"\x1b[?1049l")
        self.assertEqual(screen_text(term), "main")

    def test_dec_graphics(self):
        term = self.make()
        term.feed(b"\x1b(0lqk\x1b(Bx")
        self.assertEqual(term.chars[:4], ["┌", "─", "┐", "x"])

    def test_wide_char_overwrite(self):
        term = self.make(cols=6, rows=1)
        term.feed("한a".encode())
        self.assertEqual(term.chars[:3], ["한", "", "a"])
        term.feed(b"\x1b[1;2HX")
        self.assertEqual(term.chars[:3], [" ", "X", "a"])

    def test_diff_is_incremental(self):
        term = self.make(cols=5, rows=1)
        streamer = term_ascii.Streamer(term)
        term.feed(b"ab")
        cells = streamer.diff()
        self.assertEqual(len(cells), 2)
        self.assertEqual(streamer.diff(), [])
        term.feed(b"\x1b[1;3Hc")
        cells = streamer.diff()
        self.assertEqual(cells, [[2, "c", -1, -1, 0]])


class DriverTest(unittest.TestCase):
    def start(self, command, cols=20, rows=5):
        return subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "term_ascii.py"), str(cols), str(rows), command],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def messages(self, proc):
        line = proc.stdout.readline()
        return json.loads(line) if line else None

    def test_missing_command(self):
        proc = self.start("definitely_not_a_command_xyz")
        message = self.messages(proc)
        while message and message["t"] == "frame":
            message = self.messages(proc)
        self.assertEqual((message["t"], message["code"]), ("error", "not_found"))
        self.assertIn("definitely_not_a_command_xyz", message["detail"])
        proc.wait(timeout=5)

    def test_static_command_errors(self):
        proc = self.start("echo hello")
        self.assertEqual(self.messages(proc)["t"], "frame")
        message = self.messages(proc)
        self.assertEqual((message["t"], message["code"]), ("error", "static"))
        proc.wait(timeout=5)

    def test_failing_command_errors(self):
        proc = self.start("exit 3")
        message = self.messages(proc)
        self.assertEqual((message["t"], message["code"]), ("error", "failed"))
        proc.wait(timeout=5)

    def test_animated_command_loops(self):
        proc = self.start("for i in 1 2 3 4; do printf 'frame %s\\r\\n' $i; sleep 0.1; done")
        seen_reset = False
        frames = 0
        deadline = time.time() + 4
        while time.time() < deadline and not seen_reset:
            line = proc.stdout.readline()
            if not line:
                break
            message = json.loads(line)
            if message["t"] == "frame":
                frames += 1
            elif message["t"] == "reset":
                seen_reset = True
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        self.assertGreaterEqual(frames, 3)
        self.assertTrue(seen_reset, "animated command should restart")

    def test_fetch_commands_are_kept(self):
        import tempfile, stat
        folder = tempfile.mkdtemp()
        tool = os.path.join(folder, "fastfetch")
        with open(tool, "w") as file:
            file.write("#!/bin/sh\nprintf 'hello\\n'\n")
        os.chmod(tool, stat.S_IRWXU)
        env = dict(os.environ, PATH=folder + ":" + os.environ.get("PATH", ""))
        proc = subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "term_ascii.py"), "20", "5", "fastfetch --logo none"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        kinds = []
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            kinds.append(json.loads(line)["t"])
        proc.wait(timeout=5)
        self.assertIn("frame", kinds)
        self.assertEqual(kinds[-1], "done")

    def test_is_fetch(self):
        self.assertTrue(term_ascii.is_fetch("fastfetch --logo none"))
        self.assertTrue(term_ascii.is_fetch("myfetch"))
        self.assertTrue(term_ascii.is_fetch("env FOO=1 neofetch"))
        self.assertFalse(term_ascii.is_fetch("ls"))
        self.assertFalse(term_ascii.is_fetch("cat fastfetch.log"))
        self.assertTrue(term_ascii.is_fetch("fastfetch | head"))

    def test_terminate_kills_child(self):
        proc = self.start("sleep 30")
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=5), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
