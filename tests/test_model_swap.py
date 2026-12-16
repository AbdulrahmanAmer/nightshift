"""T09: the story model is one data change. Two stand-in models (NORTH and SOUTH, 2 KiB files that stand for
no real model) are swapped through manifest.json alone: the files come from an in-process stand-in of the
download site, the installs are the small-file installs of test_model_files, and no engine is started."""

from __future__ import annotations

import functools
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ns_supervisor.cli as ns_cli
from installer.stage2 import downloader as dl
from installer.stage2.runtime_cfg import use_model
from ns_common import story_model
from ns_common.config import load_manifest, load_runtime, save_runtime
from ns_common.errors import NsError
from ns_common.models import LlamaFlags, ModelProfile, Runtime
from ns_common.paths import Paths, repo_root
from ns_supervisor import models_get, modelswap, services, update, update_job, vram
from ns_supervisor.modelcheck import precheck
from tests.test_model_files import (
    SIZE,
    Install,
    content,
    doctor,
    make_install,
    sha,
    site,
    verify_downloads,
)
from tests.test_ns_update import make_zip

NORTH: dict[str, Any] = {
    "repo": "stand-in/north", "file": "north-Q4.gguf", "revision": "a" * 40,
    "model": {"min_ram_gb": 16, "flags": {"ctx": 8192, "kv_type": "f16"}, "fit_ctx": None, "mtp": False},
}  # fmt: skip
SOUTH: dict[str, Any] = {
    "repo": "stand-in/south", "file": "south-Q4.gguf", "revision": "b" * 40,
    "model": {
        "can": ["text", "image"], "min_ram_gb": 24, "mtp_draft_mb": 700, "kv_mb_per_1k_ctx": 90,
        "flags": {"ctx": 24576, "kv_type": "q8_0", "n_cpu_moe": 5, "spec_type": "draft-mtp"},
    },
    "projector": {
        "repo": "stand-in/south", "file": "mmproj-F16.gguf", "revision": "b" * 40,
        "sha256": sha(content("south-eyes")), "bytes": SIZE,
    },
}  # fmt: skip


@pytest.fixture(autouse=True)
def _roomy_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    """The swap asks how much room the drive has: the answer of the PC the tests run on must not decide them."""
    monkeypatch.setattr(modelswap.shutil, "disk_usage", lambda p: SimpleNamespace(free=10**12))


def entry(base: dict[str, Any], **extra: Any) -> dict[str, Any]:
    data = content(base["file"])
    return {**base, "sha256": sha(data), "bytes": SIZE, **extra}


def served() -> dict[str, bytes]:
    out = {dl.hf_url(m["repo"], m["revision"], m["file"]): content(m["file"]) for m in (NORTH, SOUTH)}
    eyes = SOUTH["projector"]
    out[dl.hf_url(eyes["repo"], eyes["revision"], eyes["file"])] = content("south-eyes")
    return out


def manifest_with(inst: Install, model: dict[str, Any], key: str = "llm") -> dict[str, Any]:
    man = json.loads((inst.app / "manifest.json").read_text(encoding="utf-8"))
    man["profiles"]["gpu"][key] = model
    return man


def ship(inst: Install, model: dict[str, Any], key: str = "llm") -> None:
    """The one data change: this program's manifest.json names another model for the tier."""
    (inst.app / "manifest.json").write_text(json.dumps(manifest_with(inst, model, key)), encoding="utf-8")


def in_use(inst: Install) -> str:
    return Path(load_runtime(inst.paths).llama.model_path).name


def command(inst: Install) -> list[str]:
    return services.build_service(load_runtime(inst.paths), inst.paths, "llama", "code").cmd


@pytest.fixture
def online(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The download site serves the two stand-ins; the list is what was fetched."""
    fetched: list[str] = []
    real = dl.run_plan
    monkeypatch.setattr(
        dl, "run_plan", functools.partial(real, client=site(served(), fetched, set()), retries=0))
    return fetched


@contextmanager
def updating(paths: Paths) -> Iterator[None]:
    """What the update worker holds while it works."""
    lock = update_job.update_lock(paths)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


class Updater:
    """`update_app` with its real steps; the check is the new program's own swap step, then `check`."""

    def __init__(self, inst: Install, check: Callable[[], bool] = lambda: True) -> None:
        self.inst, self.check = inst, check
        self.checked: list[str] = []        # the model each check ran on
        self.pauses: list[float] = []

    def verify(self, app: Path) -> bool:
        ns_cli._adopt_model(self.inst.paths)
        self.checked.append(in_use(self.inst))
        return self.check()

    def env(self) -> update.UpdateEnv:
        return update.UpdateEnv(
            stop=lambda: None, sync=lambda app: None, verify=self.verify, reregister=lambda app: [],
            untracked=lambda app: [], pause=self.pauses.append,
        )

    def to(self, version: str, model: dict[str, Any]) -> update.UpdateResult:
        folder = self.inst.app.parent / f"zip-{version}"
        folder.mkdir()
        z = make_zip(folder, version, extra={"manifest.json": json.dumps(manifest_with(self.inst, model))})
        with updating(self.inst.paths):
            return update.update_app(z, self.inst.app, self.env(), paths=self.inst.paths)

    def back(self) -> update.UpdateResult:
        with updating(self.inst.paths):
            return update.rollback_app(self.inst.app, self.env(), paths=self.inst.paths)


def north_install(root: Path) -> Install:
    """An install whose version names NORTH, set up by that version (files, marker, runtime.json)."""
    inst = make_install(root)
    (inst.app / "VERSION").write_text("0.1.0\n", encoding="utf-8")
    ship(inst, entry(NORTH))
    man = load_manifest(inst.app / "manifest.json")
    rt = load_runtime(inst.paths)
    use_model(rt, man.profiles["gpu"].llm, inst.paths.models_llm)
    save_runtime(inst.paths, rt)
    f = inst.paths.models_llm / NORTH["file"]
    f.write_bytes(content(NORTH["file"]))
    dl.write_marker(f, sha(content(NORTH["file"])))
    return inst


def report(paths: Paths, rows: list[dict[str, Any]]) -> None:
    paths.logs.mkdir(parents=True, exist_ok=True)
    (paths.logs / "verify-report.json").write_text(json.dumps({"checks": rows}), encoding="utf-8")


FULL = [
    {"name": "llama.start", "passed": False, "log": "NS-E208: Other programs were using the card (game.exe)"},
    {"name": "llama.json", "passed": False,
     "log": "NS-E202: x (llama is not available (see the llama.start check)) | Hint: y"},
    {"name": "vram.idle", "passed": False, "value": 900, "limit": "<= 300 MB", "log": "x"},
]  # fmt: skip


# ------------------------------------------------------------------------------------------------- 08a-01
def test_a_new_story_model_in_the_manifest_does_not_stop_the_night(tmp_path: Path) -> None:
    """After an update whose manifest names another model, the old one still works."""
    inst = make_install(tmp_path)
    rt = load_runtime(inst.paths)
    rt.llama.story_model_path = None        # one model, as setup leaves it
    save_runtime(inst.paths, rt)
    ship(inst, entry(SOUTH))
    assert precheck(inst.paths, inst.app) == []


def test_the_checks_read_the_model_in_use_while_a_swap_is_owed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = make_install(tmp_path)
    ship(inst, entry(SOUTH))
    assert SOUTH["file"] not in verify_downloads(inst).output
    out = doctor(inst, monkeypatch).output
    assert "[FAIL] language model files" not in out
    owed = [ln for ln in out.splitlines() if "ns models get language" in ln]
    assert owed and SOUTH["file"] in owed[0] and in_use(inst) in owed[0], out


def test_an_update_moves_the_install_to_the_new_model_and_the_next_one_back(
    tmp_path: Path, online: list[str]
) -> None:
    """The proof of the task: NORTH, an update to SOUTH, an update back to NORTH, then that update rolled
    back; on each side the engine's command and the night's check are those of the model in use."""
    inst = north_install(tmp_path)
    before = command(inst)
    assert NORTH["file"] in " ".join(before) and precheck(inst.paths, inst.app) == []

    up = Updater(inst)
    res = up.to("0.2.0", entry(SOUTH))
    assert up.checked == [SOUTH["file"]] and any("south-Q4.gguf now" in n for n in res.notes), res.notes
    south = command(inst)
    assert south[south.index("-m") + 1].endswith(SOUTH["file"])
    assert south[south.index("--mmproj") + 1].endswith("south-Q4.mmproj.gguf")
    assert south[south.index("-c") + 1] == "24576" and south[south.index("--n-cpu-moe") + 1] == "5"
    assert precheck(inst.paths, inst.app) == []
    assert (inst.paths.models_llm / NORTH["file"]).is_file()      # the way back

    fetched = len(online)
    up.to("0.3.0", entry(NORTH))
    assert command(inst) == before and precheck(inst.paths, inst.app) == []
    assert len(online) == fetched      # NORTH's file was kept: nothing is downloaded again

    up.back()
    assert command(inst) == south and precheck(inst.paths, inst.app) == []


def test_a_new_model_that_fails_the_check_is_undone_with_the_program(
    tmp_path: Path, online: list[str]
) -> None:
    inst = north_install(tmp_path)
    before = (inst.paths.config / "runtime.json").read_bytes()
    up = Updater(inst, check=lambda: False)
    with pytest.raises(NsError) as e:
        up.to("0.2.0", entry(SOUTH))
    assert e.value.code == "NS-E702" and up.checked == [SOUTH["file"]]
    assert (inst.paths.config / "runtime.json").read_bytes() == before
    assert precheck(inst.paths, inst.app) == []


def test_an_update_without_internet_keeps_the_former_model_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = north_install(tmp_path)

    def offline(*a: Any, **k: Any) -> Any:
        raise NsError("NS-E105", "huggingface.co does not answer")

    monkeypatch.setattr(dl, "run_plan", offline)
    res = Updater(inst).to("0.2.0", entry(SOUTH))
    assert res.new_version == "0.2.0" and in_use(inst) == NORTH["file"]
    assert any("ns models get language" in n and "NS-E105" in n for n in res.notes), res.notes
    assert precheck(inst.paths, inst.app) == []
    with pytest.raises(NsError) as e:
        models_get.get_model("language", inst.paths, inst.app, echo=lambda s: None)
    assert e.value.code == "NS-E105"


def test_the_swap_by_hand_after_an_update_that_could_not(tmp_path: Path, online: list[str]) -> None:
    inst = north_install(tmp_path)
    ship(inst, entry(SOUTH))
    assert modelswap.owed_sentence(inst.paths, inst.app)
    res = models_get.get_model("language", inst.paths, inst.app, echo=lambda s: None)
    assert res["downloaded"] == 1 and in_use(inst) == SOUTH["file"]
    assert modelswap.owed_sentence(inst.paths, inst.app) == ""
    assert models_get.get_model("language", inst.paths, inst.app, echo=lambda s: None)["downloaded"] == 0


def test_no_room_for_the_new_model_changes_nothing(tmp_path: Path, online: list[str]) -> None:
    inst = north_install(tmp_path)
    ship(inst, entry(SOUTH))
    need = 2 * SIZE + modelswap.SPARE_BYTES
    swap = modelswap.adopt(inst.paths, inst.app, lambda s: None, free=lambda p: need - 1)
    assert (swap.state, swap.code) == (modelswap.OWED, "NS-E104") and online == []
    assert in_use(inst) == NORTH["file"]
    assert modelswap.adopt(inst.paths, inst.app, lambda s: None, free=lambda p: need).state == "moved"


def test_verify_by_hand_downloads_nothing(tmp_path: Path, online: list[str]) -> None:
    inst = north_install(tmp_path)
    ship(inst, entry(SOUTH))
    assert ns_cli._adopt_model(inst.paths) is False and online == [] and in_use(inst) == NORTH["file"]
    with updating(inst.paths):
        assert ns_cli._adopt_model(inst.paths) is True


def test_an_install_from_before_the_record_is_moved_too(tmp_path: Path, online: list[str]) -> None:
    """0.1.15 wrote no `llama.model`: setup's marker tells the model is Nightshift's. The swap stays owed
    when the new file is there and the program stopped before the write."""
    inst = make_install(tmp_path)
    ship(inst, entry(SOUTH))
    old = in_use(inst)
    assert load_runtime(inst.paths).llama.model is None

    def cut(items: Any, **k: Any) -> Any:
        dl.run_plan(items, **k)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        modelswap.adopt(inst.paths, inst.app, lambda s: None, run_plan=cut)
    assert (inst.paths.models_llm / SOUTH["file"]).is_file() and in_use(inst) == old
    assert modelswap.adopt(inst.paths, inst.app, lambda s: None).state == modelswap.MOVED
    assert in_use(inst) == SOUTH["file"]


@pytest.mark.parametrize("custom", [False, True])
def test_the_owners_own_model_is_never_replaced(tmp_path: Path, online: list[str], custom: bool) -> None:
    own = {"repo": "someone/Own-GGUF", "file": "own.gguf", "size": SIZE}
    inst = make_install(tmp_path, custom=own if custom else None)
    rt = load_runtime(inst.paths)
    rt.llama.model_path = str(inst.paths.models_llm / "own.gguf")
    save_runtime(inst.paths, rt)
    (inst.paths.models_llm / "own.gguf").write_bytes(b"x")
    ship(inst, entry(SOUTH))
    assert modelswap.adopt(inst.paths, inst.app, lambda s: None).state == modelswap.NONE
    assert in_use(inst) == "own.gguf" and online == []


def test_settings_saved_during_the_download_are_kept(tmp_path: Path, online: list[str]) -> None:
    """Interleaving, the download slowed by hand: adopt reads runtime.json -> the Dashboard saves another
    port -> the download ends -> adopt writes. And a second adopt in the middle does not start."""
    inst = north_install(tmp_path)
    ship(inst, entry(SOUTH))
    started, go_on = threading.Event(), threading.Event()

    def slow(items: Any, **k: Any) -> Any:
        started.set()
        assert go_on.wait(30)
        return dl.run_plan(items, **k)

    got: list[modelswap.Swap] = []
    t = threading.Thread(
        target=lambda: got.append(modelswap.adopt(inst.paths, inst.app, lambda s: None, run_plan=slow)))
    t.start()
    try:
        assert started.wait(30)
        rt = load_runtime(inst.paths)
        rt.llama.port = 18999
        save_runtime(inst.paths, rt)
        second = modelswap.adopt(inst.paths, inst.app, lambda s: None)
    finally:
        go_on.set()
        t.join(30)
    assert (second.state, second.code) == (modelswap.OWED, "NS-E705")
    assert got[0].state == modelswap.MOVED
    rt = load_runtime(inst.paths)
    assert (rt.llama.port, Path(rt.llama.model_path).name) == (18999, SOUTH["file"])


def test_a_model_chosen_during_the_download_wins(tmp_path: Path, online: list[str]) -> None:
    inst = north_install(tmp_path)
    ship(inst, entry(SOUTH))

    def meanwhile(items: Any, **k: Any) -> Any:
        rt = load_runtime(inst.paths)
        rt.llama.model_path = str(inst.paths.models_llm / "own.gguf")
        save_runtime(inst.paths, rt)
        return dl.run_plan(items, **k)

    assert modelswap.adopt(inst.paths, inst.app, lambda s: None, run_plan=meanwhile).state == modelswap.NONE
    assert in_use(inst) == "own.gguf"


# ------------------------------------------------------------------------------------------------- 08a-02
def test_a_card_filled_by_other_programs_does_not_undo_an_update(tmp_path: Path) -> None:
    inst = north_install(tmp_path)

    def check() -> bool:
        report(inst.paths, FULL)
        return False

    up = Updater(inst, check)
    res = up.to("0.2.0", entry(NORTH))
    assert res.new_version == "0.2.0" and len(up.checked) == 1 + update.MEMORY_TRIES
    assert up.pauses == [update.MEMORY_PAUSE_S] * update.MEMORY_TRIES
    assert any("warning" in n and "game.exe" in n for n in res.notes), res.notes


def test_the_check_passes_once_the_card_is_free_again(tmp_path: Path) -> None:
    inst = north_install(tmp_path)

    def check() -> bool:
        report(inst.paths, FULL)
        return len(up.checked) == 2

    up = Updater(inst, check)
    res = up.to("0.2.0", entry(NORTH))
    assert len(up.checked) == 2 and not any("warning" in n for n in res.notes)


@pytest.mark.parametrize("why", ["another part", "no report", "a new model"])
def test_an_update_is_still_undone_when_the_memory_is_not_the_only_reason(
    tmp_path: Path, online: list[str], why: str
) -> None:
    inst = north_install(tmp_path)
    broken = {"name": "embed.vector", "passed": False, "log": "NS-E202: 500 from the server"}

    def check() -> bool:
        if why != "no report":
            report(inst.paths, [*FULL, broken] if why == "another part" else FULL)
        return False

    with pytest.raises(NsError):
        Updater(inst, check).to("0.2.0", entry(SOUTH if why == "a new model" else NORTH))
    assert in_use(inst) == NORTH["file"]
    assert update.current_version(inst.app) == "0.1.0"


# ------------------------------------------------------------------------------- one profile, every reader
def test_the_defaults_are_the_same_with_and_without_pydantic() -> None:
    fields = ModelProfile.model_fields
    assert {k: fields[k].default for k in story_model.DEFAULTS} == story_model.DEFAULTS


def test_the_engine_and_the_memory_plan_read_the_models_own_figures(tmp_path: Path) -> None:
    paths = Paths(tmp_path)
    rt = Runtime.default("gpu")
    plain = services.build_service(rt, paths, "llama", "code")
    assert (plain.mtp_draft_mb, plain.kv_mb_per_1k_ctx) == (1180, 64) and "--mmproj" not in plain.cmd
    man = manifest_model(SOUTH)
    use_model(rt, man, paths.models_llm)
    d = services.build_service(rt, paths, "llama", "code")
    assert (d.mtp_draft_mb, d.kv_mb_per_1k_ctx) == (700, 90)
    assert vram.estimate_mb(d) != vram.estimate_mb(plain)
    rt.llama.model_path = str(paths.models_llm / "own.gguf")     # by hand: SOUTH's facts are not its own
    by_hand = services.build_service(rt, paths, "llama", "code")
    assert (by_hand.mtp_draft_mb, by_hand.kv_mb_per_1k_ctx) == (1180, 64) and "--mmproj" not in by_hand.cmd


def manifest_model(model: dict[str, Any]) -> Any:
    from ns_common.models import LlmFile

    return LlmFile.model_validate(entry(model))


def test_the_story_models_own_flags_are_used_in_two_model_mode(tmp_path: Path) -> None:
    """06-08: `story_flags` was written in the contract and read by nothing."""
    rt = Runtime.default("gpu")
    rt.llama.story_model_path = str(tmp_path / "story.gguf")
    rt.llama.story_flags = LlamaFlags(ctx=12288)

    def ctx(alias: str) -> str:
        cmd = services.build_service(rt, Paths(tmp_path), "llama", alias).cmd
        return cmd[cmd.index("-c") + 1]

    assert (ctx("story"), ctx("code")) == ("12288", str(rt.llama.flags.ctx))


@pytest.mark.parametrize(
    ("tier", "want"),
    [
        ("small", {}),
        ("balanced", {"kv_type": "q8_0", "n_cpu_moe": 8, "spec_type": "draft-mtp", "spec_draft_n_max": 3}),
        ("best", {"kv_type": "q8_0", "n_cpu_moe": 12, "spec_type": "draft-mtp", "spec_draft_n_max": 3,
                  "ctx": 32768}),
    ],
)  # fmt: skip
def test_the_present_models_keep_their_flags_and_figures(tier: str, want: dict[str, Any]) -> None:
    """What `build_runtime` wrote in code before the manifest said it."""
    man = load_manifest(repo_root() / "manifest.json")
    rt = Runtime.default("gpu")
    use_model(rt, story_model.entry(man.profiles["gpu"], "gpu", tier), Path("m"))
    assert rt.llama.flags == Runtime.default("gpu").llama.flags.model_copy(update=want)
    facts = rt.llama.profile
    assert (facts.fit_ctx, facts.fit_kv, facts.mtp_draft_mb, facts.kv_mb_per_1k_ctx) == (
        16384, "q8_0", 1180, 64)
    assert rt.llama.projector_path is None and rt.llama.model_path.endswith(".gguf")


def test_setup_run_again_moves_the_install_to_the_new_model(tmp_path: Path) -> None:
    """10a-02: INSTALL.cmd of a newer version over an existing install."""
    from installer.stage2 import runtime_cfg
    from installer.stage2.testing import make_test_context

    inst = north_install(tmp_path)
    ship(inst, entry(SOUTH))
    ctx = make_test_context(tmp_path, manifest=load_manifest(inst.app / "manifest.json"), app_path=inst.app,
                            simulate=False)  # fmt: skip
    assert ctx.paths.home == inst.paths.home
    assert runtime_cfg.former_model(ctx) is not None and not runtime_cfg.runtime_settled(ctx)
    rt = load_runtime(inst.paths)
    rt.llama.port = 18999
    kept = runtime_cfg._follow(ctx, rt)      # before the models step fetched it: the former model stays
    assert kept.waiting and Path(kept.runtime.llama.model_path).name == NORTH["file"]
    (inst.paths.models_llm / SOUTH["file"]).write_bytes(content(SOUTH["file"]))
    after = runtime_cfg._follow(ctx, rt).runtime
    assert Path(after.llama.model_path).name == SOUTH["file"] and after.llama.flags.ctx == 24576
    assert after.llama.port == 18999


# ------------------------------------------------------------------------------------------------- 04-10
def test_the_nights_estimates_forget_the_former_models_times(tmp_path: Path, online: list[str]) -> None:
    """The stages that hold the language model start again after a swap, the others keep their history; lines
    from before the model was written are the first model's; back on the old model its times count again."""
    from ns_studio import ledger

    inst = north_install(tmp_path)

    def stage(name: str, tenant: str, seconds: float, **more: Any) -> dict[str, Any]:
        return {"kind": "stage", "outcome": "done", "plan": "p", "stage": name, "tenant": tenant,
                "seconds": seconds, "job_id": f"{name}{seconds}", **more}  # fmt: skip

    lines = [stage("draft", "llama", 900), stage("voice", "tts", 50),
             {"kind": "cut_expected", "plan": "p", "stage": "draft", "seconds": 5000, "job_id": "cut"},
             {"kind": "cut_expected", "plan": "p", "stage": "voice", "seconds": 60, "job_id": "cut"},
             {"kind": "acquire", "service": "llama", "load_s": 80}]  # fmt: skip

    def counted() -> tuple[list[float], list[float], list[float]]:
        use = ledger.of_model(lines, *ledger.story_model(inst.paths))
        return (ledger.stage_samples(use, "p", "draft"), ledger.stage_samples(use, "p", "voice"),
                ledger.load_samples(use, "llama"))  # fmt: skip

    rt = load_runtime(inst.paths)
    rt.llama.story_model_path = None
    save_runtime(inst.paths, rt)
    assert counted() == ([900, 5000], [50, 60], [80])
    ship(inst, entry(SOUTH))
    assert modelswap.adopt(inst.paths, inst.app, lambda s: None).state == modelswap.MOVED
    assert counted() == ([], [50, 60], [])
    lines.append(stage("draft", "llama", 300, llm=SOUTH["file"]))
    assert counted() == ([300], [50, 60], [])
    ship(inst, entry(NORTH))
    modelswap.adopt(inst.paths, inst.app, lambda s: None)
    assert counted() == ([900, 5000], [50, 60], [80])


# --------------------------------------------------------------------- what the owner and the partner read
def test_the_install_reports_name_the_model_and_its_flags(tmp_path: Path) -> None:
    """10a-15: file, size and flags; never the folder (it may hold the owner's name)."""
    from installer.stage2.diagzip import write_console_install_report

    inst = north_install(tmp_path)
    row = story_model.installed_row(inst.paths.home)
    assert row is not None and (row["file"], row["bytes"], row["flags"]["ctx"]) == (NORTH["file"], SIZE, 8192)
    assert story_model.row({}) is None
    out = write_console_install_report(inst.paths, outcome="done", version="0.1.0", llm=row)
    assert out is not None and json.loads(out.read_text(encoding="utf-8"))["llm"] == row


def test_the_dashboard_names_the_size_of_the_installed_model_and_offers_the_new_one(tmp_home: Path) -> None:
    """07-04: "9 GB" was written in the code; `language` could not be asked for."""
    from ns_dashboard import runtime_flags
    from tests.test_dashboard_review_fixes import make

    dash, state = make(tmp_home)
    rt = Runtime.default("gpu")
    use_model(rt, manifest_model(SOUTH), state.paths.models_llm)
    save_runtime(state.paths, rt)
    assert dash.engine._label("llama") == "the language model"      # the file is not there: no size is said
    state.paths.models_llm.mkdir(parents=True, exist_ok=True)
    (state.paths.models_llm / SOUTH["file"]).write_bytes(content(SOUTH["file"]))
    assert dash.engine._label("llama") == "the language model (2.0 KB)"
    flags = runtime_flags.flatten(rt.model_dump(mode="json"))
    assert "llama.flags.ctx" in flags and not [k for k in flags if k.startswith("llama.model.")]

    assert "language" not in dash.library.models_state()
    state.adapters.update.owed_model = "another model"  # type: ignore[attr-defined]
    assert dash.library.models_state()["language"] == {"state": "owed", "message": "another model"}


def test_stage_1_reads_the_memory_and_the_card_from_the_manifest(tmp_path: Path) -> None:
    """10b-03: 15 GB, 15000 MB and 31 GB were constants of the script."""
    from tests import test_installer_stage1 as s1

    if s1.PS is None:
        pytest.skip("PowerShell not available")
    man = json.loads((repo_root() / "manifest.json").read_text(encoding="utf-8"))
    gpu = man["profiles"]["gpu"]
    gpu["llm"]["model"] = {"min_ram_gb": 8, "min_vram_mb": 7500}
    gpu["llm_balanced"]["model"] = {"min_ram_gb": 24}
    app = tmp_path / "app"
    app.mkdir()
    (app / "manifest.json").write_text(json.dumps(man), encoding="utf-8")

    def rows(root: Path, ram: int, vram: int) -> tuple[dict[str, Any], dict[str, Any]]:
        probe = s1._probe(tmp_path, ram_gb=ram, vram_mb=vram)
        s = s1._summary(s1._run("-FakeProbe", str(probe), app=root))
        return s1._row(s, "ram"), s1._row(s, "gpu")

    ram, card = rows(app, 23, 8000)
    assert (ram["status"], card["status"]) == ("ok", "ok")
    assert "8 GB" in json.dumps(ram) and "Balanced model available" in json.dumps(ram)
    assert "NVIDIA RTX GPU, 8 GB" in json.dumps(card)
    ram, card = rows(repo_root(), 30, 14999)      # the present manifest: as before
    assert card["status"] == "warn" and "NVIDIA RTX GPU, 16 GB" in json.dumps(card)
    assert ram["status"] == "ok" and "Small model tier only" in json.dumps(ram)
    ram, card = rows(repo_root(), 31, 15000)
    assert card["status"] == "ok" and "Balanced and Best models available" in json.dumps(ram)
    assert "Memory, 16 GB minimum" in json.dumps(ram)


def test_every_model_of_the_manifest_leaves_room_for_the_longest_request() -> None:
    """The Code program's first request needs `MIN_CODE_CONTEXT` (10b-14): a model set below it would leave
    the launcher refusing to start."""
    from installer.stage2.steps.s07_configs import MIN_CODE_CONTEXT

    man = load_manifest(repo_root() / "manifest.json")
    for tier in story_model.TIERS:
        facts = story_model.entry(man.profiles["gpu"], "gpu", tier).model
        flags = facts.flags or Runtime.default("gpu").llama.flags
        assert min(flags.ctx, facts.fit_ctx or flags.ctx) >= MIN_CODE_CONTEXT, tier
