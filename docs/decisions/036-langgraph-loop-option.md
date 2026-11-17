# ADR-036 LangGraph 를 두 번째 루프로: 같은 운영 층, 같은 평가, 선택은 환경변수 하나

날짜: 2026-11-14 · 상태: 채택

## 문제

이 플랫폼의 에이전트 루프는 프레임워크 없이 직접 썼다(ADR-004, README "왜 만들었나"). 그 위에 올린 운영 층, 곧 권한 3등급과 사람 결재(ADR-002), 소형 모델 실패 모드 보정(ADR-004·013), 컨텍스트 예산, 이벤트 → 스팬 트레이스(ADR-007), 평가 러너(ADR-003)는 루프와 분리해 두었고, 2026-10-29 의 비교 실험(`docs/experiments/langgraph/`, ADR-017 추가 절)은 같은 도구·모델·문제·채점기로 LangGraph 표준 ReAct 그래프를 돌려 기본 루프의 정답률이 프레임워크와 다르지 않음을 보였다(회사 6/6, 회로 8/8, n=1).

그 실험은 두 가지가 모자랐다. 첫째, 실험 스크립트였다. 결재는 write 도구를 "승인 없음" 응답으로 바꿔 흉내 냈고, 중복 제거·상한·되묻기·절단·트레이스는 없었다. "운영 층을 어느 루프 위에도 올릴 수 있다" 는 주장이 코드로 증명되지 않았다. 둘째, 지원하는 회사가 LangGraph 를 쓴다. "직접 짰다" 와 "프레임워크를 쓸 줄 안다" 를 둘 다 보이려면, 직접 쓴 루프를 기본으로 두면서 LangGraph 루프를 제품 안에서 고를 수 있어야 하고, 같은 운영 층과 같은 평가가 두 루프에 그대로 적용된다는 것을 코드와 숫자로 보여야 한다.

## 결정

**LangGraph StateGraph 위의 두 번째 루프를 제품에 넣고, 선택 지점을 하나로 둔다.** 기본은 지금의 직접 구현 루프 그대로다. `HARNESS_LOOP=langgraph`(또는 CLI `--loop langgraph`)로만 바뀐다.

### 1. 선택 지점 하나(`harness/agent/factory.py`)

`make_agent(provider, registry, system_prompt, loop=None, **kw)` 가 `loop.Agent` 또는 `langgraph_loop.LangGraphAgent` 를 돌려준다. 루프를 만드는 곳은 셋이었고 셋 다 이 함수로 바꿨다: CLI(`_build_agent`), 평가 러너(`agent_for`), 서비스 실행기(`build_agent`). MCP 서버는 도구만 노출하고 루프를 쓰지 않으며, A2A 와 잡 큐는 서비스 실행기를 거친다. 그래서 SSE·결재 API·잡 큐·트레이스·CLI·MCP·A2A·평가 러너는 어느 루프인지 모른다. 모르는 루프 이름은 즉시 거절한다(오타로 조용히 기본 루프가 도는 일을 막는다).

### 2. 그래프(`harness/agent/langgraph_loop.py`)

```
START → agent ──(tool_calls)──→ tools ──(결재 필요)──→ approve(interrupt) ──→ tools
          │                       └──(다음 스텝)──→ agent | wrap_up | END(오류 과다)
          ├──(글로 쓴 도구 · 빈 출력)──→ nudge ──→ agent | wrap_up
          └──(최종 답 · 취소 · 모델 오류)──→ END
```

상태는 `MessagesState` 꼴(`add_messages` 리듀서)에 스텝·되묻기 횟수·도구 오류 수·결재 결정·대기 중 결재 요청을 더한 것이다. 노드 다섯 개: `agent`(모델 호출), `tools`(도구 실행), `approve`(사람 결재), `nudge`(되묻기), `wrap_up`(스텝 소진 마무리). 글로 쓴 도구 되묻기 1회와 빈 출력 재시도 1회는 요구대로 `agent` 노드 뒤의 조건 분기(`nudge` 노드)다.

### 3. 운영 층은 상속으로 공유한다. 복사하지 않는다

`LangGraphAgent` 는 `loop.Agent` 의 자식이다. 루프(제어 흐름)만 그래프이고, 운영 층은 부모의 메서드를 노드 안에서 그대로 부른다. `ToolNode` 를 쓰지 않는 이유가 바로 이 층이다.

| 요구 | 기본 루프에서 | LangGraph 루프에서 |
|---|---|---|
| (a) 실행 전 `Policy` 판정: read 자유, write 결재, destructive 차단 | `_execute` | `tools` 노드가 같은 `_execute` 를 부른다. 결재가 필요한 호출은 먼저 `approve` 노드로 보낸다(아래 4) |
| (b) 같은 이름+인자 중복 제거, 스텝당 4개 상한 | 모델 응답 직후 `_dedupe_and_cap` | `agent` 노드 끝에서 같은 함수. 기록되는 assistant 메시지에는 실행할 호출만 남고, [시스템] 메모는 상태(`batch_note`)로 넘겨 그 스텝의 마지막 도구 결과 끝에 붙인다(기본 루프와 같은 자리) |
| (c) 잘린 호출 무시 | `_drop_garbage_calls` | 같은 함수. 스트림 조각의 인자 원문을 기본 루프의 `_parse_args` 로 읽어 `{` 로 끊긴 호출을 `parse_error` 로 잡는다. LangChain 은 잘린 JSON 을 조용히 복구해 버려서 이 신호가 사라지기 때문이다 |
| (d) 도구 결과 4,000자 절단, 예산 초과 시 압축 | `truncate_result`(`_execute` 안), `compact` | 절단은 `_execute` 가 그대로. 압축은 `agent` 노드가 상태 메시지를 OpenAI 꼴로 바꿔 같은 `compact` 를 적용하고, 바뀐 tool 메시지만 같은 id 로 교체한다(`add_messages` 의 id 교체 규칙) |
| (e) `llm`/`tool`/`progress` 이벤트를 기존 통로로 | `emit` | 노드가 같은 `AgentEvent` 를 같은 `on_event` 로 낸다. 트레이스 수집기와 서비스 sink 는 코드 변경 없이 그대로 동작했다(아래 "결과") |
| 글로 쓴 툴콜 건지기, 빈 출력 재시도, 되묻기 1회, 스텝 소진 마무리, 취소, 모델 오류 | `run` | `salvage_text_tool_calls`·`_text_tool_pattern`·고정 문구 상수를 그대로 쓰고, 분기만 노드·엣지로 옮겼다 |

기본 루프에는 두 가지만 손댔고 동작은 같다: 결재 한 단계를 `_approve` 메서드로 뽑았고(LangGraph 루프가 이 메서드만 바꾼다), 모델·사용자에게 보내는 고정 문구를 상수로 올렸다(두 루프가 같은 문장을 쓴다).

### 4. 결재는 `interrupt` + 체크포인터로 멈췄다 재개한다

도구 노드는 호출 목록에서 결재가 필요한 첫 호출(정책 판정은 부수효과가 없다)을 찾으면 실행하지 않고 `approve` 노드로 보낸다. `approve` 노드는 `interrupt(요청서)` 하나만 부른다. 그래프는 `InMemorySaver` 체크포인트에 멈추고 `graph.invoke` 가 `__interrupt__` 와 함께 돌아온다. `run()` 은 그 요청서로 **기존 `approval_handler`** 를 부른다. CLI 는 y/n, 서비스는 결재 브로커(전표 생성 → 결재 API 대기 → 시간 초과), 평가는 `auto_deny`, 전부 그대로다. 결정을 `Command(resume=결정)` 으로 넣으면 `approve` 노드가 상태의 `decisions` 에 적고 도구 노드로 돌아간다. 도구 노드는 모든 결재가 결정된 뒤에만 실행을 시작하므로, 재개로 노드가 다시 실행돼도 앞선 read 도구가 두 번 돌지 않는다(`test_several_approvals_in_one_step_ask_once_each_and_execute_once`).

이벤트 순서는 기본 루프와 같게 유지했다: `tool_call → approval_request → (사람 대기) → approval_result → tool_result`. `run()` 이 interrupt 시점에 `tool_call` 과 `approval_request` 를 내고, 재개 뒤 `_execute` 가 같은 호출을 다시 알리면 (스텝, 호출 id) 로 한 번만 남긴다. `_approve` 치환은 이미 받은 결정을 돌려주고 기록만 남긴다. 그래서 트레이스의 `human.approval.*` 스팬이 실제 사람 대기 시간을 갖고 도구 스팬은 승인 뒤에 시작한다(ADR-007 의 "사람 대기 시간 분리", `test_human_wait_is_recorded_in_the_trace_like_native`).

### 5. 모델 연결

기존 프로바이더 설정 문자열(`local`, `local:별칭`, `openai:모델`, `compat:주소|모델`)로 만든 `OpenAICompatProvider` 를 같은 주소·키·모델·샘플링의 `ChatOpenAI` 로 바꾼다(`chat_model_for`). 오프라인 검사(ADR-027)는 프로바이더를 만들 때 이미 끝났다. `ChatOpenAI` 는 출력 상한을 늘 `max_completion_tokens` 로 보내는데 llama-server 가 그대로 받는다(2026-11-14 확인: 8토큰 상한에서 `finish_reason=length`, 본문 빈 응답. gpt-oss 의 "빈 출력" 실패 모드가 그대로 재현되고 `nudge` 가 잡는다). 스트리밍은 `stream_usage=True` 로 토큰을 받고, 텍스트 조각은 `delta` 이벤트로 흘린다. 도구 호출 조각은 `tool_call_chunks` 의 인자 원문을 합쳐 `_parse_args` 로 읽는다(위 (c)).

그 밖의 `Provider` 구현(테스트의 대본 프로바이더 등)은 `ProviderChatModel` 어댑터로 감싼다. 어댑터가 있어서 기본 루프의 단위 테스트 15개가 같은 가짜 프로바이더로 두 루프를 돈다.

### 6. 의존성

`pyproject.toml` 의 optional extra `langgraph`(`langgraph`, `langchain-core`, `langchain-openai`). 기본 설치(`uv sync --all-groups`)와 기본 루프는 이 패키지들을 import 하지 않는다. 설치는 `uv sync --all-groups --extra langgraph`. extra 가 없으면 `HARNESS_LOOP=langgraph` 는 설치 명령을 알려 주며 거절하고, 테스트는 LangGraph 쪽만 건너뛴다. 오프라인 모드의 소켓 가드 평가(`test_eval_round_trip_makes_no_outbound_connection`)를 두 루프로 돌려 LangGraph·LangChain import 가 밖으로 나가는 연결을 만들지 않음을 고정했다.

## 대안과 기각 이유

- **`ToolNode` + 도구 함수 안에서 정책·결재 처리(실험 방식).** 정책 판정·결재·절단을 도구 54개마다 감싼 함수 안에 넣어야 하고, 중복 제거·상한은 `ToolNode` 가 호출을 전부 병렬 실행하므로 들어갈 자리가 없다. 이벤트와 트레이스도 흩어진다. 운영 층을 한 노드에 모으는 쪽이 설명하기도 바꾸기도 쉽다.
- **`create_react_agent` 프리빌트.** 노드를 바꿀 수 없고 모델 응답 후처리(건지기·중복 제거·되묻기)를 끼울 훅이 없다. 그래프를 직접 짜는 데 든 코드는 노드 다섯 개다.
- **결재를 도구 노드 안에서 브로커를 직접 불러 스레드를 막기.** 더 단순하고 결과는 같다. 그러나 `interrupt` 를 안 쓰면 LangGraph 를 쓰는 이유가 체크포인트와 스트리밍 둘로 줄고, "사람 개입을 그래프가 멈춰서 받는다" 는 프레임워크의 핵심 패턴을 보이지 못한다. interrupt 를 채택하고, 지금은 그 이점을 다 쓰지 않는다는 점을 아래 한계에 적는다.
- **기본 루프를 LangGraph 로 교체.** 직접 쓴 루프는 의존성 0 이고 150줄로 구조를 설명할 수 있다(ADR-004). 그 자리를 비우지 않는다. 두 루프를 같은 평가로 재서 "어느 쪽이든 같다" 를 숫자로 두는 쪽이 더 많이 말해 준다.
- **어댑터 없이 ChatOpenAI 만.** 그러면 가짜 프로바이더 기반 테스트를 LangGraph 루프에 적용할 수 없어 보정·결재·트레이스의 동등성을 단위 테스트로 고정하지 못한다. 어댑터는 40줄이다.

## 결과

- **테스트 301개 통과**(이전 265개). `tests/test_loop.py` 의 Agent 기반 15개와 라이브 스팬·서비스 결재 API·오프라인 소켓 가드 평가가 `build_agent`/`loop` fixture 로 두 루프에서 돈다. LangGraph 전용 16개(`tests/test_langgraph_loop.py`): interrupt 로 멈추고 `Command(resume)` 으로 재개, CLI y/n, `auto_deny` 결과가 기본 루프와 동일, 한 스텝 결재 2건이 각 1회 질문·1회 실행, 사람 대기 시간이 트레이스에 남음, 스트림 `delta`, 잘린 인자 원문 감지, 모델 연결(ChatOpenAI 매핑, `route:` 거절), 평가 러너 `auto_deny` 와 결과 파일 이름, 토큰 합산, 메시지 모양.
- **CLI 시연(로컬 gpt-oss-20b, llama.cpp).** `HARNESS_LOOP=langgraph uv run harness ask --pack enterprise "지연 주문 몇 건?" --trace`: `run_sql` 1회, 255건, 스팬 4(run·llm×2·tool). 결재: `create_note` 요청 → 터미널 y → 실행(note_id 151) → 트레이스에 `human.approval.create_note` 스팬과 도구 스팬의 `waited_for_approval_s`, run 스팬에 `loop=langgraph`. `--pack spice` RC 저역통과 필터: `run_simulation` 1회, fc 1587.78 Hz(공식 1591.5 Hz), 스팬 4.
- **두 루프 평가 비교**(로컬 gpt-oss-20b MXFP4, llama.cpp 4슬롯, `HARNESS_HYBRID=0`, 같은 서버에서 순차 실행, 2026-11-14). 결과 파일은 `harness/evals/results/` 에 루프 이름이 들어간 채 남아 있다.

| 묶음 | 루프 | 통과율 | 평균 스텝 | 지연 p50 | 지연 p95 | 실행당 토큰 | 결과 파일 |
|---|---|---|---|---|---|---|---|
| 회사 16문제 × 3 | native | 98% (47/48) | 2.25 | 44.0s | 90.0s | 5,038 | [`20261114-044003_local_native-n3`](../../harness/evals/results/20261114-044003_local_native-n3.json) |
| 회사 16문제 × 3 | langgraph | 98% (47/48) | 2.19 | 51.4s | 118.2s | 4,897 | [`20261114-051836_local_langgraph_n3`](../../harness/evals/results/20261114-051836_local_langgraph_n3.json) |
| 회로 s01~s08 × 3 | native | 100% (24/24) | 3.58 | 86.3s | 213.8s | 17,508 | [`20261114-061126_local_spice_native-n3`](../../harness/evals/results/20261114-061126_local_spice_native-n3.json) |
| 회로 s01~s08 × 3 | langgraph | 96% (23/24) | 3.79 | 96.8s | 676.4s | 19,521 | [`20261114-071200_local_spice_langgraph_n3`](../../harness/evals/results/20261114-071200_local_spice_langgraph_n3.json) |

- 회사 16문제 × 3 · native 에서 흔들린 문제: m02 67%(cite_matches_retrieval)
- 회사 16문제 × 3 · langgraph 에서 흔들린 문제: w02 67%(approval_requested)
- 회로 s01~s08 × 3 · native 종료 사유: {'final': 22, 'max_steps': 2}
- 회로 s01~s08 × 3 · langgraph 에서 흔들린 문제: s08 67%(truth_within_tolerance)
- 회로 s01~s08 × 3 · langgraph 종료 사유: {'final': 22, 'max_steps': 2}
- 회사 16문제 × 3 · native: 되묻기(nudge) 0회, 도구 오류 0회(트레이스 스팬 기준)
- 회사 16문제 × 3 · langgraph: 되묻기(nudge) 1회, 도구 오류 0회(트레이스 스팬 기준)
- 회로 s01~s08 × 3 · native: 되묻기(nudge) 3회, 도구 오류 3회(트레이스 스팬 기준)
- 회로 s01~s08 × 3 · langgraph: 되묻기(nudge) 4회, 도구 오류 6회(트레이스 스팬 기준)
- 회로 팩의 차이는 s08(인버터, 10-28 의 기본 루프 n=3 에서도 67%) 한 문제의 한 실행이다. 두 루프 모두 s08 세 실행 중 두 번은 12스텝을 소진하고 마무리 답변으로 끝났고(직접 2/2 정답, LangGraph 1/2 정답), 그 실행들이 680~930초로 p95 를 끌어올렸다. 나머지 7문제는 두 루프에서 스텝 수와 토큰이 거의 같다(s01 2스텝 ≈7,000 토큰, s02·s05 4스텝 ≈16,500 토큰).
- **측정 환경 주의.** 이날 머신은 다른 작업(브라우저 프로세스 다수)으로 load average 24~27, 스왑 14.6/15 GB 상태였고 llama-server 생성 속도가 12~46 tok/s(평소 65) 로 흔들렸다. 그래서 절대 지연(p50 44~51초)은 ADR-035 때(p50 7.8초)보다 5배 느리고, 두 루프의 지연 차이도 머신 상태의 잡음 안이다. 통과율·스텝·토큰이 비교의 본체다.
- **루프 자체 오버헤드(모델·도구 시간 제외, 같은 머신에서 번갈아 30회)**: 대본 프로바이더로 3스텝(도구 3회) + 답 1회를 돌리면 직접 구현 p50 0.5 ms, LangGraph p50 5.3 ms(체크포인트 직렬화·메시지 변환·스레드풀), 그래프 컴파일 6 ms. 평균은 머신 스왑 정지(최대 5.9초 1회)로 의미가 없어 중앙값만 적는다. 모델 호출 수십 초 앞에서는 둘 다 보이지 않는 크기다.

## 한계

- **`route:` 프로바이더(ADR-024)는 지원하지 않는다.** 호출 단위로 모델을 바꾸고 스텝 번호를 신호로 쓰는 것은 우리 `RoutingProvider` 의 기능이고 `ChatOpenAI` 하나로는 표현할 수 없다. `HARNESS_LOOP=langgraph` 에서 `route:` 를 주면 이유를 적어 거절한다. 어댑터로 감싸면 돌긴 하지만 스텝 신호가 빠져 ADR-024 의 "스텝 소진 조짐" 올리기가 사라지므로 일부러 막았다. `anthropic:` 도 `langchain-anthropic` 을 넣지 않아 미지원이다.
- **체크포인터는 메모리고 실행마다 비운다.** 프로세스가 죽은 뒤 결재를 이어받는 재개, 결재 대기 중 스레드 해방(지금은 서비스 스레드가 기본 루프와 똑같이 브로커에서 기다린다)은 쓰지 않는다. 이것들을 쓰려면 SqliteSaver 와 "결재가 오면 재개" 하는 서비스 쪽 변경이 필요하고, 그때 interrupt 가 비로소 값을 낸다.
- **이벤트는 LangGraph 워커 스레드에서 발행된다.** 기존 sink(잠금, `call_soon_threadsafe`)와 트레이스 수집기는 문제가 없었지만, 새 소비자는 스레드 안전해야 한다. 한 `LangGraphAgent` 인스턴스는 한 번에 하나의 `run()` 만 돈다(서비스는 실행마다 새로 만들고 CLI·평가는 순차 호출한다. 기본 루프와 같은 전제).
- **`delta` 스트리밍은 ChatOpenAI 에서만.** 어댑터는 한 덩이로 온다(기본 루프의 `supports_stream` 과 같은 뜻). gpt-oss 의 분석 채널(`reasoning_content`)은 두 루프 모두 버린다.
- **MLX 서버의 harmony 원문 건지기(ADR-029)는 어댑터 경로에서만 같다.** ChatOpenAI 경로도 `_with_harmony` 를 거치지만 MLX 로는 재지 않았다.
- **평가 표본은 n=3** 이고 같은 날 같은 머신에서 순차로 잰 값이다. 지연은 서버 상태에 따라 흔들리며, 통과율 차이가 한 문제 안이면 루프 차이라고 말하지 않는다(ADR-017 추가 절과 같은 태도).

## 추가 (2026-11-18): 응답 쌍 비교와 번갈아 재측정

위 "결과" 의 지연은 집계 p50 이었다. 같은 문제의 같은 반복끼리 짝을 지어 다시 보니(`scripts/paired_loops.py`, 둘 다 통과하고 스텝 수까지 같은 쌍만) 11-14 결과에서는 LangGraph 가 일관되게 느렸다. 회사 33쌍 차이 중앙값 +6.2s(95% CI +3.4~+11.1, LangGraph 가 빠른 쌍 6/33, 부호검정 p<0.001), 회로 18쌍 +20.4s(+10.1~+27.9, 0/18). 지연을 모델 시간(llm 스팬), 도구 시간, 그 밖(루프, 직렬화 등)으로 나누면 호출당 그 밖 시간이 직접 0.4s 대 LangGraph 2.7~3.0s 였고 모델 시간도 호출당 1.2~4.0s 더 걸렸다.

그 차이가 루프 때문인지 그날 머신 때문인지는 그 데이터로 가를 수 없었다(LangGraph 블록이 매번 뒤에 돌았고 load 24~27, 스왑 포화). 그래서 11-18 에 조용한 머신(load 1.8)에서 같은 서버, 같은 설정(`HARNESS_HYBRID=0`)으로 두 루프를 n=1 블록 단위로 번갈아(직접, LangGraph, 직접, …) 회사 3블록, 회로 3블록을 다시 돌렸다. 블록을 번갈아 돌리면 머신 상태의 느린 변화가 두 루프에 고르게 섞인다.

| 묶음(둘 다 통과, 스텝 같음) | 쌍 | 지연 중앙값 직접 / LangGraph | 쌍 차이 중앙값 | 95% CI | LangGraph 가 빠른 쌍 | p | 그 밖 시간(호출당) |
|---|---|---|---|---|---|---|---|
| 회사 16문제 ×3 (11-14, 순차) | 33 | 43.0s / 50.4s | +6.2s | [+3.4, +11.1] | 6/33 | <0.001 | 0.41s / 2.74s |
| 회로 s01~s08 ×3 (11-14, 순차) | 18 | 70.6s / 88.6s | +20.4s | [+10.1, +27.9] | 0/18 | <0.001 | 0.37s / 3.04s |
| 회사 16문제 ×3 (11-18, 번갈아) | 35 | 5.3s / 5.3s | -0.1s | [-0.5, +0.2] | 20/35 | 0.39 | 0.00s / 0.00s |
| 회로 s01~s08 ×3 (11-18, 번갈아) | 11 | 13.7s / 14.3s | -0.3s | [-4.1, +1.6] | 7/11 | 0.55 | 0.00s / 0.00s |

- 잡음 기준선: 같은 루프끼리(직접 r1 대 r2, LangGraph r1 대 r2) 쌍 차이 중앙값은 -0.5~+0.0s 로, 11-18 의 두 루프 차이는 그 안이다.
- 11-18 통과율: 회사 직접 47/48(m01 1회, 정답 5건을 6건으로), LangGraph 48/48. 회로 직접 24/24, LangGraph 23/24(s08, 10스텝). s08 은 11-14 와 10-28 에도 흔들린 문제라 루프 차이로 보지 않는다.
- 11-18 의 절대 지연(회사 p50 5.3s)은 11-14(44s)의 8분의 1 이다. 11-14 의 "그 밖 시간" 호출당 2.5초는 cProfile 로 보면 재현되지 않았고(조용한 머신에서 LangGraph 10ms, 직접 20ms), LangGraph 쪽이 더 쓰는 CPU 는 프로세스당 한 번의 임포트(약 0.4초)뿐이었다. 부하와 스왑 아래에서 파이썬 작업이 많은 쪽이 더 크게 밀린 것으로 본다.
- 결론: **루프 선택은 통과율과 지연 어느 쪽에도 측정 가능한 차이를 만들지 않는다.** 11-14 표의 p50 차이(44.0s 대 51.4s)는 루프가 아니라 측정 환경이었다. 두 조건을 비교할 때는 집계 p50 대신 쌍 비교를, 순차 실행 대신 번갈아 실행을 기본으로 한다.
- 결과 파일: `harness/evals/results/20261118-02*_pair-*.json`(직접 `pair-native-r1~3`, LangGraph `pair-langgraph-r1~3`, 회사와 회로 각각). 집계: `uv run python scripts/paired_loops.py A1.json,A2.json,A3.json B1.json,B2.json,B3.json --label-a 직접 --label-b LangGraph`.
