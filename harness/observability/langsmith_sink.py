"""LangSmith 실시간 트레이스(선택 기능): HARNESS_LANGSMITH=1 일 때만 켜진다.

- tracer.py 의 스팬은 실행이 끝난 뒤 만들어 내보낸다. 여기서는 이벤트가 나오는 순간 LangSmith 에 run 을 올려,
  실행 중인 단계가 화면에 'pending' 으로 보이고 끝나면 채워진다.
- 모델이 실제로 받은 메시지 전체(시스템 프롬프트, 대화, 도구 결과)와 도구 스키마를 LLM run 의 입력으로 남긴다.
  provider.complete 를 한 번 감싸서 얻는다(루프 코드는 손대지 않는다).
- 밖으로 나가는 내용은 저장본과 같은 규칙으로 가린다(redact). 오프라인 모드에서는 주소 검사에서 거절된다.
- 올리기에 실패해도 에이전트 실행에는 영향을 주지 않는다.

환경변수: HARNESS_LANGSMITH=1, LANGSMITH_API_KEY, LANGSMITH_PROJECT(기본 agent-harness), LANGSMITH_ENDPOINT(기본 미국 리전).
LANGSMITH_TRACING 은 쓰지 않는다(LangGraph 루프가 자체 트레이스를 따로 올려 실행이 두 번 보이는 일을 막는다).
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any

from ..agent.types import AgentEvent, AgentResult
from .redact import maybe_redact

DEFAULT_ENDPOINT = "https://api.smith.langchain.com"
DEFAULT_PROJECT = "agent-harness"

_client: Any = None
_active = threading.local()  # 지금 이 스레드에서 모델을 부르는 실행(provider.complete 래퍼가 본다)


def enabled() -> bool:
    return os.getenv("HARNESS_LANGSMITH", "").strip().lower() in ("1", "true", "yes", "on")


def set_client(client: Any) -> None:
    """테스트용: 가짜 클라이언트를 꽂는다(None 이면 초기화)."""
    global _client
    _client = client


def get_client() -> Any:
    global _client
    if _client is None:
        from ..offline import check_url

        url = check_url(os.getenv("LANGSMITH_ENDPOINT") or DEFAULT_ENDPOINT, "LangSmith 트레이스")
        key = os.getenv("LANGSMITH_API_KEY", "").strip()
        if not key:
            raise RuntimeError(
                "HARNESS_LANGSMITH=1 인데 LANGSMITH_API_KEY 가 없습니다. smith.langchain.com 에서 키를 만들어 환경변수로 넣으세요."
            )
        try:
            from langsmith import Client
        except ImportError as e:
            raise RuntimeError("LangSmith 트레이스를 쓰려면 설치하세요: uv sync --all-groups --extra langsmith") from e
        _client = Client(api_url=url, api_key=key)
    return _client


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe(fn):
    """LangSmith 쪽 오류가 에이전트 실행을 깨지 않게 한다."""

    def wrapper(self, *a, **k):
        try:
            with self._lock:
                return fn(self, *a, **k)
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"{fn.__name__}: {type(e).__name__}: {e}")
            return None

    return wrapper


class LangSmithTrace:
    """에이전트 하나에 붙는 실시간 트레이스. begin → on_event… → finish 가 실행 한 번이다."""

    def __init__(self, meta: dict[str, Any] | None = None, project: str | None = None):
        self.meta = {k: v for k, v in (meta or {}).items() if v is not None}
        self.project = project or os.getenv("LANGSMITH_PROJECT") or DEFAULT_PROJECT
        self.root: Any = None
        self.errors: list[str] = []
        self.last_run_id: str | None = None
        self._llm: Any = None
        self._step: int = 0
        self._step_start: datetime | None = None
        self._tools: list[Any] = []
        self._approval: Any = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 실행 수명
    @_safe
    def begin(self, question: str, history_len: int = 0) -> None:
        from langsmith.run_trees import RunTree

        self.root = RunTree(
            name="agent.run",
            run_type="chain",
            inputs=maybe_redact({"question": question, "history_messages": history_len}),
            project_name=self.project,
            ls_client=get_client(),
            extra={"metadata": self.meta},
            tags=[str(v) for k, v in self.meta.items() if k in ("pack", "loop")],
        )
        self.last_run_id = str(self.root.id)
        self._llm, self._tools, self._approval = None, [], None
        self.root.post()

    @_safe
    def finish(self, result: AgentResult | None = None, error: str | None = None) -> None:
        if self.root is None:
            return
        self._close_open("unfinished")
        outputs = None
        if result is not None:
            outputs = maybe_redact(
                {
                    "answer": result.answer,
                    "stopped_reason": result.stopped_reason,
                    "steps": result.steps,
                    "prompt_tokens": result.usage.prompt_tokens,
                    "completion_tokens": result.usage.completion_tokens,
                    "latency_s": result.latency_s,
                    "n_tool_calls": len(result.tool_calls),
                    "n_approvals": len(result.approvals),
                }
            )
            if result.stopped_reason not in ("final", "cancelled") and not error:
                error = f"stopped: {result.stopped_reason}"
        self.root.end(outputs=outputs, error=error)
        self.root.patch()
        client = getattr(self.root, "client", None) or get_client()
        self.root = None
        if hasattr(client, "flush"):
            client.flush()  # 짧게 끝나는 CLI 에서도 마지막 묶음이 올라가게

    def url(self) -> str | None:
        """방금 끝난(또는 진행 중인) 실행의 LangSmith 화면 주소. 조회에 실패하면 None."""
        try:
            if not self.last_run_id:
                return None
            client = get_client()
            return client.read_run(self.last_run_id).url if hasattr(client, "read_run") else None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ 모델 입력(provider 래퍼가 부른다)
    @_safe
    def llm_inputs(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, model: str | None) -> None:
        if self.root is None or self._llm is not None:
            return
        self._llm = self.root.create_child(
            name=f"llm.step{self._step}",
            run_type="llm",
            inputs=maybe_redact({"messages": messages}),
            start_time=_now(),
            extra={
                "metadata": {"step": self._step, **({"ls_model_name": model} if model else {})},
                "invocation_params": {"tools": tools or []},
            },
        )
        self._llm.post()

    # ------------------------------------------------------------------ 이벤트
    @_safe
    def on_event(self, ev: AgentEvent | dict[str, Any]) -> None:
        if self.root is None:
            return
        kind = ev.kind if isinstance(ev, AgentEvent) else ev["kind"]
        step = ev.step if isinstance(ev, AgentEvent) else ev.get("step")
        d = ev.data if isinstance(ev, AgentEvent) else ev.get("data", {})
        if kind in ("delta", "progress"):
            return
        d = maybe_redact(d)
        if kind == "step":
            self._step, self._step_start, self._llm = step, _now(), None
            _active.trace = self
        elif kind == "llm":
            self._on_llm(step, d)
        elif kind == "nudge":
            sp = self.root.create_child(name="loop.nudge", run_type="chain", inputs={"step": step, **d})
            sp.end(outputs={"action": "모델에게 다시 시도하라고 알림"})
            sp.post()
        elif kind == "tool_call":
            sp = self.root.create_child(
                name=str(d.get("name")),
                run_type="tool",
                inputs=d.get("arguments") or {},
                extra={"metadata": {"step": step, "call_id": d.get("id"), "parse_error": d.get("parse_error")}},
            )
            sp.post()
            self._tools.append(sp)
        elif kind in ("tool_result", "tool_error", "denied"):
            sp = self._pop_tool(d.get("name"))
            if sp is None:
                return
            if kind == "tool_result":
                out = {"result": d["result"]} if "result" in d else {"preview": d.get("preview")}
                sp.end(outputs={**out, "chars": d.get("chars")})
            elif kind == "tool_error":
                sp.end(error=str(d.get("error") or "tool error"))
            else:
                sp.end(outputs={"denied": True, "tier": d.get("tier")})
            sp.patch()
        elif kind == "approval_request":
            self._approval = self.root.create_child(
                name=f"human.approval.{d.get('name')}",
                run_type="chain",
                inputs={"tool": d.get("name"), "arguments": d.get("arguments"), "tier": d.get("tier")},
            )
            self._approval.post()
        elif kind == "approval_result":
            if self._approval is not None:
                self._approval.end(outputs={"approved": bool(d.get("approved"))})
                self._approval.patch()
                self._approval = None
            if not d.get("approved"):
                sp = self._pop_tool(d.get("name"))
                if sp is not None:
                    sp.end(outputs={"not_approved": True})
                    sp.patch()

    def _on_llm(self, step: int, d: dict[str, Any]) -> None:
        sp = self._llm
        if sp is None:  # provider 래퍼를 거치지 않은 경로(LangGraph 루프의 ChatOpenAI): 입력 없이 결과만 남긴다
            sp = self.root.create_child(
                name=f"llm.step{step}",
                run_type="llm",
                inputs={"note": "이 루프에서는 모델 입력을 수집하지 않습니다(HARNESS_LOOP=native 에서 수집)."},
                start_time=self._step_start or _now(),
                extra={"metadata": {"step": step}},
            )
            sp.post()
        calls = [
            {
                "id": c.get("id"),
                "type": "function",
                "function": {
                    "name": c.get("name"),
                    "arguments": json.dumps(c.get("arguments") or {}, ensure_ascii=False, default=str),
                },
            }
            for c in (d.get("tool_calls") or [])
        ]
        message: dict[str, Any] = {"role": "assistant", "content": d.get("text") or ""}
        if calls:
            message["tool_calls"] = calls
        pt, ct = d.get("prompt_tokens") or 0, d.get("completion_tokens") or 0
        meta = {k: d[k] for k in ("model", "route", "finish", "latency_s") if d.get(k) is not None}
        if d.get("model"):
            meta["ls_model_name"] = d["model"]
        sp.end(
            outputs={
                "choices": [{"message": message, "finish_reason": d.get("finish")}],
                "usage_metadata": {"input_tokens": pt, "output_tokens": ct, "total_tokens": pt + ct},
            },
            metadata=meta,
        )
        sp.patch()
        self._llm = None

    def _pop_tool(self, name: str | None) -> Any:
        for i in range(len(self._tools) - 1, -1, -1):
            if name is None or self._tools[i].name == name:
                return self._tools.pop(i)
        return self._tools.pop() if self._tools else None

    def _close_open(self, why: str) -> None:
        for sp in [self._llm, self._approval, *self._tools]:
            if sp is not None:
                sp.end(error=why)
                sp.patch()
        self._llm, self._approval, self._tools = None, None, []


# ----------------------------------------------------------------------------- 붙이기
def _patch_provider(provider: Any) -> None:
    """provider.complete 를 한 번만 감싼다. 클래스는 그대로라 isinstance 검사(LangGraph 어댑터 선택 등)가 깨지지 않는다."""
    if getattr(provider, "_langsmith_patched", False):
        return
    inner = provider.complete

    def complete(messages, tools=None, *a, **k):
        trace = getattr(_active, "trace", None)
        if trace is not None:
            trace.llm_inputs(messages, tools, getattr(provider, "model", None))
        return inner(messages, tools, *a, **k)

    try:
        provider.complete = complete
        provider._langsmith_patched = True
    except Exception:  # noqa: BLE001  (속성을 못 붙이는 객체면 입력 수집만 건너뛴다)
        pass


def attach(agent: Any, provider: Any, meta: dict[str, Any] | None = None) -> LangSmithTrace:
    """만들어진 에이전트에 실시간 트레이스를 붙인다. agent.run 과 agent.on_event 를 감싼다."""
    get_client()  # 키·주소 문제는 실행 전에 드러낸다
    trace = LangSmithTrace(meta)
    _patch_provider(provider)
    inner_run = agent.run

    def on_event(ev: Any) -> None:
        trace.on_event(ev)
        nxt = (
            on_event.next
        )  # CLI 처럼 뒤에서 agent.on_event 를 바꿔도 이 래퍼가 앞에 남도록 다음 수신자를 속성으로 둔다
        if nxt:
            nxt(ev)

    on_event.next = agent.on_event  # type: ignore[attr-defined]
    agent.on_event = on_event

    def run(user_message: str, history=None, *a, **k):
        trace.begin(user_message, len(history or []))
        try:
            res = inner_run(user_message, history, *a, **k)
        except BaseException as e:
            trace.finish(error=f"{type(e).__name__}: {e}")
            raise
        finally:
            _active.trace = None
        trace.finish(res)
        return res

    agent.run = run
    agent.langsmith = trace
    return trace
