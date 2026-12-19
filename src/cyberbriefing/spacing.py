"""
A blank line before and after everything a command prints in the terminal.

Commands differ in whether they start or end with a blank line of their own,
so rather than each one adding its own, the entry point wraps the whole run.
The wrapper counts the newlines at the end of everything written so far, on
stdout and stderr together, and never lets two blank lines run together. So a
command that already starts or ends with a blank line doesn't get a second.
Help, usage errors and tracebacks are inside the wrapper too.

It only applies in a terminal: piped output, --json, scheduled runs' logs and
tab completion are left exactly as they were.

The same module is copied into every project under scripts/; keep the copies
identical.
"""

import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any

# Control sequences (colour, erase-line and the like) take no columns
_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ERASE_LINE = re.compile(r"\x1b\[[02]?K")


def _visible(text: str) -> bool:
    return bool(_ESCAPE.sub("", text).strip())


class _Spacing:
    """How many newlines end the output so far; 2 means a blank line.

    A status line drawn with a carriage return and then cleared (by an
    erase-line code, or by overwriting it with spaces) leaves nothing behind,
    so it doesn't count as text.
    """

    def __init__(self) -> None:
        self.ended = 0  # newlines ending the output before the current line
        self.dirty = False  # whether the current line shows anything

    @property
    def newlines(self) -> int:
        return 0 if self.dirty else self.ended

    @newlines.setter
    def newlines(self, value: int) -> None:
        self.ended, self.dirty = value, False

    def _line(self, segment: str) -> None:
        """Note what a piece of the current line leaves on screen."""
        if "\r" not in segment:
            self.dirty = self.dirty or _visible(segment)
            return
        *earlier, last = segment.split("\r")
        if _ERASE_LINE.search(last):
            self.dirty = _visible(last)
        elif last:
            self.dirty = self.dirty or _visible(last)
        elif earlier and earlier[-1] and not earlier[-1].strip(" "):
            self.dirty = False  # overwritten with spaces, back at the start

    def trim(self, text: str) -> str:
        """Drop any leading newlines that would make a second blank line."""
        body = text.lstrip("\n")
        kept = min(len(text) - len(body), max(0, 2 - self.newlines))
        out = "\n" * kept + body
        *ended_lines, current = out.split("\n")
        for line in ended_lines:
            self._line(line)
            self.ended = 1 if self.dirty else self.ended + 1
            self.dirty = False
        self._line(current)
        return out


class _SpacedOutput:
    """A text stream that writes through `_Spacing`; anything else passes through."""

    def __init__(self, stream: Any, spacing: _Spacing) -> None:
        self._stream = stream
        self._spacing = spacing

    def write(self, text: Any) -> int:
        if isinstance(text, str):
            self._stream.write(self._spacing.trim(text))
            return len(text)
        return self._stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _SpacedInput:
    """stdin, noting that the Enter after an answer to a prompt ends a line."""

    def __init__(self, stream: Any, spacing: _Spacing) -> None:
        self._stream = stream
        self._spacing = spacing

    def readline(self, *args: Any) -> str:
        line = self._stream.readline(*args)
        self._spacing.newlines = 1
        return line

    def __iter__(self) -> Iterator[str]:
        return iter(self._stream)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _is_terminal(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


@contextmanager
def spaced_output() -> Iterator[None]:
    """Put a blank line before and after everything written inside the block."""
    if not _is_terminal(sys.stdout):
        yield
        return

    spacing = _Spacing()
    saved = sys.stdout, sys.stderr, sys.stdin
    sys.stdout = _SpacedOutput(saved[0], spacing)
    if _is_terminal(saved[1]):
        sys.stderr = _SpacedOutput(saved[1], spacing)
    if _is_terminal(saved[2]):
        sys.stdin = _SpacedInput(saved[2], spacing)
    # The shell prompt's line has ended, so one newline here makes the blank line
    spacing.newlines = 1
    sys.stdout.write("\n")
    try:
        yield
    finally:
        sys.stdout.write("\n" * max(0, 2 - spacing.newlines))
        sys.stdout.flush()
        sys.stdout, sys.stderr, sys.stdin = saved


def spaced(function: Any) -> Any:
    """Decorate an entry point so everything it prints is spaced."""

    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with spaced_output():
            return function(*args, **kwargs)

    return wrapper
