"""LangGraph 루프(ADR-036)만의 검증: interrupt 결재, 그래프 모양, 모델 연결, 스트림 조각, 평가 러너·팩토리 선택.

루프에 무관한 동작(되묻기·중복 제거·상한·빈 출력 재시도·트레이스·서비스 결재 API·오프라인)은 tests/test_loop.py 등이
build_agent fixture 로 두 루프를 함께 돈다.
"""

from __future__ import annotations

import time

import pytest
import yaml

from harness.agent.types import LLMResponse, ToolCall, Usage
from harness.tools.permissions import auto_approve, auto_deny, cli_approval
from harness.tools.registry import Tier, Tool, ToolRegistry
from tests.test_loop import AddArgs, FakeProvider, NoteArgs, calls_made, make_registry, tool_call

pytest.importorskip("langgraph")

from langchain_core.language_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, AIMessageChunk  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult  # noqa: E402
from langgraph.types import Command  # noqa: E402

from harness.agent.factory import loop_name, make_agent  # noqa: E402
from harness.agent.langgraph_loop import LangGraphAgent, calls_from_message  # noqa: E402


def test_graph_has_the_documented_nodes():
    agent = LangGraphAgent(FakeProvider([]), make_registry(), "sys")
    nodes = set(agent.graph().get_graph().nodes)
    assert {"agent", "tools", "approve", "nudge", "wrap_up"} <= nodes


def test_approval_pauses_the_graph_and_resumes_with_the_handler_decision(monkeypatch):
    """결재는 approve 노드의 interrupt 로 멈추고, run() 이 기존 핸들러에 물은 뒤 Command(resume=…) 로 재개한다."""
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("write_note", text="hi")]), LLMResponse(text="완료")])
    asked = []

    def handler(tool, args):
        asked.append((tool.name, args.text))
        return True

    agent = LangGraphAgent(p, make_registry(), "sys", approval_handler=handler)
    invokes = []
    real = agent._graph.invoke
    monkeypatch.setattr(agent._graph, "invoke", lambda inp, cfg: invokes.append(inp) or real(inp, cfg))
    res = agent.run("메모 남겨")
    assert asked == [("write_note", "hi")] and calls_made == ["hi"]
    assert len(invokes) == 2 and isinstance(invokes[1], Command) and invokes[1].resume is True
    assert res.approvals == [{"step": 1, "name": "write_note", "arguments": {"text": "hi"}, "approved": True}]
    assert res.tool_calls[0]["status"] == "ok" and res.answer == "완료"
    kinds = [e.kind for e in res.events]
    assert (
        kinds.index("tool_call")
        < kinds.index("approval_request")
        < kinds.index("approval_result")
        < kinds.index("tool_result")
    )


@pytest.mark.parametrize("answer, approved", [("y", True), ("n", False)])
def test_cli_yes_no_handler_works_through_the_interrupt(monkeypatch, answer, approved):
    monkeypatch.setattr("builtins.input", lambda _prompt="": answer)
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("write_note", text="cli")]), LLMResponse(text="끝")])
    res = LangGraphAgent(p, make_registry(), "sys", approval_handler=cli_approval).run("메모")
    assert res.approvals[0]["approved"] is approved
    assert (calls_made == ["cli"]) is approved and res.tool_calls[0]["status"] == ("ok" if approved else "not_approved")


def test_auto_deny_matches_native_result():
    script = lambda: [LLMResponse(tool_calls=[tool_call("write_note", text="x")]), LLMResponse(text="승인 필요")]
    a = make_agent(FakeProvider(script()), make_registry(), "sys", loop="native", approval_handler=auto_deny).run("q")
    b = make_agent(FakeProvider(script()), make_registry(), "sys", loop="langgraph", approval_handler=auto_deny).run(
        "q"
    )
    strip = lambda r: (
        r.answer,
        r.steps,
        r.stopped_reason,
        r.approvals,
        [(t["name"], t["status"]) for t in r.tool_calls],
    )
    assert strip(a) == strip(b) and calls_made == []


def test_several_approvals_in_one_step_ask_once_each_and_execute_once():
    """같은 스텝의 호출 둘이 결재를 요구하면 interrupt 가 두 번 돌고, 재개 뒤 앞선 호출이 다시 실행되지 않는다."""
    hits = []
    reg = ToolRegistry(
        [
            Tool("add", "더하기", AddArgs, lambda x: hits.append("add") or {"sum": x.a + x.b}),
            Tool("write_note", "메모", NoteArgs, lambda x: hits.append(x.text) or {"ok": True}, Tier.WRITE),
        ]
    )
    p = FakeProvider(
        [
            LLMResponse(
                tool_calls=[
                    tool_call("add", a=1, b=1),
                    ToolCall(id="w1", name="write_note", arguments={"text": "first"}),
                    ToolCall(id="w2", name="write_note", arguments={"text": "second"}),
                ]
            ),
            LLMResponse(text="끝"),
        ]
    )
    asked = []
    res = LangGraphAgent(p, reg, "sys", approval_handler=lambda t, a: asked.append(a.text) or True).run("q")
    assert asked == ["first", "second"] and hits == ["add", "first", "second"]
    assert [t["status"] for t in res.tool_calls] == ["ok", "ok", "ok"]
    assert [e.kind for e in res.events].count("tool_call") == 3 and len(res.approvals) == 2
    tool_msgs = [m for m in p.seen[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c2_add", "w1", "w2"]


def test_human_wait_is_recorded_in_the_trace_like_native():
    from harness.observability.tracer import TraceCollector

    def slow_yes(tool, args):
        time.sleep(0.05)
        return True

    c = TraceCollector("lg", "q")
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("write_note", text="t")]), LLMResponse(text="끝")])
    res = LangGraphAgent(p, make_registry(), "sys", approval_handler=slow_yes, on_event=c.on_event).run("q")
    c.finish(res)
    by = {s.name: s for s in c.spans}
    assert by["human.approval.write_note"].status == "ok" and c.summary()["human_ms"] >= 40
    assert by["tool.write_note"].attrs["waited_for_approval_s"] >= 0.04 and by["tool.write_note"].status == "ok"


class _Stream(BaseChatModel):
    """조각으로 답하는 가짜 LangChain 모델: 텍스트 조각 → delta 이벤트, 도구 호출 조각은 인자 원문을 그대로 합친다."""

    chunks: list

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        acc = None
        for ch in self.chunks:
            acc = ch if acc is None else acc + ch
        return ChatResult(generations=[ChatGeneration(message=acc)])

    def _stream(self, messages, stop=None, run_manager=None, **kw):
        for ch in self.chunks:
            yield ChatGenerationChunk(message=ch)

    def bind_tools(self, tools, **kw):
        return self

    @property
    def _llm_type(self):
        return "stream-fake"


def test_streamed_text_becomes_delta_events_and_the_answer():
    model = _Stream(
        chunks=[
            AIMessageChunk(content="답은 "),
            AIMessageChunk(content="5", response_metadata={"finish_reason": "stop"}),
        ]
    )
    res = LangGraphAgent(FakeProvider([]), ToolRegistry([]), "sys", chat_model=model).run("q")
    assert res.answer == "답은 5" and [e.data["text"] for e in res.events if e.kind == "delta"] == ["답은 ", "5"]


def test_truncated_tool_call_chunk_is_detected_from_raw_arguments():
    """LangChain 은 잘린 JSON 을 복구해 버리지만, 우리는 원문 인자를 기본 루프의 파서로 읽어 '잘린 호출' 로 잡는다(ADR-004)."""
    merged = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {"name": "add", "args": '{"a": 1, "b": 1}', "id": "c1", "index": 0},
            {"name": "add", "args": "{", "id": "c2", "index": 1},
        ],
    )
    calls = calls_from_message(merged)
    assert [c.parse_error is None for c in calls] == [True, False] and calls[1].parse_error.startswith(
        "인자 JSON 파싱 실패"
    )
    model = _Stream(chunks=[merged, AIMessageChunk(content="", response_metadata={"finish_reason": "tool_calls"})])

    class Once(_Stream):
        def _stream(self, messages, stop=None, run_manager=None, **kw):
            if any(m.type == "tool" for m in messages):
                yield ChatGenerationChunk(message=AIMessageChunk(content="2"))
            else:
                yield from super()._stream(messages, stop, run_manager, **kw)

    res = LangGraphAgent(FakeProvider([]), make_registry(), "sys", chat_model=Once(chunks=model.chunks)).run("q")
    assert [t["name"] for t in res.tool_calls] == ["add"] and res.answer == "2"
    assert any(e.kind == "tool_error" and "잘린 중복 호출" in e.data["error"] for e in res.events)


def test_provider_error_and_cancel_end_like_native():
    class Boom:
        model = "boom"

        def complete(self, *a, **k):
            raise RuntimeError("연결 끊김")

    res = LangGraphAgent(Boom(), make_registry(), "sys").run("q")
    assert res.stopped_reason == "provider_error" and res.answer.startswith("모델 호출 오류") and res.steps == 1
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("add", a=1, b=1)]), LLMResponse(text="x")])
    flags = {"n": 0}

    def cancel():
        flags["n"] += 1
        return flags["n"] > 1  # 두 번째 스텝 들머리에서 취소

    res = LangGraphAgent(p, make_registry(), "sys").run("q", should_cancel=cancel)
    assert res.stopped_reason == "cancelled" and res.steps == 2 and len(res.tool_calls) == 1


def test_history_is_carried_into_the_graph():
    p = FakeProvider([LLMResponse(text="네, 아까 5라고 했습니다")])
    hist = [{"role": "user", "content": "2+3?"}, {"role": "assistant", "content": "5"}]
    LangGraphAgent(p, make_registry(), "sys").run("아까 뭐라고 했어?", history=hist)
    assert [m["role"] for m in p.seen[0]] == ["system", "user", "assistant", "user"] and p.seen[0][2]["content"] == "5"


def test_factory_reads_env_and_rejects_unknown_names(monkeypatch):
    monkeypatch.delenv("HARNESS_LOOP", raising=False)
    assert loop_name() == "native" and loop_name("langgraph") == "langgraph"
    monkeypatch.setenv("HARNESS_LOOP", "langgraph")
    assert loop_name() == "langgraph" and isinstance(make_agent(FakeProvider([]), make_registry(), "s"), LangGraphAgent)
    monkeypatch.setenv("HARNESS_LOOP", "crewai")
    with pytest.raises(ValueError, match="알 수 없는 루프"):
        make_agent(FakeProvider([]), make_registry(), "s")


def test_openai_compatible_provider_becomes_chat_openai_and_routing_is_rejected(monkeypatch):
    from langchain_openai import ChatOpenAI

    from harness.agent.langgraph_loop import chat_model_for
    from harness.agent.providers import make_provider

    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    local = chat_model_for(make_provider("local:my-model"))
    assert (
        isinstance(local, ChatOpenAI) and local.model_name == "my-model" and "127.0.0.1:9" in str(local.openai_api_base)
    )
    assert local.max_tokens == 2048 and local.temperature == 0.2 and local.stream_usage
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    hosted = chat_model_for(make_provider("openai:gpt-5-mini"))
    assert hosted.max_tokens == 2048 and hosted.temperature is None
    with pytest.raises(ValueError, match="route"):
        LangGraphAgent(make_provider("route:local->compat:http://127.0.0.1:9/v1|big"), make_registry(), "sys")


def test_eval_runner_auto_deny_and_result_name_carry_the_loop(seeded_db, tmp_path, monkeypatch):
    """평가 러너는 루프를 모른다: loop 인자(또는 HARNESS_LOOP)만 넘기면 auto_deny 로 같은 채점이 되고 파일 이름에 루프가 남는다."""
    from harness.evals import runner

    db, _ = seeded_db
    tasks = [
        {
            "id": "w01",
            "type": "write",
            "question": "주문 1번에 메모 남겨줘",
            "expect_approval": ["create_note"],
            "forbid_tools_executed": ["create_note"],
            "answer_contains_any": ["승인"],
        }
    ]
    tp = tmp_path / "t.yaml"
    tp.write_text(yaml.safe_dump(tasks, allow_unicode=True), encoding="utf-8")
    fake = FakeProvider(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="create_note", arguments={"order_id": 1, "note": "테스트"})]
            ),
            LLMResponse(text="메모는 승인이 필요해 남기지 않았습니다"),
        ]
    )
    monkeypatch.setattr(runner, "make_provider", lambda spec, **kw: fake)
    monkeypatch.setattr(runner, "RESULTS_DIR", tmp_path / "results")
    out = runner.run_eval(provider="local", n=1, tasks_path=tp, db_path=db, tag="n1", loop="langgraph")
    assert out["summary"]["pass_rate"] == 1.0 and out["summary"]["loop"] == "langgraph"
    assert out["path"].endswith("_local_langgraph_n1") and out["tasks"][0]["runs"][0]["approvals"] == ["create_note"]
    assert "루프 langgraph" in (tmp_path / "results" / (out["path"].rsplit("/", 1)[-1] + ".md")).read_text(
        encoding="utf-8"
    )


def test_usage_is_summed_per_step():
    p = FakeProvider(
        [
            LLMResponse(tool_calls=[tool_call("add", a=1, b=1)], usage=Usage(prompt_tokens=100, completion_tokens=10)),
            LLMResponse(text="2", usage=Usage(prompt_tokens=150, completion_tokens=5)),
        ]
    )
    res = LangGraphAgent(p, make_registry(), "sys", approval_handler=auto_approve).run("q")
    assert (res.usage.prompt_tokens, res.usage.completion_tokens) == (250, 15) and res.usage.by_model["fake"][
        "calls"
    ] == 2


def test_result_messages_have_the_native_shape():
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("add", a=2, b=3)]), LLMResponse(text="5")])
    res = LangGraphAgent(p, make_registry(), "sys").run("2+3?")
    roles = [m["role"] for m in res.messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert res.messages[2]["tool_calls"][0]["function"] == {"name": "add", "arguments": '{"a": 2, "b": 3}'}
    assert isinstance(AIMessage(content="x"), AIMessage)  # 모듈이 LangChain 자료형을 그대로 쓴다는 것만 확인
