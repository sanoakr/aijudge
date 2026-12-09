"""成績の確定。課題単位の一括確定と、締切経過による自動確定。

**なぜ確定の導線が要るか。** 教員の待ち行列は学習者からの異議申立だけに
なっている（ADR 0009）。それは正しい ── 91 名 × 十数課題を全件並べても
何から見ればよいか分からない ── が、そのままでは**依頼が出なかった提出が
永久に未確定で残る**。学期末に成績が閉じない。

**なぜ 2 つあるか。** 自動確定だけでは、レビュー方針が「人が見るべき」と
判定した提出（コンパイルエラー、合否境界の近傍）が残り続ける。一括確定
だけでは、教員が毎課題ごとに操作しないと成績が閉じない。両方要る。

**なぜ `HumanReview` を作らないか。** 誰も読んでいないのに「教員が AI の
判定に同意した」と記録すると、そこから測る一致度が嘘になる（ADR 0005）。
ここが作るのは `Finalization` だけで、測定側から見た状態は「まだ教員が
読んでいない」のまま変わらない。それが実態である。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aijudge_audit import AuditAction, AuditLog, AuditRecorder
from aijudge_core import (
    AUTOMATIC_JUSTIFICATION,
    Course,
    Finalization,
    FinalizationSource,
    GradingPhase,
    GradingRun,
    ReviewRequest,
    Submission,
    Task,
    auto_finalizable,
    blocks_finalization,
    bulk_finalizable,
    grace_minutes,
    new_id,
    settles_at,
)
from aijudge_core.ids import CourseId, FinalizationId, TaskId, TenantId, UserId
from aijudge_course_admin.errors import AdminError
from aijudge_course_admin.final_submission import evaluated_submissions
from aijudge_submission import JobQueue, ReviewStore
from aijudge_unit_of_work import Store, StoreUnitOfWork, UnitOfWork

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskOutcome:
    """課題 1 件分の結果。**見送った件数と理由を必ず返す。**

    「12 件確定しました」だけでは、残った 3 件が何なのか運用者に分からない。
    自動確定は毎日走るので、そこで黙って積み上がるものが見えないと困る。
    """

    task: Task
    finalized: int = 0
    # 未対応の異議申立があるので見送った。教員が 1 件ずつ読むもの。
    contested: int = 0
    # レビュー方針が人の目を求めているので自動確定を見送った。
    needs_review: int = 0
    # 未採点の観点があるので見送った。誰も見ていない観点を成績にしない。
    provisional: int = 0
    # 人が採点する観点に段階が入っていないので見送った。**一括確定でも
    # 見送る** ── 教員が署名しても、その観点には署名する対象が無い（#7）。
    awaiting_human: int = 0
    # 採点からの猶予がまだ明けていない。**見送りではなく待ちである。**
    # 一緒に数えると、運用者には「積み上がっている」ように見えてしまう。
    not_due: int = 0
    # AI 段階がまだ届いていない（キューで待っている・再試行中）。これも
    # **待ち**。確定すると、直後に届く AI の採点が確定済みの run を
    # supersede し、学習者の表示が「確定」から暫定へ逆戻りする（#400）。
    ai_pending: int = 0

    @property
    def skipped(self) -> int:
        return self.contested + self.needs_review + self.provisional + self.awaiting_human


@dataclass
class FinalizeReport:
    outcomes: list[TaskOutcome] = field(default_factory=list)
    # 失敗して次の周回に回したコース（#404）。
    failed_courses: list[Course] = field(default_factory=list)

    @property
    def finalized(self) -> int:
        return sum(outcome.finalized for outcome in self.outcomes)

    @property
    def skipped(self) -> int:
        return sum(outcome.skipped for outcome in self.outcomes)

    @property
    def waiting(self) -> int:
        """猶予中と AI 評価待ち。**見送りとは別に出す** ── 出さないと、締切後に
        残る未確定のうちどれだけが待ちなのかをログから読めない（2026-10-01）。
        """
        return sum(outcome.not_due + outcome.ai_pending for outcome in self.outcomes)

    @property
    def touched(self) -> tuple[TaskOutcome, ...]:
        """何かが起きた課題だけ。ログを静かに保つため。"""
        return tuple(o for o in self.outcomes if o.finalized or o.skipped)


# 未確定の 1 行（`CourseReviewQueries.unfinalized_for_task`）。
_Row = tuple[Submission, GradingRun, ReviewRequest | None]


def _gradable_rows(rows: Iterable[_Row]) -> tuple[_Row, ...]:
    """成績になる提出だけを残す（#108）。

    **教員・TA 自身の提出は閉じない。** 課題の動作確認や参照解答の投入は
    正当な使い方だが、それは成績ではない ── 確定させると未確定の件数に
    混ざり、自動確定が「まだ閉じていない成績がある」と言い続ける。
    採点は通す（採点されない試行は確認にならない）。
    """
    return tuple(row for row in rows if not row[0].is_trial)


def rows_to_close(uow: StoreUnitOfWork, task: Task) -> tuple[_Row, ...]:
    """この課題で閉じる対象の未確定。成績になる提出（`_gradable_rows`）のうち、
    評価するものだけ。

    **確認後に返す回は、学習者ごとの最終の提出だけ**（ADR 0035）。出し直す前の
    提出は評価しないので、確定もせず、未確定にも数えない ── 数えると、教員が
    読む必要の無いものが「自動確定されない」として残り続ける。
    """
    evaluated = evaluated_submissions(uow, task)
    return tuple(
        row
        for row in _gradable_rows(uow.reviews.unfinalized_for_task(task.id))
        if evaluated.includes(row[0].id)
    )


def _tenant_of(uow: UnitOfWork, task: Task) -> TenantId:
    """課題の属するテナント。

    `Task` はコースまでしか知らない（テナントはコースが持つ）。監査行は
    テナント単位で引くので、ここで解決する。
    """
    course = uow.identity.get_course(task.course_id)
    if course is None:  # pragma: no cover - 課題があってコースが無い状態は作れない
        raise AdminError(f"コース {task.course_id} がありません")
    return course.tenant_id


def finalize_task(
    database: Store,
    *,
    task_id: TaskId,
    actor_id: UserId,
    justification: str,
    now: datetime | None = None,
    dry_run: bool = False,
) -> TaskOutcome:
    """課題の未確定分を教員の責任でまとめて確定する。

    `review_required` も含める ── 教員が根拠説明を書いて明示的に責任を
    取る操作なので、自動確定と同じ制限は課さない。**未対応の異議申立だけは
    残す**（そこは 1 件ずつ読むべきものとして待ち行列に置いておく）。
    """
    at = now or datetime.now(UTC)
    with database.unit_of_work() as uow:
        task = uow.tasks.get_task(task_id)
        if task is None:
            raise AdminError(f"課題 {task_id} がありません")
        outcome = _apply(
            uow.reviews,
            task,
            rows_to_close(uow, task),
            jobs=uow.jobs,
            audit=uow.audit,
            tenant_id=_tenant_of(uow, task),
            source=FinalizationSource.INSTRUCTOR_BULK,
            actor_id=actor_id,
            justification=justification,
            at=at,
        )
        if not dry_run:
            uow.commit()
    return outcome


def sweep_deadlines(
    database: Store,
    *,
    now: datetime | None = None,
    course_id: CourseId | None = None,
    dry_run: bool = False,
) -> FinalizeReport:
    """採点から所定の時間が過ぎた提出を自動確定する。

    **起点は提出ごとの採点完了時刻**（`GradingRun.created_at`）で、課題の
    締切ではない。締切を起点にすると、締切前に出した学習者は自分の点が
    確定するまで何日も待つことになる。採点は提出直後に終わるので、そこから
    n 分で閉じれば締切前に確定し、締切前に出し直せる（出し直しは確定に
    妨げられない ── `Task.accepts_submissions_at` は確定を見ない）。

    猶予は**問題セットの指定がコースの既定を上書きする**（`grace_minutes`）。
    どちらにも無ければ既定の 24 時間（ADR 0034）。以前は「無ければ飛ばす」で、
    猶予を入れていない科目は自動確定しなかった。

    **課題ごとではなく提出ごとに判定するので、締切の無い課題も対象になる。**
    以前は締切が無いと確定しようがなかったが、採点完了は必ずあるため。

    **何度走らせても同じ結果になる。** 確定済みの採点は
    `unfinalized_for_task` が返さず、返ってきても保存が拒否される。
    """
    at = now or datetime.now(UTC)
    report = FinalizeReport()
    for course in _courses(database, course_id):
        # **1 コースの失敗で他のコースを止めない**（#404）。教員の一括確定と
        # 同じ採点を同時に閉じると、一意制約（`uq_finalizations_run`）で
        # そのコースの分がロールバックする。何度走らせても同じ結果になる
        # 処理なので、次の周回で残りが閉じる ── ここでは記録して進む。
        try:
            outcomes = _sweep_course(database, course, at=at, dry_run=dry_run)
        except Exception:
            logger.exception("自動確定に失敗しました（次の周回で再試行）: %s", course.code)
            report.failed_courses.append(course)
            continue
        report.outcomes.extend(outcomes)
    return report


def _sweep_course(
    database: Store, course: Course, *, at: datetime, dry_run: bool
) -> list[TaskOutcome]:
    outcomes: list[TaskOutcome] = []
    with database.unit_of_work() as uow:
        for task in uow.tasks.list_for_course(course.id):
            grace = grace_minutes(
                task.auto_finalize_after_minutes, course.auto_finalize_after_minutes
            )
            outcomes.append(
                _apply(
                    uow.reviews,
                    task,
                    rows_to_close(uow, task),
                    jobs=uow.jobs,
                    audit=uow.audit,
                    tenant_id=course.tenant_id,
                    source=FinalizationSource.AUTOMATIC,
                    actor_id=None,
                    justification=AUTOMATIC_JUSTIFICATION,
                    at=at,
                    grace=grace,
                )
            )
        if not dry_run:
            uow.commit()
    return outcomes


def finalize_tasks(
    database: Store,
    *,
    task_ids: Sequence[TaskId],
    actor_id: UserId,
    justification: str,
    now: datetime | None = None,
) -> tuple[TaskOutcome, ...]:
    """複数の課題をまとめて確定する。問題セット単位の確定がこれを使う。

    **1 つのトランザクションで閉じる。** 途中で落ちたときに半分だけ確定
    しているのは、教員から見て何が起きたのか分からない状態である。
    """
    at = now or datetime.now(UTC)
    outcomes: list[TaskOutcome] = []
    with database.unit_of_work() as uow:
        for task_id in task_ids:
            task = uow.tasks.get_task(task_id)
            if task is None:
                raise AdminError(f"課題 {task_id} がありません")
            outcomes.append(
                _apply(
                    uow.reviews,
                    task,
                    rows_to_close(uow, task),
                    jobs=uow.jobs,
                    audit=uow.audit,
                    tenant_id=_tenant_of(uow, task),
                    source=FinalizationSource.INSTRUCTOR_BULK,
                    actor_id=actor_id,
                    justification=justification,
                    at=at,
                )
            )
        uow.commit()
    return tuple(outcomes)


def pending_counts(database: Store, course_id: CourseId) -> dict[TaskId, int]:
    """課題ごとの未確定件数。管理画面が「あと何件残っているか」を出すのに使う。

    自動確定を設定したつもりで cron を仕掛け忘れると、件数が減らないことで
    気づける。画面に出ていなければ気づけない。
    """
    counts: dict[TaskId, int] = {}
    with database.unit_of_work() as uow:
        for task in uow.tasks.list_for_course(course_id):
            counts[task.id] = len(rows_to_close(uow, task))
    return counts


@dataclass(frozen=True)
class PendingBreakdown:
    """課題ごとの未確定件数と、そのうち**放っておいても閉じない**件数。

    締切を過ぎて未確定が残っていても、多くは猶予が明けるのを待っているだけで、
    自動確定が毎時少しずつ閉じていく。件数だけで「止まっている」と警告すると、
    教員は正常な待ちを障害と読む（2026-10-01、prog2 ex01 で 57 件を警告した
    うち、止まっていたのは異議申立の 1 件だけだった）。
    """

    total: dict[TaskId, int]
    stalled: dict[TaskId, int]


def _stalls(
    task: Task,
    run: GradingRun,
    request: ReviewRequest | None,
    *,
    grace: int,
    jobs: JobQueue,
) -> bool:
    """この未確定は、人が手を入れないと閉じないか。

    `_apply`（自動確定）が見送るものと同じ事実で判定する ── 未対応の異議申立、
    確認後に返す回、未採点の観点・人が採点する観点。レビュー方針が人の目を求めた
    採点は**止まらない**（猶予が明ければ閉じる・ADR 0034）。**AI 段階が
    まだ届いていない暫定の採点は待ち**に数える（届けば閉じる・#400）。
    猶予がまだ明けていないものも待ちである。

    AI のジョブを引くのは暫定の採点だけにする ── 画面を開くたびに全提出ぶん
    キューを引かないため。
    """
    del grace  # 猶予は必ずある（ADR 0034）。明けていないものは待ちである。
    if blocks_finalization(request) or task.results_after_review:
        return True
    if auto_finalizable(run, request):
        return False
    return not jobs.awaiting(run.submission_id, GradingPhase.AI)


def pending_breakdown(database: Store, course_id: CourseId) -> PendingBreakdown:
    """課題ごとの未確定件数を、止まっているものと待っているものに分けて数える。"""
    total: dict[TaskId, int] = {}
    stalled: dict[TaskId, int] = {}
    with database.unit_of_work() as uow:
        course = uow.identity.get_course(course_id)
        course_grace = None if course is None else course.auto_finalize_after_minutes
        for task in uow.tasks.list_for_course(course_id):
            grace = grace_minutes(task.auto_finalize_after_minutes, course_grace)
            rows = rows_to_close(uow, task)
            total[task.id] = len(rows)
            stalled[task.id] = sum(
                1
                for _s, run, request in rows
                if _stalls(task, run, request, grace=grace, jobs=uow.jobs)
            )
    return PendingBreakdown(total=total, stalled=stalled)


def _apply(
    reviews: ReviewStore,
    task: Task,
    rows: tuple[_Row, ...],
    *,
    jobs: JobQueue,
    audit: AuditLog,
    tenant_id: TenantId,
    source: FinalizationSource,
    actor_id: UserId | None,
    justification: str,
    at: datetime,
    grace: int | None = None,
) -> TaskOutcome:
    """1 課題ぶん確定する。

    **監査記録は確定と同じ `UnitOfWork` に載る**（ADR 0016）。呼び出し側が
    `dry_run` で commit しなければ、監査行も残らない ── 起きなかった確定を
    記録しない。
    """
    automatic = source is FinalizationSource.AUTOMATIC
    finalized = contested = needs_review = provisional = not_due = 0
    awaiting = ai_pending = 0

    # **自動確定に操作者はいない。** 教員に帰属させると、教員が確定していない
    # ものを確定したことになる ── ADR 0010 が `Finalization` と `HumanReview` を
    # 分けて塞いだ区別が、監査の側で壊れる。
    recorder = (
        AuditRecorder.for_system(audit, tenant_id=tenant_id, clock=lambda: at)
        if actor_id is None
        else AuditRecorder.for_user(audit, tenant_id=tenant_id, user_id=actor_id, clock=lambda: at)
    )

    for _submission, run, request in rows:
        if blocks_finalization(request):
            contested += 1
            continue
        if jobs.awaiting(run.submission_id, GradingPhase.AI):
            # AI 段階が届く前の暫定の採点（#400）。一括確定は「AI が判定
            # できなかった」観点を教員の署名で通す（`bulk_finalizable`）が、
            # **まだ判定していない**ものはそれと違う ── 待てば届く。
            ai_pending += 1
            continue
        if task.results_after_review:
            # **教員が読むまで返さない回は、自動でも一括でも閉じない**（ADR 0033）。
            # どちらも「読まずに閉じる」操作で、この設定はそれを断るためにある。
            # 確定だけが進むと、誰も読んでいない成績が学習者に返る。
            needs_review += 1
            continue
        if automatic and at < (settles_at(run.created_at, grace) or at):
            # **猶予がまだ明けていない。** 提出ごとに数えるので、同じ課題の
            # 中でも古い提出から順に確定していく。
            not_due += 1
            continue
        if automatic and not auto_finalizable(run, request):
            # 何で見送ったのかを分けて数える。まとめると、運用者は
            # 「人が見るべきもの」と「採点が壊れたもの」を区別できない。
            if run.is_provisional:
                provisional += 1
            else:
                needs_review += 1
            continue
        if not automatic and not bulk_finalizable(run, request):
            # 一括確定でも人採点の観点は埋まらない。個別に開いて入れる。
            awaiting += 1
            continue
        if automatic and run.awaiting_human:  # pragma: no cover - 上の provisional で弾く
            awaiting += 1
            continue

        reviews.save_finalization(
            Finalization(
                id=FinalizationId(new_id("fin")),
                grading_run_id=run.id,
                source=source,
                actor_id=actor_id,
                review_id=None,
                justification=justification,
                finalized_at=at,
            )
        )
        recorder.record(
            AuditAction.GRADE_FINALIZED,
            target_type="submission",
            target_id=str(run.submission_id),
            summary=f"成績を確定した（{source.value}）",
            detail={
                "grading_run_id": str(run.id),
                "task_id": str(task.id),
                "source": source.value,
            },
        )
        finalized += 1

    return TaskOutcome(
        task=task,
        finalized=finalized,
        contested=contested,
        needs_review=needs_review,
        provisional=provisional,
        awaiting_human=awaiting,
        not_due=not_due,
        ai_pending=ai_pending,
    )


def _courses(database: Store, course_id: CourseId | None) -> tuple[Course, ...]:
    """対象のコース。指定が無ければ全テナントの全コース。

    自動確定は運用者が cron で回すもので、テナントを 1 つずつ挙げさせると
    テナントを足したときに漏れる。
    """
    with database.unit_of_work() as uow:
        if course_id is None:
            return uow.identity.list_all_courses()
        course = uow.identity.get_course(course_id)
        return () if course is None else (course,)


__all__ = [
    "FinalizeReport",
    "PendingBreakdown",
    "TaskOutcome",
    "finalize_task",
    "pending_breakdown",
    "pending_counts",
    "rows_to_close",
    "sweep_deadlines",
]
