"""LangSmith 실시간 트레이스: 가짜 클라이언트로 run 생성·갱신 순서와 내용을 본다(네트워크 없음)."""

import pytest

pytest.importorskip("langsmith")

from harness.agent.factory import make_agent
from harness.agent.types import LLMResponse
from harness.observability import langsmith_sink
from harness.tools.permissions import auto_deny
from tests.test_loop import FakeProvider, make_registry, tool_call


class FakeClient:
    def __init__(self):
        self.created: list[dict] = []
        self.updated: list[dict] = []
        self.flushed = 0

    def create_run(self, **kw):
        self.created.append(kw)

    def update_run(self, run_id, **kw):
        self.updated.append({"run_id": run_id, **kw})

    def flush(self):
        self.flushed += 1


@pytest.fixture
def client(monkeypatch):
    c = FakeClient()
    langsmith_sink.set_client(c)
    monkeypatch.setenv("HARNESS_LANGSMITH", "1")
    yield c
    langsmith_sink.set_client(None)


def _script():
    return FakeProvider(
        [
            LLMResponse(tool_calls=[tool_call("add", a=1, b=2)]),
            LLMResponse(tool_calls=[tool_call("nope"), tool_call("write_note", text="x")]),
            LLMResponse(text="끝"),
        ]
    )


@pytest.mark.parametrize("loop", ["native", "langgraph"])
def test_live_runs_are_posted_then_patched(client, loop):
    if loop == "langgraph":
        pytest.importorskip("langgraph")
    seen = []
    agent = make_agent(
        _script(), make_registry(), "시스템 프롬프트", loop=loop, approval_handler=auto_deny, on_event=seen.append
    )
    res = agent.run("1 더하기 2 는?")
    assert res.answer == "끝" and not agent.langsmith.errors
    assert seen, "원래 on_event 수신자도 그대로 불린다"

    by_type: dict[str, list[dict]] = {}
    for r in client.created:
        by_type.setdefault(r["run_type"], []).append(r)
    root = next(r for r in client.created if r["name"] == "agent.run")
    assert root["inputs"]["question"] == "1 더하기 2 는?" and client.created[0] is root
    assert len(by_type["llm"]) == 3 and len(by_type["tool"]) == 3
    # 순서는 루프마다 다르다(LangGraph 는 결재가 필요한 호출을 먼저 멈춰 세운다)
    assert sorted(r["name"] for r in by_type["tool"]) == ["add", "nope", "write_note"]
    assert any(r["name"] == "human.approval.write_note" for r in client.created)
    # 모든 자식은 같은 트레이스, 부모는 루트
    assert all(r["trace_id"] == root["trace_id"] for r in client.created)
    assert all(r["parent_run_id"] == root["id"] for r in client.created if r is not root)

    # LLM run 입력: 모델이 실제로 받은 메시지(시스템 프롬프트 포함). 2번째 호출에는 도구 결과가 들어 있다
    first, second = by_type["llm"][0], by_type["llm"][1]
    msgs = first["inputs"]["messages"]
    assert msgs[0] == {"role": "system", "content": "시스템 프롬프트"} and msgs[-1]["content"] == "1 더하기 2 는?"
    assert any(m.get("role") == "tool" for m in second["inputs"]["messages"])
    assert first["extra"]["invocation_params"]["tools"], "도구 스키마도 남긴다"

    # 끝난 뒤 갱신: LLM 출력(도구 호출), 도구 결과·오류, 루트 답변
    upd = {u["run_id"]: u for u in client.updated}
    out = upd[first["id"]]["outputs"]
    assert out["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "add"
    assert "usage_metadata" in out
    tools = {r["name"]: upd[r["id"]] for r in by_type["tool"]}
    assert tools["add"]["error"] is None and tools["add"]["outputs"]
    assert tools["nope"]["error"]
    assert tools["write_note"]["outputs"] == {"not_approved": True}
    assert upd[root["id"]]["outputs"]["answer"] == "끝" and upd[root["id"]]["outputs"]["steps"] == 3
    assert all(u.get("end_time") for u in client.updated) and client.flushed == 1


def test_second_run_on_same_agent_is_a_new_trace(client):
    p = FakeProvider([LLMResponse(text="하나"), LLMResponse(text="둘")])
    agent = make_agent(p, make_registry(), "sys", approval_handler=auto_deny)
    agent.run("a")
    agent.run("b")
    roots = [r for r in client.created if r["name"] == "agent.run"]
    assert len(roots) == 2 and roots[0]["trace_id"] != roots[1]["trace_id"]
    assert len([r for r in client.created if r["run_type"] == "llm"]) == 2


def test_upload_failure_does_not_break_the_run(client):
    def boom(**kw):
        raise ConnectionError("LangSmith 가 응답하지 않음")

    client.create_run = boom
    agent = make_agent(FakeProvider([LLMResponse(text="답")]), make_registry(), "sys", approval_handler=auto_deny)
    assert agent.run("q").answer == "답"
    assert agent.langsmith.errors


def test_redaction_applies_to_uploaded_content(client):
    agent = make_agent(FakeProvider([LLMResponse(text="ok")]), make_registry(), "sys", approval_handler=auto_deny)
    agent.run("제 번호는 010-1234-5678 입니다")
    root = client.created[0]
    assert "010-1234-5678" not in str(root["inputs"]) and "010-1234-5678" not in str(client.created[1]["inputs"])


def test_off_by_default_and_blocked_offline(monkeypatch):
    monkeypatch.delenv("HARNESS_LANGSMITH", raising=False)
    agent = make_agent(FakeProvider([LLMResponse(text="x")]), make_registry(), "sys")
    assert not hasattr(agent, "langsmith")

    from harness.offline import OfflineViolation

    langsmith_sink.set_client(None)
    monkeypatch.setenv("HARNESS_LANGSMITH", "1")
    monkeypatch.setenv("HARNESS_OFFLINE", "1")
    monkeypatch.setenv("LANGSMITH_API_KEY", "dummy")
    with pytest.raises(OfflineViolation):
        make_agent(FakeProvider([LLMResponse(text="x")]), make_registry(), "sys")
