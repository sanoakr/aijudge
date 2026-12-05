"""確定画面は教員向けの説明と、学習者に表示する説明の両方を出す（ADR 0035）。

学習者の画面には、学習者向けの説明があればそれだけが出る。教員は確定する前に、
学習者が何を読むことになるかを見られなければならない。
"""

from __future__ import annotations

from test_console import (
    PROFILE,
    PROFILE_SAMPLES,
    PROFILES,
    World,
    _instructor_and_submission,
    needs_c_compiler,
    world,  # noqa: F401 - fixture
)

from aijudge_eval_rubric_ai_judge import EvidenceSpan, LearnerVerdict
from aijudge_grading import load_profile

INSTRUCTOR_TEXT = (
    "INSTRUCTORMARKER L5 の宣言がまとまっているので達成。命名は段階を下げる理由にならない。"
)
LEARNER_TEXT = "LEARNERMARKER 変数の役割が読み取りやすく書けています。"


@needs_c_compiler
def test_the_reveal_page_shows_what_the_learner_will_read(world: World) -> None:  # noqa: F811
    base = load_profile(PROFILES / f"{PROFILE}.yaml")
    options = dict(base.evaluator_options)
    options["rubric_ai_judge"] = {**options.get("rubric_ai_judge", {}), "learner_feedback": True}
    world.worker._profiles[PROFILE] = base.model_copy(update={"evaluator_options": options})
    says = LearnerVerdict(
        observation="変数の宣言がまとまっており、処理の流れが追える。",
        level=3,
        evidence=[EvidenceSpan(start_line=5, end_line=5, quote="int b = 0, c = 0, d = 0;")],
        rationale=INSTRUCTOR_TEXT,
        learner_feedback=LEARNER_TEXT,
    ).model_dump_json()
    world.provider._responses[:] = [says] * PROFILE_SAMPLES * 6

    _, accepted = _instructor_and_submission(world)
    world.worker.run_until_empty()
    body = world.client.get(f"/review/{accepted.submission.id}/reveal").text

    assert INSTRUCTOR_TEXT in body
    assert "学生に表示する説明" in body
    assert LEARNER_TEXT in body
