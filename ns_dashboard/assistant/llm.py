"""OpenAI-compatible tool-calling chat for the Assistant, plus a scripted fake (component C9).

`chat_tools` is implemented here on top of `ns_common.llm_client.LlmClient` until a CR moves it there.
"""
# Dense descriptor tables and long signatures: wrapping them hurts readability.
# ruff: noqa: E501

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from ns_common.acquire import Acquirer
from ns_common.card_times import BEAT_S
from ns_common.errors import NsError
from ns_common.llm_client import LlmClient, strip_thinking

OWNER = "dashboard:assistant"
#: The Assistant runs on the Balanced base model (`code`), never on the story model: in two-model mode `story` is a
#: 21 GB abliterated writer that does not fit the card and is the wrong choice for an agent that must obey confirm rules.
MODEL_ALIAS = "code"


class ToolLlm(Protocol):
    """Anything that can answer one chat turn with optional tool calls."""

    def chat_tools(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, max_tokens: int | None = None
    ) -> dict[str, Any]:
        """Return an assistant message `{role, content, tool_calls?}`; `max_tokens` caps the reply."""
        ...


class EngineBusy(Exception):
    """The GPU is held by someone else (a nightly run, Nightshift Code)."""

    def __init__(self, owner: str, held_s: float | None = None) -> None:
        super().__init__(owner)
        self.owner = owner
        self.held_s = held_s

    def who(self) -> str:
        """Who has the graphics card and, when the engine said so, for how long."""
        if self.held_s is None:
            return self.owner
        minutes = int(self.held_s // 60)
        span = "less than a minute" if minutes < 1 else f"{minutes} minute{'s' if minutes > 1 else ''}"
        return f"{self.owner} has had the graphics card for {span}"


class EngineOffline(Exception):
    """The supervisor does not answer."""


class ReplyCutInToolCall(Exception):
    """The reply hit its token cap inside a tool call: the arguments are cut and cannot be parsed (G-43 c).

    llama-server answers 500 "Failed to parse tool call arguments as JSON ... missing closing quote" for this;
    a reply that ends with finish_reason "length" and tool calls is the same cut."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


CUT_MARKERS = ("failed to parse tool call arguments", "missing closing quote")


def is_cut_tool_call(status: int, body: str) -> bool:
    """True when an HTTP error answer is llama-server's "the tool call arguments were cut" refusal."""
    low = body.lower()
    return status >= 500 and any(m in low for m in CUT_MARKERS)


class ToolLlmClient(LlmClient):
    """`LlmClient` plus `chat_tools` (chat completions with `tools`)."""

    def chat_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """One tool-calling chat turn; `tool_calls[].function.arguments` stays a JSON string."""
        body: dict[str, Any] = {
            "model": self.alias,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": temperature,
            "max_tokens": max_tokens or 1200,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            r = self.client.post(f"{self.base_url}/v1/chat/completions", json=body)
            if is_cut_tool_call(r.status_code, r.text):
                raise ReplyCutInToolCall(f"HTTP {r.status_code}: {r.text[:300]}")
            r.raise_for_status()
            choice = r.json()["choices"][0]
            msg = choice["message"]
            if choice.get("finish_reason") == "length" and msg.get("tool_calls"):
                raise ReplyCutInToolCall("finish_reason length with a tool call in the reply")
        except (NsError, ReplyCutInToolCall):
            raise
        except Exception as e:  # network or malformed reply: wrap into the coded error
            raise NsError("NS-E301", f"assistant chat failed: {e}", url=self.base_url) from e
        out: dict[str, Any] = {"role": "assistant", "content": strip_thinking(msg.get("content") or "")}
        calls = []
        for i, c in enumerate(msg.get("tool_calls") or []):
            fn = c.get("function") or {}
            args = fn.get("arguments", "{}")
            calls.append(
                {
                    "id": c.get("id") or f"call_{i}",
                    "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": args if isinstance(args, str) else json.dumps(args)},
                }
            )
        if calls:
            out["tool_calls"] = calls
        return out


#: Holders that use the loaded model only now and then: the chat may ask it between two of their calls (A-11).
SHARING_OWNERS = ("studio:", "workshop:")
#: How long one answer may take on a shared model: the holder's own call goes first.
SHARED_TIMEOUT_S = 600


def shared_base(st: dict[str, Any]) -> str | None:
    """The address of the loaded model when the chat may use it without taking the card: a job holds the
    card for it, it is ready, and it is the model the chat uses anyway. Nothing is moved or loaded."""
    info = (st.get("services") or {}).get("llama") or {}
    if st.get("gpu_service") != "llama" or not str(st.get("gpu_owner") or "").startswith(SHARING_OWNERS):
        return None
    if info.get("state") != "ready" or not info.get("port"):
        return None
    if MODEL_ALIAS not in str(info.get("model_alias") or "").split(","):
        return None
    return f"http://127.0.0.1:{info['port']}"


class SharedLlmClient(ToolLlmClient):
    """The chat's client on a model a job holds. It has no lease: before every call it looks whether the model
    is still there, and says `EngineBusy` when the job has moved on."""

    holds_lease = False

    def __init__(self, base_url: str, status_fn: Callable[[], dict[str, Any] | None], **kw: Any) -> None:
        super().__init__(base_url, MODEL_ALIAS, timeout_s=SHARED_TIMEOUT_S, **kw)
        self.status_fn = status_fn

    def _busy(self, st: dict[str, Any] | None) -> EngineBusy:
        return EngineBusy(str((st or {}).get("gpu_owner") or "the engine"), (st or {}).get("gpu_held_s"))

    def chat_tools(self, *args: Any, **kw: Any) -> dict[str, Any]:
        """One chat turn on the shared model."""
        st = self.status_fn()
        if st is None or shared_base(st) != self.base_url:
            raise self._busy(st)
        try:
            return super().chat_tools(*args, **kw)
        except NsError as e:
            if isinstance(e.__cause__, httpx.TransportError):  # the job gave the card on, or its call is long
                raise self._busy(self.status_fn()) from e
            raise


class LlmProvider(Protocol):
    """Gives the loop an LLM for one turn and takes it back afterwards."""

    def acquire(self) -> ToolLlm:
        """Raise `EngineBusy` / `EngineOffline` when the model cannot be used right now."""
        ...

    def release(self) -> None:
        """Hand the model back."""
        ...


class SupervisorLlmProvider:
    """Uses the `llama` service through the supervisor. While a job holds the card it uses the job's loaded
    model between two calls when that is the chat's own model, without a lease; else it refuses."""

    def __init__(
        self, status_fn: Callable[[], dict[str, Any] | None], acquirer: Acquirer, *, beat_s: float = BEAT_S
    ) -> None:
        self.status_fn = status_fn
        self.acquirer = acquirer
        self.beat_s = beat_s
        self._beat_stop = threading.Event()
        self._beat: threading.Thread | None = None

    def acquire(self) -> ToolLlm:
        """Acquire `llama` for the Assistant (short wait) and build a client for its endpoint."""
        st = self.status_fn()
        if st is None:
            raise EngineOffline("the supervisor does not answer")
        owner = st.get("gpu_owner")
        if owner and owner != OWNER:
            base = shared_base(st)
            if base is not None:
                return SharedLlmClient(base, self.status_fn)
            raise EngineBusy(str(owner), st.get("gpu_held_s"))
        ep = self.acquirer.acquire("llama", OWNER, model_alias=MODEL_ALIAS, timeout_s=120)
        self._start_beat()
        return ToolLlmClient(ep.base_url, ep.model_alias or MODEL_ALIAS, timeout_s=300)

    def release(self) -> None:
        """Release `llama`; the supervisor unloads it after its idle timeout."""
        self._stop_beat()
        self.acquirer.release("llama", OWNER)

    def _start_beat(self) -> None:
        """Renew the lease while the turn lasts (P4): a silent hold is reclaimed by the engine."""
        beat = getattr(self.acquirer, "heartbeat", None)
        if beat is None:
            return
        self._stop_beat()
        stop = threading.Event()
        self._beat_stop = stop

        def loop() -> None:
            while not stop.wait(self.beat_s):
                try:
                    beat(OWNER)
                except Exception:  # noqa: BLE001 - a missed beat is retried; the turn must not break
                    pass

        self._beat = threading.Thread(target=loop, name="ns-assistant-beat", daemon=True)
        self._beat.start()

    def _stop_beat(self) -> None:
        self._beat_stop.set()
        t = self._beat
        if t is not None and t is not threading.current_thread():
            t.join(1.0)
        self._beat = None


class StaticProvider:
    """Provider around an already built LLM (tests, `--fake-services`)."""

    def __init__(self, llm: ToolLlm, busy_owner: str | None = None) -> None:
        self.llm = llm
        self.busy_owner = busy_owner
        self.released = 0

    def acquire(self) -> ToolLlm:
        """The wrapped LLM, or `EngineBusy` when `busy_owner` is set."""
        if self.busy_owner:
            raise EngineBusy(self.busy_owner)
        return self.llm

    def release(self) -> None:
        """Count releases."""
        self.released += 1


# ---------------------------------------------------------------- scripted fake


def say(text: str) -> dict[str, Any]:
    """A final assistant answer."""
    return {"role": "assistant", "content": text}


def call(name: str, args: dict[str, Any] | None = None, *, content: str = "", call_id: str | None = None) -> dict[str, Any]:
    """An assistant turn that calls one tool."""
    return calls([(name, args or {})], content=content, ids=[call_id] if call_id else None)


def calls(items: list[tuple[str, dict[str, Any]]], *, content: str = "", ids: list[str | None] | None = None) -> dict[str, Any]:
    """An assistant turn that calls several tools."""
    out = []
    for i, (name, args) in enumerate(items):
        cid = (ids[i] if ids and i < len(ids) else None) or f"call_{name}_{i}"
        out.append({"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}})
    return {"role": "assistant", "content": content, "tool_calls": out}


class ScriptedToolLlm:
    """Plays back a list of assistant messages (or callables that build one from the conversation)."""

    def __init__(self, script: list[dict[str, Any] | Callable[[list[dict[str, Any]]], dict[str, Any]]]) -> None:
        self.script = list(script)
        self.requests: list[list[dict[str, Any]]] = []
        self.tool_lists: list[list[dict[str, Any]]] = []
        self.max_tokens: list[int | None] = []

    def chat_tools(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, max_tokens: int | None = None
    ) -> dict[str, Any]:
        """Next scripted message; after the script ends it answers with a stock sentence."""
        self.requests.append([dict(m) for m in messages])
        self.tool_lists.append(tools)
        self.max_tokens.append(max_tokens)
        if not self.script:
            return say("(script finished)")
        item = self.script.pop(0)
        return item(messages) if callable(item) else item


class EchoToolLlm:
    """Offline stand-in for `--fake-services`: answers with the last thing the owner said."""

    def chat_tools(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, max_tokens: int | None = None
    ) -> dict[str, Any]:
        """Echo the latest user message."""
        last = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        return say(f"(fake assistant) I heard: {last}")
