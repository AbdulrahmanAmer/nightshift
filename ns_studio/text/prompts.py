"""Prompt loader, JSON schemas for LLM answers and the `call_json` / `call_text` helpers (component C5)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import jinja2
import yaml
from pydantic import BaseModel, ValidationError

from ns_common.errors import NsError
from ns_common.models import Idea, PolicyCheckResult, Seo, VisualBeat
from ns_common.paths import Paths, contracts_dir, repo_root
from ns_studio.context import JobContext
from ns_studio.text.exemplars import load_exemplars
from ns_studio.text.llm_retry import retry_once
from ns_studio.text.story_profile import NORMAL, profile_of

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
FIXTURES = repo_root() / "tests" / "fixtures" / "llm"
_ENV = jinja2.Environment(
    undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True, autoescape=False
)


@lru_cache(maxsize=1)
def _labels() -> dict[str, str]:
    return yaml.safe_load((PROMPTS_DIR.parent / "presets" / "story_labels.yaml").read_text(encoding="utf-8"))


def label_meaning(label: str) -> str:
    """A pool label as the model reads it: "slow burn (small wrong details pile up...)" (08b-04)."""
    words = str(label).replace("_", " ")
    said = _labels().get(str(label))
    return f"{words} ({said})" if said else words


_ENV.globals["meaning"] = label_meaning
# The thresholds a prompt names (reading grade, beats per chapter) come from the job's story profile
# (`_common_vars`); a caller that renders a prompt without one says what the prompts always said.
_ENV.globals["story_profile"] = NORMAL


def _arr(item: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"type": "array", "items": item, **extra}


RUBRIC_KEYS = ("hook", "clarity", "pacing", "payoff", "cliffhangers", "originality", "voice_fit")
SCORES: dict[str, Any] = {
    "type": "object",
    "properties": {k: {"type": "number", "minimum": 1, "maximum": 10} for k in RUBRIC_KEYS},
    "required": list(RUBRIC_KEYS),
}

# What `policy_check.md` asks beyond the shared `PolicyCheckResult` (which lives in ns_common and is
# shared with contracts/): how dark the story is and whether its setting is a real place. Studio-side keys.
POLICY_STUDIO_KEYS = ("intensity", "real_setting")


def _policy_check_schema() -> dict[str, Any]:
    schema = PolicyCheckResult.model_json_schema()
    schema["properties"]["intensity"] = {"type": "string", "enum": ["low", "medium", "high"]}
    schema["properties"]["real_setting"] = {"anyOf": [{"type": "boolean"}, {"type": "null"}]}
    schema["required"] = [*schema.get("required", []), *POLICY_STUDIO_KEYS]
    return schema


PROMPT_SCHEMAS: dict[str, dict[str, Any]] = {
    "ideas": {
        "type": "object",
        "properties": {"ideas": _arr(Idea.model_json_schema(), minItems=1)},
        "required": ["ideas"],
    },
    "story_plan": {
        "type": "object",
        "properties": {
            "beats": _arr(
                {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "summary": {"type": "string"}},
                    "required": ["name", "summary"],
                },
                minItems=3,
            ),
            "part_breaks": _arr({"type": "integer"}),
            "ending_line_idea": {"type": "string"},
        },
        "required": ["beats", "part_breaks", "ending_line_idea"],
    },
    "critic": {
        "type": "object",
        "properties": {"scores": SCORES, "fixes": _arr({"type": "string"}), "verdict": {"type": "string"}},
        "required": ["scores", "fixes"],
    },
    # What the model is asked for: the code works out the number, hook, word count and seconds of each part
    # itself (`SplitStage`), so it is not asked for them (08b-08). `cliffhanger` is read by the voice stage.
    "split": {
        "type": "object",
        "properties": {
            "parts": _arr(
                {
                    "type": "object",
                    "properties": {"text": {"type": "string"}, "cliffhanger": {"type": "boolean"}},
                    "required": ["text", "cliffhanger"],
                },
                minItems=1,
            )
        },
        "required": ["parts"],
    },
    "hook": {
        "type": "object",
        "properties": {
            "hooks": _arr({"type": "string"}, minItems=5, maxItems=5),
            "closing_line": {"type": "string"},
        },
        "required": ["hooks", "closing_line"],
    },
    "judge": {
        "type": "object",
        "properties": {"index": {"type": "integer", "minimum": 0}, "reason": {"type": "string"}},
        "required": ["index", "reason"],
    },
    "seo": Seo.model_json_schema(),
    "visual_plan": {
        "type": "object",
        "properties": {"beats": _arr(VisualBeat.model_json_schema(), minItems=1)},
        "required": ["beats"],
    },
}


_STR = {"type": "string"}
MAX_WINDOW_CLIPS = 10  # the most moments asked of one transcript window

# One moment of a clip_select answer. Short on purpose: ten of them come out of one window, and everything the
# code or a later call per clip can find out (framing, the spoken text) is not asked here (02-03).
_SCORE = {"type": "number", "minimum": 0, "maximum": 1}
_CLIP_ITEM: dict[str, Any] = {
    "type": "object",
    "properties": {
        "start_s": {"type": "number", "minimum": 0},
        "end_s": {"type": "number", "minimum": 0},
        "title": {**_STR, "maxLength": 100},
        "why": {**_STR, "maxLength": 200},
        "score": _SCORE,
        "keywords": _arr(_STR, maxItems=6),
        "caption_style": _STR,
        "emphasis": _arr(_STR, maxItems=3),
    },
    "required": ["start_s", "end_s", "title", "why", "score"],
}
_INT = {"type": "integer"}
_SEO_PROPS = Seo.model_json_schema()["properties"]
# clip_seo: the metadata, and the clip's words as a reader expects them (spec 17.2).
_CLIP_SEO = Seo.model_json_schema()
_CLIP_SEO["properties"] = {**_SEO_PROPS, "caption_text": _STR}
_SEO_TITLES = Seo.model_json_schema()
_SEO_TITLES["properties"] = {**_SEO_PROPS, "titles": _arr(_STR, minItems=1, maxItems=8)}

PROMPT_SCHEMAS.update(
    {
        "seo_titles": _SEO_TITLES,
        "clip_seo": _CLIP_SEO,
        "long_plan": {
            "type": "object",
            "properties": {
                "working_title": _STR,
                # (before the chapters: the model answers in this order, and the chapters use it. Spelled out:
                # the references of `StoryBible`'s own schema would point outside of it here)
                "bible": {
                    "type": "object",
                    "properties": {
                        "cast": _arr(
                            {
                                "type": "object",
                                "properties": {"name": _STR, "who": _STR, "wants": _STR},
                                "required": ["name", "who", "wants"],
                            },
                            minItems=1,
                            maxItems=6,
                        ),
                        "places": _arr(_STR, minItems=1, maxItems=6),
                        "rules": _arr(_STR, maxItems=6),
                        "plants": _arr(
                            {
                                "type": "object",
                                "properties": {
                                    "what": _STR,
                                    "planted_in": {"type": "integer", "minimum": 1},
                                    "pays_off_in": {"type": "integer", "minimum": 1},
                                },
                                "required": ["what", "planted_in", "pays_off_in"],
                            },
                            maxItems=6,
                        ),
                    },
                    "required": ["cast", "places", "rules", "plants"],
                },
                "chapters": _arr(
                    {
                        "type": "object",
                        "properties": {
                            "n": _INT,
                            "title": _STR,
                            "beats": _arr(_STR, minItems=1),
                            "when": _STR,
                            "turn": _STR,
                            "cliff": _STR,
                            "word_budget": _INT,
                        },
                        "required": ["title", "when", "beats", "turn", "cliff"],
                    },
                    minItems=5,
                    maxItems=7,
                ),
            },
            "required": ["working_title", "bible", "chapters"],
        },
        "plan_review": {
            "type": "object",
            "properties": {
                "problems": _arr(
                    {
                        "type": "object",
                        "properties": {"chapter": _INT, "problem": _STR, "fix": _STR},
                        "required": ["chapter", "problem", "fix"],
                    },
                    maxItems=6,
                ),
            },
            "required": ["problems"],
        },
        "chapter_draft": {
            "type": "object",
            "properties": {"text": _STR, "summary": _STR},
            "required": ["text", "summary"],
        },
        "continuity": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "issues": _arr(
                    {
                        "type": "object",
                        "properties": {"chapter": _INT, "problem": _STR, "fix": _STR},
                        "required": ["chapter", "problem", "fix"],
                    }
                ),
            },
            "required": ["ok", "issues"],
        },
        "long_seo": {
            "type": "object",
            "properties": {
                "titles": _arr(_STR, minItems=5, maxItems=5),
                "description": _STR,
                "tags": _arr(_STR, minItems=1),
                "hashtags": _arr(_STR),
                "keywords": _arr(_STR),
                "chapter_titles": _arr(
                    {
                        "type": "object",
                        "properties": {"n": _INT, "title": _STR},
                        "required": ["n", "title"],
                    },
                    minItems=1,
                ),
            },
            "required": ["titles", "description", "tags", "hashtags", "chapter_titles"],
        },
        "shorts_select": {
            "type": "object",
            "properties": {
                "moments": _arr(
                    {
                        "type": "object",
                        "properties": {
                            "chapter": _INT,
                            "sentence_start": {"type": "integer", "minimum": 0},
                            "sentence_end": {"type": "integer", "minimum": 0},
                            "length_bucket": _INT,
                            "why_standalone": _STR,
                        },
                        "required": ["chapter", "sentence_start", "sentence_end", "why_standalone"],
                    },
                    minItems=1,
                )
            },
            "required": ["moments"],
        },
        "short_hook": {
            "type": "object",
            "properties": {"hooks": _arr(_STR, minItems=5, maxItems=5), "closing_line": _STR},
            "required": ["hooks", "closing_line"],
        },
        "policy_check": _policy_check_schema(),
        "clip_judge": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "score": {"type": "number", "minimum": 0, "maximum": 10},
                "reasons": _arr({**_STR, "maxLength": 200}, maxItems=6),
            },
            "required": ["ok", "score", "reasons"],
        },
        "clip_plan": {
            "type": "object",
            "properties": {"clips": _arr(_CLIP_ITEM, maxItems=MAX_WINDOW_CLIPS)},
            "required": ["clips"],
        },
    }
)


@dataclass(frozen=True)
class Prompt:
    """A parsed prompt file: front-matter fields, the fixed system text and the user template."""

    name: str
    version: int
    thinking: bool
    schema: str | None
    system: str
    user_template: jinja2.Template
    # set only when the system text uses template syntax (it names a number the story profile owns)
    system_template: jinja2.Template | None = None


def _stamp(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_mtime_ns, st.st_size


def _prompt_source(name: str) -> Path:
    """The prompt file to use: the owner's `<home>/prompt_overrides/<name>.md` when it parses, else ours."""
    own = Paths.from_env().prompt_overrides / f"{name}.md"
    if own.is_file():
        try:
            _parse_prompt(name, str(own), _stamp(own))
            return own
        except (ValueError, OSError, yaml.YAMLError, jinja2.TemplateError):
            pass  # a broken override must not stop the nightly run: fall back to the shipped prompt
    return PROMPTS_DIR / f"{name}.md"


@cache
def _parse_prompt(name: str, path: str, stamp: tuple[int, int]) -> Prompt:
    """Parse one prompt file (`stamp` = mtime and size keys the cache so an edited override is picked up)."""
    raw = Path(path).read_text(encoding="utf-8").replace("\r\n", "\n")
    if not raw.startswith("---\n"):
        raise ValueError(f"prompt {name}: missing front-matter")
    parts = raw.split("---\n", 2)
    if len(parts) < 3:
        raise ValueError(f"prompt {name}: unterminated front-matter")
    meta = yaml.safe_load(parts[1])
    if not isinstance(meta, dict) or not {"version", "thinking", "schema"} <= set(meta):
        raise ValueError(f"prompt {name}: front-matter needs version, thinking, schema")
    system, _, user = parts[2].partition("---USER---")
    system = system.strip()
    return Prompt(
        name=name,
        version=int(meta["version"]),
        thinking=bool(meta["thinking"]),
        schema=meta["schema"],
        system=system,
        user_template=_ENV.from_string(user.strip()),
        system_template=_ENV.from_string(system) if "{{" in system or "{%" in system else None,
    )


clear_prompt_cache = _parse_prompt.cache_clear


def load_prompt(name: str) -> Prompt:
    """Load `prompt_overrides/<name>.md` from the owner's home, else `prompts/<name>.md`.

    Raises ValueError when the shipped file's YAML front-matter is missing or incomplete.
    """
    path = _prompt_source(name)
    return _parse_prompt(name, str(path), _stamp(path))


@lru_cache(maxsize=1)
def unsafe_categories() -> tuple[dict[str, Any], ...]:
    """The categories of `contracts/policy/unsafe_topics.yaml` (id, label, description, examples)."""
    path = contracts_dir() / "policy" / "unsafe_topics.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return tuple(data["categories"])


@lru_cache(maxsize=1)
def policy_rules_text() -> str:
    """Bullet list of the content rules injected into prompts (unsafe topics plus misleading claims)."""
    lines = [f"- {c['label']}: {c['description']}" for c in unsafe_categories()]
    raw = (contracts_dir() / "policy" / "misleading_claims.txt").read_text(encoding="utf-8").splitlines()
    claims = [ln.strip() for ln in raw if ln.strip() and not ln.startswith("#")]
    lines.append("- Never claim the story is real. Forbidden phrases include: " + ", ".join(claims[:8]) + ".")
    return "\n".join(lines)


def render(prompt: Prompt, **vars: Any) -> str:
    """Render the user part of `prompt`; undefined variables raise (StrictUndefined)."""
    return prompt.user_template.render(**vars)


def render_system(prompt: Prompt, **vars: Any) -> str:
    """The system text of `prompt`: as written, or rendered when it names a number the story profile owns.

    A system text with template syntax that does not render (an owner's override with a stray brace) is sent
    as written: a broken override must not stop the nightly run.
    """
    if prompt.system_template is None:
        return prompt.system
    try:
        return prompt.system_template.render(**vars)
    except jinja2.TemplateError:
        return prompt.system


def _common_vars(ctx: JobContext) -> dict[str, Any]:
    return {
        "channel": ctx.channel,
        "combo": ctx.combo,
        "policy_rules": policy_rules_text(),
        "categories": unsafe_categories(),
        "exemplars": load_exemplars(ctx.channel.niche),
        "story_profile": profile_of(ctx),
    }


BASE_TEMPERATURE = 0.8  # the LLM clients' default
#: Prompts that judge instead of write. They stay cool on every pass, a regeneration too: at 0.8 the real
#: model scored one unchanged story between 5.1 and 7.1 (GPU bench, 2026-12-16).
JUDGE_TEMPERATURE = 0.2
JUDGES = frozenset({"critic", "plan_review", "clip_judge"})
RETRY_TEMPERATURE_STEP = 0.15
MAX_TEMPERATURE = 1.1


def attempt_temperature(attempt: int) -> float:
    """Sampling temperature of regeneration `attempt` (0 = first pass): hotter each time, capped at 1.1."""
    return round(min(MAX_TEMPERATURE, BASE_TEMPERATURE + RETRY_TEMPERATURE_STEP * attempt), 2)


def attempt_kwargs(ctx: JobContext, name: str = "") -> dict[str, Any]:
    """Extra LLM arguments of prompt `name`: a judge is always cool, a regenerated job writes hotter; empty
    on a first pass so clients keep their defaults."""
    if name in JUDGES:
        return {"temperature": JUDGE_TEMPERATURE}
    return {"temperature": attempt_temperature(ctx.attempt)} if ctx.attempt else {}


def rendered(ctx: JobContext, name: str, **vars: Any) -> tuple[str, str]:
    """The system and user text `call_json` sends for prompt `name` with `vars`."""
    p = load_prompt(name)
    all_vars = _common_vars(ctx) | vars
    return render_system(p, **all_vars), render(p, **all_vars)


def call_json(
    ctx: JobContext,
    name: str,
    *,
    fixture: str | None = None,
    schema_name: str | None = None,
    max_tokens: int | None = None,
    **vars: Any,
) -> dict[str, Any]:
    """Render prompt `name`, call the LLM for JSON and record the prompt version on `ctx`.

    `fixture` is the `prompt_name` passed to the LLM (a fake serves `<fixture>.json`); `schema_name`
    overrides the front-matter schema; `max_tokens` replaces the client's default answer limit (thinking
    and JSON together). Template variables go in `vars`.
    """
    p = load_prompt(name)
    schema_key = schema_name or p.schema
    if not schema_key:
        raise ValueError(f"prompt {name} has no schema")
    ctx.note_prompt(name, p.version)
    system, user = rendered(ctx, name, **vars)
    return retry_once(
        ctx,
        lambda: ctx.services.llm.complete_json(
            prompt_name=fixture or name,
            system=system,
            user=user,
            schema=PROMPT_SCHEMAS[schema_key],
            thinking=p.thinking,
            **attempt_kwargs(ctx, name),
            **({"max_tokens": max_tokens} if max_tokens else {}),
        ),
    )


def call_text(ctx: JobContext, name: str, *, fixture: str | None = None, **vars: Any) -> str:
    """Render prompt `name` and return the LLM's plain-text answer; records the prompt version."""
    p = load_prompt(name)
    ctx.note_prompt(name, p.version)
    all_vars = _common_vars(ctx) | vars
    user = render(p, **all_vars)
    system = render_system(p, **all_vars)
    return retry_once(
        ctx,
        lambda: ctx.services.llm.complete_text(
            prompt_name=fixture or name,
            system=system,
            user=user,
            thinking=p.thinking,
            **attempt_kwargs(ctx, name),
        ),
    )


def parse_policy_check(data: Any, what: str) -> PolicyCheckResult:
    """Validate a `policy_check` answer as the shared model; the studio-side keys are set aside first."""
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in POLICY_STUDIO_KEYS}
    return parse_model(PolicyCheckResult, data, what)


def parse_model[M: BaseModel](model: type[M], data: Any, what: str) -> M:
    """Validate an LLM answer with a pydantic model; a mismatch raises NS-E302."""
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise NsError("NS-E302", f"{what}: {e.error_count()} problem(s): {str(e)[:300]}") from e
