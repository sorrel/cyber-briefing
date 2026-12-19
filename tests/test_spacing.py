"""
Tests for the blank line before and after everything a command prints.

Streams are StringIOs pretending to be terminals; nothing leaves the test.
The same file is copied into every project under scripts/.
"""

import io
import sys

import pytest

from cyberbriefing.spacing import spaced, spaced_output


class FakeTerminal(io.StringIO):
    def isatty(self):
        return True


def _terminal(monkeypatch):
    """Make stdout and stderr one fake terminal (inside the test, after pytest's capture)."""
    out = FakeTerminal()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", out)
    return out


def _run(*lines):
    with spaced_output():
        for line in lines:
            print(line)


def test_adds_a_blank_line_before_and_after(monkeypatch):
    terminal = _terminal(monkeypatch)
    _run("Done.")
    assert terminal.getvalue() == "\nDone.\n\n"


def test_never_doubles_a_blank_line_the_command_already_prints(monkeypatch):
    terminal = _terminal(monkeypatch)
    _run("", "Header", "row", "")
    assert terminal.getvalue() == "\nHeader\nrow\n\n"


def test_keeps_blank_lines_between_sections(monkeypatch):
    terminal = _terminal(monkeypatch)
    _run("one", "", "two")
    assert terminal.getvalue() == "\none\n\ntwo\n\n"


def test_print_and_unfinished_lines_are_spaced_too(monkeypatch):
    terminal = _terminal(monkeypatch)
    with spaced_output():
        print("Working", end="")
        print("... done")
    assert terminal.getvalue() == "\nWorking... done\n\n"


def test_errors_on_stderr_count_towards_the_spacing(monkeypatch):
    terminal = _terminal(monkeypatch)
    with spaced_output():
        print("Request failed", file=sys.stderr)
        print(file=sys.stderr)
    assert terminal.getvalue() == "\nRequest failed\n\n"


def test_an_answered_prompt_ends_its_line(monkeypatch):
    terminal = _terminal(monkeypatch)
    monkeypatch.setattr(sys, "stdin", FakeTerminal("yes\n"))
    with spaced_output():
        answer = input("Go on: ")
    assert answer == "yes"
    # The terminal echoes the Enter, so only one more newline is needed
    assert terminal.getvalue() == "\nGo on: \n"


def test_piped_input_is_left_alone(monkeypatch):
    terminal = _terminal(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("a\nb\n"))
    with spaced_output():
        lines = [line.strip() for line in sys.stdin]
        print(" ".join(lines))
    assert lines == ["a", "b"]
    assert terminal.getvalue() == "\na b\n\n"


def test_leaves_piped_output_alone(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    _run("plain")
    assert out.getvalue() == "plain\n"


def _print_then_exit():
    with spaced_output():
        print("bye")
        raise SystemExit(1)


def test_restores_the_streams_after_an_exit(monkeypatch):
    terminal = _terminal(monkeypatch)
    with pytest.raises(SystemExit):
        _print_then_exit()
    assert sys.stdout is terminal
    assert terminal.getvalue() == "\nbye\n\n"


def test_the_decorator_spaces_a_whole_entry_point(monkeypatch):
    terminal = _terminal(monkeypatch)

    @spaced
    def main():
        print("hello")
        return 3

    assert main() == 3
    assert terminal.getvalue() == "\nhello\n\n"


def test_a_cleared_status_line_leaves_nothing_behind(monkeypatch):
    terminal = _terminal(monkeypatch)
    with spaced_output():
        print("Result")
        sys.stderr.write("\rChecking 1 of 3")
        sys.stderr.write("\rChecking 2 of 3")
        sys.stderr.write("\r\x1b[K")
    # Result, then the cleared line becomes the one blank line
    assert terminal.getvalue() == "\nResult\n\rChecking 1 of 3\rChecking 2 of 3\r\x1b[K\n"


def test_a_status_line_overwritten_with_spaces_counts_as_cleared(monkeypatch):
    terminal = _terminal(monkeypatch)
    with spaced_output():
        sys.stderr.write("\rWorking... 4")
        sys.stderr.write("\r" + " " * 12 + "\r")
        print("\nDone.")
    assert terminal.getvalue().endswith("\r" + " " * 12 + "\r" + "Done.\n\n")


def test_a_status_line_left_showing_still_gets_its_blank_line(monkeypatch):
    terminal = _terminal(monkeypatch)
    with spaced_output():
        sys.stderr.write("\rWorking... 4")
    assert terminal.getvalue() == "\n\rWorking... 4\n\n"


def test_colour_codes_alone_are_not_text(monkeypatch):
    terminal = _terminal(monkeypatch)
    with spaced_output():
        print("\x1b[1mHeading\x1b[0m")
        print("\x1b[0m")
        print()
    assert terminal.getvalue() == "\n\x1b[1mHeading\x1b[0m\n\x1b[0m\n"
