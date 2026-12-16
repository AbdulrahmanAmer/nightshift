"""Was the sentence said? What speech recognition heard, against the words a voice was given (T11).

Loud audio is not speech: a voice that babbles, repeats itself or says something else is loud too. The measure
is the share of words the two texts have in common, in order, over both of them, so a missing half and an
added one both cost. Speech recognition writes a word or two its own way, hence the tolerance.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

#: The share of common words a spoken sentence needs: four words in seventeen may be heard wrong.
SAID_SHARE = 0.75


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower().replace("'", "").replace("\N{RIGHT SINGLE QUOTATION MARK}", ""))


def share_said(text: str, heard: str) -> float:
    """0.0 (nothing of `text` was heard) to 1.0 (every word, in order, and no other)."""
    return round(SequenceMatcher(None, _words(text), _words(heard), autojunk=False).ratio(), 2)


def was_said(text: str, heard: str) -> bool:
    """True when `heard` is `text`, give or take what speech recognition gets wrong."""
    return bool(_words(text)) and share_said(text, heard) >= SAID_SHARE
