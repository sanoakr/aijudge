"""S2 / S3 のプロトコルの SQLAlchemy 実装。

インメモリ実装と**同じ規則**を守る。ここで緩めると、テストが通るのに
本番で落ちる（あるいはその逆）。特に:

- `GradingRunRepository.save` は上書きを拒否する（P8）
- `supersede` は二度書き換えない
- `JobQueue.enqueue` は冪等キーで既存を返す
- `reserve` はリースの切れた RUNNING を取り直し、**行ロックで二重配布を防ぐ**

インメモリ実装との違いが 1 つある。同時実行である。アプリ側の
「あれば返す」だけでは、同時に来た 2 つのリクエストが両方「無い」を見て
両方作る。DB 側の一意制約と行ロックが最後の砦になる。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aijudge_authoring.draft_store import TaskDraftRecord
from aijudge_authoring.repository import (
    TaskImmutabilityViolation,
    TaskStoreError,
    substantive,
)
from aijudge_authoring.verification import TaskChecks
from aijudge_core import (
    BlindMark,
    BlindMarkCorrection,
    Finalization,
    GradingRun,
    HumanReview,
    ReviewRequest,
    ReviewState,
    Submission,
    Task,
    TaskVersion,
    final_score,
    final_submission_ids,
    score_withheld,
)
from aijudge_core.events import EVENT_TYPES, DomainEvent
from aijudge_core.ids import (
    ArtifactId,
    CourseId,
    GradingJobId,
    GradingRunId,
    HumanReviewId,
    ReviewRequestId,
    SubmissionId,
    TaskId,
    TaskVersionId,
    TenantId,
    UserId,
)
from aijudge_submission import (
    GradingJob,
    GradingPhase,
    JobLane,
    JobState,
    QueueLoad,
    SubmissionCounts,
)
from aijudge_submission.jobs import JobReason
from aijudge_submission.protocols import (
    AttentionCounts,
    ImmutabilityViolation,
    RunDecision,
    ScoredRow,
    SubmissionStoreError,
)

from .schema import (
    BlindMarkCorrectionRow,
    BlindMarkRow,
    FinalizationRow,
    GradingJobRow,
    GradingRunRow,
    HumanReviewRow,
    IdeBufferRow,
    IdeSubmissionLinkRow,
    OutboxRow,
    ReviewRequestRow,
    RunRequestRow,
    SubmissionKeyRow,
    SubmissionRow,
    TaskChecksRow,
    TaskDraftRow,
    TaskEmbeddingRow,
    TaskRow,
    TaskVersionRow,
)


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


class SqlSubmissionRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def save(self, submission: Submission) -> None:
        existing = self._session.get(SubmissionRow, str(submission.id))
        if existing is not None:
            if existing.submitted_at is not None:
                raise ImmutabilityViolation(f"submission {submission.id} is already submitted")
            existing.state = submission.state.value
            existing.attempt = submission.attempt
            existing.submitted_at = submission.submitted_at
            # **模型から写す。** 列は `Submission.is_trial` の索引であって
            # 定義ではない（`schema.py`）。下書きのうちに `submitted_as` が
            # 変わる経路があるので、保存のたびに写し直す。
            existing.is_trial = submission.is_trial
            existing.document = _dump(submission)
            return
        # tenant_id は Submission に無い（コアはテナントを持たない）。
        # 冪等キーの記録時に埋まる。ここでは空で入れ、下で更新する。
        self._session.add(
            SubmissionRow(
                id=str(submission.id),
                tenant_id="",
                task_version_id=str(submission.task_version_id),
                learner_id=str(submission.learner_id),
                state=submission.state.value,
                attempt=submission.attempt,
                created_at=submission.created_at,
                submitted_at=submission.submitted_at,
                is_trial=submission.is_trial,
                document=_dump(submission),
            )
        )
        self._session.flush()

    def get(self, submission_id: SubmissionId) -> Submission | None:
        row = self._session.get(SubmissionRow, str(submission_id))
        return None if row is None else Submission.model_validate(row.document)

    def find_by_idempotency_key(self, tenant_id: TenantId, key: str) -> Submission | None:
        row = self._session.get(SubmissionKeyRow, (str(tenant_id), key))
        return None if row is None else self.get(SubmissionId(row.submission_id))

    def remember_idempotency_key(
        self, tenant_id: TenantId, key: str, submission_id: SubmissionId
    ) -> None:
        try:
            self._session.add(
                SubmissionKeyRow(
                    tenant_id=str(tenant_id),
                    idempotency_key=key,
                    submission_id=str(submission_id),
                )
            )
            # テナントは提出行にも持たせる（テナント単位の走査に索引を使うため）。
            # **`execute` は書き出し待ちの行を先に flush する**ので、一意制約の違反はここで
            # 出る（#679）。以前は `try` の外にあり、生の `IntegrityError` が呼び出し側へ抜けた。
            self._session.execute(
                update(SubmissionRow)
                .where(SubmissionRow.id == str(submission_id))
                .values(tenant_id=str(tenant_id))
            )
            self._session.flush()
        except IntegrityError as exc:
            # 同時に来た 2 つのリクエストが両方「無い」を見た場合。
            # 一意制約が止めるので、呼び出し側は再読み込みして既存を使う。
            raise ImmutabilityViolation(
                f"idempotency key {key!r} was claimed concurrently"
            ) from exc

    def list_for_learner(
        self,
        tenant_id: TenantId,
        learner_id: UserId,
        task_version_id: TaskVersionId | None = None,
    ) -> tuple[Submission, ...]:
        statement = (
            select(SubmissionRow)
            .where(
                SubmissionRow.tenant_id == str(tenant_id),
                SubmissionRow.learner_id == str(learner_id),
            )
            .order_by(SubmissionRow.created_at, SubmissionRow.id)
        )
        if task_version_id is not None:
            statement = statement.where(SubmissionRow.task_version_id == str(task_version_id))
        return tuple(
            Submission.model_validate(row.document)
            for row in self._session.execute(statement).scalars()
        )

    def list_for_course(
        self,
        course_id: CourseId,
        *,
        limit: int = 5000,
        offset: int = 0,
        task_ids: Sequence[TaskId] | None = None,
        learner_ids: Sequence[UserId] | None = None,
    ) -> tuple[Submission, ...]:
        """このコースの提出。**新しい順。** 教員の一覧が読む。

        提出は課題版を指しており、コースを直接持たない（持たせると課題の
        移動で片方だけ古くなる）ので、課題 → コースの経路で絞る。

        **絞り込みは問い合わせに載せる**（#247）。読んでから Python で
        絞ると、絞った表示でも読み込み量はコース全体のままで、上限に
        当たったときは切られた後ろを探すことになる。
        """
        statement = (
            select(SubmissionRow)
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .where(TaskRow.course_id == str(course_id))
            # **新しい順**（#233）。上限に当たったとき落ちるのを古い側に
            # する ── 一覧が見たいのは最近の提出である。
            .order_by(SubmissionRow.created_at.desc(), SubmissionRow.id.desc())
            # **並びを決めてから切る。** 頁送りは並びが定まっていなければ
            # 意味を持たない ── 同じ頁を二度開いて違う行が出る（#255）。
            .offset(offset)
            .limit(limit)
        )
        # **空の列は「該当なし」。** 絞らないときは `None` が来る ── 空を
        # 「絞らない」と読むと、条件に誰も当たらない絞り込みが全件表示に
        # 化ける（絞り込みが壊れているようにしか見えない）。
        # **課題で絞る。課題版ではない**（#247）── 提出は出したときの版を
        # 指すので、最新版だけで絞ると課題を直す前の提出が消える。join は
        # 既にあるので、絞る先を課題側に置くだけで済む。
        if task_ids is not None:
            statement = statement.where(TaskVersionRow.task_id.in_([str(t) for t in task_ids]))
        if learner_ids is not None:
            statement = statement.where(SubmissionRow.learner_id.in_([str(u) for u in learner_ids]))
        return tuple(
            Submission.model_validate(row.document)
            for row in self._session.execute(statement).scalars()
        )

    def iter_for_course(self, course_id: CourseId, *, chunk: int = 1000) -> Iterator[Submission]:
        """このコースの全提出を、古い順に区切って流す（#219）。

        **打ち切らない。** `list_for_course` の上限は画面のためのもので、
        消してよいかの判断に使うと、古い側だけを見て決めることになる。

        `is_trial` は行の列ではなく `document` の中にあるので、SQL 側で
        「学習者の提出だけ」を数えられない ── **数えるために全部を一度に
        持つのではなく、区切って読んで呼び手に止めさせる。** 列にするのが
        本筋だが、それは表の形を変える話なので別に扱う。
        """
        offset = 0
        while True:
            statement = (
                select(SubmissionRow)
                .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
                .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
                .where(TaskRow.course_id == str(course_id))
                .order_by(SubmissionRow.created_at, SubmissionRow.id)
                .offset(offset)
                .limit(chunk)
            )
            rows = list(self._session.execute(statement).scalars())
            if not rows:
                return
            for row in rows:
                yield Submission.model_validate(row.document)
            if len(rows) < chunk:
                return
            offset += chunk

    def list_for_versions(self, version_ids: Sequence[TaskVersionId]) -> tuple[Submission, ...]:
        """この課題版たちへの提出。古い順。**上限を持たない**（#230）。

        問題セット 1 つぶんなので、コース全体より桁が小さい ── ここに上限を
        置くと、置いた意味より取りこぼしの害が大きい。
        """
        if not version_ids:
            return ()
        statement = (
            select(SubmissionRow)
            .where(SubmissionRow.task_version_id.in_([str(v) for v in version_ids]))
            .order_by(SubmissionRow.created_at, SubmissionRow.id)
        )
        return tuple(
            Submission.model_validate(row.document)
            for row in self._session.execute(statement).scalars()
        )

    def final_for_task(self, version_ids: Sequence[TaskVersionId]) -> frozenset[SubmissionId]:
        """学習者ごとの最終の提出（Protocol の docstring）。**文書は読まない。**"""
        if not version_ids:
            return frozenset()
        statement = select(
            SubmissionRow.id,
            SubmissionRow.learner_id,
            func.coalesce(SubmissionRow.submitted_at, SubmissionRow.created_at),
            SubmissionRow.attempt,
        ).where(
            SubmissionRow.task_version_id.in_([str(v) for v in version_ids]),
            SubmissionRow.is_trial.is_(False),
        )
        return final_submission_ids(
            (SubmissionId(row[0]), UserId(row[1]), TaskId("same-task"), row[2], row[3])
            for row in self._session.execute(statement)
        )

    def scored_for_course(
        self,
        course_id: CourseId,
        *,
        task_ids: Sequence[TaskId] | None = None,
        learner_ids: Sequence[UserId] | None = None,
    ) -> tuple[ScoredRow, ...]:
        """得点の分布のための細い読み出し（#253）。**打ち切らない。**

        **文書を読まない。** 図に要るのは点と、誰のどの課題かだけである。
        提出の文書を読むと 1 行 650 バイト・数千件になり、それを Pydantic に
        通す費用まで払うことになる ── ここは列だけで済む。

        点は**提出ごとの最新の採点**から取り、確認があればそちらを優先する
        （`COALESCE`）── 教員が段階を直したり猶予を認めたりした結果が
        一覧に出ている点であり、図はそれと同じ数でなければならない
        （`final_ratio`・#253）。「提出ごとの最新 1 件」の絞り方は
        `latest_for_many` と同じものを使う。
        """
        latest = (
            select(
                GradingRunRow.submission_id.label("submission_id"),
                func.max(GradingRunRow.created_at).label("created_at"),
            )
            .group_by(GradingRunRow.submission_id)
            .subquery()
        )
        latest_review = (
            select(
                HumanReviewRow.grading_run_id.label("grading_run_id"),
                func.max(HumanReviewRow.reviewed_at).label("reviewed_at"),
            )
            .group_by(HumanReviewRow.grading_run_id)
            .subquery()
        )
        statement = (
            select(
                SubmissionRow.id,
                SubmissionRow.learner_id,
                TaskVersionRow.task_id,
                func.coalesce(HumanReviewRow.final_ratio, GradingRunRow.final_ratio),
                SubmissionRow.is_trial,
                func.coalesce(SubmissionRow.submitted_at, SubmissionRow.created_at),
                SubmissionRow.attempt,
                GradingRunRow.id,
                HumanReviewRow.id,
                FinalizationRow.id,
                ReviewRequestRow.id,
                ReviewRequestRow.resolved_by,
                SubmissionRow.task_version_id,
            )
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            # **採点が無い提出も出す。** 採点中は点を持たないが、図の下に出る
            # 「該当 N 件」はそれを含む数である（一覧に並ぶのと同じ範囲）。
            .outerjoin(latest, latest.c.submission_id == SubmissionRow.id)
            .outerjoin(
                GradingRunRow,
                (GradingRunRow.submission_id == latest.c.submission_id)
                & (GradingRunRow.created_at == latest.c.created_at),
            )
            # **最新の確認だけを結合する**（#275）。訂正で 2 件目ができると、
            # 素直に結合した場合 1 提出が複数行になり、図の母数が水増しされる。
            .outerjoin(
                latest_review,
                latest_review.c.grading_run_id == GradingRunRow.id,
            )
            .outerjoin(
                HumanReviewRow,
                (HumanReviewRow.grading_run_id == latest_review.c.grading_run_id)
                & (HumanReviewRow.reviewed_at == latest_review.c.reviewed_at),
            )
            .outerjoin(FinalizationRow, FinalizationRow.grading_run_id == GradingRunRow.id)
            .outerjoin(ReviewRequestRow, ReviewRequestRow.grading_run_id == GradingRunRow.id)
            .where(TaskRow.course_id == str(course_id))
        )
        # 空の列は「該当なし」（`list_for_course` と同じ約束）。
        if task_ids is not None:
            statement = statement.where(TaskVersionRow.task_id.in_([str(t) for t in task_ids]))
        if learner_ids is not None:
            statement = statement.where(SubmissionRow.learner_id.in_([str(u) for u in learner_ids]))
        return tuple(
            ScoredRow(
                submission_id=SubmissionId(row[0]),
                learner_id=UserId(row[1]),
                task_id=TaskId(row[2]),
                final_ratio=row[3],
                is_trial=bool(row[4]),
                submitted_at=row[5],
                attempt=row[6],
                graded=row[7] is not None,
                reviewed=row[8] is not None,
                finalized=row[9] is not None,
                # 依頼は**未対応のときだけ**「再確認の依頼あり」。対応済みの
                # 依頼が残っていても状態は戻らない（`Row.contested` と同じ）。
                contested=row[10] is not None and row[11] is None,
                task_version_id=TaskVersionId(row[12]),
            )
            for row in self._session.execute(statement)
        )

    def count_for_course(self, course_id: CourseId) -> SubmissionCounts:
        """このコースの提出を、数えるためだけに数える（#219）。

        **行を持ってこない。** 消してよいかの判断も画面の件数も数しか要らず、
        提出の文書を数千件転送する理由が無い。`is_trial` が列になったので
        SQL の側で分けられる（`schema.py`）。
        """
        statement = (
            select(SubmissionRow.is_trial, func.count())
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .where(TaskRow.course_id == str(course_id))
            .group_by(SubmissionRow.is_trial)
        )
        counts = {bool(is_trial): total for is_trial, total in self._session.execute(statement)}
        return SubmissionCounts(learner=counts.get(False, 0), trial=counts.get(True, 0))

    def next_attempt(
        self, tenant_id: TenantId, learner_id: UserId, task_version_id: TaskVersionId
    ) -> int:
        return len(self.list_for_learner(tenant_id, learner_id, task_version_id)) + 1

    def delete(self, submission_ids: Sequence[SubmissionId]) -> None:
        """提出と、それを指す記録を消す（#156）。

        **提出を消す経路はここだけ。** コースを丸ごと消すときにしか通らない
        （学習者の提出があるコースは消せないので、届くのは教員の動作確認＝
        trial だけ・`aijudge_course_admin.courses`）。

        **提出を指す表を数え漏らすと、存在しない提出を指す行が残る。**
        `submission_id` を持つ表を足したら、ここにも足すこと ──
        `tests/test_deleting_a_course_leaves_nothing_behind.py` が、
        スキーマを走査して漏れを検出する。
        """
        keys = [str(submission_id) for submission_id in submission_ids]
        if not keys:
            return
        for table, column in (
            (SubmissionKeyRow, SubmissionKeyRow.submission_id),
            (GradingRunRow, GradingRunRow.submission_id),
            (HumanReviewRow, HumanReviewRow.submission_id),
            (FinalizationRow, FinalizationRow.submission_id),
            (ReviewRequestRow, ReviewRequestRow.submission_id),
            (BlindMarkRow, BlindMarkRow.submission_id),
            (BlindMarkCorrectionRow, BlindMarkCorrectionRow.submission_id),
            (GradingJobRow, GradingJobRow.submission_id),
            # IDE からの提出の出どころ（設計書 §9）。
            (IdeSubmissionLinkRow, IdeSubmissionLinkRow.submission_id),
        ):
            self._session.execute(delete(table).where(column.in_(keys)))
        self._session.execute(delete(SubmissionRow).where(SubmissionRow.id.in_(keys)))
        self._session.flush()

    def mark_artifacts_purged(
        self, artifacts: Sequence[tuple[SubmissionId, ArtifactId]], *, purged_at: datetime
    ) -> int:
        """保存期間を過ぎて消した成果物に印を付ける（ADR 0020）。

        **`save` を通さない。** あちらが守るのは提出の中身の不変性で、ここが
        書くのは保管の事実である。通せば `ImmutabilityViolation` になる ──
        提出済みの提出にしか起きない操作なので、必ずそうなる。

        文書は**丸ごと入れ替える**。`document` は JSON の列で、入れ子の辞書を
        その場で書き換えても SQLAlchemy は変更を検知しない（`JsonType` に
        変更追跡は付いていない）。読んで、模型に通して、書き戻す。
        """
        wanted: dict[str, set[str]] = {}
        for submission_id, artifact_id in artifacts:
            wanted.setdefault(str(submission_id), set()).add(str(artifact_id))
        if not wanted:
            return 0
        marked = 0
        for key, artifact_ids in wanted.items():
            row = self._session.get(SubmissionRow, key)
            if row is None:
                continue
            submission = Submission.model_validate(row.document)
            kept = []
            changed = False
            for artifact in submission.artifacts:
                if str(artifact.id) in artifact_ids and artifact.purged_at is None:
                    kept.append(artifact.model_copy(update={"purged_at": purged_at}))
                    changed = True
                    marked += 1
                else:
                    kept.append(artifact)
            if changed:
                row.document = _dump(submission.model_copy(update={"artifacts": tuple(kept)}))
        self._session.flush()
        return marked


def _final_ratio(session: Session, run: GradingRun, review: HumanReview | None) -> float | None:
    """一覧に出ている点（#253）。**`aijudge_core.final_score` が唯一の出どころ。**

    `score_ratio` は評価そのもので、学習者にも教員にも見えている点ではない
    ── 遅延減点と教員の修正を畳んだ後の値がこれである。**列にするのは、
    得点の分布を行ではなく集計から出すため**で、行から作っていると一覧の
    上限がそのまま図の母数になる（#233・#255）。

    **ここで計算して列に書く。表示のたびに計算し直さない。** 2 か所で計算
    すると、必ず食い違う ── 食い違った瞬間に図が嘘になる。同じ値である
    ことは `test_repositories.py` が確かめる。

    **NULL は「数えない」。** 保留した採点（#235）と、課題版が引けない採点が
    これに当たる。どちらも一覧に点として出ていない（後者は `load_rows` が
    行ごと落とす）ので、数から外れるのが正しい。
    """
    if score_withheld(run, review):
        return None
    row = session.get(TaskVersionRow, str(run.context.task_version_id))
    if row is None:
        return None
    version = TaskVersion.model_validate(row.document)
    return final_score(run, version, review).final


class SqlGradingRunRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def save(self, run: GradingRun) -> None:
        if self._session.get(GradingRunRow, str(run.id)) is not None:
            raise ImmutabilityViolation(
                f"GradingRun {run.id} already exists; re-grading creates a new run (P8)"
            )
        self._session.add(
            GradingRunRow(
                id=str(run.id),
                submission_id=str(run.submission_id),
                task_version_id=str(run.context.task_version_id),
                subject_profile=run.context.subject_profile,
                input_hash=run.context.input_hash,
                score_ratio=run.score_ratio,
                final_ratio=_final_ratio(self._session, run, None),
                confidence=run.confidence,
                routing=run.routing.value,
                superseded_by=None if run.superseded_by is None else str(run.superseded_by),
                created_at=run.created_at,
                document=_dump(run),
            )
        )
        self._session.flush()

    def get(self, run_id: GradingRunId) -> GradingRun | None:
        row = self._session.get(GradingRunRow, str(run_id))
        return None if row is None else GradingRun.model_validate(row.document)

    def list_for(self, submission_id: SubmissionId) -> tuple[GradingRun, ...]:
        rows = self._session.execute(
            select(GradingRunRow)
            .where(GradingRunRow.submission_id == str(submission_id))
            .order_by(GradingRunRow.created_at, GradingRunRow.id)
        ).scalars()
        return tuple(GradingRun.model_validate(row.document) for row in rows)

    def latest_for(self, submission_id: SubmissionId) -> GradingRun | None:
        runs = self.list_for(submission_id)
        return runs[-1] if runs else None

    def latest_for_many(
        self, submission_ids: Sequence[SubmissionId]
    ) -> dict[SubmissionId, GradingRun]:
        """複数の提出の最新採点を 1 クエリで引く。一覧画面のためにある。

        `unfinalized_for_task` と同じ「提出ごとの最新 1 件」の絞り方を使う。
        """
        if not submission_ids:
            return {}
        keys = [str(submission_id) for submission_id in submission_ids]
        latest = (
            select(
                GradingRunRow.submission_id.label("submission_id"),
                func.max(GradingRunRow.created_at).label("created_at"),
            )
            .where(GradingRunRow.submission_id.in_(keys))
            .group_by(GradingRunRow.submission_id)
            .subquery()
        )
        rows = self._session.execute(
            select(GradingRunRow)
            .join(
                latest,
                (latest.c.submission_id == GradingRunRow.submission_id)
                & (latest.c.created_at == GradingRunRow.created_at),
            )
            .order_by(GradingRunRow.created_at, GradingRunRow.id)
        ).scalars()
        # 同じ時刻の採点が 2 件あると 2 行返る。順序どおりに詰めれば
        # 後の（= `latest_for` が返すのと同じ）ものが残る。
        return {
            SubmissionId(row.submission_id): GradingRun.model_validate(row.document) for row in rows
        }

    def supersede(self, old_id: GradingRunId, new_id: GradingRunId) -> None:
        # **行ロックを取ってから確かめる**（#399）。読んでから書くだけだと、
        # 同じ提出の採点を 2 つのワーカーが同時に保存したとき、両方が
        # 「まだ置き換わっていない」と読み、片方の置き換えが失われる。
        # ロックがあれば後の側は待ち、`already superseded` で止まる
        # （ジョブは一時的な失敗として再試行され、次は正しい最新の上に積む）。
        locks = self._session.bind is not None and self._session.bind.dialect.name != "sqlite"
        row = self._session.get(
            GradingRunRow, str(old_id), with_for_update=locks, populate_existing=locks
        )
        if row is None:
            raise SubmissionStoreError(f"no GradingRun {old_id}")
        if row.superseded_by is not None:
            raise ImmutabilityViolation(
                f"GradingRun {old_id} is already superseded by {row.superseded_by}"
            )
        row.superseded_by = str(new_id)
        document = dict(row.document)
        document["superseded_by"] = str(new_id)
        row.document = document
        self._session.flush()


class SqlReviewRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def save_review(self, review: HumanReview) -> None:
        run = self._session.get(GradingRunRow, str(review.grading_run_id))
        if run is None:
            raise SubmissionStoreError(f"no GradingRun {review.grading_run_id}")
        row = self._session.get(HumanReviewRow, str(review.id))
        if row is None:
            # **2 件目を拒まない**（#275）。TA も 1 件ずつなら確定できるので
            # （`require_grader`）、そこでの判断ちがいを教員が直せないと、
            # 誤った成績が再採点以外では動かせない。追記で直す ── 誰がいつ
            # 何をしたかは全部残り、成績は最新のものを使う。
            #
            # **誰が直してよいかはここで決めない。** 保存層は言われたものを
            # 書く（`delete_task` と同じ分担）── 教員だけが直せるという規則は
            # 経路側にある（`app.py`）。
            #
            # 一致度（κ）には影響しない。あちらの標本は blind 採点だけで
            # （`ObservationRecord.usable_for_agreement`）、AI の判定を見ながら
            # 付けた確認は最初から入っていない。
            self._session.add(
                HumanReviewRow(
                    id=str(review.id),
                    grading_run_id=str(review.grading_run_id),
                    submission_id=str(run.submission_id),
                    grader_id=str(review.grader_id),
                    agreed=review.agreed,
                    final_ratio=_final_ratio(
                        self._session, GradingRun.model_validate(run.document), review
                    ),
                    reviewed_at=review.reviewed_at,
                    document=_dump(review),
                )
            )
        else:
            raise ImmutabilityViolation(f"HumanReview {review.id} already exists")
        self._session.flush()

    def get_review(self, review_id: HumanReviewId) -> HumanReview | None:
        row = self._session.get(HumanReviewRow, str(review_id))
        return None if row is None else HumanReview.model_validate(row.document)

    def find_review_for_run(self, run_id: GradingRunId) -> HumanReview | None:
        """この採点の確認。**訂正されていれば最新のもの**（#275）。

        1 採点につき 1 件だったころは順序を気にしなくてよかったが、教員が
        TA の判断を直せるようになったので、**成績は最新の確認が決める**。
        並びを指定しないと、どれが返るかは実装まかせになる。
        """
        row = (
            self._session.execute(
                select(HumanReviewRow)
                .where(HumanReviewRow.grading_run_id == str(run_id))
                .order_by(HumanReviewRow.reviewed_at.desc(), HumanReviewRow.id.desc())
            )
            .scalars()
            .first()
        )
        return None if row is None else HumanReview.model_validate(row.document)

    def reviews_for_run(self, run_id: GradingRunId) -> tuple[HumanReview, ...]:
        """この採点の確認を**古い順に全部**（#275）。

        訂正の履歴を画面に出すためにある ── 「直された」とだけ言われても、
        何がどう変わったのかが分からなければ、学習者は納得のしようがない。
        """
        rows = self._session.execute(
            select(HumanReviewRow)
            .where(HumanReviewRow.grading_run_id == str(run_id))
            .order_by(HumanReviewRow.reviewed_at, HumanReviewRow.id)
        ).scalars()
        return tuple(HumanReview.model_validate(row.document) for row in rows)

    def save_blind_mark(self, mark: BlindMark) -> None:
        if self._session.get(BlindMarkRow, str(mark.submission_id)) is not None:
            raise ImmutabilityViolation(
                f"submission {mark.submission_id} already has a blind mark; "
                "overwriting it would let a post-AI grade become ground truth (ADR 0005)"
            )
        self._session.add(
            BlindMarkRow(
                submission_id=str(mark.submission_id),
                grader_id=str(mark.grader_id),
                marked_at=mark.marked_at,
                document=_dump(mark),
            )
        )
        self._session.flush()

    def find_blind_mark(self, submission_id: SubmissionId) -> BlindMark | None:
        row = self._session.get(BlindMarkRow, str(submission_id))
        return None if row is None else BlindMark.model_validate(row.document)

    def save_blind_correction(self, correction: BlindMarkCorrection) -> None:
        if self._session.get(BlindMarkCorrectionRow, str(correction.id)) is not None:
            raise ImmutabilityViolation(f"blind correction {correction.id} already exists")
        self._session.add(
            BlindMarkCorrectionRow(
                id=str(correction.id),
                submission_id=str(correction.submission_id),
                corrected_by=str(correction.corrected_by),
                corrected_at=correction.corrected_at,
                document=_dump(correction),
            )
        )
        self._session.flush()

    def blind_corrections(self, submission_id: SubmissionId) -> tuple[BlindMarkCorrection, ...]:
        rows = (
            self._session.execute(
                select(BlindMarkCorrectionRow)
                .where(BlindMarkCorrectionRow.submission_id == str(submission_id))
                .order_by(BlindMarkCorrectionRow.corrected_at, BlindMarkCorrectionRow.id)
            )
            .scalars()
            .all()
        )
        return tuple(BlindMarkCorrection.model_validate(row.document) for row in rows)

    # -- 学習者からの再確認の依頼 ------------------------------------------

    def save_request(self, request: ReviewRequest) -> None:
        existing = (
            self._session.execute(
                select(ReviewRequestRow).where(
                    ReviewRequestRow.grading_run_id == str(request.grading_run_id)
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            raise ImmutabilityViolation(
                f"GradingRun {request.grading_run_id} already has a review request"
            )
        self._session.add(
            ReviewRequestRow(
                id=str(request.id),
                grading_run_id=str(request.grading_run_id),
                submission_id=str(request.submission_id),
                learner_id=str(request.learner_id),
                requested_at=request.requested_at,
                resolved_by=None,
                document=_dump(request),
            )
        )
        self._session.flush()

    def find_request_for_run(self, run_id: GradingRunId) -> ReviewRequest | None:
        row = (
            self._session.execute(
                select(ReviewRequestRow).where(ReviewRequestRow.grading_run_id == str(run_id))
            )
            .scalars()
            .first()
        )
        return None if row is None else ReviewRequest.model_validate(row.document)

    def get_request(self, request_id: ReviewRequestId) -> ReviewRequest | None:
        row = self._session.get(ReviewRequestRow, str(request_id))
        return None if row is None else ReviewRequest.model_validate(row.document)

    def resolve_request(self, request_id: ReviewRequestId, review_id: HumanReviewId) -> None:
        row = self._session.get(ReviewRequestRow, str(request_id))
        if row is None:
            return
        row.resolved_by = str(review_id)
        document = dict(row.document)
        document["resolved_by"] = str(review_id)
        row.document = document
        self._session.flush()

    def close_request_for_superseded_run(
        self, old_run_id: GradingRunId, new_run_id: GradingRunId, at: datetime
    ) -> ReviewRequest | None:
        # **列を足さず document に追記する**（`resolve_request` と同じ形）。待ち行列は
        # 「依頼の採点が置き換わっていない」（`grading_runs.superseded_by`）で絞るので、
        # 閉じたかどうかを SQL で引く必要が無い。`resolved_by` は空のまま ── 教員は
        # 読んでいない（ADR 0010）。
        row = (
            self._session.execute(
                select(ReviewRequestRow).where(ReviewRequestRow.grading_run_id == str(old_run_id))
            )
            .scalars()
            .first()
        )
        if row is None:
            return None
        request = ReviewRequest.model_validate(row.document)
        if not request.pending:
            return None
        closed = request.model_copy(update={"closed_by_run": new_run_id, "closed_at": at})
        row.document = _dump(closed)
        self._session.flush()
        return closed

    def request_closed_by(self, run_id: GradingRunId) -> ReviewRequest | None:
        # 置き換えた採点は `grading_runs.superseded_by` で辿れる（列なので JSON を検索しない）。
        row = (
            self._session.execute(
                select(ReviewRequestRow)
                .join(GradingRunRow, GradingRunRow.id == ReviewRequestRow.grading_run_id)
                .where(GradingRunRow.superseded_by == str(run_id))
            )
            .scalars()
            .first()
        )
        if row is None:
            return None
        request = ReviewRequest.model_validate(row.document)
        return request if request.closed_by_run == run_id else None

    # -- レビュー待ち行列（教員 UI 用の読み取り）--------------------------

    def requested_for_course(
        self, course_id: CourseId, *, include_resolved: bool = False, limit: int = 200
    ) -> tuple[tuple[Submission, GradingRun, ReviewRequest], ...]:
        """このコースで**学習者が再確認を依頼した**提出。

        教員の待ち行列はこれである。全提出を並べると受講 91 名 × 課題数に
        なり、教員は何から見ればよいか分からない。AI の判定は採点直後に
        学習者へ示しているので、**疑いが出たものだけ**が人間の判断を要する。

        自発的に見たい提出は課題や学習者から辿る（依頼が無くても確定できる）。
        """
        statement = (
            select(SubmissionRow, GradingRunRow, ReviewRequestRow)
            .join(
                ReviewRequestRow,
                ReviewRequestRow.grading_run_id == GradingRunRow.id,
            )
            .join(SubmissionRow, SubmissionRow.id == GradingRunRow.submission_id)
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .where(TaskRow.course_id == str(course_id))
            .order_by(ReviewRequestRow.requested_at, ReviewRequestRow.id)
            .limit(limit)
        )
        if not include_resolved:
            # 教員が答えたものと、**再採点で対象の採点が置き換わったもの**は出さない
            # （2026-11-13）。後者は「再採点により終了」として閉じてある
            # （`close_request_for_superseded_run`）。依頼はその採点への申し立てで、
            # 新しい採点を読んだ確認では答えない。学習者は新しい採点に改めて依頼する。
            statement = statement.where(
                ReviewRequestRow.resolved_by.is_(None), GradingRunRow.superseded_by.is_(None)
            )

        return tuple(
            (
                Submission.model_validate(submission_row.document),
                GradingRun.model_validate(run_row.document),
                ReviewRequest.model_validate(request_row.document),
            )
            for submission_row, run_row, request_row in self._session.execute(statement).all()
        )

    # -- 成績の確定 --------------------------------------------------------

    def save_finalization(self, finalization: Finalization) -> None:
        run = self._session.get(GradingRunRow, str(finalization.grading_run_id))
        if run is None:
            raise SubmissionStoreError(f"no GradingRun {finalization.grading_run_id}")
        if self._session.get(FinalizationRow, str(finalization.id)) is not None:
            raise ImmutabilityViolation(f"Finalization {finalization.id} already exists")
        existing = (
            self._session.execute(
                select(FinalizationRow).where(
                    FinalizationRow.grading_run_id == str(finalization.grading_run_id)
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            # 二度確定できると成績が二つ存在する。やり直しは再採点から。
            raise ImmutabilityViolation(
                f"GradingRun {finalization.grading_run_id} is already finalised ({existing.source})"
            )
        self._session.add(
            FinalizationRow(
                id=str(finalization.id),
                grading_run_id=str(finalization.grading_run_id),
                submission_id=str(run.submission_id),
                source=finalization.source.value,
                actor_id=None if finalization.actor_id is None else str(finalization.actor_id),
                finalized_at=finalization.finalized_at,
                document=_dump(finalization),
            )
        )
        self._session.flush()

    def find_finalization_for_run(self, run_id: GradingRunId) -> Finalization | None:
        row = (
            self._session.execute(
                select(FinalizationRow).where(FinalizationRow.grading_run_id == str(run_id))
            )
            .scalars()
            .first()
        )
        return None if row is None else Finalization.model_validate(row.document)

    def decisions_for_runs(
        self, run_ids: Sequence[GradingRunId]
    ) -> dict[GradingRunId, RunDecision]:
        """複数の採点のレビュー・依頼・確定をまとめて引く。一覧画面のためにある。

        3 つの表を外部結合せず 3 クエリに分ける。どれも採点 1 件につき
        高々 1 行なので結合しても正しいが、分けた方が読める。
        """
        if not run_ids:
            return {}
        keys = [str(run_id) for run_id in run_ids]
        # **訂正があれば最新のものを採る**（#275）。並びを指定しないと、
        # 辞書に最後に入った行が勝ち、どれが勝つかは実装まかせになる ──
        # 古い順に読んで上書きすれば、残るのは最新である。
        reviews = {
            GradingRunId(row.grading_run_id): HumanReview.model_validate(row.document)
            for row in self._session.execute(
                select(HumanReviewRow)
                .where(HumanReviewRow.grading_run_id.in_(keys))
                .order_by(HumanReviewRow.reviewed_at, HumanReviewRow.id)
            ).scalars()
        }
        requests = {
            GradingRunId(row.grading_run_id): ReviewRequest.model_validate(row.document)
            for row in self._session.execute(
                select(ReviewRequestRow).where(ReviewRequestRow.grading_run_id.in_(keys))
            ).scalars()
        }
        finalizations = {
            GradingRunId(row.grading_run_id): Finalization.model_validate(row.document)
            for row in self._session.execute(
                select(FinalizationRow).where(FinalizationRow.grading_run_id.in_(keys))
            ).scalars()
        }
        return {
            run_id: RunDecision(
                review=reviews.get(run_id),
                request=requests.get(run_id),
                finalization=finalizations.get(run_id),
            )
            for run_id in reviews.keys() | requests.keys() | finalizations.keys()
        }

    def attention_counts_for_course(self, course_id: CourseId) -> AttentionCounts:
        """このコースの「人待ち」の件数（#189）。

        **2 文で済ませる。** 課題ごとに引く `pending_counts` は 41 問の
        コースで 42 クエリになり、それを全ページに出る帯に置くことはできない。

        **試行を数えないのを SQL でやる。** `Submission.is_trial` は
        `submitted_as` と `is_demo` から導かれる派生プロパティなので、列は
        無く JSON の中にある。行を持ってきて Python で弾くと、数えるためだけ
        に提出の文書を数百件転送することになる ── ここは数しか要らない。

        **述語は列を見る。** 直前まではここで `is_trial` の規則を JSON パスで
        手写ししており、`is_demo` を落としてデモコースへの提出を人待ちとして
        数えていた。写しを持つのをやめ、保存のときに模型から書いた
        `submissions.is_trial` を読む（`schema.py`）。
        """
        learner_submitted = SubmissionRow.is_trial.is_(False)

        # **異議は試行も数える。** 上の `unfinalized` と揃えないのは意図で
        # ある ── 確定は成績の話で、デモの提出に閉じるべき成績は無い。
        # 異議は**人が書いて送った問い**で、成績に残らなくてもその事実は
        # 残る。絞り込みの入れ忘れに見えるので、ここに書いておく。
        #
        # ただしデモコースには担当者が居ない（ログインした教職員が全員
        # instructor になる）。**答えが来るとは限らない**ことは学習者側の
        # 画面が言う（`submission.html`）── 帯から消して見えなくするより、
        # 見えるが約束はしない方を採った。
        contested = (
            select(func.count())
            .select_from(ReviewRequestRow)
            .join(GradingRunRow, GradingRunRow.id == ReviewRequestRow.grading_run_id)
            .join(SubmissionRow, SubmissionRow.id == GradingRunRow.submission_id)
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .where(TaskRow.course_id == str(course_id))
            .where(ReviewRequestRow.resolved_by.is_(None))
            # 再採点で終了した依頼は数えない（待ち行列と同じ範囲・`requested_for_course`）。
            .where(GradingRunRow.superseded_by.is_(None))
        )

        # 最新の採点 1 件につき 1 行。**再採点された提出で古い採点まで
        # 数えると、1 提出が複数件として出る。**
        latest = (
            select(
                GradingRunRow.submission_id.label("submission_id"),
                func.max(GradingRunRow.created_at).label("created_at"),
            )
            .group_by(GradingRunRow.submission_id)
            .subquery()
        )
        finalised = select(FinalizationRow.grading_run_id)
        unfinalized = (
            select(func.count())
            .select_from(SubmissionRow)
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .join(GradingRunRow, GradingRunRow.submission_id == SubmissionRow.id)
            .join(
                latest,
                (latest.c.submission_id == GradingRunRow.submission_id)
                & (latest.c.created_at == GradingRunRow.created_at),
            )
            .where(TaskRow.course_id == str(course_id))
            .where(GradingRunRow.id.not_in(finalised))
            .where(learner_submitted)
        )

        # 内訳は同じ条件で課題と振り分けごとに数える（行は持ってこない）。
        breakdown = unfinalized.with_only_columns(
            TaskRow.id, GradingRunRow.routing, func.count()
        ).group_by(TaskRow.id, GradingRunRow.routing)
        by_task = tuple(
            (str(task_id), str(routing), int(count))
            for task_id, routing, count in self._session.execute(breakdown).all()
        )
        return AttentionCounts(
            contested=self._session.execute(contested).scalar_one(),
            unfinalized=self._session.execute(unfinalized).scalar_one(),
            unfinalized_by_task=by_task,
        )

    def unfinalized_for_task(
        self, task_id: TaskId, *, limit: int | None = None
    ) -> tuple[tuple[Submission, GradingRun, ReviewRequest | None], ...]:
        """この課題でまだ確定していない提出。一括確定と自動確定が読む。

        **既定では打ち切らない**（#403）。以前は 500 行で切っていたが、並びは
        提出時刻順で、確定されない行（要レビュー・異議・暫定・試行）も毎回
        その中に入る。それが 500 件を超えると、後ろの新しい提出がいつまでも
        確定の候補に上がらず、未確定の件数も 500 で頭打ちになっていた。

        **最新の採点 1 件につき 1 行。** 再採点された提出で古い採点まで
        確定させると、学習者に見えている点と確定した点が食い違う。

        未対応の異議申立があるものを呼び出し側が外せるよう、依頼も返す
        （`aijudge_core.blocks_finalization`）。
        """
        latest = (
            select(
                GradingRunRow.submission_id.label("submission_id"),
                func.max(GradingRunRow.created_at).label("created_at"),
            )
            .group_by(GradingRunRow.submission_id)
            .subquery()
        )
        finalised = select(FinalizationRow.grading_run_id)
        statement = (
            select(SubmissionRow, GradingRunRow, ReviewRequestRow)
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(GradingRunRow, GradingRunRow.submission_id == SubmissionRow.id)
            .join(
                latest,
                (latest.c.submission_id == GradingRunRow.submission_id)
                & (latest.c.created_at == GradingRunRow.created_at),
            )
            .outerjoin(ReviewRequestRow, ReviewRequestRow.grading_run_id == GradingRunRow.id)
            .where(TaskVersionRow.task_id == str(task_id))
            .where(GradingRunRow.id.not_in(finalised))
            .order_by(SubmissionRow.submitted_at, SubmissionRow.id)
            .limit(limit)
        )
        return tuple(
            (
                Submission.model_validate(submission_row.document),
                GradingRun.model_validate(run_row.document),
                None if request_row is None else ReviewRequest.model_validate(request_row.document),
            )
            for submission_row, run_row, request_row in self._session.execute(statement).all()
        )

    def blind_candidates_for_course(self, course_id: CourseId) -> tuple[tuple[str, str], ...]:
        """blind 採点の候補の（提出 ID, 最新の採点の課題版 ID）（Protocol の docstring）。"""
        latest = (
            select(
                GradingRunRow.submission_id.label("submission_id"),
                func.max(GradingRunRow.created_at).label("created_at"),
            )
            .group_by(GradingRunRow.submission_id)
            .subquery()
        )
        marked = select(BlindMarkRow.submission_id)
        statement = (
            select(SubmissionRow.id, GradingRunRow.task_version_id)
            .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .join(GradingRunRow, GradingRunRow.submission_id == SubmissionRow.id)
            .join(
                latest,
                (latest.c.submission_id == GradingRunRow.submission_id)
                & (latest.c.created_at == GradingRunRow.created_at),
            )
            .where(TaskRow.course_id == str(course_id))
            .where(SubmissionRow.is_trial.is_(False))
            .where(SubmissionRow.id.not_in(marked))
            .distinct()
        )
        return tuple((row[0], row[1]) for row in self._session.execute(statement).all())

    def pending_for_course(
        self, course_id: CourseId, *, include_decided: bool = False, limit: int | None = 200
    ) -> tuple[tuple[Submission, GradingRun], ...]:
        """このコースで教員の確認を待っている提出。

        「採点が届いていて、まだ確定していない」もの。採点が届いていない
        提出をレビュー画面に出さないのは、そこで採点を起動しないため
        （ADR 0007）。提出のたびに 1 行ではなく、**最新の採点 1 件につき 1 行**。

        課題 → コースの経路で絞る。提出は課題版を指しており、コースを
        直接持たない（持たせると課題の移動で片方だけ古くなる）。

        `limit=None` は全件。**上限は古い順に効く**ので、結果をさらに絞る
        呼び出し側（blind の抽出・確定処理）が上限付きで呼ぶと、新しい提出が
        絞り込みの前に落ちる（2026-10-01、prog2 で抽出済みの提出が blind の
        一覧に出なかった）。
        """
        latest = (
            select(
                GradingRunRow.submission_id.label("submission_id"),
                func.max(GradingRunRow.created_at).label("created_at"),
            )
            .group_by(GradingRunRow.submission_id)
            .subquery()
        )
        statement = (
            select(SubmissionRow, GradingRunRow)
            .join(
                TaskVersionRow,
                TaskVersionRow.id == SubmissionRow.task_version_id,
            )
            .join(TaskRow, TaskRow.id == TaskVersionRow.task_id)
            .join(GradingRunRow, GradingRunRow.submission_id == SubmissionRow.id)
            .join(
                latest,
                (latest.c.submission_id == GradingRunRow.submission_id)
                & (latest.c.created_at == GradingRunRow.created_at),
            )
            .where(TaskRow.course_id == str(course_id))
            .order_by(SubmissionRow.submitted_at, SubmissionRow.id)
        )
        if limit is not None:
            statement = statement.limit(limit)
        if not include_decided:
            # 確定の有無は Finalization で見る。HumanReview は「教員が読んだ」
            # 記録であって確定ではない（ADR 0010）。
            finalised = select(FinalizationRow.grading_run_id)
            statement = statement.where(GradingRunRow.id.not_in(finalised))

        return tuple(
            (
                Submission.model_validate(submission_row.document),
                GradingRun.model_validate(run_row.document),
            )
            for submission_row, run_row in self._session.execute(statement).all()
        )


class SqlJobQueue:
    def __init__(self, session: Session) -> None:
        self._session = session

    def enqueue(self, job: GradingJob) -> GradingJob:
        existing = self.find_by_idempotency_key(job.idempotency_key)
        if existing is not None:
            return existing
        try:
            # **衝突しうる INSERT だけを SAVEPOINT で囲む**（#764）。`session.rollback()` は
            # セッション全体を戻すので、同じトランザクションで先に書いたもの（ワーカーの
            # `_record_success` なら採点結果・outbox・DONE）が黙って消え、そのあとの commit は
            # 空のまま成功した。SAVEPOINT なら、止められたこの行だけが戻る。
            with self._session.begin_nested():
                self._session.add(_job_row(job))
        except IntegrityError:
            # 同時投入。一意制約が止めた側は既存を読んで返す。
            existing = self.find_by_idempotency_key(job.idempotency_key)
            if existing is None:  # pragma: no cover - 制約違反の原因が別
                raise
            return existing
        return job

    def reserve(
        self,
        now: datetime,
        *,
        worker: str,
        lease_seconds: float,
        subject_profile: str | None = None,
        phase: GradingPhase | None = None,
        lane: JobLane | None = None,
    ) -> GradingJob | None:
        """実行可能なジョブを 1 つ取る。

        **行ロックを取る**（`with_for_update(skip_locked=True)`）。取らないと、
        複数のワーカーが同じジョブを読んで両方が採点し、同じ提出に対する
        GradingRun が二重にできる。`skip_locked` なのは、他のワーカーが
        見ている行を待たずに次の仕事へ行くため。
        """
        queued = select(GradingJobRow).where(
            GradingJobRow.state == JobState.QUEUED.value,
            GradingJobRow.available_at <= now,
        )
        expired = select(GradingJobRow).where(
            GradingJobRow.state == JobState.RUNNING.value,
            GradingJobRow.lease_expires_at.is_not(None),
            GradingJobRow.lease_expires_at <= now,
        )
        if subject_profile is not None:
            queued = queued.where(GradingJobRow.subject_profile == subject_profile)
            expired = expired.where(GradingJobRow.subject_profile == subject_profile)
        if phase is not None:
            # 段階を絞ったワーカーは、遅い段階の後ろに並ばない。これが
            # 「決定的評価の結果を先に返す」の実体（GradingPhase 参照）。
            queued = queued.where(GradingJobRow.phase == phase.value)
            expired = expired.where(GradingJobRow.phase == phase.value)
        if lane is not None:
            # 書き起こしの要る提出が、1 秒で終わる提出の前を塞がない（#627）。
            queued = queued.where(GradingJobRow.lane == lane.value)
            expired = expired.where(GradingJobRow.lane == lane.value)

        for statement in (queued, expired):
            statement = statement.order_by(
                GradingJobRow.available_at, GradingJobRow.created_at, GradingJobRow.id
            ).limit(1)
            if self._locks_rows:
                # SQLite は行ロックを持たない。単一プロセスの開発用なので許容する。
                statement = statement.with_for_update(skip_locked=True)
            # 試行を使い切ったリース切れは FAILED にして次を探す（#398）。
            # 1 周ごとに 1 行が RUNNING から抜けるので、この繰り返しは終わる。
            while (row := self._session.execute(statement).scalars().first()) is not None:
                job = GradingJob.model_validate(row.document)
                taken = job.taken(now, worker=worker, lease_seconds=lease_seconds)
                _apply(row, taken)
                self._session.flush()
                if taken.state is JobState.RUNNING:
                    return taken
        return None

    @property
    def _locks_rows(self) -> bool:
        return self._session.bind is not None and self._session.bind.dialect.name != "sqlite"

    def update(self, job: GradingJob) -> None:
        row = self._session.get(GradingJobRow, str(job.id))
        if row is None:
            raise SubmissionStoreError(f"no job {job.id}")
        _apply(row, job)
        self._session.flush()

    def get(self, job_id: GradingJobId) -> GradingJob | None:
        row = self._session.get(GradingJobRow, str(job_id))
        return None if row is None else GradingJob.model_validate(row.document)

    def lock(self, job_id: GradingJobId) -> GradingJob | None:
        # `populate_existing` ── 同じセッションで先に読んでいても、ロックを
        # 取った時点の値で読み直す。古い値で「まだ持っている」と判定しない。
        row = self._session.get(
            GradingJobRow,
            str(job_id),
            with_for_update=self._locks_rows,
            populate_existing=True,
        )
        return None if row is None else GradingJob.model_validate(row.document)

    def find_by_idempotency_key(self, key: str) -> GradingJob | None:
        row = (
            self._session.execute(select(GradingJobRow).where(GradingJobRow.idempotency_key == key))
            .scalars()
            .first()
        )
        return None if row is None else GradingJob.model_validate(row.document)

    def awaiting(self, submission_id: SubmissionId, phase: GradingPhase) -> bool:
        statement = select(GradingJobRow).where(
            GradingJobRow.submission_id == str(submission_id),
            GradingJobRow.phase == phase.value,
            GradingJobRow.state.in_((JobState.QUEUED.value, JobState.RUNNING.value)),
        )
        return self._session.execute(statement).scalars().first() is not None

    def release_waiting(self, submission_ids: Sequence[SubmissionId], now: datetime) -> int:
        """待たせているジョブを「いま取れる」状態にする。**件数を返す。**

        試験の一括採点（#67）。採点開始時刻まで寝かせてあるジョブの
        `available_at` を早めるだけで、**新しい状態は増やさない** ── ワーカー
        側はもともとこの時刻を見ている。

        **すでに取れるジョブは触らない。** 触ると、走っている最中のリースを
        巻き戻すことになる。
        """
        if not submission_ids:
            return 0
        rows = (
            self._session.execute(
                select(GradingJobRow).where(
                    GradingJobRow.submission_id.in_([str(i) for i in submission_ids]),
                    GradingJobRow.state == JobState.QUEUED.value,
                    GradingJobRow.available_at > now,
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            # **列と文書を一緒に書く**（`reschedule_waiting` と同じ・#680）。列だけだと、
            # 文書は古い時刻のままで、次の `reserve` が文書由来の値を列へ書き戻して解放が
            # 黙って巻き戻る。インメモリ実装はモデルを更新するので、2 つの実装も食い違っていた。
            job = GradingJob.model_validate(row.document)
            _apply(row, job.model_copy(update={"available_at": now, "updated_at": now}))
        return len(rows)

    def reschedule_waiting(
        self, submission_ids: Sequence[SubmissionId], starts_at: datetime | None, now: datetime
    ) -> int:
        """寝かせてあるジョブを新しい採点開始時刻に合わせる。**件数を返す。**

        **提出の採点待ちだけを動かす。** 再試行の待ち（`attempts` が 1 以上）は
        間隔の制御なので触らない。すでに取れるジョブも触らない（`release_waiting`）。
        """
        if not submission_ids:
            return 0
        available_at = max(now, starts_at) if starts_at else now
        rows = (
            self._session.execute(
                select(GradingJobRow).where(
                    GradingJobRow.submission_id.in_([str(i) for i in submission_ids]),
                    GradingJobRow.state == JobState.QUEUED.value,
                    GradingJobRow.reason == JobReason.SUBMISSION.value,
                    GradingJobRow.attempts == 0,
                    GradingJobRow.available_at > now,
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            job = GradingJob.model_validate(row.document)
            _apply(row, job.model_copy(update={"available_at": available_at, "updated_at": now}))
        return len(rows)

    def waiting_count(self, submission_ids: Sequence[SubmissionId], now: datetime) -> int:
        """まだ寝かせてあるジョブの件数。**押す前に「何件動くか」を出すため。**"""
        if not submission_ids:
            return 0
        return int(
            self._session.execute(
                select(func.count())
                .select_from(GradingJobRow)
                .where(
                    GradingJobRow.submission_id.in_([str(i) for i in submission_ids]),
                    GradingJobRow.state == JobState.QUEUED.value,
                    GradingJobRow.available_at > now,
                )
            ).scalar_one()
        )

    def failed_for(self, submission_ids: Sequence[SubmissionId]) -> tuple[GradingJob, ...]:
        """リトライ上限まで落ちたジョブ。**教員に見せるため**（#67）。

        一括採点で 90 名分が一斉に流れて一部が落ちると、いまはログにしか
        出ない ── 気づかなければ、その提出だけ成績が欠けたまま確定する。
        """
        if not submission_ids:
            return ()
        rows = (
            self._session.execute(
                select(GradingJobRow)
                .where(
                    GradingJobRow.submission_id.in_([str(i) for i in submission_ids]),
                    GradingJobRow.state == JobState.FAILED.value,
                )
                .order_by(GradingJobRow.updated_at.desc())
            )
            .scalars()
            .all()
        )
        return tuple(GradingJob.model_validate(row.document) for row in rows)

    def pending_count(
        self,
        subject_profile: str | None = None,
        phase: GradingPhase | None = None,
        lane: JobLane | None = None,
    ) -> int:
        statement = select(GradingJobRow).where(
            GradingJobRow.state.in_((JobState.QUEUED.value, JobState.RUNNING.value))
        )
        if subject_profile is not None:
            statement = statement.where(GradingJobRow.subject_profile == subject_profile)
        if phase is not None:
            statement = statement.where(GradingJobRow.phase == phase.value)
        if lane is not None:
            statement = statement.where(GradingJobRow.lane == lane.value)
        return len(self._session.execute(statement).scalars().all())

    def load(self, now: datetime) -> tuple[QueueLoad, ...]:
        # **集計は DB でする。** 締切前は数千件が積まれるので、行を読んで数えない。
        # 区分の式は副問い合わせで 1 度だけ作り、外側で名前で束ねる。同じ `case` を
        # SELECT と GROUP BY に 2 度書くと、PostgreSQL は束縛変数（`now`）が別々の
        # 式として扱い「GROUP BY に無い列」で断る（SQLite は通すので見逃す）。
        slot = case(
            (GradingJobRow.state == JobState.RUNNING.value, "running"),
            (GradingJobRow.available_at <= now, "ready"),
            else_="held",
        ).label("slot")
        live = (
            select(GradingJobRow.phase, GradingJobRow.lane, slot)
            .where(GradingJobRow.state.in_((JobState.QUEUED.value, JobState.RUNNING.value)))
            .subquery()
        )
        rows = self._session.execute(
            select(live.c.phase, live.c.lane, live.c.slot, func.count()).group_by(
                live.c.phase, live.c.lane, live.c.slot
            )
        ).all()
        counts: dict[tuple[str, str], dict[str, int]] = {}
        for phase, lane, which, count in rows:
            counts.setdefault((phase, lane), {})[which] = int(count)
        return tuple(
            QueueLoad(phase=GradingPhase(phase), lane=JobLane(lane), **values)
            for (phase, lane), values in sorted(counts.items())
        )

    def position_in_queue(
        self, submission_id: SubmissionId, phase: GradingPhase, now: datetime
    ) -> int | None:
        mine = (
            self._session.execute(
                select(GradingJobRow).where(
                    GradingJobRow.submission_id == str(submission_id),
                    GradingJobRow.phase == phase.value,
                    GradingJobRow.state.in_((JobState.QUEUED.value, JobState.RUNNING.value)),
                )
            )
            .scalars()
            .first()
        )
        if mine is None:
            return None
        if mine.state == JobState.RUNNING.value:
            return 0
        if mine.available_at > now:
            # 採点開始時刻まで寝かせてある（試験）。順位は約束できない。
            return None
        running = (
            select(func.count())
            .select_from(GradingJobRow)
            .where(
                GradingJobRow.phase == phase.value,
                GradingJobRow.lane == mine.lane,
                GradingJobRow.state == JobState.RUNNING.value,
            )
        )
        # `reserve` の順序（available_at, created_at, id）で「自分より前」を数える。
        # 行値比較は SQLite のビルドで挙動が揺れるので明示的に展開する。
        before_me = or_(
            GradingJobRow.available_at < mine.available_at,
            and_(
                GradingJobRow.available_at == mine.available_at,
                or_(
                    GradingJobRow.created_at < mine.created_at,
                    and_(
                        GradingJobRow.created_at == mine.created_at,
                        GradingJobRow.id < mine.id,
                    ),
                ),
            ),
        )
        ahead = (
            select(func.count())
            .select_from(GradingJobRow)
            .where(
                GradingJobRow.phase == phase.value,
                GradingJobRow.lane == mine.lane,
                GradingJobRow.state == JobState.QUEUED.value,
                GradingJobRow.available_at <= now,
                before_me,
            )
        )
        return int(self._session.execute(running).scalar_one()) + int(
            self._session.execute(ahead).scalar_one()
        )


def _job_row(job: GradingJob) -> GradingJobRow:
    return GradingJobRow(
        id=str(job.id),
        tenant_id=str(job.tenant_id),
        submission_id=str(job.submission_id),
        subject_profile=job.subject_profile,
        reason=job.reason.value,
        phase=job.phase.value,
        lane=job.lane.value,
        idempotency_key=job.idempotency_key,
        state=job.state.value,
        attempts=job.attempts,
        available_at=job.available_at,
        lease_expires_at=job.lease_expires_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
        document=_dump(job),
    )


def _apply(row: GradingJobRow, job: GradingJob) -> None:
    row.state = job.state.value
    # 列は付け替わる（`GradingJob.moved_to`）。写さないと、取る側は古い列で絞る。
    row.lane = job.lane.value
    row.attempts = job.attempts
    row.available_at = job.available_at
    row.lease_expires_at = job.lease_expires_at
    row.updated_at = job.updated_at
    row.document = _dump(job)


class SqlOutbox:
    def __init__(self, session: Session) -> None:
        self._session = session

    def append(self, event: DomainEvent) -> None:
        self._session.add(
            OutboxRow(
                event_id=str(event.event_id),
                tenant_id=str(event.tenant_id),
                type=event.type,
                occurred_at=event.occurred_at,
                published_at=None,
                document=_dump(event),
            )
        )
        self._session.flush()

    def unpublished(self, limit: int = 100) -> tuple[DomainEvent, ...]:
        rows = self._session.execute(
            select(OutboxRow)
            .where(OutboxRow.published_at.is_(None))
            .order_by(OutboxRow.occurred_at, OutboxRow.event_id)
            .limit(limit)
        ).scalars()
        return tuple(_revive(row) for row in rows)

    def mark_published(self, event_ids: Sequence[str]) -> None:
        if not event_ids:
            return
        from datetime import UTC

        self._session.execute(
            update(OutboxRow)
            .where(OutboxRow.event_id.in_([str(item) for item in event_ids]))
            .values(published_at=datetime.now(UTC))
        )
        self._session.flush()


def _revive(row: OutboxRow) -> DomainEvent:
    event_type = EVENT_TYPES.get(row.type)
    if event_type is None:
        raise SubmissionStoreError(f"unknown event type in the outbox: {row.type!r}")
    return event_type.model_validate(row.document)  # type: ignore[return-value]


class SqlTaskRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def save_task(self, task: Task) -> None:
        row = self._session.get(TaskRow, str(task.id))
        if row is None:
            self._session.add(
                TaskRow(
                    id=str(task.id),
                    course_id=str(task.course_id),
                    unit=task.unit,
                    session=task.session,
                    position=task.position,
                    document=_dump(task),
                )
            )
        else:
            row.course_id = str(task.course_id)
            row.unit = task.unit
            row.session = task.session
            row.position = task.position
            row.document = _dump(task)
        self._session.flush()

    def get_task(self, task_id: TaskId) -> Task | None:
        row = self._session.get(TaskRow, str(task_id))
        return None if row is None else Task.model_validate(row.document)

    def save_version(self, version: TaskVersion) -> None:
        row = self._session.get(TaskVersionRow, str(version.id))
        if row is not None:
            if substantive(TaskVersion.model_validate(row.document)) == substantive(version):
                # 同じ内容の取り込みは冪等。決定的 ID の経路で普通に起きる。
                # 判定から `created_at` を外している（authoring/repository.py 参照）。
                return
            raise TaskImmutabilityViolation(
                f"TaskVersion {version.id} already exists with different content; "
                "corrections create a new version (P8)"
            )
        self._session.add(
            TaskVersionRow(
                id=str(version.id),
                task_id=str(version.task_id),
                version=version.version,
                subject_profile=version.subject_profile,
                review_state=version.provenance.review_state.value,
                allow_handwriting=version.allow_handwriting,
                statement=version.statement,
                created_at=version.created_at,
                document=_dump(version),
            )
        )
        try:
            self._session.flush()
        except IntegrityError as exc:
            raise TaskStoreError(
                f"task {version.task_id} already has a version {version.version}"
            ) from exc

    def get_version(self, version_id: TaskVersionId) -> TaskVersion | None:
        row = self._session.get(TaskVersionRow, str(version_id))
        return None if row is None else TaskVersion.model_validate(row.document)

    def get_versions(
        self, version_ids: Iterable[TaskVersionId]
    ) -> dict[TaskVersionId, TaskVersion]:
        keys = sorted({str(version_id) for version_id in version_ids})
        if not keys:
            return {}
        rows = self._session.execute(
            select(TaskVersionRow).where(TaskVersionRow.id.in_(keys))
        ).scalars()
        versions = (TaskVersion.model_validate(row.document) for row in rows)
        return {version.id: version for version in versions}

    def versions_for_tasks(self, task_ids: Iterable[TaskId]) -> tuple[TaskVersion, ...]:
        keys = sorted({str(task_id) for task_id in task_ids})
        if not keys:
            return ()
        rows = self._session.execute(
            select(TaskVersionRow).where(TaskVersionRow.task_id.in_(keys))
        ).scalars()
        return tuple(TaskVersion.model_validate(row.document) for row in rows)

    def latest_version(self, task_id: TaskId) -> TaskVersion | None:
        row = (
            self._session.execute(
                select(TaskVersionRow)
                .where(TaskVersionRow.task_id == str(task_id))
                .order_by(TaskVersionRow.version.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        return None if row is None else TaskVersion.model_validate(row.document)

    def submission_count(self, task_id: TaskId) -> int:
        """この課題（全版）に対する提出の件数。

        **消してよいかの判定に使う。** 1 件でもあれば消せない ── 採点結果は
        課題版を指しており（P8）、消すと過去の成績が何の課題の点なのか
        辿れなくなる。
        """
        return int(
            self._session.execute(
                select(func.count())
                .select_from(SubmissionRow)
                .join(TaskVersionRow, TaskVersionRow.id == SubmissionRow.task_version_id)
                .where(TaskVersionRow.task_id == str(task_id))
            ).scalar_one()
        )

    def delete_task(self, task_id: TaskId) -> None:
        """課題と全版を消す。**提出が無いことは呼び出し側が確かめる。**

        検査結果と埋め込みは版に紐づくので一緒に消す ── 残すと、存在しない
        版を指す行が溜まる。

        ここに「提出があるなら消さない」を書かないのは、**規則の置き場所を
        1 つにする**ため（`aijudge_course_admin.tasks.delete`）。保存層は言われた
        ものを消す。
        """
        version_ids = [
            row[0]
            for row in self._session.execute(
                select(TaskVersionRow.id).where(TaskVersionRow.task_id == str(task_id))
            ).all()
        ]
        if version_ids:
            self._session.execute(
                delete(TaskChecksRow).where(TaskChecksRow.task_version_id.in_(version_ids))
            )
            self._session.execute(
                delete(TaskEmbeddingRow).where(TaskEmbeddingRow.task_version_id.in_(version_ids))
            )
            # IDE の試しの実行（ADR 0024）。版を指すので版と一緒に消す。
            self._session.execute(
                delete(RunRequestRow).where(RunRequestRow.task_version_id.in_(version_ids))
            )
            self._session.execute(
                delete(TaskVersionRow).where(TaskVersionRow.task_id == str(task_id))
            )
        # IDE の自動保存と提出の出どころは課題を指す。**書きかけは提出が無くても
        # ある**（提出の無い課題を消す経路でも残さない）。
        self._session.execute(delete(IdeBufferRow).where(IdeBufferRow.task_id == str(task_id)))
        self._session.execute(
            delete(IdeSubmissionLinkRow).where(IdeSubmissionLinkRow.task_id == str(task_id))
        )
        self._session.execute(delete(TaskRow).where(TaskRow.id == str(task_id)))
        self._session.flush()

    # -- 承認待ちの下書き（#321）------------------------------------------

    def save_draft(self, draft: TaskDraftRecord) -> None:
        """**同じ ID なら上書きする。** 下書きは承認まで何度でも直せるもので、
        版を積む対象ではない（積むのは課題版だけ・P8）。
        """
        row = self._session.get(TaskDraftRow, str(draft.id))
        if row is None:
            self._session.add(
                TaskDraftRow(
                    id=str(draft.id),
                    course_id=str(draft.course_id),
                    kind=draft.kind.value,
                    task_id=None if draft.task_id is None else str(draft.task_id),
                    created_at=draft.created_at,
                    document=_dump(draft),
                )
            )
        else:
            row.course_id = str(draft.course_id)
            row.kind = draft.kind.value
            row.task_id = None if draft.task_id is None else str(draft.task_id)
            row.document = _dump(draft)
        self._session.flush()

    def get_draft(self, draft_id: str) -> TaskDraftRecord | None:
        row = self._session.get(TaskDraftRow, str(draft_id))
        return None if row is None else TaskDraftRecord.model_validate(row.document)

    def list_drafts(self, course_id: CourseId) -> tuple[TaskDraftRecord, ...]:
        """このコースの承認待ち。**古い順** ── 溜まった順に片付ける。"""
        rows = (
            self._session.execute(
                select(TaskDraftRow)
                .where(TaskDraftRow.course_id == str(course_id))
                .order_by(TaskDraftRow.created_at, TaskDraftRow.id)
            )
            .scalars()
            .all()
        )
        return tuple(TaskDraftRecord.model_validate(row.document) for row in rows)

    def delete_draft(self, draft_id: str) -> None:
        """**無い ID でも落とさない**（二度押しは普通に起きる）。"""
        self._session.execute(delete(TaskDraftRow).where(TaskDraftRow.id == str(draft_id)))
        self._session.flush()

    def list_versions(self, task_id: TaskId) -> tuple[TaskVersion, ...]:
        """この課題の版を、**新しい順**に全部（#319）。

        版は上書きせず積む（P8）ので履歴は残っている ── 画面から読めなかった
        だけである。戻したい版を選ぶには、何があるかが見えていなければならない。
        """
        rows = (
            self._session.execute(
                select(TaskVersionRow)
                .where(TaskVersionRow.task_id == str(task_id))
                .order_by(TaskVersionRow.version.desc())
            )
            .scalars()
            .all()
        )
        return tuple(TaskVersion.model_validate(row.document) for row in rows)

    def latest_published_version(self, task_id: TaskId) -> TaskVersion | None:
        """**学習者に出してよい**最新版。承認済みが 1 つも無ければ None。

        `latest_version` は版番号だけを見る。学習者に出す経路でそれを使うと、
        **生成したまま誰も見ていない版**（と、却下した版）がそのまま出る ──
        画面には「未承認 — 出題されません」と書いてあるのに出ていた（#48）。
        門 1・門 2 は「参照解答とテストが整合している」までしか言わず、
        問題文の意図と合っているかは見ていない（設計原則 P5・ADR 0008）。

        版番号の降順に見て、最初に見つかった承認済みを返す。**新しい版が
        承認待ちのあいだは、1 つ前の承認済みが出続ける** ── 訂正の途中で
        課題が学習者から消えない。
        """
        rows = (
            self._session.execute(
                select(TaskVersionRow)
                .where(TaskVersionRow.task_id == str(task_id))
                .order_by(TaskVersionRow.version.desc())
            )
            .scalars()
            .all()
        )
        for row in rows:
            version = TaskVersion.model_validate(row.document)
            if version.is_published:
                return version
        return None

    def save_checks(self, version_id: TaskVersionId, checks: TaskChecks) -> None:
        """検査の結果を残す。**上書きしてよい**（課題版と違い測り直せる）。"""
        row = self._session.get(TaskChecksRow, str(version_id))
        document = checks.model_dump(mode="json")
        if row is None:
            self._session.add(
                TaskChecksRow(
                    task_version_id=str(version_id),
                    usable=checks.verification.usable,
                    checked_at=checks.checked_at,
                    document=document,
                )
            )
        else:
            row.usable = checks.verification.usable
            row.checked_at = checks.checked_at
            row.document = document
        self._session.flush()

    def get_checks(self, version_id: TaskVersionId) -> TaskChecks | None:
        row = self._session.get(TaskChecksRow, str(version_id))
        return None if row is None else TaskChecks.model_validate(row.document)

    def save_embedding(
        self,
        version_id: TaskVersionId,
        *,
        model: str,
        subject_profile: str,
        vector: tuple[float, ...],
    ) -> None:
        row = self._session.get(TaskEmbeddingRow, (str(version_id), model))
        values = [float(v) for v in vector]
        if row is None:
            self._session.add(
                TaskEmbeddingRow(
                    task_version_id=str(version_id),
                    model=model,
                    subject_profile=subject_profile,
                    dimensions=len(values),
                    vector=values,
                )
            )
        else:
            row.dimensions = len(values)
            row.vector = values
        self._session.flush()

    def list_embeddings(self, *, model: str, subject_profile: str) -> dict[str, tuple[float, ...]]:
        """同じモデル・同じ科目のベクトルだけを返す。

        **モデルを跨いで混ぜない。** 次元が同じでも意味空間が違うので、
        混ぜると無関係な課題が似ていることになる。
        """
        rows = self._session.execute(
            select(TaskEmbeddingRow).where(
                TaskEmbeddingRow.model == model,
                TaskEmbeddingRow.subject_profile == subject_profile,
            )
        ).scalars()
        return {row.task_version_id: tuple(float(v) for v in row.vector) for row in rows}

    def pass_rates(
        self, version_ids: tuple[TaskVersionId, ...], *, threshold: float
    ) -> dict[str, tuple[int, int]]:
        """課題版ごとの `(提出数, 通った数)`。難度推定の材料。

        **最新の採点だけを数える**（`superseded_by` が空のもの）。二段階
        キューは 1 提出につき採点を 2 つ作るので、素直に数えると提出数が
        倍になる（ADR 0011）。

        **提出そのものではなく採点を数えている。** 採点されていない提出は
        入らない ── 通ったかどうかが分からないものを分母に入れると、
        正答率が実際より低く出る。

        **総合点を保留した採点も入れない**（`final_ratio` が NULL・#406）。
        S6 が止まっている間の暫定の採点は、AI 観点を除いた重みで比例配分した
        点を `score_ratio` に持つので、数えると実際より高くも低くも出る。

        通ったかは `score_ratio`（評価そのもの）で見る。`final_ratio` は遅延の
        減点を畳んだ値で、遅れて出したことは課題の難しさではない。教員の
        訂正はここには入らない（訂正後の評価だけを持つ列が無い）。
        """
        if not version_ids:
            return {}
        rows = self._session.execute(
            select(
                GradingRunRow.task_version_id,
                func.count(GradingRunRow.id),
                func.sum(case((GradingRunRow.score_ratio >= threshold, 1), else_=0)),
            )
            .where(
                GradingRunRow.task_version_id.in_([str(v) for v in version_ids]),
                GradingRunRow.superseded_by.is_(None),
                GradingRunRow.final_ratio.is_not(None),
            )
            .group_by(GradingRunRow.task_version_id)
        ).all()
        return {row[0]: (int(row[1]), int(row[2] or 0)) for row in rows}

    def list_versions_in_review(self) -> tuple[TaskVersion, ...]:
        """教員のレビュー待ち。**生成物が溜まる場所。**"""
        rows = self._session.execute(
            select(TaskVersionRow)
            .where(TaskVersionRow.review_state == ReviewState.IN_REVIEW.value)
            .order_by(TaskVersionRow.created_at, TaskVersionRow.id)
        ).scalars()
        return tuple(TaskVersion.model_validate(row.document) for row in rows)

    def course_ids_using_profile(self, subject_profile: str) -> tuple[CourseId, ...]:
        """この科目プロファイルを指す課題版を持つコース（#691）。テナントで絞らない。"""
        rows = self._session.execute(
            select(TaskRow.course_id)
            .join(TaskVersionRow, TaskVersionRow.task_id == TaskRow.id)
            .where(TaskVersionRow.subject_profile == subject_profile)
            .distinct()
            .order_by(TaskRow.course_id)
        ).scalars()
        return tuple(CourseId(course_id) for course_id in rows)

    def list_for_course(self, course_id: CourseId) -> tuple[Task, ...]:
        rows = self._session.execute(
            select(TaskRow)
            .where(TaskRow.course_id == str(course_id))
            # 何回目 → まとまり → その中の順。回の無い課題（試験など）は後ろ。
            .order_by(
                TaskRow.session.is_(None),
                TaskRow.session,
                TaskRow.unit,
                TaskRow.position,
                TaskRow.id,
            )
        ).scalars()
        return tuple(Task.model_validate(row.document) for row in rows)
