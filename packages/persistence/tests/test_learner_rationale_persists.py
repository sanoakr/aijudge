"""学習者向けの説明（`CriterionScore.learner_rationale`・ADR 0035）の保存。

採点は `grading_runs.document`（JSON）に丸ごと入るので、列もマイグレーションも要らない。
確かめるのは 2 つ ── 新しい採点で往復すること、この欄より前の採点（鍵が無い）が読めること。
`[postgres]` でも走る（JSONB の往復）。
"""

from __future__ import annotations

from sqlalchemy import select
from test_repositories import a_run, database  # noqa: F401 - fixture

from aijudge_core.ids import GradingRunId, SubmissionId
from aijudge_persistence import Database
from aijudge_persistence.schema import GradingRunRow

LEARNER_TEXT = "処理の流れを順に説明できています。次は例外の扱いも書いてみましょう。"


def _with_learner_text(run_id: str, submission_id: SubmissionId):
    run = a_run(run_id, submission_id)
    (score,) = run.criterion_scores
    return run.model_copy(
        update={"criterion_scores": (score.model_copy(update={"learner_rationale": LEARNER_TEXT}),)}
    )


def test_a_learner_text_round_trips(database: Database) -> None:  # noqa: F811
    submission_id = SubmissionId("sub_" + "d" * 32)
    run_id = GradingRunId("grn_" + "d" * 32)
    with database.unit_of_work() as uow:
        uow.runs.save(_with_learner_text(run_id, submission_id))
        uow.commit()
    with database.unit_of_work() as uow:
        loaded = uow.runs.get(run_id)
    assert loaded is not None
    (score,) = loaded.criterion_scores
    assert score.learner_rationale == LEARNER_TEXT
    assert score.rationale == "all tests pass"


def test_a_run_saved_before_the_field_existed_still_loads(database: Database) -> None:  # noqa: F811
    submission_id = SubmissionId("sub_" + "e" * 32)
    run_id = GradingRunId("grn_" + "e" * 32)
    with database.unit_of_work() as uow:
        uow.runs.save(a_run(run_id, submission_id))
        uow.commit()
    # 配備より前の行を作る: 文書から鍵ごと消す
    with database.engine.begin() as connection:
        document = connection.execute(
            select(GradingRunRow.document).where(GradingRunRow.id == run_id)
        ).scalar_one()
        for score in document["criterion_scores"]:
            score.pop("learner_rationale", None)
        connection.execute(
            GradingRunRow.__table__.update()
            .where(GradingRunRow.__table__.c.id == run_id)
            .values(document=document)
        )
    with database.unit_of_work() as uow:
        loaded = uow.runs.get(run_id)
    assert loaded is not None
    (score,) = loaded.criterion_scores
    assert score.learner_rationale is None
