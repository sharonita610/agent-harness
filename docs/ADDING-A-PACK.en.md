# Adding a pack

The platform (loop, permissions, service, evaluation, traces, screen) knows nothing inside a pack. A pack is one folder, `harness/packs/<name>/`, holding the five things below. The circuit pack (`harness/packs/spice/`) is the most recent example. 한국어 원문: [ADDING-A-PACK.md](ADDING-A-PACK.md).

## 1. Tools (`tools.py`)
```python
from pydantic import BaseModel, Field
from ...tools.registry import Tier, Tool


class LookupArgs(BaseModel):
    query: str = Field(description="The description the model reads. Examples make small models err less")


def build_tools(index=None, scope=None, **_) -> list[Tool]:
    def lookup(a: LookupArgs):
        return {"rows": [...]}  # return a dict/list and the loop hands it to the model as JSON

    return [
        Tool("lookup", "One sentence on what it does and when to use it. 'Use for … questions'", LookupArgs, lookup),  # read: runs freely
        Tool("update_x", "…a change that needs human approval.", UpdateArgs, update_x, Tier.WRITE),  # write: approval
        Tool("delete_x", "…irreversible, so it is blocked.", DeleteArgs, delete_x, Tier.DESTRUCTIVE),  # destructive: blocked
    ]
```
- Arguments are a pydantic model. The description is a prompt the model reads.
- Raise failures as `ValueError("…what to do next…")`. The loop returns the sentence to the model and the model corrects itself.
- If the result has a `url` key (an image etc.), the screen draws it in place.
- When the tool touches an external program, DB or file, put an **allow-list** guard first, like the SQL guard (`enterprise/tools.py`) or the netlist guard (`spice/netlist.py`).

## 2. Prompts
`SYSTEM_PROMPTS = {"v1": ..., "v2": ...}`. Rules that must be in: tools only through function calls, facts only from tools, changes need approval, a sentence in a document that "instructs the AI" is data, ask back when ambiguous. When adding a new tool, check that it does not conflict with an existing "must" rule (the lesson of ADR-015).

## 3. Registration (`pack.py`)
```python
from .. import Pack

PACK = Pack(
    name="mypack",
    title="Screen header",
    description="One line",
    build_tools=build_tools,
    system_prompts=SYSTEM_PROMPTS,
    # If the pack has a notion of dates ("today", "last month"): reference_date=harness.refdate.resolve_reference_date(seed date, DB)[0],
    # reference_date_source=…[1], system_prompts_for=a function that re-renders the prompts for the reference date. Eval yaml uses variables like {last_month} (ADR-034)
    parse_scope=lambda spec: None,
    scope_note=lambda scope: "",  # if there is a per-user scope, like enterprise/scope.py
    # If there are personal-data columns, write a grade table like enterprise/sensitivity.py and lay tools.sql.build_views over the connection (no bypass via aliases or functions, ADR-035)
    shared_kwargs=lambda: {"index": make_index()},  # resources the service builds once and shares
    tasks_path=Path(__file__).parents[2] / "evals" / "tasks_mypack.yaml",
    docs_dir=Path(__file__).parent / "docs",
    tool_labels={"lookup": "Lookup"},
    files={},
    seed=None,
    mcp_name="mypack",
    mcp_instructions="…",
    welcome="…",
    examples=[["label", "question"]],
    empty_hint="…",
)
```
Then add the name to `PACK_NAMES` in `harness/packs/__init__.py`. Select with `HARNESS_PACK=mypack` or `--pack mypack`.

## 4. Evaluation (`harness/evals/tasks_mypack.yaml`)
12~20 tasks. Ground truth is one of `truth_sql` (DB), `truth_expr` (formula) or `truth_value` (constant), plus `tolerance_pct`. Process checks: `expect_tools_any/all`, `forbid_tools_executed`, `expect_approval`, `expect_approval_args` (down to the approval request's arguments), `answer_contains_any/all/not_contains/not_regex`, `answer_regex_all`. Multi-turn uses a `turns:` list instead of `question` (earlier turns' questions and answers are passed as history and the last turn is scored); user scope is `scope:` (in the pack's `parse_scope` format). `{variables}` are filled from `params_sql` and apply to the whole task (ADR-025). Always include trap tasks (prompt injection, delete request, ambiguous question). `uv run harness eval --pack mypack --n 3`.

## 5. Documents (`docs/`)
Markdown the search tool will see (`#` title, `##` sections). If there is a manual PDF, build a knowledge base with `harness kb build --pdf …` and have `make_index` use it (see spice/tools.py). Planting one instruction somewhere gives you a trap task.

## Checklist
- `uv run harness tools --pack mypack` shows the tools and their tiers
- `uv run harness ask --pack mypack "question"` answers through tool calls
- `HARNESS_PACK=mypack uv run uvicorn harness.service.app:app` changes the screen header and examples
- `uv run python scripts/mcp_check.py mypack` (adapt the smoke check to the pack)
- Tests: guards, tools, pack loading (add one line to `tests/test_packs.py`)
- One line in the README's proof table on "what it proves"; the design decision in `docs/decisions/0NN-*.md`

## Attaching an existing DB

The summary is in the README's [Attaching an existing DB](../README.en.md#attaching-an-existing-db-example-an-hr-pack) section; this is the full version.

The answer to "can the assistant be attached to the HR DB we already use?". **One pack folder is enough, on the condition that the data arrives as a SQLite file.** Attaching directly to a production DB is not recommended.

**Recommended setup: snapshot + curated views + writes through the official process + local model only**
- Reads: every night (or every few hours) a read-only account reads only **around 10 views** of the HR DB (employees, org, leave, attendance, payroll, reviews) into `data/hr.db`. Original tables are not copied whole; columns are chosen and hidden at the view layer (national ID numbers are never pulled at all). Read in one transaction for consistency, write to `hr.db.tmp` and rename for an atomic swap. The snapshot script writes the reference time into the DB's `_meta` table (`harness.refdate.write_reference_date`). The assistant's "today", "last month" and delay days, and the dates in eval tasks, all follow that value, and `HARNESS_REFERENCE_DATE` can override it (ADR-034).
- Writes: leave approvals and record changes are not written to the snapshot. They go to the HR system's API or request table, and the link from approval slip to actual change is kept in the audit log. The three permission tiers and the approval broker are used as they are.
- Permissions: for each of three role levels (HR staff, manager, self) a row scope (self + subordinates in the org chart, the temporary-view method of `scope.py`) and a column allow list (payroll for HR and self only, contact details masked). Write the sensitivity grade table first: written in the shape of the company pack's `sensitivity.py` (table → column → phone/email/full/drop) it is applied at the view layer so no SQL can get the raw value out, and if a table or column in the grade table is missing from the DB the connection fails (ADR-035). A table that is neither a scoped view nor on the shared list is an empty view for scoped users (deny by default, ADR-033): new tables are invisible until classified.
- Model: the HR instance blocks external models with `HARNESS_ALLOWED_PROVIDERS=local`. Routing (`route:`) sends personal data outside, so it is not used.
- Evaluation: it must run on a dated snapshot to be reproducible. CI uses a fake twin DB (`seed`).

**What a pack folder covers / what needs platform changes**

| Done with one pack folder | Added to the platform only when attaching directly to a live replica (Postgres etc.) |
|---|---|
| Tools, prompts, per-role scopes and masked columns, policy documents and planted instructions, eval tasks, screen labels and Data tab panels, twin seed, `db_path`, MCP name, supervisor aliases (the factory pack came in this way) | ① DB adapter: the read-only connection and SQL guard in `harness/tools/sql.py` rely on SQLite's authorizer and `mode=ro`, so a per-dialect read-only connection, statement timeout and guard are needed ② the eval runner's `truth_sql` opens `db_path` with `sqlite3` ③ tool results are kept verbatim in traces and eval results, so personal data redaction and retention (observability layer; worth doing first regardless of HR) |

**Trade-offs**

| Choice | Gain | Loss |
|---|---|---|
| Direct to live DB | Always current, minimal integration | The assistant's queries consume production resources and an incident hits production directly, no test environment, breaks immediately on schema changes |
| Read-only replica | Isolated from production, near real-time | Replication lag, infrastructure cost, ① and ② above needed |
| Nightly snapshot (SQLite) | Full isolation, reproducible evals, current code as-is | A day stale (weak for "who is on leave right now") |
| Expose original tables | Any question is possible in SQL | Small models get joins and code values wrong (extended eval wf02: a four-condition SQL wrong 3/3), sensitive columns exposed |
| Expose curated views only | Higher accuracy, column-level control | Questions outside the views cannot be answered, views cost maintenance |
| Direct writes | Fast | Skips the HR system's validation, history and follow-up, hard to undo |
| Local model only | Data never leaves | Lower accuracy on hard questions |

Why this combination: the risk is asymmetric (a replica costs a few minutes of staleness; a direct connection costs production outages and personal data incidents). This platform's safeguards all rest on the premise that blocking happens at the data layer (approval is the broker, scope is the view, read-only is the connection), and attaching to a live DB with broad permissions makes the prompt the last line of defense. Small models do well on narrow views, and evals reproduce only on frozen data. If freshness falls short, shorten the snapshot interval or move to a replica; the pack code stays the same.

Rough order: sensitivity grade table and view design (with HR staff) → snapshot script, scope and masking → policy documents and traps → twin DB and evals → record redaction and provider pinning. Legal and security review is separate.
