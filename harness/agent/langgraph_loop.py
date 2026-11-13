"""두 번째 에이전트 루프: LangGraph StateGraph 위에 기본 루프와 같은 운영 층을 올린다(ADR-036).

선택은 HARNESS_LOOP=langgraph 또는 CLI --loop langgraph 로만 한다(agent.factory). 기본 루프 loop.Agent 와 생성자·run()·
AgentResult·이벤트가 같아서 서비스(SSE·결재 API·잡 큐·트레이스)·CLI·MCP·A2A·평가 러너는 어느 루프인지 모른다.

그래프:
    START → agent ──(tool_calls)──→ tools ──(결재 필요)──→ approve(interrupt) ──→ tools
              │                       └──(다음 스텝)──→ agent | wrap_up | END(오류 과다)
              ├──(글로 쓴 도구 · 빈 출력)──→ nudge ──→ agent | wrap_up
              └──(최종 답 · 취소 · 모델 오류)──→ END

운영 층은 Agent 의 메서드를 그대로 쓴다(복사하지 않는다): 도구 실행·권한 판정·결과 절단·이벤트(_execute), 중복 제거·스텝당 상한
(_dedupe_and_cap), 잘린 호출 무시(_drop_garbage_calls), 글로 쓴 도구 패턴(_text_tool_pattern), 컨텍스트 예산(context.compact),
글로 쓴 툴콜 건지기(providers.salvage_text_tool_calls), 결과 조립(_result). ToolNode 를 쓰지 않는 이유가 바로 이 층이다.
결재만 다르다: 도구 노드가 결재가 필요한 호출을 만나면 approve 노드의 `interrupt` 로 그래프를 멈추고(체크포인터 InMemorySaver),
run() 이 기존 approval_handler(CLI y/n · 서비스 브로커 · 평가 auto_deny)를 불러 `Command(resume=결정)` 으로 재개한다.
모델은 OpenAI 호환 프로바이더(local · openai · compat)를 ChatOpenAI 로 연결하고, 그 밖의 Provider 구현(테스트 대본 등)은
ProviderChatModel 어댑터로 감싼다. route:(호출 단위 모델 전환)와 anthropic: 은 첫 판에서 지원하지 않는다(ADR-036 한계).

이 모듈은 선택 의존성(uv sync --extra langgraph)이 있어야 import 된다. 기본 루프와 기본 설치는 이 모듈을 import 하지 않는다.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    convert_to_messages,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from ..tools.permissions import Decision
from .context import compact
from .loop import (
    ANSWER_CANCELLED,
    ANSWER_TOO_MANY_TOOL_ERRORS,
    NUDGE_TEXT_TOOL,
    NUDGE_TRUNCATED,
    WRAP_UP_PROMPT,
    Agent,
)
from .providers import _parse_args, _with_harmony, salvage_text_tool_calls
from .types import AgentEvent, AgentResult, LLMResponse, ToolCall, Usage


# ----------------------------------------------------------------------------- 메시지 변환
def calls_from_message(msg: AIMessage) -> list[ToolCall]:
    """LangChain AIMessage(또는 스트림을 합친 AIMessageChunk) → 우리 ToolCall.
    스트림 조각이 있으면 원문 인자 문자열을 기본 루프와 같은 _parse_args 로 읽는다. LangChain 은 잘린 JSON 을 '복구' 해 버려서
    소형 모델이 `{` 로 끊은 쓰레기 호출을 못 잡는다(ADR-004 의 잘린 호출 무시가 그 신호를 쓴다)."""
    chunks = getattr(msg, "tool_call_chunks", None)
    if isinstance(msg, AIMessageChunk) and chunks:
        slots: dict[int, dict[str, Any]] = {}
        for ch in chunks:
            slot = slots.setdefault(ch.get("index") or 0, {"id": None, "name": "", "args": ""})
            slot["id"] = slot["id"] or ch.get("id")
            slot["name"] += ch.get("name") or ""
            slot["args"] += ch.get("args") or ""
        out = []
        for idx in sorted(slots):
            s = slots[idx]
            args, err = _parse_args(s["args"])
            out.append(ToolCall(id=s["id"] or f"call_{idx}", name=s["name"], arguments=args, parse_error=err))
        return out
    out = [
        ToolCall(id=tc.get("id") or f"call_{i}", name=tc["name"], arguments=dict(tc.get("args") or {}))
        for i, tc in enumerate(msg.tool_calls)
    ]
    for j, bad in enumerate(msg.invalid_tool_calls):
        raw = bad.get("args")
        err = bad.get("error") or f"인자 JSON 파싱 실패: {str(raw)[:200]}"
        out.append(
            ToolCall(id=bad.get("id") or f"call_bad{j}", name=bad.get("name") or "?", arguments={}, parse_error=err)
        )
    return out


def response_from_message(msg: AIMessage) -> LLMResponse:
    """AIMessage → 기본 루프가 프로바이더에서 받는 LLMResponse. 두 루프가 같은 자료형으로 보정·이벤트를 만들게 한다."""
    content = msg.content
    if not isinstance(content, str):
        content = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    um = msg.usage_metadata or {}
    meta = msg.response_metadata or {}
    return _with_harmony(
        LLMResponse(
            text=content or None,
            tool_calls=calls_from_message(msg),
            usage=Usage(
                prompt_tokens=um.get("input_tokens", 0) or 0, completion_tokens=um.get("output_tokens", 0) or 0
            ),
            finish_reason=meta.get("finish_reason"),
        )
    )


def message_from_response(resp: LLMResponse) -> AIMessage:
    """LLMResponse → AIMessage(ProviderChatModel 어댑터용). parse_error 는 invalid_tool_calls 로 가져가 왕복이 정확하다."""
    return AIMessage(
        content=resp.text or "",
        tool_calls=[
            {"name": c.name, "args": c.arguments, "id": c.id, "type": "tool_call"}
            for c in resp.tool_calls
            if not c.parse_error
        ],
        invalid_tool_calls=[
            {"name": c.name, "args": None, "id": c.id, "error": c.parse_error, "type": "invalid_tool_call"}
            for c in resp.tool_calls
            if c.parse_error
        ],
        response_metadata={"finish_reason": resp.finish_reason, "model_name": resp.model},
        usage_metadata={
            "input_tokens": resp.usage.prompt_tokens,
            "output_tokens": resp.usage.completion_tokens,
            "total_tokens": resp.usage.prompt_tokens + resp.usage.completion_tokens,
        },
    )


def to_openai_dicts(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """그래프 상태 → 기본 루프와 같은 모양의 OpenAI 메시지 목록(compact 입력, AgentResult.messages, 어댑터 호출)."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if isinstance(m, SystemMessage):
            out.append({"role": "system", "content": m.content})
        elif isinstance(m, HumanMessage):
            out.append({"role": "user", "content": m.content})
        elif isinstance(m, ToolMessage):
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content})
        elif isinstance(m, AIMessage):
            calls = calls_from_message(m)
            content = m.content if isinstance(m.content, str) else str(m.content)
            out.append(
                Agent._assistant_message(content or None, calls) if calls else {"role": "assistant", "content": content}
            )
    return out


# ----------------------------------------------------------------------------- 모델 연결
class ProviderChatModel(BaseChatModel):
    """우리 Provider(complete(messages, tools) -> LLMResponse) 를 LangChain 채팅 모델로 감싼다.
    OpenAI 호환이 아닌 Provider 구현(테스트의 대본 프로바이더 등)이 LangGraph 루프를 그대로 쓰게 한다."""

    provider: Any
    tool_schemas: list[dict[str, Any]] | None = None

    def bind_tools(self, tools, **kwargs):  # type: ignore[override]
        return self.model_copy(update={"tool_schemas": list(tools) or None})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        resp = self.provider.complete(to_openai_dicts(messages), self.tool_schemas)
        return ChatResult(generations=[ChatGeneration(message=message_from_response(resp))])

    @property
    def _llm_type(self) -> str:
        return "harness-provider"


def chat_model_for(provider: Any) -> BaseChatModel:
    """프로바이더 설정(local · openai:모델 · compat:주소|모델)으로 만든 Provider 를 LangChain 모델로.
    OpenAI 호환은 ChatOpenAI(같은 주소·키·모델·샘플링), 그 밖은 ProviderChatModel 어댑터. route:·anthropic: 은 거절(ADR-036 한계)."""
    from .providers import AnthropicProvider, OpenAICompatProvider, RoutingProvider

    if isinstance(provider, RoutingProvider):
        raise ValueError(
            "LangGraph 루프는 route:(호출 단위 모델 전환) 프로바이더를 지원하지 않습니다. "
            "기본 루프(HARNESS_LOOP=native)를 쓰거나 local/openai/compat 하나를 지정하세요 (ADR-036 한계)."
        )
    if isinstance(provider, AnthropicProvider):
        raise ValueError(
            "LangGraph 루프는 anthropic: 프로바이더를 지원하지 않습니다(langchain-anthropic 미포함, ADR-036 한계)."
        )
    if isinstance(provider, OpenAICompatProvider):
        from langchain_openai import ChatOpenAI

        client = provider._client  # 기본 루프가 만든 같은 주소·키(오프라인 검사를 이미 거쳤다)
        kw: dict[str, Any] = dict(
            model=provider.model,
            base_url=str(client.base_url),
            api_key=client.api_key,
            timeout=300,
            max_retries=1,
            stream_usage=True,
        )
        if provider.extra_body:
            kw["extra_body"] = provider.extra_body
        # ChatOpenAI 는 출력 상한을 늘 max_completion_tokens 로 보낸다(llama-server 도 받는다, 2026-11-14 확인).
        # gpt-5·o 시리즈는 temperature 를 바꿀 수 없다(providers.OpenAICompatProvider.reasoning_api 와 같은 규칙)
        kw["max_completion_tokens"] = provider.max_tokens
        if not provider.reasoning_api:
            kw["temperature"] = provider.temperature
        return ChatOpenAI(**kw)
    if hasattr(provider, "complete"):
        return ProviderChatModel(provider=provider)
    raise TypeError(f"LangGraph 루프가 쓸 수 없는 프로바이더: {type(provider).__name__}")


# ----------------------------------------------------------------------------- 그래프 상태
class LoopState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    step: int
    nudges: int
    truncations: int
    tool_errors: int
    nudge_reason: str | None  # agent 노드가 정하고 조건 분기가 읽는다: truncated_empty | text_tool_pattern
    last_text: str
    last_completion_tokens: int
    batch_note: str | None  # 중복 제거·상한의 [시스템] 메모. 그 스텝의 마지막 도구 결과 끝에 붙인다
    decisions: dict[str, bool]  # 이 스텝에서 사람이 결정한 결재 {call_id: 승인 여부}
    awaiting: dict[str, Any] | None  # 결재를 기다리는 호출(approve 노드가 interrupt 로 올린다)
    answer: str
    stopped: str


@dataclass
class _RunContext:
    """run() 한 번의 기록. 그래프 상태에 넣지 않는 것들(이벤트·도구 기록·토큰·결재 기록)."""

    t0: float
    should_cancel: Callable[[], bool] | None = None
    events: list[AgentEvent] = field(default_factory=list)
    tool_log: list[dict[str, Any]] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    decisions: dict[str, bool] = field(default_factory=dict)
    current_call_id: str | None = None
    emitted_calls: set[tuple[int, str]] = field(default_factory=set)


class LangGraphAgent(Agent):
    """loop.Agent 와 같은 인터페이스. 루프만 StateGraph 이고 운영 층은 Agent 의 메서드다.

    chat_model 을 주지 않으면 provider 로부터 만든다(chat_model_for). 한 인스턴스는 한 번에 하나의 run() 만 돈다
    (서비스는 실행마다 새로 만들고, CLI·평가는 순차 호출한다). 기본 루프와 같은 전제다.
    """

    def __init__(
        self,
        provider: Any,
        registry: Any,
        system_prompt: str,
        *,
        chat_model: BaseChatModel | None = None,
        stream: bool = True,
        **kw: Any,
    ):
        super().__init__(provider, registry, system_prompt, **kw)
        self._llm = chat_model or chat_model_for(provider)
        self._model_name = getattr(provider, "model", None) or getattr(self._llm, "model_name", "langgraph")
        schemas = registry.schemas()  # 기본 루프가 보내는 것과 같은 스키마(파괴 도구도 포함, 실행 시점에 정책이 막는다)
        self._llm_tools = self._llm.bind_tools(schemas) if schemas else self._llm
        # 기본 루프의 supports_stream 과 같은 뜻: 모델이 진짜 스트리밍을 구현했을 때만 delta 를 흘린다(어댑터는 한 덩이로 온다)
        self._stream = stream and type(self._llm)._stream is not BaseChatModel._stream
        self._checkpointer = InMemorySaver()
        self._graph = self._build_graph()
        self._ctx: _RunContext | None = None

    # ------------------------------------------------------------------ 그래프
    def _build_graph(self):
        g = StateGraph(LoopState)
        g.add_node("agent", self._agent_node)
        g.add_node("tools", self._tools_node)
        g.add_node("approve", self._approve_node)
        g.add_node("nudge", self._nudge_node)
        g.add_node("wrap_up", self._wrap_up_node)
        g.add_edge(START, "agent")
        g.add_conditional_edges("agent", self._after_agent, {"tools": "tools", "nudge": "nudge", END: END})
        g.add_conditional_edges(
            "tools", self._next_step, {"approve": "approve", "agent": "agent", "wrap_up": "wrap_up", END: END}
        )
        g.add_edge("approve", "tools")
        g.add_conditional_edges("nudge", self._next_step, {"agent": "agent", "wrap_up": "wrap_up", END: END})
        g.add_edge("wrap_up", END)
        return g.compile(checkpointer=self._checkpointer)

    def graph(self):
        """컴파일된 그래프(그림·검사용). `agent.graph().get_graph().draw_mermaid()`"""
        return self._graph

    # ------------------------------------------------------------------ 실행
    def run(
        self,
        user_message: str,
        history: list[dict[str, Any]] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> AgentResult:
        ctx = _RunContext(t0=time.perf_counter(), should_cancel=should_cancel)
        self._ctx = ctx
        thread_id = uuid.uuid4().hex
        config = {
            "configurable": {"thread_id": thread_id},
            # 한 스텝 = agent + tools (+ approve × 호출 수, nudge). 스텝 상한은 우리 max_steps 가 관리하고 이 값은 안전망
            "recursion_limit": self.max_steps * (4 + self.max_calls_per_step) + 10,
        }
        init: LoopState = {
            "messages": [
                SystemMessage(content=self.system_prompt),
                *convert_to_messages(history or []),
                HumanMessage(content=user_message),
            ],
            "step": 0,
            "nudges": 0,
            "truncations": 0,
            "tool_errors": 0,
            "nudge_reason": None,
            "batch_note": None,
            "decisions": {},
            "awaiting": None,
            "answer": "",
            "stopped": "",
        }
        try:
            state = self._graph.invoke(init, config)
            while state.get("__interrupt__"):
                # 결재 대기: 그래프는 체크포인트에 멈춰 있고, 사람의 결정은 기존 핸들러가 받는다
                request = state["__interrupt__"][0].value
                decision = self._ask_human(request)
                state = self._graph.invoke(Command(resume=decision), config)
        finally:
            self._ctx = None
            try:
                self._checkpointer.delete_thread(thread_id)
            except Exception:
                pass
        return self._result(
            state.get("answer", ""),
            state.get("step", 0),
            state.get("stopped") or "max_steps",
            ctx.tool_log,
            ctx.approvals,
            ctx.events,
            ctx.usage,
            ctx.t0,
            to_openai_dicts(state["messages"]),
        )

    def _emit(self, kind: str, step: int, **data: Any) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        if kind == "tool_call":
            # 결재가 필요한 호출은 run() 이 interrupt 시점에 먼저 알린다(사람 대기가 도구 스팬 안에 들어가게, 기본 루프와 같은 순서).
            # 재개 뒤 _execute 가 같은 호출을 다시 알리면 한 번만 남긴다.
            key = (step, str(data.get("id")))
            if key in ctx.emitted_calls:
                return
            ctx.emitted_calls.add(key)
        ev = AgentEvent(kind=kind, step=step, data=data)  # type: ignore[arg-type]
        ctx.events.append(ev)
        if self.on_event:
            self.on_event(ev)

    def _ask_human(self, request: dict[str, Any]) -> bool:
        """interrupt 가 올린 결재 요청을 기존 approval_handler 에 묻는다. 이벤트 순서는 기본 루프와 같다:
        tool_call → approval_request → (사람 대기) → approval_result → (재개 뒤) tool_result."""
        tool = self.registry.get(request["name"])
        args = tool.validate(request["arguments"])
        step = request["step"]
        self._emit(
            "tool_call", step, id=request["call_id"], name=tool.name, arguments=request["arguments"], parse_error=None
        )
        self._emit("approval_request", step, name=tool.name, arguments=args.model_dump(), tier=str(tool.tier))
        approved = bool(self.approval_handler(tool, args))
        self._emit("approval_result", step, name=tool.name, approved=approved)
        return approved

    def _approve(self, tool, args, step: int, emit, approvals: list) -> bool:
        """결재 단계 치환: 그래프가 interrupt 로 멈춰 사람에게 물은 결정을 돌려준다. 이벤트는 _ask_human 이 이미 냈다.
        그래프 밖에서 _execute 가 불리면(결정이 없으면) 기본 루프와 같이 핸들러에 바로 묻는다."""
        ctx = self._ctx
        if ctx is None or ctx.current_call_id not in ctx.decisions:
            return super()._approve(tool, args, step, emit, approvals)
        approved = ctx.decisions[ctx.current_call_id]
        approvals.append({"step": step, "name": tool.name, "arguments": args.model_dump(), "approved": approved})
        return approved

    # ------------------------------------------------------------------ 노드
    def _invoke_model(self, messages: list[BaseMessage], step: int, with_tools: bool = True) -> AIMessage:
        model = self._llm_tools if with_tools else self._llm
        if not self._stream:
            return model.invoke(messages)
        acc: AIMessage | None = None
        for chunk in model.stream(
            messages
        ):  # 토큰 조각은 delta 이벤트로 즉시 흘린다(SSE·CLI 가 기본 루프와 같이 받는다)
            piece = chunk.content if isinstance(chunk.content, str) else ""
            if piece:
                self._emit("delta", step, text=piece)
            acc = chunk if acc is None else acc + chunk  # type: ignore[operator]
        return acc if acc is not None else AIMessage(content="")

    def _compacted(self, messages: list[AnyMessage]) -> tuple[list[AnyMessage], list[AnyMessage]]:
        """컨텍스트 예산: 기본 루프의 compact 를 그대로 적용하고, 바뀐 tool 메시지는 같은 id 로 상태에서 교체한다."""
        oai = to_openai_dicts(messages)
        squeezed = compact(oai, self.context_budget_tokens)
        if squeezed is oai:
            return list(messages), []
        out, replaced = list(messages), []
        for i, (before, after) in enumerate(zip(oai, squeezed)):
            if before is not after and isinstance(messages[i], ToolMessage):
                m = ToolMessage(content=after["content"], tool_call_id=messages[i].tool_call_id, id=messages[i].id)
                out[i] = m
                replaced.append(m)
        return out, replaced

    def _agent_node(self, state: LoopState) -> dict[str, Any]:
        ctx = self._ctx
        step = state["step"] + 1
        if ctx and ctx.should_cancel and ctx.should_cancel():
            self._emit("stopped", step, reason="cancelled")
            return {"step": step, "stopped": "cancelled", "answer": ANSWER_CANCELLED}
        self._emit("step", step)
        messages, replaced = self._compacted(state["messages"])
        t_call = time.perf_counter()
        try:
            msg = self._invoke_model(messages, step)
        except Exception as e:  # 네트워크/프로바이더 오류: 기본 루프와 같은 답·이벤트
            self._emit("stopped", step, reason="provider_error", error=str(e))
            return {"step": step, "stopped": "provider_error", "answer": f"모델 호출 오류: {e}", "messages": replaced}
        resp = response_from_message(msg)
        if ctx:
            ctx.usage.add(resp.usage, model=self._model_name)
        self._emit(
            "llm",
            step,
            text=resp.text,
            tool_calls=[tc.model_dump() for tc in resp.tool_calls],
            finish=resp.finish_reason,
            prompt_tokens=resp.usage.prompt_tokens,
            completion_tokens=resp.usage.completion_tokens,
            latency_s=round(time.perf_counter() - t_call, 2),
        )
        # 소형 모델 실패 모드 보정(ADR-004): 기본 루프와 같은 함수, 같은 순서. 기록되는 assistant 메시지엔 실행할 호출만 남는다
        calls = resp.tool_calls or salvage_text_tool_calls(resp.text)
        calls = self._drop_garbage_calls(calls, step, self._emit)
        calls, note = self._dedupe_and_cap(calls, step, self._emit)
        if calls:
            ai = message_from_response(
                LLMResponse(
                    text=resp.text if not resp.tool_calls else None, tool_calls=calls, finish_reason=resp.finish_reason
                )
            )
            return {"step": step, "messages": [*replaced, ai], "batch_note": note, "nudge_reason": None}
        text = (resp.text or "").strip()
        if not text and resp.finish_reason == "length" and state["truncations"] < self.max_truncation_retries:
            return {
                "step": step,
                "messages": replaced,
                "nudge_reason": "truncated_empty",
                "last_text": text,
                "last_completion_tokens": resp.usage.completion_tokens,
            }
        if state["nudges"] < self.max_nudges and self._text_tool_pattern.search(text):
            return {"step": step, "messages": replaced, "nudge_reason": "text_tool_pattern", "last_text": text}
        self._emit("final", step, answer=text)
        return {"step": step, "messages": [*replaced, AIMessage(content=text)], "answer": text, "stopped": "final"}

    def _after_agent(self, state: LoopState) -> str:
        if state.get("stopped"):
            return END
        if state.get("nudge_reason"):
            return "nudge"
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and (last.tool_calls or last.invalid_tool_calls):
            return "tools"
        return END

    def _nudge_node(self, state: LoopState) -> dict[str, Any]:
        """agent 노드 뒤의 조건 분기: 도구를 글로만 쓴 답은 1회 되묻고(ADR-004), 빈 출력(길이 제한)은 1회 짧게 되묻는다(ADR-013)."""
        step, text = state["step"], state.get("last_text", "")
        if state["nudge_reason"] == "truncated_empty":
            self._emit(
                "nudge", step, reason="truncated_empty", completion_tokens=state.get("last_completion_tokens", 0)
            )
            return {
                "messages": [HumanMessage(content=NUDGE_TRUNCATED)],
                "truncations": state["truncations"] + 1,
                "nudge_reason": None,
            }
        self._emit("nudge", step, reason="text_tool_pattern", text_head=text[:200])
        return {
            "messages": [AIMessage(content=text), HumanMessage(content=NUDGE_TEXT_TOOL)],
            "nudges": state["nudges"] + 1,
            "nudge_reason": None,
        }

    def _approval_request(self, call: ToolCall, step: int) -> dict[str, Any] | None:
        """이 호출이 사람 결재를 필요로 하면 요청서(interrupt 값), 아니면 None. 부수효과 없음(approve 노드가 재실행돼도 안전)."""
        tool = self.registry.get(call.name)
        if tool is None or call.parse_error:
            return None
        try:
            args = tool.validate(call.arguments)
        except ValidationError:
            return None
        if self.policy.decide(tool, args) != Decision.REQUIRE_APPROVAL:
            return None
        return {
            "call_id": call.id,
            "name": call.name,
            "arguments": call.arguments,
            "tier": str(tool.tier),
            "step": step,
        }

    def _tools_node(self, state: LoopState) -> dict[str, Any]:
        """커스텀 도구 노드(ToolNode 대신). 결재가 필요한 호출이 남아 있으면 먼저 approve 로 보내고, 전부 결정된 뒤 순서대로 실행한다.
        실행은 기본 루프의 _execute: 정책 판정(read 자유 · write 결재 · destructive 차단), 인자 검증, 4,000자 절단, 진행률, 이벤트."""
        ctx = self._ctx
        assert ctx is not None
        step = state["step"]
        ai = state["messages"][-1]
        calls = calls_from_message(ai) if isinstance(ai, AIMessage) else []
        decisions = state.get("decisions") or {}
        for call in calls:
            request = self._approval_request(call, step)
            if request and call.id not in decisions:
                return {"awaiting": request}
        ctx.decisions = decisions
        note = state.get("batch_note")
        out: list[AnyMessage] = []
        errors = 0
        for i, call in enumerate(calls):
            ctx.current_call_id = call.id
            content, ok = self._execute(call, step, self._emit, ctx.tool_log, ctx.approvals)
            if not ok:
                errors += 1
            if note and i == len(calls) - 1:
                content += "\n\n" + note
            out.append(ToolMessage(content=content, tool_call_id=call.id, name=call.name))
        ctx.current_call_id = None
        total = state.get("tool_errors", 0) + errors
        update: dict[str, Any] = {
            "messages": out,
            "tool_errors": total,
            "batch_note": None,
            "awaiting": None,
            "decisions": {},
        }
        if total > self.max_tool_errors:
            self._emit("stopped", step, reason="too_many_tool_errors")
            update.update(stopped="too_many_tool_errors", answer=ANSWER_TOO_MANY_TOOL_ERRORS)
        return update

    def _approve_node(self, state: LoopState) -> dict[str, Any]:
        """사람 결재: interrupt 로 그래프를 멈춘다. run() 이 핸들러에게 물은 결정이 Command(resume=…) 로 돌아온다."""
        request = state["awaiting"]
        assert request is not None
        decision = interrupt(request)
        return {"decisions": {**(state.get("decisions") or {}), request["call_id"]: bool(decision)}, "awaiting": None}

    def _next_step(self, state: LoopState) -> str:
        if state.get("awaiting"):
            return "approve"
        if state.get("stopped"):
            return END
        if state["step"] >= self.max_steps:
            return "wrap_up"
        return "agent"

    def _wrap_up_node(self, state: LoopState) -> dict[str, Any]:
        """스텝 소진: 도구 없이 마무리 답변 한 번(기본 루프와 같은 문구·같은 stopped_reason)."""
        ctx = self._ctx
        step = state["step"]
        prompt = HumanMessage(content=WRAP_UP_PROMPT)
        try:
            msg = self._invoke_model([*state["messages"], prompt], step, with_tools=False)
            resp = response_from_message(msg)
            if ctx:
                ctx.usage.add(resp.usage, model=self._model_name)
            answer = (resp.text or "").strip()
        except Exception as e:
            answer = f"스텝 한도 도달 후 마무리 호출 실패: {e}"
        self._emit("stopped", step, reason="max_steps")
        return {"messages": [prompt, AIMessage(content=answer)], "answer": answer, "stopped": "max_steps"}
