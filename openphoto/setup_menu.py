"""Full-screen terminal prompts for the setup wizard."""
import os
import sys
from contextlib import suppress
from textwrap import wrap
from unicodedata import combining, east_asian_width

try:
    import curses
except ImportError:
    curses = None


def _columns(text):
    return sum(0 if combining(char) else 2 if east_asian_width(char) in "WF" else 1 for char in text)


def _clip(text, width):
    end = 0
    remaining = width
    for char in text:
        remaining -= _columns(char)
        if remaining < 0:
            break
        end += 1
    return "".join(char if char.isprintable() else "?" for char in text[:end])


class SetupMenu:
    def __init__(self):
        self.progress = ""
        self.plain = False

    @staticmethod
    def supported():
        return (
            curses is not None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
            and os.environ.get("TERM", "") not in ("", "dumb")
        )

    def _run(self, draw):
        if self.plain:
            return None
        try:
            result = curses.wrapper(draw)
        except curses.error:
            result = None
        if result is None:
            # Keep later prompts and background progress readable if the terminal cannot show menus.
            self.plain = True
        return result

    def _frame(self, screen, step, title, hint, preferred_height):
        rows, columns = screen.getmaxyx()
        if rows < 16 or columns < 50:
            return None
        width = min(columns - 4, 84)
        height = min(rows - 2, preferred_height, 25)
        left = (columns - width) // 2
        top = (rows - height) // 2
        accent = curses.A_BOLD
        if curses.has_colors() and curses.COLOR_PAIRS > 2:
            curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLUE)
            curses.init_pair(2, curses.COLOR_CYAN, curses.COLOR_BLACK)
            screen.bkgd(" ", curses.color_pair(1))
            accent |= curses.color_pair(2)
        screen.erase()
        panel = screen.derwin(height, width, top, left)
        panel.bkgd(" ", curses.A_NORMAL)
        panel.erase()
        panel.box()
        panel.addstr(1, 3, "OPENPHOTO  /  SETUP", accent)
        panel.addstr(2, 3, _clip(step, width - 6), curses.A_DIM)
        title_lines = wrap(title, width - 6, max_lines=2, placeholder="…")
        for row, line in enumerate(title_lines, start=4):
            panel.addstr(row, 3, _clip(line, width - 6), curses.A_BOLD)
        if self.progress:
            panel.addstr(height - 4, 3, _clip(self.progress, width - 6), accent)
        panel.addstr(height - 2, 3, _clip(hint, width - 6), curses.A_DIM)
        screen.noutrefresh()
        return panel, height, width

    @staticmethod
    def _key(screen, panel):
        screen.timeout(200)
        panel.noutrefresh()
        curses.doupdate()
        try:
            key = screen.get_wch()
        except curses.error:
            return None
        if key == "\x1b":
            raise KeyboardInterrupt
        return key

    def choose(self, step, title, options, default=0, *, checked=None):
        """Return an option index, or a set of indexes for a checklist."""
        def draw(screen):
            with suppress(curses.error):
                curses.curs_set(0)
            selected = set(checked or ())
            current = default
            while True:
                hint = "↑ ↓  Move   Enter  Continue   Esc  Cancel"
                if checked is not None:
                    hint = "↑ ↓  Move   Space  Toggle   Enter  OK   Esc"
                frame = self._frame(screen, step, title, hint, max(14, len(options) + 11))
                if frame is None:
                    return None
                panel, height, width = frame
                visible = height - 11
                start = max(0, min(current - visible + 1, len(options) - visible))
                for index, label in enumerate(options[start:start + visible], start=start):
                    if checked is None:
                        prefix = "> " if index == current else "  "
                    else:
                        prefix = "[x] " if index in selected else "[ ] "
                    attr = curses.A_REVERSE if index == current else curses.A_NORMAL
                    line = _clip(prefix + label, width - 6)
                    panel.addstr(index - start + 6, 3, line + " " * (width - 6 - _columns(line)), attr)
                if len(options) > visible:
                    panel.addstr(height - 5, 3, f"Choice {current + 1} of {len(options)}", curses.A_DIM)
                key = self._key(screen, panel)
                if key == curses.KEY_UP:
                    current = (current - 1) % len(options)
                elif key == curses.KEY_DOWN:
                    current = (current + 1) % len(options)
                elif key == " " and checked is not None:
                    selected.symmetric_difference_update({current})
                elif key in ("\n", "\r", curses.KEY_ENTER):
                    return current if checked is None else selected
        return self._run(draw)

    def text(self, step, title, default="", *, detail=""):
        def draw(screen):
            with suppress(curses.error):
                curses.curs_set(1)
            value = default
            cursor = len(value)
            while True:
                frame = self._frame(screen, step, title, "Enter  Continue   Ctrl+U  Clear   Esc  Cancel", 16)
                if frame is None:
                    return None
                panel, height, width = frame
                field_width = width - 8
                start = 0
                caret = _columns(value[:cursor])
                while caret >= field_width:
                    caret -= _columns(value[start])
                    start += 1
                field = _clip(value[start:], field_width)
                panel.addstr(7, 4, field + " " * (field_width - _columns(field)), curses.A_REVERSE)
                detail_lines = wrap(detail, width - 6, max_lines=min(2, height - 13), placeholder="…")
                for row, line in enumerate(detail_lines, start=9):
                    panel.addstr(row, 3, _clip(line, width - 6), curses.A_DIM)
                panel.move(7, 4 + caret)
                key = self._key(screen, panel)
                if key in ("\n", "\r", curses.KEY_ENTER):
                    return value.strip()
                if key == curses.KEY_LEFT:
                    cursor = max(0, cursor - 1)
                elif key == curses.KEY_RIGHT:
                    cursor = min(len(value), cursor + 1)
                elif key in (curses.KEY_HOME, "\x01"):
                    cursor = 0
                elif key in (curses.KEY_END, "\x05"):
                    cursor = len(value)
                elif key in (curses.KEY_BACKSPACE, "\x7f", "\b") and cursor:
                    value = value[:cursor - 1] + value[cursor:]
                    cursor -= 1
                elif key == curses.KEY_DC:
                    value = value[:cursor] + value[cursor + 1:]
                elif key == "\x15":
                    value, cursor = "", 0
                elif isinstance(key, str) and key.isprintable():
                    value = value[:cursor] + key + value[cursor:]
                    cursor += 1
        return self._run(draw)
