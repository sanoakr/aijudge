"""確認後に返す回は、学習者ごとに最終の提出だけを教員の確認に並べる（ADR 0036）。

一覧から外す     出し直す前の提出は「人が読む」に並ばない。最終の提出は並ぶ
確定させない     出し直す前の提出を開くと断り書きが出て、確定は 409
件数も同じ       未確定の件数（`pending_counts`）にも数えない
blind も外す     この回の提出は、最終の提出も含めて blind 採点の対象にしない（ADR 0037）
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
from aijudge_reviewconsole.rail_context import course_attention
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
def test_no_submission_of_the_unit_is_blind_sampled(blind_world: World) -> None:
    """全件が blind に当たる世界でも、確認後に返す回は blind に回さない（ADR 0037）。"""
    _hold(blind_world)
    first, second = _twice(blind_world)

    blind_page = blind_world.client.get(f"/courses/{COURSE}/blind").text
    reveal = blind_world.client.get(f"/review/{second}/reveal", follow_redirects=False)
    read_page = blind_world.client.get(f"/courses/{COURSE}/read").text

    # blind 採点へのリンクが無い（手動確定へ進む案内は出てよい）。
    assert f"/review/{first}/blind" not in blind_page
    assert f"/review/{second}/blind" not in blind_page
    # 確定の画面を開いても blind へ送り返さない。
    assert reveal.status_code == 200
    # 最終の提出は、手動確定として読む一覧に並ぶ。
    assert str(second)[:12] in read_page
    assert str(first)[:12] not in read_page
    # 左の帯の blind の件数にも数えない。
    with blind_world.database.unit_of_work() as uow:
        course = uow.identity.get_course(COURSE)
        attention = course_attention(uow, course, blind_rate=1.0)
    assert attention.blind == 0


@needs_c_compiler
def test_other_units_are_still_blind_sampled(blind_world: World) -> None:
    """設定の無い回は従来どおり blind に回す（科目プロファイルの割合は変えない）。"""
    _first, second = _twice(blind_world)

    reveal = blind_world.client.get(f"/review/{second}/reveal", follow_redirects=False)

    assert reveal.status_code == 303
    assert reveal.headers["location"].endswith(f"/review/{second}/blind")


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
