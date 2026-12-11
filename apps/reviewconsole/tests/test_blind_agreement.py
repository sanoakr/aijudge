"""blind 採点が AI と一致したら、確定の画面を飛ばして確定する（2026-10-01）。

教員は AI を見る前に自分で段階を付けている。全観点で AI と同じなら、確定の画面で
同じ段階を選び直して根拠を打つのは手間でしかない。固定したいのは 5 つ。

一致したら確定する     教員の確認と確定の 2 つが書かれ、根拠はルーブリックの記述
次の 1 件へ進む        順に採点しているなら、確定の画面ではなく次の blind へ
食い違えば画面へ        1 観点でも違えば、今までどおり確定の画面で教員が決める
減点があれば画面へ      免除するかどうかは教員の判断（ADR 0013 §4）
根拠の初期値            確定の画面の根拠の欄には、選ばれている段階の記述が入る
"""

from __future__ import annotations

from test_console import (
    COURSE,
    World,
    _agree_form,
    _instructor_and_submission,
    needs_c_compiler,
)
from test_console import blind_world as blind_world  # フィクスチャを借りる

from aijudge_core import FinalizationSource
from aijudge_course_admin.rubric_text import (
    AGREED_PREFIX,
    LEAD,
    level_blocks,
    rubric_justification,
)


def _machine(world: World, submission_id) -> dict:
    with world.database.unit_of_work() as uow:
        run = uow.runs.latest_for(submission_id)
    return {score.criterion_id: score.level for score in run.criterion_scores}


def _records(world: World, submission_id):
    with world.database.unit_of_work() as uow:
        run = uow.runs.latest_for(submission_id)
        return (
            uow.reviews.find_review_for_run(run.id),
            uow.reviews.find_finalization_for_run(run.id),
        )


def _blind_form(world: World, levels: dict) -> dict[str, str]:
    form = _agree_form(world, levels)
    form.pop("comment")
    return form


@needs_c_compiler
def test_an_agreeing_blind_mark_finalizes_without_the_reveal_page(blind_world: World) -> None:
    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()
    machine = _machine(blind_world, accepted.submission.id)

    response = blind_world.client.post(
        f"/review/{accepted.submission.id}/blind?from=blind",
        data=_blind_form(blind_world, machine),
        follow_redirects=False,
    )

    assert response.status_code == 303
    # 待ちはこの 1 件だけなので、一覧に戻る。
    assert response.headers["location"].endswith(f"/courses/{COURSE}/read")
    review, finalization = _records(blind_world, accepted.submission.id)
    assert review is not None and review.agreed
    assert review.comment.startswith(AGREED_PREFIX)
    assert finalization is not None
    assert finalization.source is FinalizationSource.INSTRUCTOR_REVIEW
    # 確定したことを一度だけ言う。
    page = blind_world.client.get(f"/courses/{COURSE}/blind").text
    assert "一致したので確定しました" in page
    assert "一致したので確定しました" not in blind_world.client.get(f"/courses/{COURSE}/blind").text


@needs_c_compiler
def test_an_agreeing_mark_moves_on_to_the_next_blind_submission(blind_world: World) -> None:
    from aijudge_core import Role

    first_learner = blind_world.register("s2400001", role=Role.LEARNER)
    second_learner = blind_world.register("s2400002", role=Role.LEARNER)
    blind_world.register("instructor", role=Role.INSTRUCTOR)
    first = blind_world.submit(first_learner)
    second = blind_world.submit(second_learner)
    blind_world.login("instructor")
    blind_world.worker.run_until_empty()

    response = blind_world.client.post(
        f"/review/{first.submission.id}/blind?from=blind",
        data=_blind_form(blind_world, _machine(blind_world, first.submission.id)),
        follow_redirects=False,
    )

    assert response.headers["location"].endswith(f"/review/{second.submission.id}/blind?from=blind")
    page = blind_world.client.get(response.headers["location"]).text
    assert "一致したので確定しました" in page


@needs_c_compiler
def test_a_differing_blind_mark_still_goes_to_the_reveal_page(blind_world: World) -> None:
    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()
    machine = _machine(blind_world, accepted.submission.id)
    criterion = next(iter(machine))
    differing = machine | {criterion: 0 if machine[criterion] else 1}

    response = blind_world.client.post(
        f"/review/{accepted.submission.id}/blind?from=blind",
        data=_blind_form(blind_world, differing),
        follow_redirects=False,
    )

    assert "/reveal" in response.headers["location"]
    assert _records(blind_world, accepted.submission.id) == (None, None)


@needs_c_compiler
def test_a_late_submission_goes_to_the_reveal_page_even_when_agreeing(
    blind_world: World, monkeypatch
) -> None:
    """**減点があれば一致しても画面へ。** 免除するかどうかは教員が決める。"""
    from datetime import UTC, datetime

    from aijudge_core import LatePenalty
    from aijudge_reviewconsole import app as console_app

    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()
    machine = _machine(blind_world, accepted.submission.id)
    real = console_app._load
    penalty = LatePenalty(
        ratio=0.5,
        hours_late=1.0,
        due_at=datetime(2026, 10, 1, tzinfo=UTC),
        submitted_at=datetime(2026, 10, 1, 1, tzinfo=UTC),
        reason="締切を 1.0 時間超えています",
    )

    def late(*args, **kwargs):
        context = real(*args, **kwargs)
        context.run = context.run.model_copy(update={"penalty": penalty})
        return context

    monkeypatch.setattr(console_app, "_load", late)
    response = blind_world.client.post(
        f"/review/{accepted.submission.id}/blind?from=blind",
        data=_blind_form(blind_world, machine),
        follow_redirects=False,
    )

    assert "/reveal" in response.headers["location"]
    assert _records(blind_world, accepted.submission.id) == (None, None)


@needs_c_compiler
def test_the_reveal_page_starts_with_the_rubric_text_of_the_chosen_levels(
    blind_world: World,
) -> None:
    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()
    machine = _machine(blind_world, accepted.submission.id)
    criterion = next(iter(machine))
    differing = machine | {criterion: 0 if machine[criterion] else 1}
    blind_world.client.post(
        f"/review/{accepted.submission.id}/blind",
        data=_blind_form(blind_world, differing),
    )

    body = blind_world.client.get(f"/review/{accepted.submission.id}/reveal").text

    # **blind の段階**（最初に選ばれている方）の塊が入る。所見の有無は観点ごとに
    # 違う（機械と同じ段階にだけ付く）ので、見出しの行で確かめる。
    heads = [
        block.splitlines()[0]
        for block in level_blocks(blind_world.task_version.criteria, differing)
    ]
    assert heads and all(head in body for head in heads)
    assert "data-rubric-block=" in body


def test_the_text_lists_each_chosen_level_and_marks_an_agreement() -> None:
    from aijudge_core import RubricCriterion, RubricLevel
    from aijudge_core.ids import CriterionId

    criterion = RubricCriterion(
        id=CriterionId("crt_" + "6" * 32),
        code="certificate",
        title="認定証が確認できる",
        description="学籍番号入りの認定証",
        weight=1.0,
        levels=(
            RubricLevel(level=0, label="未達", descriptor="提出が無い", score_ratio=0.0),
            RubricLevel(level=1, label="一部", descriptor="学籍番号が読めない", score_ratio=0.5),
            RubricLevel(level=2, label="達成", descriptor="学籍番号まで読める", score_ratio=1.0),
        ),
    )

    assert rubric_justification([criterion], {criterion.id: 1}) == (
        f"{LEAD}\n\n■ 認定証が確認できる: 一部（50%）\n　学籍番号が読めない"
    )
    assert rubric_justification([criterion], {criterion.id: 0}, agreed=True) == (
        f"{AGREED_PREFIX}\n{LEAD}\n\n■ 認定証が確認できる: 未達（0%）\n　提出が無い"
    )


@needs_c_compiler
def test_the_ai_draft_is_offered_but_not_put_in_the_box(blind_world: World, monkeypatch) -> None:
    """**AI の素案は教員が選んで足す**（ADR 0030 §2）。欄の初期値には入れない。"""
    import re

    from aijudge_reviewconsole import app as console_app

    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()
    machine = _machine(blind_world, accepted.submission.id)
    criterion = next(iter(machine))
    blind_world.client.post(
        f"/review/{accepted.submission.id}/blind",
        data=_blind_form(blind_world, machine | {criterion: 0 if machine[criterion] else 1}),
    )
    real = console_app._load
    draft = "AIDRAFTMARKER テストケース 3 の出力で改行が欠けています。"

    def drafted(*args, **kwargs):
        context = real(*args, **kwargs)
        context.run = context.run.model_copy(update={"justification_draft": draft})
        return context

    monkeypatch.setattr(console_app, "_load", drafted)
    body = blind_world.client.get(f"/review/{accepted.submission.id}/reveal").text

    box = re.search(r'<textarea id="comment"[^>]*>(.*?)</textarea>', body, re.S)
    assert box is not None and "AIDRAFTMARKER" not in box.group(1), "素案が欄に入っている"
    assert 'id="add-ai-draft"' in body and "AIDRAFTMARKER" in body
    assert 'id="ai-draft-differs"' in body


@needs_c_compiler
def test_an_agreement_opened_outside_the_queue_does_not_show_the_reveal_page(
    blind_world: World,
) -> None:
    """**どこから開いた blind でも、一致したら確定の画面を出さない**（ADR 0030）。

    提出一覧などから開いた（帯から順に進めていない）ときに確定の画面へ戻していたので、
    確定済みの成績と確定の欄が出て、まだ操作が要るように読めた。
    """
    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()

    response = blind_world.client.post(
        f"/review/{accepted.submission.id}/blind",
        data=_blind_form(blind_world, _machine(blind_world, accepted.submission.id)),
        follow_redirects=False,
    )

    assert response.headers["location"].endswith(f"/courses/{COURSE}/read")
    assert "一致したので確定しました" in blind_world.client.get(response.headers["location"]).text


@needs_c_compiler
def test_the_blind_page_folds_the_statement_but_keeps_the_title(blind_world: World) -> None:
    """問題文は畳む。題名と冒頭は畳んでも見える（2026-10-01）。"""
    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()

    body = blind_world.client.get(f"/review/{accepted.submission.id}/blind").text

    assert 'class="statement-fold"' in body
    assert 'id="statement-open"' in body and "問題文をすべて表示" in body
    heading = body[body.index("<h2>問題") : body.index("</h2>", body.index("<h2>問題"))]
    with blind_world.database.unit_of_work() as uow:
        task = uow.tasks.get_task(blind_world.task_version.task_id)
    assert task.title in heading


@needs_c_compiler
def test_an_agreement_on_an_auto_finalized_grade_records_the_review_only(
    blind_world: World,
) -> None:
    """**自動確定済みでも、一致すれば確定の画面へ回さない**（ADR 0030 追記）。

    自動確定は採点の猶予で閉じるので、blind を付けるころには確定済みのことが多い。
    確定の記録は最初のもの（自動確定）を残し、教員の確認だけを足す（P8）。
    """
    from datetime import UTC, datetime

    from aijudge_core import AUTOMATIC_JUSTIFICATION, Finalization, new_id
    from aijudge_core.ids import FinalizationId

    _, accepted = _instructor_and_submission(blind_world)
    blind_world.worker.run_until_empty()
    with blind_world.database.unit_of_work() as uow:
        run = uow.runs.latest_for(accepted.submission.id)
        uow.reviews.save_finalization(
            Finalization(
                id=FinalizationId(new_id("fin")),
                grading_run_id=run.id,
                source=FinalizationSource.AUTOMATIC,
                actor_id=None,
                review_id=None,
                justification=AUTOMATIC_JUSTIFICATION,
                finalized_at=datetime.now(UTC),
            )
        )
        uow.commit()

    response = blind_world.client.post(
        f"/review/{accepted.submission.id}/blind?from=blind",
        data=_blind_form(blind_world, _machine(blind_world, accepted.submission.id)),
        follow_redirects=False,
    )

    assert "/reveal" not in response.headers["location"]
    review, finalization = _records(blind_world, accepted.submission.id)
    assert review is not None and review.agreed
    assert finalization.source is FinalizationSource.AUTOMATIC, "確定の記録は最初のものを残す"
