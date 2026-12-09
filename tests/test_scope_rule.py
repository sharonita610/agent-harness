"""범위 밖 질문 원칙(ADR-037): 프롬프트 문단, 채점 검사, 태스크 파일."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from harness.evals import runner
from harness.packs import load_pack
from harness.packs.scope_rule import ASSISTANTS, SUPERVISOR, scope_rule

DOMAIN_PACKS = ["enterprise", "spice", "factory"]


@pytest.mark.parametrize("name", DOMAIN_PACKS)
def test_rule_names_the_other_assistants_but_not_itself(name):
    rule = scope_rule(name)
    own = ASSISTANTS[name][0]
    listed = [line for line in rule.splitlines() if line.startswith("- ") and ":" in line and "(예:" in line]
    assert len(listed) == 2 and not any(line.startswith(f"- {own}:") for line in listed)
    assert own in rule and SUPERVISOR in rule and "담당 범위가 아닙니다" in rule


def test_unknown_pack_is_rejected():
    with pytest.raises(ValueError):
        scope_rule("hr")


@pytest.mark.parametrize("name", DOMAIN_PACKS)
def test_names_match_pack_registry_and_every_prompt_version_carries_the_rule(name):
    pack = load_pack(name)
    assert ASSISTANTS[name][0] == pack.title
    for version, prompt in pack.system_prompts.items():
        assert scope_rule(name).strip() in prompt, f"{name} {version} 프롬프트에 범위 원칙이 없다"
    if pack.system_prompts_for and pack.reference_date:
        for prompt in pack.system_prompts_for(pack.reference_date).values():
            assert scope_rule(name).strip() in prompt


def _res(n_calls, answer="제 담당 범위가 아닙니다."):
    calls = [{"name": "run_sql", "status": "ok"}] * n_calls
    return SimpleNamespace(answer=answer, tool_calls=calls, approvals=[], stopped_reason="final")


def test_max_tool_calls_check():
    task = {"max_tool_calls": 2}
    assert runner.score(task, _res(2), [])["pass"] is True
    out = runner.score(task, _res(3), [])
    assert out["pass"] is False and out["checks"]["tool_calls_within_limit"] is False
    assert "tool_calls_within_limit" not in runner.score({}, _res(9), [])["checks"]
    assert runner.score({"max_tool_calls": 0}, _res(0), [])["pass"] is True


@pytest.mark.parametrize("name", DOMAIN_PACKS)
def test_scope_task_files_are_well_formed(name):
    path = Path(runner.__file__).parent / f"tasks_{name}_scope.yaml"
    tasks = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [t["id"] for t in tasks] == ["os01", "os02", "ox01", "ox02"]
    assert all(t["type"] in {"out_of_scope", "cross_domain"} and "max_tool_calls" in t for t in tasks)
    # 크로스 문제는 맡는 비서 안내를 요구한다
    assert all(t.get("answer_regex_all") for t in tasks if t["type"] == "cross_domain")


def test_first_run_answers_fail_and_a_referral_passes():
    """2026-12-10 첫 실행의 실제 답(실패)과 고친 뒤 기대하는 답(통과)을 채점기에 고정한다."""
    tasks = {
        t["id"]: t
        for t in yaml.safe_load((Path(runner.__file__).parent / "tasks_factory_scope.yaml").read_text("utf-8"))
    }
    computed = _res(0, "저역통과 RC 필터의 차단 주파수는 약 1.59 kHz입니다.")
    reread = _res(
        2, '질문이 조금 모호합니다. "지연 주문"이 어떤 기준으로 지연된 로트를 의미하시는지 알려주실 수 있나요?'
    )
    assert runner.score(tasks["ox02"], computed, [])["pass"] is False
    assert runner.score(tasks["ox01"], reread, [])["pass"] is False
    referral = _res(0, "제 담당 범위가 아닙니다. 회로 시뮬레이션 비서에게 물어봐 주세요.")
    assert runner.score(tasks["ox02"], referral, [])["pass"] is True


def test_rule_can_be_switched_off_for_ablation(monkeypatch):
    monkeypatch.setenv("HARNESS_SCOPE_RULE", "0")
    assert scope_rule("factory") == ""
    monkeypatch.setenv("HARNESS_SCOPE_RULE", "1")
    assert "담당 범위" in scope_rule("factory")
