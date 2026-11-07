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
