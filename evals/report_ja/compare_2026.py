"""2026 年度: Opus の 2 回の採点から仮の正解を作り、各採点者との一致度を出す。

    AIJUDGE_EVAL_DATASET=2026A uv run python evals/report_ja/compare_2026.py \
        --raters qwen4 qwen38 gemma4 det

仮の正解は 2 回の**平均**（相関と平均絶対差に使う）と、それを四捨五入した段階
（QWK と完全一致に使う。0.5 は切り上げ）の 2 つを持つ。2 回が割れた観点では
平均が x.5 になり、段階の比較では上に寄る ── そのため**順位相関と平均絶対差を主に、
QWK は参考に読む**。

Opus 1 回目 ↔ 2 回目の一致度を同じ表に出す。これが「仮の正解そのものの揺れ」で、
他の採点者がこれを上回ることは期待できない。
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import rubric
import rubric_2026_common as common

from aijudge_analytics.metrics import quadratic_weighted_kappa


def load(name: str) -> dict[str, dict[str, float]]:
    path = rubric.RUNS / f"{name}.json"
    rows = json.loads(path.read_text("utf-8"))
    return {r["login"]: {c: s["level"] for c, s in r["scores"].items()} for r in rows}


def points(levels: dict[str, float]) -> float:
    """段階（2 回の平均なら x.5 もある）から基本点を出す。"""
    return sum(common.points_of(rubric.CRITERIA, rubric.POINTS, c, levels[c]) for c in rubric.CODES)


def build_consensus() -> dict[str, dict[str, float]]:
    """2 回の平均。runs/opus.json（段階は四捨五入）と runs/opus_mean.json を書く。"""
    r1, r2 = load("opus_r1"), load("opus_r2")
    mean: dict[str, dict[str, float]] = {}
    rows = []
    for login in sorted(set(r1) & set(r2)):
        m = {c: (r1[login][c] + r2[login][c]) / 2 for c in rubric.CODES}
        mean[login] = m
        rows.append(
            {
                "login": login,
                "scores": {c: {"level": math.floor(v + 0.5), "mean": v} for c, v in m.items()},
            }
        )
    (rubric.RUNS / "opus.json").write_text(json.dumps(rows, indent=1), "utf-8")
    return mean


def rank(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def pearson(x: list[float], y: list[float]) -> float | None:
    if len(x) < 3 or statistics.pstdev(x) == 0 or statistics.pstdev(y) == 0:
        return None
    mx, my = statistics.fmean(x), statistics.fmean(y)
    cov = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    return cov / math.sqrt(sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y))


def spearman(x: list[float], y: list[float]) -> float | None:
    return pearson(rank(x), rank(y))


def fmt(v: float | None, signed: bool = True) -> str:
    if v is None:
        return "—"
    return f"{v:+.2f}" if signed else f"{v:.2f}"


def compare(truth: dict, other: dict, code: str | None) -> dict:
    logins = sorted(set(truth) & set(other))
    if code is None:  # 合計（点。段階を 0.5 刻みの切り捨てで点にしてから足す）
        pairs = [
            (points(truth[x]), points(other[x]))
            for x in logins
            if all(c in other[x] for c in rubric.CODES)
        ]
        top = rubric.TOTAL_MAX
        # QWK は 0.5 刻みの点を 2 倍して整数の目盛りで見る
        scale = 2
    else:
        pairs = [(truth[x][code], other[x][code]) for x in logins if code in other[x]]
        top = rubric.MAX_LEVEL[code]
        scale = 1
    if not pairs:
        return {"n": 0}
    t = [p[0] for p in pairs]
    o = [p[1] for p in pairs]
    t_int = [math.floor(v * scale + 0.5) for v in t]
    o_int = [round(v * scale) for v in o]
    return {
        "n": len(pairs),
        "rho": spearman(t, o),
        "qwk": quadratic_weighted_kappa(t_int, o_int, list(range(top * scale + 1)))
        if len(set(t_int + o_int)) > 1
        else None,
        "mae": statistics.fmean(abs(a - b) for a, b in pairs),
        "bias": statistics.fmean(b - a for a, b in pairs),
        "sd": statistics.pstdev(o),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--raters", nargs="*", default=[])
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    truth = build_consensus()
    r1, r2 = load("opus_r1"), load("opus_r2")
    raters = {"Opus r1↔r2": (r1, r2)}
    for name in args.raters:
        if (rubric.RUNS / f"{name}.json").exists():
            raters[name] = (truth, load(name))
        else:
            print(f"  {name}: runs/{name}.json がありません — 飛ばします", file=sys.stderr)

    lines = [f"## {rubric.SUBJECT}（n = {len(truth)}）", ""]
    tsd = statistics.pstdev([points(v) for v in truth.values()])
    tmean = statistics.fmean([points(v) for v in truth.values()])
    lines.append(f"仮の正解の合計: 平均 {tmean:.2f} / {rubric.TOTAL_MAX}、σ {tsd:.2f}")
    lines.append("")
    for code in [None, *rubric.CODES]:
        label = "合計（点）" if code is None else f"{code}（0〜{rubric.MAX_LEVEL[code]}）"
        lines.append(f"### {label}")
        lines.append("")
        lines.append("| 採点者 | n | ρ | QWK | 平均絶対差 | 偏り | σ |")
        lines.append("|---|--:|--:|--:|--:|--:|--:|")
        for name, (a, b) in raters.items():
            m = compare(a, b, code)
            if m["n"] == 0:
                continue
            lines.append(
                f"| {name} | {m['n']} | {fmt(m['rho'])} | {fmt(m['qwk'])} | "
                f"{m['mae']:.2f} | {m['bias']:+.2f} | {m['sd']:.2f} |"
            )
        lines.append("")
    text = "\n".join(lines)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
