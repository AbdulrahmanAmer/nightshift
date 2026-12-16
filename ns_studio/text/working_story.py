"""The working file of a text that is being written (T06B): numbered scenes that are held, measured and
changed one at a time.

A model asked to retype a whole story "20 words shorter" cannot count and loses good lines on the way. Here
code holds the scenes and counts the words, picks the scene that is furthest from its share, and the model
rewrites only that one; code swaps it in when it brings the text closer to its length and keeps the version
it replaces. The file is saved after every change, so a stopped job goes on from what it had.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ns_common.atomic import write_text_atomic
from ns_common.textstats import split_sentences, word_count
from ns_studio.context import JobContext
from ns_studio.text.budget import Budget
from ns_studio.text.prompts import call_text

#: Scenes of a text whose plan names no beats.
DEFAULT_SCENES = 5
#: A scene shorter than this says nothing by itself: such texts are held in fewer scenes.
MIN_SCENE_WORDS = 15
#: The least a scene is cut to in one edit, as a share of its words: more than this loses its event.
MAX_CUT = 0.75
#: Edits beyond one per scene before a text that will not fit is given back as it is.
SPARE_EDITS = 3
_MARKER = re.compile(r"^\s*\[(?:SCENE TO EDIT|END OF SCENE)\]\s*$", re.M)


@dataclass
class Scene:
    """One scene: its text, what separates it from the scene before, and the versions it replaced."""

    text: str
    sep: str = "\n\n"
    older: list[str] = field(default_factory=list)

    @property
    def words(self) -> int:
        """Words of the scene now."""
        return word_count(self.text)


def split_scenes(text: str, count: int) -> list[Scene]:
    """`text` in at most `count` scenes of about equal length, cut between sentences. Joined again they are
    the same sentences in the same paragraphs."""
    total = word_count(text)
    count = max(1, min(count, total // MIN_SCENE_WORDS))
    out: list[Scene] = []
    at, seen = -1, 0
    for para in re.split(r"\n\s*\n", text.strip()):
        for i, sentence in enumerate(split_sentences(para)):
            where = min(count - 1, seen * count // max(1, total))
            sep = "\n\n" if i == 0 else " "
            if where != at:
                out.append(Scene(sentence, sep))
                at = where
            else:
                out[-1].text += sep + sentence
            seen += word_count(sentence)
    return out


class WorkingStory:
    """The scenes of one text, saved at `path` (None: in memory only)."""

    def __init__(self, scenes: list[Scene], path: Path | None = None) -> None:
        self.scenes = scenes
        self.path = path

    @classmethod
    def load(cls, path: Path) -> WorkingStory | None:
        """The saved file, or None when there is none or it cannot be read."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls([Scene(**s) for s in data["scenes"]], path)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    @classmethod
    def hold(cls, text: str, count: int, path: Path | None = None) -> WorkingStory:
        """`text` in scenes; the saved file goes on with its older versions when it holds the same text."""
        saved = cls.load(path) if path else None
        if saved is not None and saved.text == cls(split_scenes(text, count)).text:
            return saved
        return cls(split_scenes(text, count), path)

    @property
    def text(self) -> str:
        """The whole text."""
        return "".join((s.sep if i else "") + s.text for i, s in enumerate(self.scenes))

    @property
    def words(self) -> int:
        """Words of the whole text."""
        return word_count(self.text)

    def replace(self, i: int, text: str) -> None:
        """Put `text` in place of scene `i`, keep the old version, save."""
        scene = self.scenes[i]
        scene.older.append(scene.text)
        scene.text = text
        self.save()

    def save(self) -> None:
        """Write the file (atomic); nothing for a text held in memory only."""
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(
                self.path,
                json.dumps({"words": self.words, "scenes": [asdict(s) for s in self.scenes]},
                           ensure_ascii=False, indent=1) + "\n",
            )  # fmt: skip


def next_edit(story: WorkingStory, goal: int, failed: set[int]) -> tuple[int, int] | None:
    """(scene, words it should have) of the edit that helps most, or None when every scene was tried in vain.

    The scene is the one furthest from an equal share of `goal` on the side that is wrong. It takes the whole
    difference when that is sane, else as much as one scene can take."""
    gap = goal - story.words
    share = goal / len(story.scenes)
    open_ = [i for i in range(len(story.scenes)) if i not in failed]
    if not open_ or gap == 0:
        return None
    if gap > 0:
        i = min(open_, key=lambda j: story.scenes[j].words)
        now = story.scenes[i].words
        want = min(now + gap, max(round(share * 1.5), now + 40))
    else:
        i = max(open_, key=lambda j: story.scenes[j].words)
        now = story.scenes[i].words
        want = max(now + gap, round(now * (1 - MAX_CUT)), 8)
    return (i, want) if want != now else None


def fit_length(ctx: JobContext, story: WorkingStory, budget: Budget, beats: list[str]) -> int:
    """Edit scenes of `story` until it is inside the window of `budget`; returns how many edits were asked.

    An edit that does not bring the text closer is dropped and its scene left alone until another one has
    changed. The text may still be outside its window at the end: the caller decides what that means."""
    failed: set[int] = set()
    edits = 0
    story.save()
    for _ in range(len(story.scenes) + SPARE_EDITS):
        if budget.min_words <= story.words <= budget.max_words:
            break
        pick = next_edit(story, budget.words, failed)
        if pick is None:
            break
        i, want = pick
        now = story.scenes[i].words
        new = call_text(
            ctx, "scene_edit", scenes=[s.text for s in story.scenes], edit=i, beats=beats, words_now=now,
            words_want=want, last=i == len(story.scenes) - 1,
        )  # fmt: skip
        new = _MARKER.sub("", new).strip()
        edits += 1
        gap = budget.words - story.words
        if new and abs(gap + now - word_count(new)) < abs(gap):
            story.replace(i, new)
            failed.clear()
        else:
            failed.add(i)
    return edits
