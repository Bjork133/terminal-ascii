#!/usr/bin/env python3
"""Runs a shell command in a pseudo terminal and streams its screen to the widget.

The command gets a real terminal (TERM=xterm-256color) of the requested size. Its output is
parsed into a character grid with colours and attributes; every change is written to stdout
as one line of JSON:

    {"t":"frame","cells":[[index,"char",fg,bg,attrs], ...]}
    {"t":"reset"}
    {"t":"error","code":"...","detail":"..."}

fg and bg are -1 for the terminal default, 0..15 for the theme palette, or 0x1000000 | rgb.
A command that finishes after animating is run again; one that fails or never animates ends
with an error instead. Only python3 is needed.
"""

import codecs
import ctypes
import errno
import fcntl
import json
import os
import select
import shlex
import signal
import struct
import sys
import termios
import time
import unicodedata

BOLD, DIM, ITALIC, UNDERLINE, REVERSE, STRIKE, HIDDEN = 1, 2, 4, 8, 16, 32, 64
RGB_FLAG = 0x1000000
FRAME_INTERVAL = 0.04  # at most 25 frames a second
STATIC_SECONDS = 5.0  # less than two frames by then means the command is not an animation
LOOP_DELAY = 0.15
MIN_FRAMES = 3
LEVELS = (0, 95, 135, 175, 215, 255)

DEC_GRAPHICS = {
    "`": "◆", "a": "▒", "b": "␉", "c": "␌", "d": "␍", "e": "␊", "f": "°", "g": "±",
    "h": "␤", "i": "␋", "j": "┘", "k": "┐", "l": "┌", "m": "└", "n": "┼", "o": "⎺",
    "p": "⎻", "q": "─", "r": "⎼", "s": "⎽", "t": "├", "u": "┤", "v": "┴", "w": "┬",
    "x": "│", "y": "≤", "z": "≥", "{": "π", "|": "≠", "}": "£", "~": "·",
}
BLANK = (" ", -1, -1, 0)

stop_requested = False


def on_signal(signum, frame):
    global stop_requested
    stop_requested = True


def clamp(value, low, high):
    return low if value < low else high if value > high else value


def rgb(r, g, b):
    return RGB_FLAG | (clamp(r, 0, 255) << 16) | (clamp(g, 0, 255) << 8) | clamp(b, 0, 255)


def indexed(n):
    if n < 16:
        return n
    if n < 232:
        n -= 16
        return rgb(LEVELS[n // 36], LEVELS[(n % 36) // 6], LEVELS[n % 6])
    gray = 8 + 10 * (n - 232)
    return rgb(gray, gray, gray)


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class Terminal:
    """A character grid with the escape sequences a full screen program sends."""

    def __init__(self, cols, rows, writer=None):
        self.cols = cols
        self.rows = rows
        self.writer = writer
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.full_reset()

    def full_reset(self):
        self.blank_state()
        self.state = "ground"
        self.params = ""
        self.charset_target = "("

    def blank_state(self):
        n = self.cols * self.rows
        self.chars = [" "] * n
        self.fgs = [-1] * n
        self.bgs = [-1] * n
        self.attrs = [0] * n
        self.cx = 0
        self.cy = 0
        self.wrap = False
        self.top = 0
        self.bottom = self.rows - 1
        self.fg = -1
        self.bg = -1
        self.attr = 0
        self.autowrap = True
        self.g0_dec = False
        self.saved_cursor = (0, 0, False)
        self.saved_main = None

    # -- grid helpers --

    def blank_cell(self):
        return (" ", -1, self.bg, 0)

    def blank_row(self):
        cell = self.blank_cell()
        return [cell[0]] * self.cols, [cell[1]] * self.cols, [cell[2]] * self.cols, [cell[3]] * self.cols

    def erase(self, start, end):
        """Clears cells [start, end) with the current background."""
        if start < 0:
            start = 0
        if end > len(self.chars):
            end = len(self.chars)
        count = end - start
        if count <= 0:
            return
        self.chars[start:end] = [" "] * count
        self.fgs[start:end] = [-1] * count
        self.bgs[start:end] = [self.bg] * count
        self.attrs[start:end] = [0] * count

    def clear_wide_partner(self, y, x):
        if x < 0 or x >= self.cols:
            return
        idx = y * self.cols + x
        ch = self.chars[idx]
        if ch == "":
            if x > 0:
                self.chars[idx - 1] = " "
        elif ch != " " and char_width(ch) == 2 and x + 1 < self.cols:
            self.chars[idx + 1] = " "

    def put(self, ch):
        if char_width(ch) == 0:
            self.combine(ch)
            return
        width = char_width(ch)
        if self.wrap and self.autowrap:
            self.wrap = False
            self.cx = 0
            self.linefeed()
        if width == 2 and self.cx >= self.cols - 1:
            if self.autowrap:
                self.cx = 0
                self.linefeed()
            else:
                self.cx = max(0, self.cols - 2)
        if self.cx >= self.cols:
            self.cx = self.cols - 1
        self.clear_wide_partner(self.cy, self.cx)
        if width == 2 and self.cx + 1 < self.cols:
            self.clear_wide_partner(self.cy, self.cx + 1)
        idx = self.cy * self.cols + self.cx
        self.chars[idx] = ch
        self.fgs[idx] = self.fg
        self.bgs[idx] = self.bg
        self.attrs[idx] = self.attr
        if width == 2 and self.cx + 1 < self.cols:
            self.chars[idx + 1] = ""
            self.fgs[idx + 1] = self.fg
            self.bgs[idx + 1] = self.bg
            self.attrs[idx + 1] = self.attr
        self.cx += width
        if self.cx >= self.cols:
            self.cx = self.cols - 1
            self.wrap = self.autowrap

    def combine(self, ch):
        if self.cx > 0 or self.wrap:
            x = self.cx - 1 if not self.wrap else self.cx
            if x >= 0:
                idx = self.cy * self.cols + x
                if self.chars[idx] == "" and x > 0:
                    idx -= 1
                if self.chars[idx] != " ":
                    self.chars[idx] += ch

    def linefeed(self):
        self.wrap = False
        if self.top <= self.cy <= self.bottom:
            if self.cy == self.bottom:
                self.scroll_up(1)
            else:
                self.cy += 1
        elif self.cy < self.rows - 1:
            self.cy += 1

    def reverse_index(self):
        self.wrap = False
        if self.top <= self.cy <= self.bottom:
            if self.cy == self.top:
                self.scroll_down(1)
            else:
                self.cy -= 1
        elif self.cy > 0:
            self.cy -= 1

    def scroll_up(self, n):
        top, bottom = self.top, self.bottom
        n = max(1, min(n, bottom - top + 1))
        cols = self.cols
        for y in range(top, bottom - n + 1):
            dst = y * cols
            src = (y + n) * cols
            self.chars[dst:dst + cols] = self.chars[src:src + cols]
            self.fgs[dst:dst + cols] = self.fgs[src:src + cols]
            self.bgs[dst:dst + cols] = self.bgs[src:src + cols]
            self.attrs[dst:dst + cols] = self.attrs[src:src + cols]
        blank = self.blank_row()
        for y in range(bottom - n + 1, bottom + 1):
            dst = y * cols
            self.chars[dst:dst + cols] = blank[0]
            self.fgs[dst:dst + cols] = blank[1]
            self.bgs[dst:dst + cols] = blank[2]
            self.attrs[dst:dst + cols] = blank[3]

    def scroll_down(self, n):
        top, bottom = self.top, self.bottom
        n = max(1, min(n, bottom - top + 1))
        cols = self.cols
        for y in range(bottom, top + n - 1, -1):
            dst = y * cols
            src = (y - n) * cols
            self.chars[dst:dst + cols] = self.chars[src:src + cols]
            self.fgs[dst:dst + cols] = self.fgs[src:src + cols]
            self.bgs[dst:dst + cols] = self.bgs[src:src + cols]
            self.attrs[dst:dst + cols] = self.attrs[src:src + cols]
        blank = self.blank_row()
        for y in range(top, top + n):
            dst = y * cols
            self.chars[dst:dst + cols] = blank[0]
            self.fgs[dst:dst + cols] = blank[1]
            self.bgs[dst:dst + cols] = blank[2]
            self.attrs[dst:dst + cols] = blank[3]

    def erase_display(self, mode):
        cols, rows = self.cols, self.rows
        if mode in (2, 3):
            self.erase(0, cols * rows)
        elif mode == 0:
            self.erase(self.cy * cols + self.cx, cols * rows)
        elif mode == 1:
            self.erase(0, self.cy * cols + self.cx + 1)

    def erase_line(self, mode):
        base = self.cy * self.cols
        if mode == 0:
            self.erase(base + self.cx, base + self.cols)
        elif mode == 1:
            self.erase(base, base + self.cx + 1)
        elif mode == 2:
            self.erase(base, base + self.cols)

    def insert_lines(self, n):
        if not (self.top <= self.cy <= self.bottom):
            return
        n = max(1, min(n, self.bottom - self.cy + 1))
        cols = self.cols
        for y in range(self.bottom, self.cy + n - 1, -1):
            dst = y * cols
            src = (y - n) * cols
            self.chars[dst:dst + cols] = self.chars[src:src + cols]
            self.fgs[dst:dst + cols] = self.fgs[src:src + cols]
            self.bgs[dst:dst + cols] = self.bgs[src:src + cols]
            self.attrs[dst:dst + cols] = self.attrs[src:src + cols]
        blank = self.blank_row()
        for y in range(self.cy, self.cy + n):
            dst = y * cols
            self.chars[dst:dst + cols] = blank[0]
            self.fgs[dst:dst + cols] = blank[1]
            self.bgs[dst:dst + cols] = blank[2]
            self.attrs[dst:dst + cols] = blank[3]

    def delete_lines(self, n):
        if not (self.top <= self.cy <= self.bottom):
            return
        n = max(1, min(n, self.bottom - self.cy + 1))
        cols = self.cols
        for y in range(self.cy, self.bottom - n + 1):
            dst = y * cols
            src = (y + n) * cols
            self.chars[dst:dst + cols] = self.chars[src:src + cols]
            self.fgs[dst:dst + cols] = self.fgs[src:src + cols]
            self.bgs[dst:dst + cols] = self.bgs[src:src + cols]
            self.attrs[dst:dst + cols] = self.attrs[src:src + cols]
        blank = self.blank_row()
        for y in range(self.bottom - n + 1, self.bottom + 1):
            dst = y * cols
            self.chars[dst:dst + cols] = blank[0]
            self.fgs[dst:dst + cols] = blank[1]
            self.bgs[dst:dst + cols] = blank[2]
            self.attrs[dst:dst + cols] = blank[3]

    def insert_chars(self, n):
        if self.cx >= self.cols:
            return
        n = max(1, min(n, self.cols - self.cx))
        base = self.cy * self.cols
        start = base + self.cx
        end = base + self.cols
        self.chars[start + n:end] = self.chars[start:end - n]
        self.fgs[start + n:end] = self.fgs[start:end - n]
        self.bgs[start + n:end] = self.bgs[start:end - n]
        self.attrs[start + n:end] = self.attrs[start:end - n]
        self.erase(start, start + n)

    def delete_chars(self, n):
        if self.cx >= self.cols:
            return
        n = max(1, min(n, self.cols - self.cx))
        base = self.cy * self.cols
        start = base + self.cx
        end = base + self.cols
        self.chars[start:end - n] = self.chars[start + n:end]
        self.fgs[start:end - n] = self.fgs[start + n:end]
        self.bgs[start:end - n] = self.bgs[start + n:end]
        self.attrs[start:end - n] = self.attrs[start + n:end]
        self.erase(end - n, end)

    def erase_chars(self, n):
        if self.cx >= self.cols:
            return
        self.erase(self.cy * self.cols + self.cx, self.cy * self.cols + min(self.cols, self.cx + max(1, n)))

    # -- escape sequences --

    def feed(self, data):
        text = self.decoder.decode(data)
        for ch in text:
            self.consume(ch)

    def consume(self, ch):
        state = self.state
        if state == "ground":
            self.ground(ch)
        elif state == "escape":
            self.escape(ch)
        elif state == "csi":
            code = ord(ch)
            if 0x40 <= code <= 0x7E:
                self.dispatch_csi(ch)
                self.state = "ground"
                self.params = ""
            elif 0x20 <= code <= 0x3F:
                self.params += ch
            else:
                self.state = "ground"
                self.params = ""
        elif state == "charset":
            if self.charset_target == "(":
                self.g0_dec = ch == "0"
            self.state = "ground"
        elif state == "osc":
            if ch == "\x07":
                self.state = "ground"
            elif ch == "\x1b":
                self.state = "osc_esc"
        elif state == "string":
            if ch == "\x1b":
                self.state = "string_esc"
        elif state in ("osc_esc", "string_esc"):
            if ch == "\\":
                self.state = "ground"
            elif ch == "\x1b":
                pass
            else:
                self.state = "escape"
                self.escape(ch)

    def ground(self, ch):
        code = ord(ch)
        if ch == "\x1b":
            self.state = "escape"
        elif ch == "\r":
            self.cx = 0
            self.wrap = False
        elif ch in "\n\x0b\x0c":
            self.linefeed()
        elif ch == "\b":
            if self.cx > 0:
                self.cx -= 1
            self.wrap = False
        elif ch == "\t":
            self.cx = min(self.cols - 1, (self.cx // 8 + 1) * 8)
            self.wrap = False
        elif code < 32 or code == 127:
            pass
        else:
            if self.g0_dec and ch in DEC_GRAPHICS:
                ch = DEC_GRAPHICS[ch]
            self.put(ch)

    def escape(self, ch):
        self.state = "ground"
        if ch == "[":
            self.state = "csi"
            self.params = ""
        elif ch == "]":
            self.state = "osc"
        elif ch in "()*+":
            self.charset_target = ch
            self.state = "charset"
        elif ch in "PX^_":
            self.state = "string"
        elif ch == "7":
            self.saved_cursor = (self.cx, self.cy, self.wrap)
        elif ch == "8":
            self.cx, self.cy, self.wrap = self.saved_cursor
        elif ch == "D":
            self.linefeed()
        elif ch == "M":
            self.reverse_index()
        elif ch == "E":
            self.cx = 0
            self.linefeed()
        elif ch == "c":
            pen_bg = self.bg
            self.full_reset()
            self.bg = pen_bg
        elif ch in "=>\\":
            pass

    def nums(self, raw):
        if raw == "":
            return []
        out = []
        for part in raw.split(";"):
            try:
                out.append(int(part) if part else 0)
            except ValueError:
                out.append(0)
        return out

    def param(self, values, index, default=1):
        value = values[index] if index < len(values) else 0
        return value if value != 0 else default

    def dispatch_csi(self, final):
        raw = self.params
        private = ""
        body = raw
        while body and body[0] in "?>=!":
            private += body[0]
            body = body[1:]
        body = "".join(c for c in body if c.isdigit() or c in ";:")
        values = self.nums(body)
        if private == "?":
            self.private_mode(final, values)
            return
        if final == "m":
            self.sgr(body)
        elif final == "A":
            self.cy = max(0, self.cy - self.param(values, 0))
            self.wrap = False
        elif final == "B":
            self.cy = min(self.rows - 1, self.cy + self.param(values, 0))
            self.wrap = False
        elif final == "C":
            self.cx = min(self.cols - 1, self.cx + self.param(values, 0))
            self.wrap = False
        elif final == "D":
            self.cx = max(0, self.cx - self.param(values, 0))
            self.wrap = False
        elif final == "E":
            self.cy = min(self.rows - 1, self.cy + self.param(values, 0))
            self.cx = 0
            self.wrap = False
        elif final == "F":
            self.cy = max(0, self.cy - self.param(values, 0))
            self.cx = 0
            self.wrap = False
        elif final == "G":
            self.cx = clamp(self.param(values, 0) - 1, 0, self.cols - 1)
            self.wrap = False
        elif final == "d":
            self.cy = clamp(self.param(values, 0) - 1, 0, self.rows - 1)
            self.wrap = False
        elif final in ("H", "f"):
            self.cy = clamp(self.param(values, 0) - 1, 0, self.rows - 1)
            self.cx = clamp(self.param(values, 1) - 1, 0, self.cols - 1)
            self.wrap = False
        elif final == "J":
            self.erase_display(values[0] if values else 0)
        elif final == "K":
            self.erase_line(values[0] if values else 0)
        elif final == "L":
            self.insert_lines(self.param(values, 0))
        elif final == "M":
            self.delete_lines(self.param(values, 0))
        elif final == "@":
            self.insert_chars(self.param(values, 0))
        elif final == "P":
            self.delete_chars(self.param(values, 0))
        elif final == "X":
            self.erase_chars(self.param(values, 0))
        elif final == "S":
            self.scroll_up(self.param(values, 0))
        elif final == "T":
            self.scroll_down(self.param(values, 0))
        elif final == "r":
            top = clamp(self.param(values, 0) - 1, 0, self.rows - 1)
            bottom = clamp(self.param(values, 1, self.rows) - 1, 0, self.rows - 1)
            if top < bottom:
                self.top, self.bottom = top, bottom
            self.cx = 0
            self.cy = 0
            self.wrap = False
        elif final == "s":
            self.saved_cursor = (self.cx, self.cy, self.wrap)
        elif final == "u":
            self.cx, self.cy, self.wrap = self.saved_cursor
        elif final == "n":
            mode = values[0] if values else 0
            if self.writer:
                if mode == 6:
                    self.writer(f"\x1b[{self.cy + 1};{self.cx + 1}R".encode())
                elif mode == 5:
                    self.writer(b"\x1b[0n")
        elif final == "c":
            if self.writer and not raw.startswith(">"):
                self.writer(b"\x1b[?1;2c")

    def private_mode(self, final, values):
        on = final == "h"
        if final not in ("h", "l"):
            return
        for value in values:
            if value == 7:
                self.autowrap = on
                if not on:
                    self.wrap = False
            elif value in (47, 1047, 1049):
                if on:
                    self.enter_alt()
                else:
                    self.leave_alt()

    def enter_alt(self):
        if self.saved_main is not None:
            return
        self.saved_main = (
            self.chars, self.fgs, self.bgs, self.attrs,
            self.cx, self.cy, self.wrap, self.top, self.bottom,
        )
        n = self.cols * self.rows
        self.chars = [" "] * n
        self.fgs = [-1] * n
        self.bgs = [-1] * n
        self.attrs = [0] * n
        self.cx = self.cy = 0
        self.wrap = False
        self.top = 0
        self.bottom = self.rows - 1

    def leave_alt(self):
        if self.saved_main is None:
            return
        (
            self.chars, self.fgs, self.bgs, self.attrs,
            self.cx, self.cy, self.wrap, self.top, self.bottom,
        ) = self.saved_main
        self.saved_main = None

    def sgr(self, raw):
        parts = raw.split(";") if raw != "" else [""]
        i = 0
        while i < len(parts):
            try:
                sub = [int(x) if x else 0 for x in parts[i].split(":")]
            except ValueError:
                sub = [0]
            code = sub[0]
            if code == 0:
                self.fg = self.bg = -1
                self.attr = 0
            elif code == 1:
                self.attr |= BOLD
            elif code == 2:
                self.attr |= DIM
            elif code == 3:
                self.attr |= ITALIC
            elif code == 4:
                self.attr |= UNDERLINE
            elif code == 7:
                self.attr |= REVERSE
            elif code == 8:
                self.attr |= HIDDEN
            elif code == 9:
                self.attr |= STRIKE
            elif code == 22:
                self.attr &= ~(BOLD | DIM)
            elif code == 23:
                self.attr &= ~ITALIC
            elif code == 24:
                self.attr &= ~UNDERLINE
            elif code == 27:
                self.attr &= ~REVERSE
            elif code == 28:
                self.attr &= ~HIDDEN
            elif code == 29:
                self.attr &= ~STRIKE
            elif 30 <= code <= 37:
                self.fg = code - 30
            elif code in (38, 48):
                color, used = self.extended_color(sub, parts, i)
                if color is not None:
                    if code == 38:
                        self.fg = color
                    else:
                        self.bg = color
                i += used
            elif code == 39:
                self.fg = -1
            elif 40 <= code <= 47:
                self.bg = code - 40
            elif code == 49:
                self.bg = -1
            elif 90 <= code <= 97:
                self.fg = 8 + code - 90
            elif 100 <= code <= 107:
                self.bg = 8 + code - 100
            i += 1

    def extended_color(self, sub, parts, i):
        if len(sub) >= 2:
            if sub[1] == 5 and len(sub) >= 3:
                return indexed(sub[2]), 0
            if sub[1] == 2 and len(sub) >= 5:
                return rgb(sub[-3], sub[-2], sub[-1]), 0
            return None, 0
        if i + 1 >= len(parts):
            return None, 0
        try:
            kind = int(parts[i + 1] or 0)
        except ValueError:
            return None, 0
        if kind == 5 and i + 2 < len(parts):
            try:
                return indexed(int(parts[i + 2] or 0)), 2
            except ValueError:
                return None, 0
        if kind == 2 and i + 4 < len(parts):
            try:
                return rgb(int(parts[i + 2] or 0), int(parts[i + 3] or 0), int(parts[i + 4] or 0)), 4
            except ValueError:
                return None, 0
        return None, 0

    def has_content(self):
        return any(ch != " " for ch in self.chars) or any(bg != -1 for bg in self.bgs)

    def last_line(self):
        """The text on the screen, for error details. Rows are joined because lines wrap."""
        parts = []
        for y in range(self.rows):
            base = y * self.cols
            text = "".join(self.chars[base:base + self.cols]).rstrip()
            if text:
                parts.append(text)
        return "".join(parts)[-160:]


class Streamer:
    """Sends only the cells that changed since the last frame."""

    def __init__(self, term):
        self.term = term
        self.reset()

    def reset(self):
        n = self.term.cols * self.term.rows
        self.last_chars = [" "] * n
        self.last_fgs = [-1] * n
        self.last_bgs = [-1] * n
        self.last_attrs = [0] * n

    def diff(self):
        term = self.term
        cells = []
        chars, fgs, bgs, attrs = term.chars, term.fgs, term.bgs, term.attrs
        lc, lf, lb, la = self.last_chars, self.last_fgs, self.last_bgs, self.last_attrs
        for i in range(len(chars)):
            c, f, b, a = chars[i], fgs[i], bgs[i], attrs[i]
            if c != lc[i] or f != lf[i] or b != lb[i] or a != la[i]:
                lc[i], lf[i], lb[i], la[i] = c, f, b, a
                cells.append([i, c, f, b, a])
        return cells


def emit(message):
    try:
        sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, ValueError):
        global stop_requested
        stop_requested = True


def spawn(command, cols, rows):
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    env = os.environ.copy()
    env.update({
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "COLUMNS": str(cols),
        "LINES": str(rows),
    })
    sys.stdout.flush()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(master)
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            try:
                # Kill the command even if this driver is killed without a chance to clean up.
                ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
            except Exception:
                pass
            os.dup2(slave, 0)
            os.dup2(slave, 1)
            os.dup2(slave, 2)
            if slave > 2:
                os.close(slave)
            os.execvpe("/bin/sh", ["/bin/sh", "-c", command], env)
        finally:
            os._exit(127)
    os.close(slave)
    return pid, master


def terminate(pid, grace=0.2):
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if done == pid:
            return
        time.sleep(0.01)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def pump(term, streamer, pid, master, allow_static=False):
    """Reads the command until it ends. Returns ("finished", 0, ""), ("done", 0, "") or ("error", code, detail)."""
    started = time.monotonic()
    last_emit = started
    frames = 0
    eof = False
    status = None

    while True:
        if stop_requested:
            terminate(pid)
            return None
        timeout = 0.02
        ready = []
        if not eof:
            try:
                ready, _, _ = select.select([master], [], [], timeout)
            except (OSError, ValueError):
                eof = True
        else:
            time.sleep(timeout)
        if ready:
            try:
                data = os.read(master, 65536)
            except OSError as error:
                if error.errno in (errno.EIO, errno.EBADF):
                    eof = True
                elif error.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    eof = True
                data = b""
            if data:
                term.feed(data)

        now = time.monotonic()
        if now - last_emit >= FRAME_INTERVAL:
            cells = streamer.diff()
            if cells:
                emit({"t": "frame", "cells": cells})
                frames += 1
            last_emit = now

        if status is None:
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                status = 0
                done = pid
            if done == 0:
                status = None
                if now - started > STATIC_SECONDS and frames < MIN_FRAMES:
                    terminate(pid)
                    return ("error", "static", "")
            elif eof:
                break
        if status is not None:
            # The child is gone; read what is left in the terminal buffer, then stop.
            if eof:
                break
            try:
                ready, _, _ = select.select([master], [], [], 0.05)
            except (OSError, ValueError):
                ready = []
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    eof = True
                    data = b""
                if data:
                    term.feed(data)
                else:
                    eof = True
            else:
                eof = True

    cells = streamer.diff()
    if cells:
        emit({"t": "frame", "cells": cells})
        frames += 1

    if status is None:
        try:
            _, status = os.waitpid(pid, 0)
        except ChildProcessError:
            status = 0
    try:
        code = os.waitstatus_to_exitcode(status)
    except ValueError:
        code = -1
    runtime = time.monotonic() - started
    detail = term.last_line()
    animated = frames >= MIN_FRAMES or (frames >= 2 and runtime >= 1.0)
    if animated:
        # Some animations, sl for one, exit with a non zero code when they are done.
        return ("finished", 0, "")
    if code == 127:
        return ("error", "not_found", detail)
    if code != 0:
        return ("error", "failed", detail)
    if allow_static and term.has_content():
        return ("done", 0, "")
    return ("error", "static", "")


def main():
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, on_signal)
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except (AttributeError, ValueError):
        pass
    if len(sys.argv) < 4:
        emit({"t": "error", "code": "no_command", "detail": ""})
        return 0
    try:
        cols = int(sys.argv[1])
        rows = int(sys.argv[2])
    except ValueError:
        emit({"t": "error", "code": "failed", "detail": "bad grid size"})
        return 0
    cols = clamp(cols, 1, 400)
    rows = clamp(rows, 1, 200)
    command = sys.argv[3]
    if command.strip() == "":
        emit({"t": "error", "code": "no_command", "detail": ""})
        return 0

    term = Terminal(cols, rows)
    streamer = Streamer(term)
    first = True
    while not stop_requested:
        if not first:
            emit({"t": "reset"})
            term.full_reset()
            streamer.reset()
        first = False
        pid, master = spawn(command, cols, rows)
        term.writer = lambda data: write_master(master, data)
        try:
            result = pump(term, streamer, pid, master, is_fetch(command))
        finally:
            try:
                os.close(master)
            except OSError:
                pass
        if result is None or stop_requested:
            return 0
        kind, code, detail = result
        if kind == "error":
            emit({"t": "error", "code": code, "detail": detail})
            return 0
        if kind == "done":
            emit({"t": "done"})
            return 0
        deadline = time.monotonic() + LOOP_DELAY
        while time.monotonic() < deadline and not stop_requested:
            time.sleep(0.01)
    return 0


FETCH_COMMANDS = {"macchina"}


def is_fetch(command):
    """True for fastfetch-like commands, whose one-shot output is a picture to keep."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for token in tokens:
        if token in ("env", "command", "exec"):
            continue
        name, _, value = token.partition("=")
        if value and name.replace("_", "").isalnum():
            continue
        if token.startswith("-"):
            continue
        base = os.path.basename(token).lower()
        return base.endswith("fetch") or base in FETCH_COMMANDS
    return False


def write_master(master, data):
    try:
        os.write(master, data)
    except OSError:
        pass


if __name__ == "__main__":
    sys.exit(main())
