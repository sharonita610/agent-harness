"""루프 선택 지점. 서비스·CLI·평가 러너는 이 함수만 부르고 어느 루프인지 모른다(ADR-036).

HARNESS_LOOP=native(기본) 는 프레임워크 없이 직접 구현한 loop.Agent, HARNESS_LOOP=langgraph 는 LangGraph StateGraph 위의
langgraph_loop.LangGraphAgent. 두 루프는 생성자·run()·AgentResult·이벤트가 같고, 도구 실행·정책·결재·컨텍스트 예산·
이벤트 발행 같은 운영 층을 공유한다. langgraph 는 선택 설치(uv sync --extra langgraph)라 그 루프를 고를 때만 import 한다.
"""

from __future__ import annotations

import os
from typing import Any

LOOP_NAMES = ("native", "langgraph")
DEFAULT_LOOP = "native"


def loop_name(explicit: str | None = None) -> str:
    """명시값(CLI --loop) > HARNESS_LOOP > native. 모르는 이름은 즉시 거절한다(오타로 조용히 기본 루프가 도는 일을 막는다)."""
    name = (explicit or os.getenv("HARNESS_LOOP") or DEFAULT_LOOP).strip().lower()
    if name not in LOOP_NAMES:
        raise ValueError(f"알 수 없는 루프 {name!r}. 가능: {', '.join(LOOP_NAMES)} (HARNESS_LOOP 또는 --loop)")
    return name


def make_agent(provider: Any, registry: Any, system_prompt: str, *, loop: str | None = None, **kw: Any):
    """loop.Agent 와 같은 인자를 받아 선택된 루프의 에이전트를 만든다."""
    name = loop_name(loop)
    if name == "langgraph":
        try:
            from .langgraph_loop import LangGraphAgent
        except ImportError as e:  # extra 미설치
            raise RuntimeError(
                "HARNESS_LOOP=langgraph 를 쓰려면 선택 의존성을 설치하세요: uv sync --all-groups --extra langgraph"
            ) from e
        agent = LangGraphAgent(provider, registry, system_prompt, **kw)
    else:
        from .loop import Agent

        agent = Agent(provider, registry, system_prompt, **kw)
    if os.getenv("HARNESS_LANGSMITH", "").strip().lower() in ("1", "true", "yes", "on"):
        # 선택 기능: 실행 과정을 LangSmith 에 실시간으로 올린다. 꺼져 있으면 import 도 하지 않는다.
        from ..observability.langsmith_sink import attach

        attach(agent, provider, {"loop": name, "model": getattr(provider, "model", None)})
    return agent
