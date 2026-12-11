"""選んだ段階から、確定の根拠の文を組む（2026-10-01・書式は 2026-12-11）。

確定の根拠は必須で学習者に表示される（ADR 0009 §4）。空欄から書かせると、教員は
毎回「テストを通っており妥当」のような同じ文を打つことになり、人が採点する課題
（AI の素案が作れない）では特に手間だった。

**材料は 2 つ。** 教員が選んだ段階の記述と、**教員の段階が機械の段階と同じ観点に
限って**、機械が学習者向けに書いた説明（`CriterionScore.learner_rationale`）。

- 段階の記述は、その段階が何を意味するかを教員自身が決めた文で、選んだこと自体が
  判断である。ただし課題に共通の定型文なので、それだけでは「この提出の何を見て
  そう判断したか」が学習者に伝わらない（2026-12-11）。
- 学習者向けの説明は、その提出について書かれた所見である。**教員が段階を変えた
  観点には添えない** ── 退けた判定の理由が、教員の根拠として学習者に届く
  （ADR 0030 §2 と同じ線引き）。教員向けの詳しい説明（`rationale`）は使わない。
  段階の境目や評価基準に触れるので、学習者に出さないもの。

**1 観点を 1 つの塊にし、塊の間を空ける**（2026-12-11）。以前は「観点: 段階 ──
記述」を改行でつないだだけで、学習者の画面では改行が消えて 1 段落につながっていた。
配点のある課題では、観点ごとの得点を点数で書く（割合だけでは、どの観点で何点
失ったかが読み取りにくい）。

教員は必要なら書き足して確定する。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from aijudge_core import RubricCriterion, RubricLevel
from aijudge_core.ids import CriterionId

# 一致して確定するときの書き出し。**誰が何をしたかを先に言う** ── 学習者には
# 機械の判定を追認しただけに見えないよう、教員が先に採点したことを書く。
AGREED_PREFIX = "教員が先に採点し、システムの判定と一致しました。"

# 観点の塊の前に置く 1 文。何が並んでいるかを先に言う。
LEAD = "観点ごとの評価と、その理由は次のとおりです。"

# 塊の見出しの印と、本文の字下げ。
HEAD_MARK = "■"
INDENT = "　"

# % を表すときの倍率。
PERCENT = 100

# 点数を出すときの桁。0.5 刻みの配点を丸めずに出し、浮動小数の端数は落とす。
POINT_DIGITS = 2


def _amount(value: float) -> str:
    """点数の表記。整数なら小数点を付けない（7 / 2.5 / 1.75）。"""
    return f"{round(value, POINT_DIGITS):g}"


def _level_of(criterion: RubricCriterion, chosen: int) -> RubricLevel | None:
    return next((lv for lv in criterion.levels if lv.level == chosen), None)


def criterion_block(
    criterion: RubricCriterion,
    level: RubricLevel,
    *,
    note: str | None = None,
    max_score: float | None = None,
) -> str:
    """1 観点の塊。見出し（観点名・段階名・得点）、段階の記述、所見の順。

    `max_score` は課題の配点。あれば観点の得点を「得点 / 観点の配点 点」で、
    無ければ割合で書く。`note` は機械の学習者向けの説明（段階が同じときだけ渡す）。
    """
    if max_score is None:
        earned = f"{level.score_ratio * PERCENT:.0f}%"
    else:
        possible = criterion.weight * max_score
        earned = f"{_amount(level.score_ratio * possible)} / {_amount(possible)} 点"
    lines = [f"{HEAD_MARK} {criterion.title}: {level.label}（{earned}）"]
    descriptor = level.descriptor.strip()
    if descriptor:
        lines.append(f"{INDENT}{descriptor}")
    if note and note.strip():
        lines.append(f"{INDENT}{note.strip()}")
    return "\n".join(lines)


def level_blocks(
    criteria: Sequence[RubricCriterion],
    levels: Mapping[CriterionId, int],
    *,
    notes: Mapping[CriterionId, str] | None = None,
    max_score: float | None = None,
) -> list[str]:
    """選んだ段階の塊を観点の順に。段階の無い観点は飛ばす。

    `notes` は観点 → 学習者向けの説明。**呼び出し側が、段階が機械と同じ観点だけを
    渡す**（`machine_notes`）。
    """
    blocks: list[str] = []
    for criterion in criteria:
        chosen = levels.get(criterion.id)
        if chosen is None:
            continue
        level = _level_of(criterion, chosen)
        if level is None:
            continue
        note = None if notes is None else notes.get(criterion.id)
        blocks.append(criterion_block(criterion, level, note=note, max_score=max_score))
    return blocks


def machine_notes(
    machine: Mapping[CriterionId, tuple[int, str | None]],
    levels: Mapping[CriterionId, int],
) -> dict[CriterionId, str]:
    """段階が機械と同じ観点の、学習者向けの説明。`machine` は観点 → (段階, 説明)。"""
    return {
        criterion_id: note
        for criterion_id, (level, note) in machine.items()
        if note and levels.get(criterion_id) == level
    }


def join_blocks(blocks: Sequence[str], *, agreed: bool = False) -> str:
    """塊を根拠の文に。書き出し（一致なら一致の文）を置き、塊の間を 1 行空ける。

    画面の側（`reveal.html`）も段階を選び直したときに同じ形で組む。
    """
    if not blocks:
        return AGREED_PREFIX if agreed else ""
    head = f"{AGREED_PREFIX}\n{LEAD}" if agreed else LEAD
    return "\n\n".join([head, *blocks])


def rubric_justification(
    criteria: Sequence[RubricCriterion],
    levels: Mapping[CriterionId, int],
    *,
    agreed: bool = False,
    notes: Mapping[CriterionId, str] | None = None,
    max_score: float | None = None,
) -> str:
    """確定の根拠の文。`agreed` なら一致して確定したことを書き出しに置く。"""
    blocks = level_blocks(criteria, levels, notes=notes, max_score=max_score)
    return join_blocks(blocks, agreed=agreed)


__all__ = [
    "AGREED_PREFIX",
    "LEAD",
    "criterion_block",
    "join_blocks",
    "level_blocks",
    "machine_notes",
    "rubric_justification",
]
