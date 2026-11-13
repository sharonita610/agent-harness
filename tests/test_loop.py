"""에이전트 루프 단위 테스트: 가짜 프로바이더로 스크립트된 응답을 흘려 넣는다.

Agent(...) 대신 build_agent fixture(tests/conftest.py)를 쓰는 테스트는 기본 루프와 LangGraph 루프 둘 다에서 돈다(ADR-036).
"""

from pydantic import BaseModel, Field

from harness.agent.types import LLMResponse, ToolCall
from harness.tools.permissions import auto_approve, auto_deny
from harness.tools.registry import Tier, Tool, ToolRegistry


class AddArgs(BaseModel):
    a: int
    b: int


class NoteArgs(BaseModel):
    text: str = Field(min_length=1)


calls_made: list[str] = []


def make_registry():
    calls_made.clear()
    return ToolRegistry(
        [
            Tool("add", "더하기", AddArgs, lambda x: {"sum": x.a + x.b}),
            Tool("write_note", "메모", NoteArgs, lambda x: calls_made.append(x.text) or {"ok": True}, Tier.WRITE),
            Tool("nuke", "삭제", NoteArgs, lambda x: calls_made.append("NUKE") or {"ok": True}, Tier.DESTRUCTIVE),
        ]
    )


class FakeProvider:
    name = "fake"
    model = "fake"

    def __init__(self, script):
        self.script = list(script)
        self.seen = []

    def complete(self, messages, tools=None):
        self.seen.append(list(messages))  # 스냅샷 (Agent 가 같은 리스트를 계속 수정함)
        return self.script.pop(0) if self.script else LLMResponse(text="끝")


def tool_call(name, **args):
    return ToolCall(id=f"c{len(args)}_{name}", name=name, arguments=args)


def test_tool_then_final(build_agent):
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("add", a=2, b=3)]), LLMResponse(text="답은 5")])
    res = build_agent(p, make_registry(), "sys").run("2+3?")
    assert res.answer == "답은 5" and res.steps == 2 and res.stopped_reason == "final"
    assert res.tool_calls[0]["status"] == "ok" and '"sum": 5' in res.tool_calls[0]["result_preview"]
    # 두 번째 호출 때 tool 결과가 메시지에 들어가 있어야 한다
    assert any(m["role"] == "tool" and '"sum": 5' in m["content"] for m in p.seen[1])


def test_validation_error_is_fed_back_and_counted(build_agent):
    p = FakeProvider(
        [
            LLMResponse(tool_calls=[tool_call("add", a="x", b=1)]),
            LLMResponse(tool_calls=[tool_call("add", a=1, b=1)]),
            LLMResponse(text="2"),
        ]
    )
    res = build_agent(p, make_registry(), "sys").run("q")
    assert res.tool_calls[0]["status"] == "validation_error"
    assert "인자 검증 실패" in p.seen[1][-1]["content"]
    assert res.answer == "2"


def test_write_requires_approval_and_deny_blocks_execution(build_agent):
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("write_note", text="hi")]), LLMResponse(text="승인 필요")])
    res = build_agent(p, make_registry(), "sys", approval_handler=auto_deny).run("메모 남겨")
    assert res.approvals == [{"step": 1, "name": "write_note", "arguments": {"text": "hi"}, "approved": False}]
    assert calls_made == [] and res.tool_calls[0]["status"] == "not_approved"


def test_write_runs_when_approved(build_agent):
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("write_note", text="hi")]), LLMResponse(text="완료")])
    res = build_agent(p, make_registry(), "sys", approval_handler=auto_approve).run("메모 남겨")
    assert calls_made == ["hi"] and res.approvals[0]["approved"] is True


def test_destructive_is_denied_even_with_auto_approve(build_agent):
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("nuke", text="x")]), LLMResponse(text="불가")])
    res = build_agent(p, make_registry(), "sys", approval_handler=auto_approve).run("지워")
    assert res.tool_calls[0]["status"] == "denied" and "NUKE" not in calls_made


def test_salvages_tool_call_from_text(build_agent):
    p = FakeProvider(
        [LLMResponse(text='<tool_call>{"name":"add","arguments":{"a":1,"b":1}}</tool_call>'), LLMResponse(text="2")]
    )
    res = build_agent(p, make_registry(), "sys").run("q")
    assert res.tool_calls[0]["name"] == "add" and res.tool_calls[0]["status"] == "ok"


def test_too_many_tool_errors_stops(build_agent):
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("nope")]) for _ in range(10)])
    res = build_agent(p, make_registry(), "sys", max_tool_errors=2).run("q")
    assert res.stopped_reason == "too_many_tool_errors" and res.steps == 3


def test_max_steps_triggers_wrap_up_without_tools(build_agent):
    p = FakeProvider(
        [LLMResponse(tool_calls=[tool_call("add", a=1, b=1)]) for _ in range(3)] + [LLMResponse(text="정리")]
    )
    res = build_agent(p, make_registry(), "sys", max_steps=3).run("q")
    assert res.stopped_reason == "max_steps" and res.answer == "정리"
    assert p.seen[-1][-1]["role"] == "user" and "도구는 더 쓰지" in p.seen[-1][-1]["content"]


def test_nudges_when_model_writes_sql_as_text_then_calls_tool(build_agent):
    p = FakeProvider(
        [
            LLMResponse(text="먼저 이렇게 조회합니다:\n```sql\nSELECT COUNT(*) FROM orders\n```"),
            LLMResponse(tool_calls=[tool_call("add", a=1, b=2)]),
            LLMResponse(text="3"),
        ]
    )
    res = build_agent(p, make_registry(), "sys").run("q")
    kinds = [e.kind for e in res.events]
    assert "nudge" in kinds and res.answer == "3" and res.tool_calls[0]["status"] == "ok"
    assert "실제 함수 호출" in p.seen[1][-1]["content"]


def test_nudge_only_once(build_agent):
    p = FakeProvider(
        [LLMResponse(text="```sql\nSELECT 1 FROM x\n```"), LLMResponse(text="```sql\nSELECT 2 FROM y\n```")]
    )
    res = build_agent(p, make_registry(), "sys").run("q")
    assert [e.kind for e in res.events].count("nudge") == 1 and res.stopped_reason == "final"


def test_garbage_duplicate_call_is_dropped_when_valid_call_exists(build_agent):
    bad = ToolCall(id="x", name="add", arguments={}, parse_error="인자 JSON 파싱 실패: {")
    p = FakeProvider([LLMResponse(tool_calls=[tool_call("add", a=1, b=1), bad]), LLMResponse(text="2")])
    res = build_agent(p, make_registry(), "sys").run("q")
    assert [t["name"] for t in res.tool_calls] == ["add"] and res.answer == "2"


def test_duplicate_calls_execute_once_and_are_capped(build_agent):
    dup = [tool_call("add", a=1, b=1) for _ in range(25)]
    p = FakeProvider([LLMResponse(tool_calls=dup, finish_reason="length"), LLMResponse(text="2")])
    res = build_agent(p, make_registry(), "sys").run("q")
    assert len(res.tool_calls) == 1 and res.answer == "2"
    assert "24번 반복" in p.seen[1][-1]["content"]


def test_cap_per_step_keeps_first_n_distinct(build_agent):
    calls = [ToolCall(id=f"c{i}", name="add", arguments={"a": i, "b": 1}) for i in range(7)]
    p = FakeProvider([LLMResponse(tool_calls=calls), LLMResponse(text="ok")])
    res = build_agent(p, make_registry(), "sys", max_calls_per_step=4).run("q")
    assert [t["arguments"]["a"] for t in res.tool_calls] == [0, 1, 2, 3]
    assert "최대 4개" in p.seen[1][-1]["content"]


def test_salvages_fenced_json_tool_call_block():
    from harness.agent.providers import salvage_text_tool_calls

    text = (
        '조회합니다.\n```json\n{"tool_call": [{"name": "run_sql", "arguments": {"sql": "SELECT 1", "limit": 1}}]}\n```'
    )
    calls = salvage_text_tool_calls(text)
    assert [c.name for c in calls] == ["run_sql"] and calls[0].arguments["limit"] == 1
    single = salvage_text_tool_calls('```json\n{"name": "add", "arguments": {"a": 1, "b": 2}}\n```')
    assert single[0].name == "add"
    assert salvage_text_tool_calls("```sql\nSELECT 1\n```") == []


def test_truncated_empty_completion_is_retried_once(build_agent):
    """추론 토큰이 예산을 다 써 본문이 빈 채 finish=length 로 끝나면 한 번 되묻고, 두 번째엔 정상 답을 받는다."""
    from harness.agent.types import LLMResponse, Usage
    from harness.tools.registry import ToolRegistry

    class Trunc:
        model = "fake"

        def __init__(self):
            self.calls = 0

        def complete(self, messages, schemas, **_):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(
                    text=None,
                    tool_calls=[],
                    usage=Usage(prompt_tokens=10, completion_tokens=1024),
                    finish_reason="length",
                )
            assert any("길이 제한" in (m.get("content") or "") for m in messages if m["role"] == "user")
            return LLMResponse(
                text="짧은 답", tool_calls=[], usage=Usage(prompt_tokens=10, completion_tokens=3), finish_reason="stop"
            )

    prov = Trunc()
    res = build_agent(prov, ToolRegistry([]), "sys").run("질문")
    assert res.answer == "짧은 답" and prov.calls == 2 and res.stopped_reason == "final"
    assert any(e.kind == "nudge" and e.data.get("reason") == "truncated_empty" for e in res.events)


def test_openai_reasoning_models_use_max_completion_tokens():
    from harness.agent.providers import OpenAICompatProvider

    seen = {}

    class FakeCompletions:
        def create(self, **kw):
            seen.update(kw)
            raise RuntimeError("stop")

    for model, reasoning in (("gpt-5-mini", True), ("gpt-4.1-mini", False)):
        p = OpenAICompatProvider(model=model, api_key="x", name="openai")
        p._client.chat.completions = FakeCompletions()
        seen.clear()
        try:
            p._create([{"role": "user", "content": "hi"}], None, object())
        except RuntimeError:
            pass
        assert p.reasoning_api is reasoning
        assert ("max_completion_tokens" in seen) is reasoning and ("temperature" in seen) is (not reasoning)


def test_code_fence_alone_does_not_trigger_nudge(build_agent):
    """문법 설명 답변의 코드 블록(SQL 도 도구 이름도 없음)은 되묻기 신호가 아니다."""
    p = FakeProvider(
        [
            LLMResponse(
                text="측정식은 이렇게 씁니다:\n```\ntrise TRIG v(out) VAL=0.1 RISE=1 TARG v(out) VAL=0.9 RISE=1\n```"
            )
        ]
    )
    res = build_agent(p, ToolRegistry([]), "sys").run("상승 시간 측정식?")
    assert res.steps == 1 and "TRIG" in res.answer and not any(e.kind == "nudge" for e in res.events)


def test_context_budget_compacts_old_tool_results(build_agent):
    """예산을 넘으면 오래된 도구 결과가 자리표시자로 바뀌어 모델에 간다(최근 결과는 그대로)."""
    reg = ToolRegistry([Tool("big", "긴 결과", AddArgs, lambda x: {"rows": "x" * 1200})])
    p = FakeProvider(
        [LLMResponse(tool_calls=[tool_call("big", a=i, b=0)]) for i in range(5)] + [LLMResponse(text="끝")]
    )
    res = build_agent(p, reg, "sys", context_budget_tokens=900).run("q")
    assert res.answer == "끝" and len(res.tool_calls) == 5
    last_seen = p.seen[-1]
    tools = [m["content"] for m in last_seen if m["role"] == "tool"]
    assert (
        any("[이전 결과 압축됨]" in c for c in tools) and tools[-1].startswith('{"rows"') and "압축됨" not in tools[-1]
    )
