#!/usr/bin/env python3
"""두 평가 결과를 '같은 문제, 같은 반복' 쌍으로 묶어 지연·토큰·모델 시간을 비교한다.

    uv run python scripts/paired_loops.py A.json B.json [--label-a 직접 --label-b LangGraph] [--skip-first N]

집계 전체의 p50 을 나란히 두는 것과 달리, 쌍 비교는 문제별 난이도 차이를 빼고 두 조건의 차이만 남긴다.
세 묶음으로 본다: 전체 쌍, 둘 다 통과한 쌍, 둘 다 통과하고 스텝 수까지 같은 쌍(같은 양의 일을 한 쌍).
지연은 트레이스 요약으로 모델 시간(llm_ms)·도구 시간(tool_ms)·사람 대기(human_ms)·그 밖(루프와 직렬화 등)으로 나눈다.
표준 라이브러리만 쓴다. 부호검정은 이항분포 양측, 신뢰구간은 쌍 차이 중앙값의 부트스트랩(4,000회).
"""

from __future__ import annotations

import argparse
import json
import random
import statistics as st
from math import comb
from pathlib import Path


def load(spec: str) -> dict[tuple[str, int], dict]:
    """결과 파일 하나, 또는 쉼표로 이은 여러 파일. 여러 파일이면 파일 순서대로 반복 번호를 이어 붙인다
    (n=1 블록을 번갈아 돌린 결과를 한 조건으로 합칠 때)."""
    out = {}
    offset = 0
    for path in spec.split(","):
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        max_run = 0
        for t in d["tasks"]:
            for r in t["runs"]:
                max_run = max(max_run, int(r["run"]))
                _add(out, t, r, offset)
        offset += max_run
    return out


def _add(out: dict, t: dict, r: dict, offset: int) -> None:
    ts = r.get("trace_summary") or {}
    llm = (ts.get("llm_ms") or 0) / 1000
    tool = (ts.get("tool_ms") or 0) / 1000
    human = (ts.get("human_ms") or 0) / 1000
    out[(t["id"], int(r["run"]) + offset)] = {
        "pass": bool(r["pass"]),
        "lat": float(r["latency_s"]),
        "steps": int(r["steps"]),
        "tok": int(r.get("prompt_tokens", 0)) + int(r.get("completion_tokens", 0)),
        "llm": llm,
        "tool": tool,
        "human": human,
        "calls": int(ts.get("llm_calls") or 0),
        "outside": float(r["latency_s"]) - llm - tool - human,
    }


def sign_test(diffs: list[float]) -> float:
    d = [x for x in diffs if x != 0]
    n = len(d)
    if n == 0:
        return 1.0
    k = sum(1 for x in d if x > 0)
    p = sum(comb(n, i) for i in range(0, min(k, n - k) + 1)) / 2**n * 2
    return min(1.0, p)


def boot_ci(diffs: list[float], B: int = 4000, seed: int = 7) -> tuple[float, float]:
    rng = random.Random(seed)
    ms = sorted(st.median(rng.choices(diffs, k=len(diffs))) for _ in range(B))
    return ms[int(0.025 * B)], ms[int(0.975 * B)]


def med(xs: list[float]) -> float:
    return st.median(xs) if xs else float("nan")


def report(A: dict, B: dict, la: str, lb: str, skip_first: int) -> None:
    keys = sorted(set(A) & set(B))
    if skip_first:
        # 각 조건의 실행 순서는 (문제 순서, 반복) 이다. 예열 효과를 빼려면 앞쪽 쌍을 뺀다.
        keys = keys[skip_first:]
    groups = {
        "전체 쌍": keys,
        "둘 다 통과": [k for k in keys if A[k]["pass"] and B[k]["pass"]],
        "둘 다 통과, 스텝 같음": [k for k in keys if A[k]["pass"] and B[k]["pass"] and A[k]["steps"] == B[k]["steps"]],
    }
    print(f"| 묶음 | n | 지연 중앙값 {la} / {lb} | 쌍 차이 중앙값 ({lb} - {la}) | 95% CI | {lb} 가 빠른 쌍 | 부호검정 p | 모델 시간 쌍 차이 | 그 밖 시간 쌍 차이 | 토큰 쌍 차이 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for name, ks in groups.items():
        if not ks:
            print(f"| {name} | 0 | | | | | | | | |")
            continue
        dl = [B[k]["lat"] - A[k]["lat"] for k in ks]
        lo, hi = boot_ci(dl)
        faster = sum(1 for x in dl if x < 0)
        dllm = [B[k]["llm"] - A[k]["llm"] for k in ks]
        dout = [B[k]["outside"] - A[k]["outside"] for k in ks]
        dtok = [B[k]["tok"] - A[k]["tok"] for k in ks]
        print(
            f"| {name} | {len(ks)} | {med([A[k]['lat'] for k in ks]):.1f}s / {med([B[k]['lat'] for k in ks]):.1f}s "
            f"| {med(dl):+.1f}s | [{lo:+.1f}, {hi:+.1f}] | {faster}/{len(ks)} | {sign_test(dl):.3f} "
            f"| {med(dllm):+.1f}s | {med(dout):+.2f}s | {med(dtok):+.0f} |"
        )
    # 호출당 분해: 모델 시간과 그 밖 시간을 LLM 호출 수로 나눈다
    per_call = lambda X, k, f: X[k][f] / max(X[k]["calls"], 1)
    ks = groups["둘 다 통과, 스텝 같음"] or keys
    print()
    print(f"호출당(둘 다 통과, 스텝 같음, n={len(ks)}): 모델 시간 {la} {med([per_call(A,k,'llm') for k in ks]):.1f}s / {lb} {med([per_call(B,k,'llm') for k in ks]):.1f}s, "
          f"그 밖 시간 {la} {med([per_call(A,k,'outside') for k in ks]):.2f}s / {lb} {med([per_call(B,k,'outside') for k in ks]):.2f}s")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--label-a", default="A")
    ap.add_argument("--label-b", default="B")
    ap.add_argument("--skip-first", type=int, default=0, help="예열을 빼려고 앞쪽 쌍 N 개를 제외")
    args = ap.parse_args()
    report(load(args.a), load(args.b), args.label_a, args.label_b, args.skip_first)


if __name__ == "__main__":
    main()
