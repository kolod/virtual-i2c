"""HD44780 character generator ROMs mapped to Unicode.

Every entry is a single, single-column character so text output stays aligned.
A few glyphs have no exact Unicode equivalent; the closest narrow character is
used. Codes 0x00-0x0F address CGRAM (custom characters); they are handled by
the device, not by these tables.
"""

from __future__ import annotations

BLANK = " "


def _ascii() -> dict[int, str]:
    return {c: chr(c) for c in range(0x20, 0x80)}


def _a00() -> dict[int, str]:
    """HD44780UA00 — Japanese standard font (most common LCD1602/2004 modules)."""
    m = {c: BLANK for c in range(0x10, 0x100)}
    m.update(_ascii())
    m[0x5C] = "¥"
    m[0x7E] = "→"
    m[0x7F] = "←"
    # 0xA1-0xDF: JIS X 0201 katakana == Unicode halfwidth forms U+FF61-U+FF9F
    for c in range(0xA1, 0xE0):
        m[c] = chr(0xFF61 + c - 0xA1)
    m[0xDF] = "°"  # handakuten; universally used as the degree sign
    hi = "αäβεμσρg√¹jˣ¢£ñöpqθ∞ΩüΣπxyｾﾏ¥÷ █"
    for i, ch in enumerate(hi):
        m[0xE0 + i] = ch
    return m


def _a02() -> dict[int, str]:
    """HD44780UA02 — European font (Latin-1 + Cyrillic + Greek + symbols)."""
    m = {c: BLANK for c in range(0x10, 0x100)}
    for i, ch in enumerate("▶◀“”↟↡●↵↑↓→←≤≥▲▼"):
        m[0x10 + i] = ch
    m.update(_ascii())
    m[0x7F] = "⌂"
    for i, ch in enumerate("БДЖЗИЙЛПУЦЧШЩЪЫЭ"):
        m[0x80 + i] = ch
    for i, ch in enumerate("α♪ΓπΣσ♬τ♫ΘΩδ∞♥ε∩"):
        m[0x90 + i] = ch
    m[0xA0] = BLANK
    for c in range(0xA1, 0x100):
        m[c] = chr(c)  # ISO-8859-1
    return m


def _ascii_only() -> dict[int, str]:
    """Plain ASCII; everything else shows as '?'. Handy for tests."""
    m = {c: "?" for c in range(0x10, 0x100)}
    m.update(_ascii())
    return m


CHARMAPS: dict[str, dict[int, str]] = {
    "A00": _a00(),
    "A02": _a02(),
    "ASCII": _ascii_only(),
}


def get(name: str) -> dict[int, str]:
    try:
        return dict(CHARMAPS[name.upper()])
    except KeyError:
        raise ValueError(f"unknown charmap {name!r}; expected one of {', '.join(CHARMAPS)}") from None
