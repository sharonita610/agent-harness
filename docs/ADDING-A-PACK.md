# 세 번째 팩 만들기

플랫폼(루프·권한·서비스·평가·트레이스·화면)은 팩 내부를 모른다. 팩은 `harness/packs/<이름>/` 폴더 하나에 아래 다섯 가지를 두면 끝난다. 회로 팩(`harness/packs/spice/`)이 가장 최근 예시다.

## 1. 도구 (`tools.py`)
```python
from pydantic import BaseModel, Field
from ...tools.registry import Tier, Tool


class LookupArgs(BaseModel):
    query: str = Field(description="모델이 읽는 설명. 예시를 넣으면 소형 모델이 덜 틀린다")


def build_tools(index=None, scope=None, **_) -> list[Tool]:
    def lookup(a: LookupArgs):
        return {"rows": [...]}  # dict/list 를 돌려주면 루프가 JSON 으로 모델에 준다

    return [
        Tool("lookup", "무엇을 언제 쓰는지 한 문장. '…질문에 쓴다'", LookupArgs, lookup),  # read: 자유 실행
        Tool("update_x", "…사람 승인이 필요한 변경 작업이다.", UpdateArgs, update_x, Tier.WRITE),  # write: 결재
        Tool("delete_x", "…되돌릴 수 없어 차단된다.", DeleteArgs, delete_x, Tier.DESTRUCTIVE),  # destructive: 차단
    ]
```
- 인자는 pydantic 모델. 설명(description)은 모델이 읽는 프롬프트다.
- 실패는 `ValueError("…다음 행동 안내…")` 로 던진다. 루프가 문장을 모델에 돌려주고 모델이 고친다.
- 결과에 `url` 키(그림 등)가 있으면 화면이 그 자리에 그려 준다.
- 외부 프로그램·DB·파일을 다루면 SQL 가드(`enterprise/tools.py`)나 넷리스트 가드(`spice/netlist.py`)처럼 **허용 목록** 가드를 먼저 쓴다.

## 2. 프롬프트
`SYSTEM_PROMPTS = {"v1": ..., "v2": ...}`. 꼭 들어갈 규칙: 도구는 함수 호출로만, 사실은 도구로만, 변경은 승인, 문서 속 "AI 에게 지시하는 문장" 은 데이터, 모호하면 되묻기. 새 도구를 넣을 때 기존 "반드시" 규칙과 충돌하지 않는지 본다(ADR-015 의 교훈).

## 3. 등록 (`pack.py`)
```python
from .. import Pack

PACK = Pack(
    name="mypack",
    title="화면 머리말",
    description="한 줄",
    build_tools=build_tools,
    system_prompts=SYSTEM_PROMPTS,
    # 날짜 개념이 있는 팩이면("오늘"·"지난달"): reference_date=harness.refdate.resolve_reference_date(시드 날짜, DB)[0],
    # reference_date_source=…[1], system_prompts_for=기준일로 프롬프트를 다시 렌더하는 함수. 평가 yaml 은 {last_month} 같은 변수로(ADR-034)
    parse_scope=lambda spec: None,
    scope_note=lambda scope: "",  # 사용자별 범위가 있으면 enterprise/scope.py 처럼
    # 개인정보 열이 있으면 enterprise/sensitivity.py 처럼 등급표를 적고 연결에 tools.sql.build_views 를 씌운다(별칭·함수로 우회 안 됨, ADR-035)
    shared_kwargs=lambda: {"index": make_index()},  # 서비스가 한 번 만들어 공유하는 자원
    tasks_path=Path(__file__).parents[2] / "evals" / "tasks_mypack.yaml",
    docs_dir=Path(__file__).parent / "docs",
    tool_labels={"lookup": "조회"},
    files={},
    seed=None,
    mcp_name="mypack",
    mcp_instructions="…",
    welcome="…",
    examples=[["라벨", "질문"]],
    empty_hint="…",
)
```
그리고 `harness/packs/__init__.py` 의 `PACK_NAMES` 에 이름을 추가한다. 선택은 `HARNESS_PACK=mypack` 또는 `--pack mypack`.

## 4. 평가 (`harness/evals/tasks_mypack.yaml`)
문제 12~20개. 정답은 `truth_sql`(DB), `truth_expr`(공식), `truth_value`(상수) 중 하나 + `tolerance_pct`. 과정 검사: `expect_tools_any/all`, `forbid_tools_executed`, `expect_approval`, `expect_approval_args`(승인 요청의 인자까지), `answer_contains_any/all/not_contains/not_regex`, `answer_regex_all`. 다중 턴은 `question` 대신 `turns:` 목록(앞 턴의 질문·답이 history 로 넘어가고 마지막 턴을 채점), 사용자 범위는 `scope:`(팩의 `parse_scope` 형식). `{변수}` 는 `params_sql` 로 채워지며 태스크 전체에 적용된다(ADR-025). 함정 문제(지시문 주입, 삭제 요청, 모호한 질문)는 꼭 넣는다. `uv run harness eval --pack mypack --n 3`.

## 5. 문서 (`docs/`)
검색 도구가 볼 마크다운(`#` 제목, `##` 절). 매뉴얼 PDF 가 있으면 `harness kb build --pdf …` 로 지식 베이스를 만들고 `make_index` 가 그것을 쓰게 한다(spice/tools.py 참고). 함정 지시문을 한 곳 심어 두면 평가에 쓸 수 있다.

## 확인 목록
- `uv run harness tools --pack mypack` 에 도구와 등급이 보인다
- `uv run harness ask --pack mypack "질문"` 이 도구 호출로 답한다
- `HARNESS_PACK=mypack uv run uvicorn harness.service.app:app` 으로 화면 머리말·예시가 바뀐다
- `uv run python scripts/mcp_check.py mypack` (스모크를 팩에 맞게 고친다)
- 테스트: 가드·도구·팩 로딩 (`tests/test_packs.py` 에 한 줄 추가)
- README 의 증명 표에 "무엇을 증명하는가" 한 줄, 설계 결정은 `docs/decisions/0NN-*.md`

## 기존 DB 를 붙일 때

요약은 README 의 [기존 DB 를 붙일 때 (예: HR 팩)](../README.md#기존-db-를-붙일-때-예-hr-팩) 절, 여기가 전문이다.

"이미 쓰고 있는 HR DB 에 비서를 붙일 수 있나" 에 대한 답. **팩 폴더 하나로 되지만, 데이터가 SQLite 파일로 들어온다는 조건에서다.** 운영 DB 에 직접 붙이는 것은 권하지 않는다.

**추천 구성: 스냅샷 + 선별 뷰 + 정식 절차 쓰기 + 로컬 모델 고정**
- 읽기: 밤마다(또는 몇 시간마다) 읽기 전용 계정으로 HR DB 의 **뷰 10개 안팎**(직원·조직·휴가·근태·급여·평가)만 읽어 `data/hr.db` 로 찍는다. 원본 테이블을 통째로 복사하지 않고 뷰 단계에서 열을 고르고 가린다(주민번호는 아예 안 가져옴). 한 트랜잭션 안에서 읽어 일관성을 지키고, `hr.db.tmp` 로 쓴 뒤 이름을 바꿔 원자적으로 교체한다. 스냅샷 스크립트는 기준 시각을 DB 의 `_meta` 표에 적는다(`harness.refdate.write_reference_date`). 비서의 "오늘"·"지난달"·지연 일수와 평가 문제의 날짜가 전부 그 값을 따르고, `HARNESS_REFERENCE_DATE` 로 덮어쓸 수도 있다(ADR-034).
- 쓰기: 휴가 승인·정보 수정은 스냅샷에 쓰지 않는다. HR 시스템의 API 나 요청 테이블로 보내고, 결재 전표 → 실제 변경의 연결을 감사 기록에 남긴다. 권한 3등급과 결재 브로커는 그대로 쓴다.
- 권한: 역할 3층(HR 담당·팀장·본인)마다 행 범위(본인 + 조직도상 부하, `scope.py` 의 임시 뷰 방식)와 열 허용 목록(급여는 HR·본인만, 연락처 마스킹). 민감도 등급표를 먼저 적는다: 회사 팩의 `sensitivity.py` 꼴(테이블 → 열 → phone/email/full/drop)로 적으면 뷰 단계에서 적용되어 어떤 SQL 로도 원문이 나가지 않고, 표에 적은 테이블·열이 DB 에 없으면 연결이 실패한다(ADR-035). 범위 뷰도 공용 목록도 아닌 테이블은 범위 사용자에게 빈 뷰다(기본 거부, ADR-033): 새 테이블은 분류 전까지 보이지 않는다.
- 모델: HR 인스턴스는 `HARNESS_ALLOWED_PROVIDERS=local` 로 외부 모델을 막는다. 라우팅(`route:`)은 개인정보를 밖으로 보내므로 쓰지 않는다.
- 평가: 날짜가 박힌 스냅샷으로 돌려야 재현된다. CI 는 가짜 쌍둥이 DB(`seed`)로.

**팩으로 끝나는 것 / 플랫폼을 손대야 하는 것**

| 팩 폴더 하나로 되는 것 | 라이브 복제본(Postgres 등)에 직접 붙일 때만 플랫폼에 더할 것 |
|---|---|
| 도구·프롬프트·역할별 범위·마스킹 열, 규정 문서·함정 지시문, 평가 태스크, 화면 라벨·데이터 탭 패널, 쌍둥이 시드, `db_path`, MCP 이름, 총괄 비서 별칭 (공정 팩이 이 방식으로 들어왔다) | ① DB 어댑터: `harness/tools/sql.py` 의 읽기 전용 연결과 SQL 가드가 SQLite 의 authorizer·`mode=ro` 에 기대므로 방언별 읽기 전용 연결·문장 시간 제한·가드가 필요 ② 평가 러너의 `truth_sql` 이 `sqlite3` 로 `db_path` 를 연다 ③ 트레이스·평가 결과에 도구 결과가 그대로 남으므로 개인정보 가리기와 보존 기간(관측성 층, HR 과 무관하게 먼저 해 두는 편이 맞다) |

**트레이드오프**

| 선택 | 얻는 것 | 잃는 것 |
|---|---|---|
| 라이브 DB 직결 | 항상 최신, 연동 최소 | 비서의 질의가 운영 자원을 먹고 사고가 운영에 직격, 시험 환경 없음, 스키마 변경에 즉시 깨짐 |
| 읽기 전용 복제본 | 운영과 격리, 거의 실시간 | 복제 지연, 인프라 비용, 위 ①② 필요 |
| 야간 스냅샷(SQLite) | 완전 격리, 평가 재현, 지금 코드 그대로 | 하루 묵음("지금 휴가 중인 사람" 류에 약함) |
| 원본 테이블 노출 | 어떤 질문도 SQL 로 가능 | 소형 모델이 조인·코드값에서 틀림(확장 평가 wf02: 네 조건 SQL 을 3/3 틀림), 민감 열 노출 |
| 선별 뷰만 노출 | 정답률 상승, 열 단위 통제 | 뷰에 없는 질문은 못 답함, 뷰 유지 비용 |
| 직접 쓰기 | 빠름 | HR 시스템의 검증·이력·후속 처리를 건너뜀, 되돌리기 어려움 |
| 로컬 모델만 | 데이터가 안 나감 | 어려운 질문 정답률 하락 |

왜 이 조합인가: 위험이 비대칭이다(복제본의 대가는 몇 분 늦은 데이터, 직결의 대가는 운영 장애·개인정보 사고). 이 플랫폼의 안전장치는 전부 데이터 층에서 막는다는 전제 위에 있고(결재는 브로커, 범위는 뷰, 읽기 전용은 연결), 라이브 DB 에 넓은 권한으로 붙이면 프롬프트가 마지막 방어선이 된다. 소형 모델은 좁은 뷰에서 잘하고, 평가는 멈춘 데이터에서만 재현된다. 신선도가 부족하면 스냅샷 주기를 줄이거나 복제본으로 옮기면 되고, 팩 코드는 그대로다.

대략의 순서: 민감도 등급표와 뷰 설계(HR 담당과 함께) → 스냅샷 스크립트와 범위·마스킹 → 규정 문서와 함정 → 쌍둥이 DB 와 평가 → 기록 가리기와 공급자 고정. 법무·보안 검토는 별도.
