"""How well a stock clip fits what the narration says at that point (03-03, 08b-05).

Footage used to be matched to the story by the order of a site's answer alone. The fit of a candidate is now
the overlap of the beat's words with the clip's tags and title, and, when the text embedding service answers,
the closeness of the two texts in embedding space. No picture is looked at: the site's own words about the
clip are the evidence. The vector of a downloaded clip's words is kept in the `clips` table (`embedding`), so
a clip the cache holds is matched against a new beat without asking the site or the service again.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from ns_common.db import Db
from ns_common.embed_client import Embed, cosine, from_blob, to_blob
from ns_common.logging import NsLogger

if TYPE_CHECKING:
    from ns_studio.media.clip_sources import ClipCandidate
    from ns_studio.media.transcribe import Word

_FILLER = frozenset({"the", "and", "with", "from", "into", "over", "under", "for", "that", "this", "a", "an",
                     "of", "in", "on", "at", "to", "is", "it", "its", "my", "me", "i", "you", "was", "were"})
#: Cosines below `COS_LOW` count as no match and above `COS_HIGH` as a full one. Short stock tags against a
#: short phrase sit between 0.3 and 0.8 on the studio's embedding model (unverified on the real model: this
#: was set from the fake's range and a small model's usual spread; the scale only decides how much the
#: embedding weighs against a clip's size).
COS_LOW, COS_HIGH = 0.3, 0.8
Key = tuple[str, str]


def words_of(text: str) -> set[str]:
    """The content words of a text, lowercased and without a plural s (words under 3 letters are dropped)."""
    out: set[str] = set()
    for w in re.findall(r"[^\W_]+", text.lower()):
        if len(w) < 3 or w in _FILLER:
            continue
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")) else w)
    return out


#: Words that say nothing about a picture, left out when keywords are taken from the narration.
_COMMON = frozenset({
    "have", "were", "they", "their", "there", "what", "when", "then", "them", "would", "could", "about",
    "never", "again", "just", "said", "like", "know", "back", "some", "even", "only", "nobody",
    "something", "nothing", "because", "after", "before", "been", "being", "than", "your", "will",
    "didn", "wasn", "don", "heard", "felt", "went", "came", "made", "make",
})


def narration_keywords(words: Sequence[Word], n: int = 3) -> list[str]:
    """The `n` most often said picture words of the narration (4 letters or more), in order of first use."""
    seen: dict[str, int] = {}
    for w in words:
        if w.sentence_idx < 0:  # the hook and the closing line are not the part's story
            continue
        for t in re.findall(r"[^\W\d_]+", w.w.lower()):
            if len(t) >= 4 and t not in _FILLER and t not in _COMMON:
                seen[t] = seen.get(t, 0) + 1
    order = sorted(seen, key=lambda t: -seen[t])  # stable: first use breaks a tie
    return order[:n]


def clip_text(c: ClipCandidate) -> str:
    """What the site says the clip shows: its tags, else its title."""
    return ", ".join(c.tags) if c.tags else c.title


def beat_text(beat: dict[str, Any], words: Sequence[Word]) -> str:
    """The beat's search words and what the narrator says in its sentences (`sentence_start`..`_end`)."""
    first, last = int(beat.get("sentence_start", 0)), int(beat.get("sentence_end", 0))
    said = " ".join(w.w for w in words if first <= w.sentence_idx <= last)
    return f"{' '.join(map(str, beat.get('keywords', [])))}. {said}".strip()


def lexical_fit(query: set[str], c: ClipCandidate) -> float:
    """0..1: the share of the beat's words (at most 3 count in full) that the clip's tags or title carry."""
    if not query:
        return 0.0
    have = words_of(f"{clip_text(c)} {c.title}")
    return min(1.0, len(query & have) / min(len(query), 3))


class FitScorer:
    """Scores candidates against a beat; keeps vectors across beats and writes them to the cache's table."""

    def __init__(
        self,
        embed: Embed | None,
        db: Db | None = None,
        log: NsLogger | None = None,
        vectors: dict[Key, list[float]] | None = None,
    ) -> None:
        self.embed = embed
        self.db = db
        self.log = log
        #: Vectors of clip texts by (source, clip id); `ClipCache.record` stores the ones it downloads (pass
        #: the cache's own dict as `vectors` so it sees them).
        self.vectors: dict[Key, list[float]] = {} if vectors is None else vectors
        self._said = False
        self._query: dict[str, list[float]] = {}

    @property
    def semantic(self) -> bool:
        """True while the embedding service is in use (it is dropped for the job after its first failure)."""
        return self.embed is not None

    def _off(self, why: Exception) -> None:
        self.embed = None
        if self.log and not self._said:
            self._said = True
            self.log.warn("clip_fit_words_only", f"the text embedding service did not answer ({why}); "
                          "footage is matched by the overlap of words", code=getattr(why, "code", None))

    def _embed(self, texts: list[str]) -> list[list[float]] | None:
        if self.embed is None or not texts:
            return None
        try:
            return self.embed.embed(texts)
        except Exception as e:  # noqa: BLE001 - a service that is down must not end a video
            self._off(e)
            return None

    def prepare(self, cands: Sequence[ClipCandidate]) -> None:
        """Get the vectors of candidates not known yet: from the cache's table, else from the service."""
        if self.embed is None:
            return
        todo: list[ClipCandidate] = []
        for c in cands:
            key = (c.source, c.id)
            if key in self.vectors:
                continue
            stored = self._stored(key)
            if stored is not None:
                self.vectors[key] = stored
            elif clip_text(c):
                todo.append(c)
        for i in range(0, len(todo), 64):
            chunk = todo[i:i + 64]
            vecs = self._embed([clip_text(c) for c in chunk])
            if vecs is None:
                return
            for c, v in zip(chunk, vecs, strict=True):
                self.vectors[(c.source, c.id)] = v
                self._store(c, v)

    def _stored(self, key: Key) -> list[float] | None:
        if self.db is None:
            return None
        row = self.db.one("select embedding from clips where source=? and clip_id=?", key)
        return from_blob(row["embedding"]) if row is not None and row["embedding"] else None

    def _store(self, c: ClipCandidate, vec: list[float]) -> None:
        if self.db is not None:  # a row of the cache only: a candidate not downloaded has none
            self.db.execute("update clips set embedding=? where source=? and clip_id=?",
                            (to_blob(vec), c.source, c.id))

    def for_beat(self, beat: dict[str, Any], words: Sequence[Word] = ()) -> Callable[[ClipCandidate], float]:
        """A function giving the fit (0..1) of a candidate to this beat."""
        query = set()
        for k in beat.get("keywords", []):
            query |= words_of(str(k))
        text = beat_text(beat, words)
        qvec: list[float] | None = None
        if self.embed is not None and text not in self._query:
            got = self._embed([text])
            if got:
                self._query[text] = got[0]
        qvec = self._query.get(text)

        def fit(c: ClipCandidate) -> float:
            lex = lexical_fit(query, c)
            vec = self.vectors.get((c.source, c.id))
            if qvec is None or vec is None or len(vec) != len(qvec):
                return lex
            sem = max(0.0, min(1.0, (cosine(qvec, vec) - COS_LOW) / (COS_HIGH - COS_LOW)))
            return 0.5 * lex + 0.5 * sem

        return fit
