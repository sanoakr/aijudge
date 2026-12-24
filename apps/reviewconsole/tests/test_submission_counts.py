"""提出数の図（`aijudge_reviewconsole.submissions.submission_counts_for`・2026-12-24）。

絞っていなければ問題セットごと、問題セットで絞ればその中の問題ごとに数える。
数える行は得点の分布と同じ（試行は数えない・採点待ちは数える）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from test_console import COURSE, EXAMPLE_SOURCE, World, _instructor_and_submission, needs_c_compiler
from test_console import world as world  # フィクスチャを借りる

from aijudge_core import Role
from aijudge_core.ids import SubmissionId, TaskId, UserId
from aijudge_reviewconsole.overview import unit_key
from aijudge_reviewconsole.submissions import Filters, distribution_for, submission_counts_for
from aijudge_submission.protocols import ScoredRow

NOW = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
P1, P2, P3 = (TaskId("tsk_" + digit * 32) for digit in "123")


def _group(key: str, *tasks: tuple[TaskId, str], visibility: str = "learners") -> SimpleNamespace:
    return SimpleNamespace(
        key=key,
        unit=key,
        label=key,
        visibility=visibility,
        tasks=tuple((SimpleNamespace(id=id_, title=title), None) for id_, title in tasks),
    )


UNITS = (_group("ex01", (P1, "和"), (P2, "積")), _group("ex02", (P3, "配列")))


def _row(
    index: int, task: TaskId, *, learner: int = 1, trial: bool = False, ratio: float | None = 1.0
) -> ScoredRow:
    return ScoredRow(
        submission_id=SubmissionId(f"sub_{index:032d}"),
        learner_id=UserId(f"usr_{learner:032d}"),
        task_id=task,
        final_ratio=ratio,
        is_trial=trial,
        submitted_at=NOW,
        attempt=index,
        graded=ratio is not None,
    )


def _pairs(chart) -> list[tuple[str, int]]:
    return [(bar.label, bar.count) for bar in chart.bars]


def test_without_a_unit_each_bar_is_a_problem_set() -> None:
    rows = (_row(1, P1), _row(2, P1), _row(3, P2), _row(4, P3))
    chart = submission_counts_for(rows, Filters(), UNITS)
    assert not chart.by_task
    assert _pairs(chart) == [("ex01", 3), ("ex02", 1)]


def test_with_a_unit_each_bar_is_a_task_and_zero_is_shown() -> None:
    chart = submission_counts_for((_row(1, P1), _row(2, P1)), Filters(unit="ex01"), UNITS)
    assert chart.by_task
    assert _pairs(chart) == [("和", 2), ("積", 0)]


def test_the_bars_add_up_to_the_distribution_total() -> None:
    """採点待ちは数え、試行は数えない。隣の図の「該当 N 件」と一致する。"""
    rows = (_row(1, P1), _row(2, P2, ratio=None), _row(3, P3, trial=True))
    chart = submission_counts_for(rows, Filters(), UNITS)
    assert _pairs(chart) == [("ex01", 2), ("ex02", 0)]
    total = sum(bar.count for bar in chart.bars)
    assert total == chart.total == distribution_for(rows, Filters()).total
    demo = submission_counts_for(rows, Filters(), UNITS, count_trials=True)
    assert _pairs(demo) == [("ex01", 2), ("ex02", 1)]


def test_repeats_are_stacked_on_the_number_of_learners() -> None:
    """1 段目は学生の数、全長は延べ。**採点前でも学生の数は 0 にならない。**"""
    rows = (
        _row(1, P1, ratio=None),
        _row(2, P1, ratio=None),
        _row(3, P1, learner=2, ratio=None),
    )
    bar = submission_counts_for(rows, Filters(unit="ex01"), UNITS).bars[0]
    assert (bar.first, bar.repeats, bar.count, bar.learners) == (2, 1, 3, 2)


def test_a_problem_set_adds_up_its_tasks_and_keeps_the_head_count() -> None:
    rows = (_row(1, P1), _row(2, P2), _row(3, P2), _row(4, P2, learner=2))
    bar = submission_counts_for(rows, Filters(), UNITS).bars[0]
    assert (bar.first, bar.repeats, bar.count, bar.learners) == (3, 1, 4, 2)


def test_an_unopened_set_is_left_out_only_while_it_is_empty() -> None:
    units = (UNITS[0], _group("exam", (P3, "試験"), visibility="instructors"))
    assert _pairs(submission_counts_for((_row(1, P1),), Filters(), units)) == [("ex01", 1)]
    shown = submission_counts_for((_row(1, P1), _row(2, P3)), Filters(), units)
    assert _pairs(shown) == [("ex01", 1), ("exam", 1)]


def test_a_single_task_draws_nothing() -> None:
    assert submission_counts_for((_row(1, P1),), Filters(task=str(P1)), UNITS).bars == ()


@needs_c_compiler
def test_the_page_switches_the_unit_of_the_bars(world: World) -> None:
    _instructor_and_submission(world)
    world.worker.run_until_empty()
    with world.database.unit_of_work() as uow:
        task = uow.tasks.list_for_course(COURSE)[0]

    url = f"/courses/{COURSE}/submissions"
    body = world.client.get(url).text
    assert (
        body.index("得点の分布") < body.index("問題セットごとの提出数") < body.index("提出の時刻")
    )

    narrowed = world.client.get(url, params={"unit": unit_key(task)}).text
    assert "<h2>問題ごとの提出数</h2>" in narrowed
    assert f'title="{task.title}: 学生 1 名・延べ 1 件"' in narrowed

    single = world.client.get(url, params={"task": str(task.id)}).text
    assert 'class="hbars"' not in single


@needs_c_compiler
def test_the_charts_agree_with_the_list_when_the_best_score_is_tied(world: World) -> None:
    """同じ点の答案を 2 回出しても、「最高得点だけ」では一覧も図も 1 件。"""
    learner = world.register("s2400001", role=Role.LEARNER)
    world.register("instructor", role=Role.INSTRUCTOR)
    world.submit(learner)
    # 中身が同じ提出は 1 件にまとめられるので、注釈だけ変える。
    world.submit(learner, EXAMPLE_SOURCE.read_bytes() + b"\n/* v2 */\n")
    world.login("instructor")
    world.worker.run_until_empty()

    url = f"/courses/{COURSE}/submissions"
    every = world.client.get(url).text
    assert "該当 2 件／" in every and "採点済み 2 件／該当 2 件" in every
    best = world.client.get(url, params={"adopted": 1}).text
    assert "該当 1 件／" in best and "採点済み 1 件／該当 1 件" in best
    assert "<b>1</b> / 1</span>" in best
