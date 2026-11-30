"""Text helpers for Vietnamese trading chat."""
from __future__ import annotations

import re
import unicodedata

# A price-like number: 90, 62.6, 50,5 (decimal comma), 7,234.0, 135,000
NUM = r"\d+(?:[.,]\d+)*"


def normalize(text: str) -> str:
    """Lowercase, strip Vietnamese diacritics (đ -> d), collapse spaces.

    "STL dưới 89" -> "stl duoi 89", "Nhỏ" -> "nho", "nửa" -> "nua".
    """
    t = text.replace("đ", "d").replace("Đ", "D")
    t = unicodedata.normalize("NFD", t)
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Mn")
    t = t.lower()
    t = re.sub(r"[ \t ]+", " ", t)
    return t


def parse_number(raw: str) -> float | None:
    """Parse a number written the way people type it in chat.

    "7,234.0" -> 7234.0, "135,000" -> 135000, "50,5" -> 50.5, "620+" -> 620.
    """
    s = raw.strip().rstrip("$+ ").strip()
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(",", "")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        if len(tail) == 3:
            s = s.replace(",", "")  # thousands separator
        else:
            s = head.replace(",", "") + "." + tail  # decimal comma
    try:
        return float(s)
    except ValueError:
        return None
