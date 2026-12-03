"""提出の時刻（`aijudge_reviewconsole.submissions.timeline_for`・2026-10-22）。

固定したいのは 4 つ。

分布と同じ行   試行は数えない・採点待ちは数える（点の図ではない）
棒の幅       締切が無ければ、範囲が 2 日以内は 1 時間、62 日以内は 1 日、それより長ければ 1 週
表示の時刻     時刻帯も区切りも表示のタイムゾーン（既定は日本）で数える
締切         絞り込んだ回は公開から締切までを 1 日ごと・1 時間ごとに描き、締切後は 1 本にまとめる
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from test_console import COURSE, World, _instructor_and_submission, needs_c_compiler
from test_console import world as world  # フィクスチャを借りる

from aijudge_core.ids import SubmissionId, TaskId, UserId
from aijudge_reviewconsole.submissions import Filters, timeline_for
from aijudge_submission.protocols import ScoredRow

TASK = TaskId("tsk_" + "3" * 32)
# 2026-10-22 00:00 JST
START = datetime(2026, 10, 21, 15, 0, tzinfo=UTC)


def _row(index: int, at: datetime, *, trial: bool = False, graded: bool = True) -> ScoredRow:
    return ScoredRow(
        submission_id=SubmissionId(f"sub_{index:032d}"),
        learner_id=UserId(f"usr_{index:032d}"),
        task_id=TASK,
        final_ratio=1.0 if graded else None,
        is_trial=trial,
        submitted_at=at,
        attempt=1,
        graded=graded,
    )


def test_a_short_span_is_drawn_hour_by_hour_in_local_time() -> None:
    rows = (
        _row(1, START + timedelta(minutes=10)),
        _row(2, START + timedelta(minutes=50)),
        _row(3, START + timedelta(hours=3, minutes=5)),
    )
    chart = timeline_for(rows, Filters())

    assert chart.width == "1 時間"
    # 空の時間も棒として出す（0 時・1 時・2 時・3 時）── 詰めると間隔が読めない。
    assert [b.count for b in chart.bins] == [2, 0, 0, 1]
    assert chart.bins[0].start.hour == 0, "区切りは日本時間の 0 時"
    assert chart.hours[0] == 2 and chart.hours[3] == 1
    assert chart.total == 3


def test_the_width_grows_with_the_span() -> None:
    days = timeline_for((_row(1, START), _row(2, START + timedelta(days=6))), Filters())
    assert days.width == "1 日" and len(days.bins) == 7

    weeks = timeline_for((_row(1, START), _row(2, START + timedelta(days=120))), Filters())
    assert weeks.width == "1 週"
    assert all(b.start.weekday() == 0 for b in weeks.bins), "週は月曜から"
    assert sum(b.count for b in weeks.bins) == 2


def test_trials_are_left_out_but_ungraded_submissions_count() -> None:
    rows = (
        _row(1, START, trial=True),
        _row(2, START + timedelta(minutes=1), graded=False),
    )
    chart = timeline_for(rows, Filters())
    assert chart.total == 1 and chart.trials == 1

    demo = timeline_for(rows, Filters(), count_trials=True)
    assert demo.total == 2


def test_the_window_runs_from_opening_to_the_deadline_and_late_work_is_one_bar() -> None:
    opens = START + timedelta(hours=9)  # 10-22 09:00 JST
    due = START + timedelta(days=3, hours=12)  # 10-25 12:00 JST
    rows = (
        _row(1, START + timedelta(hours=10)),
        _row(2, due - timedelta(hours=2)),
        _row(3, due - timedelta(minutes=5)),
        _row(4, due + timedelta(hours=1)),
        _row(5, due + timedelta(days=2)),
    )
    chart = timeline_for(rows, Filters(), opens_at=opens, due_at=due)

    assert chart.windowed and chart.width == "1 日"
    assert [b.start.day for b in chart.bins] == [22, 23, 24, 25], "公開の日から締切の日まで"
    assert [b.count for b in chart.bins] == [1, 0, 0, 2], "締切後は日の棒に入れない"
    assert chart.after_due == 2 and chart.before_due == 2

    assert chart.hourly[0].start.hour == 9, "公開の 9 時台から"
    assert len(chart.hourly) == 3 * 24 + 3, "締切の 12 時台は含めない（12:00 ちょうどで終わる）"
    assert sum(b.count for b in chart.hourly) == 3
    assert chart.hourly[-1].count == 1 and chart.hourly[-2].count == 1
    assert chart.hourly_peak == 2, "締切後の 1 本も高さの基準に入れる"


def test_the_deadline_moment_counts_as_on_time() -> None:
    due = START + timedelta(days=1)  # 10-23 00:00 JST
    chart = timeline_for((_row(1, START), _row(2, due)), Filters(), opens_at=START, due_at=due)
    assert len(chart.bins) == 1 and chart.bins[0].count == 2
    assert chart.after_due == 0


def test_without_an_opening_the_window_starts_at_the_first_submission() -> None:
    due = START + timedelta(days=7)
    chart = timeline_for(
        (_row(1, START + timedelta(days=5, hours=3)), _row(2, due - timedelta(hours=1))),
        Filters(),
        due_at=due,
    )
    assert chart.bins[0].start.day == 27 and len(chart.bins) == 2
    assert chart.hourly[0].start.hour == 3


def test_a_window_too_long_for_hours_is_drawn_by_day_only() -> None:
    due = START + timedelta(days=60)
    chart = timeline_for((_row(1, START),), Filters(), opens_at=START, due_at=due)
    assert len(chart.bins) == 60 and chart.hourly == ()


def test_nothing_to_draw_says_so() -> None:
    chart = timeline_for((_row(1, START, trial=True),), Filters())
    assert chart.bins == () and chart.trials == 1 and chart.total == 0


@needs_c_compiler
def test_the_submissions_page_shows_when_work_arrived(world: World) -> None:
    _instructor_and_submission(world)
    world.worker.run_until_empty()

    body = world.client.get(f"/courses/{COURSE}/submissions").text
    assert "提出の時刻" in body
    assert 'class="hist timeline"' in body
    assert 'class="hist hours"' in body


def test_no_hourly_chart_without_a_deadline() -> None:
    week = (_row(1, START), _row(2, START + timedelta(days=6)))
    chart = timeline_for(week, Filters())
    assert chart.hourly == () and not chart.windowed and chart.after_due == 0


@needs_c_compiler
def test_narrowing_to_a_task_draws_the_window_by_day_and_by_hour(world: World) -> None:
    """問題で絞ると公開から締切までの 2 枚と、締切後の 1 本が出る。"""
    _instructor_and_submission(world)
    world.worker.run_until_empty()
    with world.database.unit_of_work() as uow:
        task = uow.tasks.list_for_course(COURSE)[0]
        # 提出は今来たので、締切を過去に置けば締切後の 1 本に入る。
        due = datetime.now(UTC) - timedelta(days=1)
        uow.tasks.save_task(
            task.model_copy(update={"opens_at": due - timedelta(days=7), "due_at": due})
        )
        uow.commit()

    body = world.client.get(f"/courses/{COURSE}/submissions?task={task.id}").text
    assert "公開から締切まで（棒 1 本 = 1 日）" in body
    assert 'class="hist timeline hourly"' in body
    assert body.count('class="bar late"') == 2
    assert 'class="hist hours"' in body
