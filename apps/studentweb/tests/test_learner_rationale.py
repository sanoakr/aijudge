"""学習者向けの短い説明があれば、学習者にはそれだけを見せる（ADR 0035）。

教員向けの説明（`CriterionScore.rationale`）は、上下の段階の境目・根拠の行・評価基準に
触れる詳しいもので、学習者に読ませるためのものではない。学習者向けの説明
（`learner_rationale`）がある観点では、成績の説明にも「調整する前の判定の説明」にも
教員向けの説明を出さない。無ければ（他の評価器・この欄より前の採点）従来どおり。
"""

from __future__ import annotations

from test_adjusted_criterion_rationale import _render
from test_visibility import NOW, READABILITY, _run_missing_the_ai_criterion, _task_version

from aijudge_core import CriterionScore, EvaluatorKind, HumanReview, Routing, new_id
from aijudge_core.ids import CriterionScoreId, EvaluatorResultId, HumanReviewId, UserId
from aijudge_studentweb.visibility import build_result_view

INSTRUCTOR_TEXT = (
    "INSTRUCTORONLY 段階 3 にした。L12–L18 の関数分割が根拠。段階 4 には命名が足りない。"
)
LEARNER_TEXT = (
    "処理を関数に分けて読みやすく書けています。変数名を役割が分かる名前にするとさらに良くなります。"
)


def _run(*, learner: str | None):
    run = _run_missing_the_ai_criterion()
    return run.model_copy(
        update={
            "unscored_criteria": (),
            "routing": Routing.AUTO,
            "criterion_scores": (
                *run.criterion_scores,
                CriterionScore(
                    id=CriterionScoreId(new_id("cs")),
                    criterion_id=READABILITY,
                    evaluator_result_id=EvaluatorResultId(new_id("evr")),
                    kind=EvaluatorKind.AI,
                    level=3,
                    score_ratio=1.0,
                    weight=1.0,
                    confidence=1.0,
                    rationale=INSTRUCTOR_TEXT,
                    learner_rationale=learner,
                ),
            ),
        }
    )


def _row(run, review=None):
    view = build_result_view(run, _task_version(), review)
    return {row.criterion.code: row for row in view.criteria}["readability"]


def test_the_learner_text_replaces_the_instructor_rationale() -> None:
    row = _row(_run(learner=LEARNER_TEXT))
    assert row.rationale == LEARNER_TEXT
    html = _render(row)
    assert LEARNER_TEXT in html
    assert "INSTRUCTORONLY" not in html


def test_without_a_learner_text_the_rationale_is_shown_as_before() -> None:
    row = _row(_run(learner=None))
    assert row.rationale == INSTRUCTOR_TEXT


def test_an_adjusted_criterion_folds_the_learner_text_not_the_instructor_one() -> None:
    """「調整する前の判定の説明」にも教員向けの説明は出さない。"""
    run = _run(learner=LEARNER_TEXT)
    review = HumanReview(
        id=HumanReviewId(new_id("hrv")),
        grading_run_id=run.id,
        grader_id=UserId("usr_" + "6" * 32),
        adjusted_levels={READABILITY: 0},
        comment="命名がまだ追えないので段階を下げます。次回は役割の分かる名前にしてください。",
        reviewed_at=NOW,
    )
    row = _row(run, review)
    assert row.adjusted
    html = _render(row)
    assert "調整する前の判定の説明" in html
    assert LEARNER_TEXT in html
    assert "INSTRUCTORONLY" not in html
