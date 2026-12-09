"""確認後に返す回は、学習者ごとに最終の提出だけを教員の確認に並べる（ADR 0035）。

一覧から外す     出し直す前の提出は「人が読む」に並ばない。最終の提出は並ぶ
確定させない     出し直す前の提出を開くと断り書きが出て、確定は 409
件数も同じ       未確定の件数（`pending_counts`）にも数えない
blind も外す     出し直す前の提出は blind 採点の候補にもならない
採用は最終       成績の採用は、点が低くても最終の提出
ほかの回は従来   設定の無い回は、出し直す前の提出も並ぶ
"""

from __future__ import annotations

from dataclasses import replace

from test_console import (
    COURSE,
    EXAMPLE_SOURCE,
    World,
    _agree_form,
    needs_c_compiler,
)
from test_console import blind_world as blind_world  # フィクスチャを借りる
from test_console import world as world  # フィクスチャを借りる

from aijudge_core import Role
from aijudge_course_admin.finalization import pending_counts
from aijudge_reviewconsole.submissions import adopted_ids, final_only_tasks


def _hold(world: World) -> None:
    with world.database.unit_of_work() as uow:
        task = uow.tasks.get_task(world.task_version.task_id)
        uow.tasks.save_task(task.model_copy(update={"results_after_review": True}))
        uow.commit()


def _twice(world: World):
    """同じ学習者が 2 回出し、どちらも採点が届いた状態。（前の提出, 最終の提出）。"""
    learner = world.register("s2400001", role=Role.LEARNER)
    world.register("instructor", role=Role.INSTRUCTOR)
    first = world.submit(learner).submission.id
    second = world.submit(learner, EXAMPLE_SOURCE.read_bytes() + b"\n/* v2 */\n").submission.id
    world.worker.run_until_empty()
    world.login("instructor")
    return first, second


def _machine(world: World, submission_id):
    with world.database.unit_of_work() as uow:
        run = uow.runs.latest_for(submission_id)
    assert run is not None
    return {score.criterion_id: score.level for score in run.criterion_scores}


@needs_c_compiler
def test_only_the_final_submission_is_listed(world: World) -> None:
    _hold(world)
    first, second = _twice(world)

    page = world.client.get(f"/courses/{COURSE}/read").text

    assert str(second)[:12] in page
    assert str(first)[:12] not in page


@needs_c_compiler
def test_an_earlier_submission_is_not_finalized(world: World) -> None:
    _hold(world)
    first, second = _twice(world)

    page = world.client.get(f"/review/{first}/reveal").text
    refused = world.client.post(
        f"/review/{first}/finalize",
        data=_agree_form(world, _machine(world, first)),
        follow_redirects=False,
    )
    accepted = world.client.post(
        f"/review/{second}/finalize",
        data=_agree_form(world, _machine(world, second)),
        follow_redirects=False,
    )

    assert "この学習者は、この後に出し直しています" in page
    assert refused.status_code == 409
    assert accepted.status_code == 303, accepted.text


@needs_c_compiler
def test_pending_counts_only_the_final_submission(world: World) -> None:
    _hold(world)
    _twice(world)

    counts = pending_counts(world.database, COURSE)

    assert counts[world.task_version.task_id] == 1


@needs_c_compiler
def test_an_earlier_submission_is_not_a_blind_candidate(blind_world: World) -> None:
    _hold(blind_world)
    first, second = _twice(blind_world)

    page = blind_world.client.get(f"/courses/{COURSE}/read").text

    assert str(second)[:12] in page
    assert str(first)[:12] not in page


@needs_c_compiler
def test_the_final_submission_is_adopted(world: World) -> None:
    _hold(world)
    first, second = _twice(world)

    with world.database.unit_of_work() as uow:
        rows = uow.submissions.scored_for_course(COURSE)
        final_only = final_only_tasks(uow, COURSE)
    # 前の提出の方が点が高くても、採るのは最終の提出。
    ratios = {first: 1.0, second: 0.1}
    rows = tuple(replace(row, final_ratio=ratios[row.submission_id]) for row in rows)

    assert adopted_ids(rows, final_only=final_only) == {second}
    assert adopted_ids(rows) == {first}


@needs_c_compiler
def test_other_units_still_list_every_submission(world: World) -> None:
    first, second = _twice(world)

    counts = pending_counts(world.database, COURSE)

    assert counts[world.task_version.task_id] == 2
    assert first != second
