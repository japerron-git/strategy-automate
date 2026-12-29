"""Console output that survives any code page.

`safe()` is for every command: a character that the output's encoding lacks is written as its ASCII stand-in. Python writes
to a Windows console as Unicode, but captured output (an AI tool, a pipe, `> file`) gets the old code page, and printing an
arrow or a check mark there ended the command with a UnicodeEncodeError, even after a change had been made (2026-12-28).

`enable()` is for commands run from a generated PowerShell script.

Windows PowerShell 5.1 shows a native command's stderr as a red NativeCommandError, and decodes its output with
the console code page whatever the script sets: a check mark written by Python came out as "\\u2713" and an
ellipsis as "à" in a phase log (2026-11-15). When MOSAIC_PLAIN_OUTPUT=1 (the generated scripts set it), stderr
is merged into stdout and every character outside ASCII is written as an ASCII stand-in, so the console and
the log read the same on any code page. When the variable is not set, it does what `safe()` does.
"""
from __future__ import annotations

import codecs
import io
import os
import sys

ENV = "MOSAIC_PLAIN_OUTPUT"
_ASCII = str.maketrans({"✓": "OK", "✔": "OK", "✗": "X", "✘": "X", "→": "->", "←": "<-", "↳": "->",
                        "…": "...", "—": "-", "–": "-", "≥": ">=", "≤": "<=", "≠": "!=", "×": "x",
                        "‘": "'", "’": "'", "“": '"', "”": '"', "•": "*", "·": "-", "⚠": "!", " ": " "})


def ascii_text(text: str) -> str:
    """Text with the usual symbols spelled in ASCII and anything else as \\uXXXX."""
    return text.translate(_ASCII).encode("ascii", "backslashreplace").decode("ascii")


class _PlainStream(io.TextIOBase):
    def __init__(self, target):
        self._target = target

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        self._target.write(ascii_text(s))
        if "\n" in s:
            self._target.flush()
        return len(s)

    def flush(self) -> None:
        self._target.flush()


def _stand_in(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeEncodeError):
        raise error
    return ascii_text(error.object[error.start:error.end]), error.end


def safe() -> None:
    """Never let a character the output can't show end the command. A UTF-8 output is written as before."""
    codecs.register_error("ascii-stand-in", _stand_in)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="ascii-stand-in")   # type: ignore[union-attr]
        except (AttributeError, ValueError):              # not a text file: a test's StringIO, a closed stream
            pass


def enable(environ=os.environ) -> bool:
    """Merge stderr into stdout and write ASCII only, when the generated script asked for it."""
    if environ.get(ENV) != "1" or isinstance(sys.stdout, _PlainStream):
        safe()
        return False
    sys.stdout = _PlainStream(sys.stdout)
    sys.stderr = sys.stdout
    return True
