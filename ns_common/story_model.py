"""The one place that says which story model a tier means and what that model needs (T09).

`manifest.json` holds the facts of each story model beside its file: `profiles.<profile>.<tier key>.model`
(`ns_common.models.ModelProfile`) and, for a model that also reads pictures, `projector` (the second GGUF
llama.cpp loads with `--mmproj`). Changing the story model is a change of that entry and of nothing else:
setup, the updater, the engine, the Dashboard and the launchers read it through this module or through the
copy of the facts that setup and the updater keep in `runtime.json` (`llama.model`).

Standard library only: the setup window runs on the bare Python and passes plain dicts, everyone else passes
the pydantic models. A fact the entry does not name has the default in `DEFAULTS`; a test keeps those equal to
the model's own.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

#: The sizes setup offers, smallest first, with the manifest key of each one's model.
TIER_KEYS: dict[str, str] = {"small": "llm", "balanced": "llm_balanced", "best": "llm_best"}
TIERS: tuple[str, ...] = tuple(TIER_KEYS)
#: The facts read without pydantic, with the default of `ModelProfile`.
DEFAULTS: dict[str, Any] = {"min_ram_gb": 16, "min_vram_mb": 0, "recommended": False, "about": ""}


def _get(holder: Any, name: str) -> Any:
    return holder.get(name) if isinstance(holder, Mapping) else getattr(holder, name, None)


def entry(models: Any, profile: str, tier: str) -> Any:
    """The manifest entry of the tier's story model. `models`: `manifest.profiles[profile]`, as a dict or a
    model. Only the gpu profile has more than one; a tier this version does not have is the plain one."""
    found = _get(models, TIER_KEYS.get(tier, "llm")) if profile == "gpu" else None
    return found or _get(models, "llm")


def tier_files(manifest: Any) -> set[str]:
    """The file names of every story model any tier of any profile names."""
    out: set[str] = set()
    for models in _get(manifest, "profiles").values():
        out |= {file_name(e) for e in (_get(models, key) for key in TIER_KEYS.values()) if e}
    return out


def file_name(entry: Any) -> str:
    """The entry's file name on disk (the manifest may name a folder in the repository)."""
    return PurePosixPath(str(_get(entry, "file"))).name


def projector_name(entry: Any) -> str | None:
    """The name the model's picture reader (`projector`) has in `models/llm`, None when it has none. Named
    after the model: repositories call this file `mmproj-F16.gguf` whatever the model, and the former model's
    must stay beside the new one's for a rollback."""
    return f"{PurePosixPath(file_name(entry)).stem}.mmproj.gguf" if _get(entry, "projector") else None


def fact(entry: Any, name: str) -> Any:
    """One of `DEFAULTS` for this manifest entry."""
    value = _get(_get(entry, "model") or {}, name) if entry else None
    return DEFAULTS[name] if value is None else value


def enough_ram(entry: Any, ram_gb: float) -> bool:
    """A PC reports a little less memory than is fitted ("32 GB" reads as 31.x): one GB is allowed for."""
    return ram_gb >= fact(entry, "min_ram_gb") - 1


def row(runtime: Mapping[str, Any]) -> dict[str, Any] | None:
    """Which story model these `runtime.json` settings run, and how, for the install reports (10a-15): the
    file name, its size on disk (None: not there) and the flags. Never the folder: a path may hold a name."""
    llama = runtime.get("llama")
    if not isinstance(llama, Mapping) or not llama.get("model_path"):
        return None
    path = str(llama["model_path"])
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = None
    return {"file": PureWindowsPath(path).name, "bytes": size, "flags": llama.get("flags")}


def installed_row(home: Path) -> dict[str, Any] | None:
    """`row` of the install in `home`, None when its `runtime.json` is not there or cannot be read."""
    try:
        data = json.loads((Path(home) / "config" / "runtime.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return row(data) if isinstance(data, dict) else None


def swap_record(home: Path) -> Path:
    """What the last change of the story model did (`ns_supervisor.modelswap` writes it)."""
    return Path(home) / "run" / "model-swap.json"


def former_story_model(home: Path) -> str | None:
    """The file name of the model this install had before its first change of model, None when it never had
    another: everything measured before that change was measured with it."""
    try:
        data = json.loads(swap_record(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    name = data.get("first") if isinstance(data, dict) else None
    return str(name) if name else None


@lru_cache(maxsize=1)
def _shipped(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def shipped_manifest() -> dict[str, Any]:
    """The manifest.json this program came with, for a caller that has none at hand."""
    return _shipped(str(Path(__file__).resolve().parents[1] / "manifest.json"))


def recommended_tier(ram_gb: float, manifest: Any = None, profile: str = "gpu") -> str:
    """The tier setup preselects: the one marked `recommended` when this PC has the memory for it, else Small
    (the fallback)."""
    models = _get(manifest or shipped_manifest(), "profiles")[profile]
    for tier in TIERS:
        e = _get(models, TIER_KEYS[tier])
        if e and fact(e, "recommended") and enough_ram(e, ram_gb):
            return tier
    return "small"


def min_ram_gb(manifest: Any = None, tier: str = "small") -> int:
    """The memory the tier's model needs, as it is sold (16, 32)."""
    models = _get(manifest or shipped_manifest(), "profiles")["gpu"]
    return int(fact(entry(models, "gpu", tier), "min_ram_gb"))
