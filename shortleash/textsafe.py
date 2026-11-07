"""Make text from an untrusted source safe to show on a terminal.

A tool name, a model name or an error message comes from the agent. Printed
raw, an escape sequence in it can retitle the window, clear the screen or
(on some terminals) move the cursor over the line above, and a bidi control
(U+202E and friends) can make ``Bash`` display as something else. ``safe``
turns every control, format and line/paragraph separator character into a
visible ``\\xNN`` / ``\\uNNNN`` escape. Newline and tab are kept only when
``keep_newlines`` is set (for text we compose ourselves).
"""

from __future__ import annotations

import codecs
import unicodedata


def _bad(ch: str, keep: bool) -> bool:
    if keep and ch in "\n\t":
        return False
    if ch == "\x7f":
        return True
    cat = unicodedata.category(ch)
    # Cc control (incl. ESC, C1 CSI), Cf format (bidi, zero width, BOM),
    # Zl / Zp line and paragraph separators, Cs lone surrogates, Co, Cn.
    return cat in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn")


def safe(text, keep_newlines: bool = False) -> str:
    text = text if isinstance(text, str) else str(text)
    out = []
    for ch in text:
        if _bad(ch, keep_newlines):
            o = ord(ch)
            out.append(f"\\x{o:02x}" if o < 0x100 else
                       f"\\u{o:04x}" if o < 0x10000 else f"\\U{o:08x}")
        else:
            out.append(ch)
    return "".join(out)


# What our own decoration becomes on a console that cannot show it (a Windows
# cp1252 pipe, an ASCII locale). Anything else unencodable becomes "?".
_ASCII_LOOKALIKES = {
    "\u2500": "-", "\u2501": "-", "\u2014": "-", "\u2013": "-",
    "\u2713": "ok", "\u2717": "x", "\u2192": "->", "\u2026": "...",
    "\u00b7": ".", "\u00d7": "x", "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"', "\u2265": ">=", "\u2264": "<=",
}


def _console_fallback(exc):
    if not isinstance(exc, UnicodeEncodeError):
        raise exc
    chunk = exc.object[exc.start:exc.end]
    return "".join(_ASCII_LOOKALIKES.get(ch, "?") for ch in chunk), exc.end


codecs.register_error("shortleash-console", _console_fallback)


def harden_stream(stream, own_symbols: bool = False) -> bool:
    """Make `stream` print an ASCII lookalike (or ``?``) for a character its
    encoding lacks, instead of raising or printing ``\\u2713``. Only a stream
    that really cannot show our own symbols is touched. A lenient handler the
    user chose is kept, except ``backslashreplace`` on a stream we print our
    own decoration to (``own_symbols``: stderr, where it is only the default).
    True if changed."""
    reconfigure = getattr(stream, "reconfigure", None)
    encoding = getattr(stream, "encoding", None)
    if reconfigure is None or not encoding:
        return False
    errors = getattr(stream, "errors", None)
    if errors not in ("strict", "surrogateescape") and not (
            own_symbols and errors == "backslashreplace"):
        return False
    try:
        "\u2713\u2500".encode(encoding)
        return False
    except UnicodeEncodeError:
        pass
    except LookupError:
        return False
    try:
        reconfigure(errors="shortleash-console")
    except (OSError, ValueError):
        return False
    return True
