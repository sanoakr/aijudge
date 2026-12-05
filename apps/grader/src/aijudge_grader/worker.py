"""採点ワーカー。

キューに積まれたジョブを取り、採点し、結果を保存してイベントを出す。
**S3 と S5 を束ねるのはここだけ。** 提出受付は採点エンジンを知らず、
採点エンジンはキューを知らない（ADR 0001 / 設計方針 §2.3）。

1 ジョブの流れ:

    予約（リースを取って commit）
      → 提出と課題を読む
      → 採点する
      → 採点結果を保存（追記のみ）／旧採点に superseded_by を記す
      → 観測を書く（失敗しても採点は成立させる）
      → GradingCompleted を outbox に積む
      → ジョブを DONE にして commit

予約だけ先に commit するのが要点。採点は数十秒かかるので、その間
リースが他のワーカーから見えていなければ二重に採点される。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from aijudge_authoring.repository import TaskStoreError
from aijudge_core import (
    Course,
    EvaluatorKind,
    GradingPhase,
    GradingRun,
    Routing,
    Submission,
    Task,
    TaskVersion,
    corrected_mark,
    effective_aggregation,
    effective_late_penalty_steps,
    late_penalty_for,
    new_id,
)
from aijudge_core.ids import GradingJobId
from aijudge_feedback import FeedbackGenerator
from aijudge_grading import (
    EvaluatorRegistry,
    GradingPipeline,
    OverrideError,
    SubjectProfile,
    effective_profile,
    grading_completed_event,
    load_profile,
    project_observations,
    with_task_case_timeout,
)
from aijudge_llm_gateway import ENV_LOCAL_DOMAINS, is_local_url
from aijudge_persistence import Database, ObservationFileStore
from aijudge_submission import (
    ArtifactStore,
    GradingJob,
    JobLane,
    JobReason,
    follow_up_idempotency_key,
    gradable_contents,
)
from aijudge_telemetry import bind

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 900.0
# 採点中にリースを延ばす間隔の、リース長に対する割合（#399）。3 分の 1 なら、
# 延長が 2 回続けて失敗（DB の一時的な不調など）してもまだリースは残っている。
LEASE_RENEWAL_FRACTION = 1 / 3
# 持ち主でなくなった（リースを失った）ワーカーが結果を捨てたときの記録。
LEASE_LOST = "lease lost to another worker; result discarded"
# 停止を求められて、採点中のジョブをキューへ戻したときの記録（#424）。
STOPPED = "worker stopped; the job went back to the queue uncounted"
# 書き起こしの要る提出を、その列へ回したときの記録（#627）。
HANDED_OFF = "needs transcription; moved to the transcription lane uncounted"


class WorkerStopping(BaseException):
    """停止の要求（SIGTERM）で採点を打ち切る。`GradingWorker.interrupt` が投げる。

    **`Exception` ではなく `BaseException` を継ぐ**（`KeyboardInterrupt` と同じ）。
    合図はシグナルハンドラから、評価器や抽出器の実行の最中に投げられる。パイプラインは
    それらの例外を `except Exception` で「評価器が失敗した」と記録するので、`Exception`
    を継ぐとそこで捕まり、実行テストが失敗した採点として保存されて確認待ちに回った
    （2026-10-15、デプロイの再起動のたびに、そのとき採点中だった提出がそうなった）。
    ワーカーの `except WorkerStopping` まで素通りさせ、ジョブを数えずにキューへ戻す。
    """


class HandOff(Exception):
    """このジョブは別の列のワーカーが取る。**採点を始める前に**投げる（#627）。"""

    def __init__(self, lane: JobLane) -> None:
        super().__init__(lane.value)
        self.lane = lane


def _require_local_judge_hosts(profile: SubjectProfile) -> None:
    """重さが名指したホスト（`JudgeModel.base_url`）が学内であることを確かめる（P7）。

    **プロファイルを読んだ時点で落とす。** ゲートウェイも送る前に断る
    （`LlmGateway._route`）が、そこで断るとその重さの観点だけが採点のたびに
    「評価器の失敗」になり、決定的評価は通るので気づきにくい。科目ごと止めて
    人が直すまで直らない誤りとして扱う。規則は従系の URL と同じ（`is_local_url`）。
    採点（S5）は S6 を import できないので、合成ルートのここで見る（ADR 0001）。
    """
    for name, judge_model in profile.judge_models.items():
        if judge_model.base_url is not None and not is_local_url(judge_model.base_url):
            raise ValueError(
                f"judge_models.{name}.base_url {judge_model.base_url!r} is not a permitted "
                f"local host (P7; set {ENV_LOCAL_DOMAINS})"
            )


class PermanentGradingError(Exception):
    """何度やっても同じ失敗。リトライせず打ち切る。

    課題定義が無い、科目プロファイルに存在しない評価器が書いてある、といった
    構成の誤り。リトライしても GPU を無駄に回すだけで、直るのは人間が
    設定を直したときだけ。
    """


@dataclass(frozen=True)
class WorkResult:
    """1 ジョブの処理結果。"""

    job: GradingJob
    run: GradingRun | None = None
    error: str | None = None
    # 別の列へ回した（#627）。採点していないが、失敗でもない。
    handed_off: bool = False

    @property
    def graded(self) -> bool:
        return self.run is not None


class GradingWorker:
    def __init__(
        self,
        database: Database,
        artifact_store: ArtifactStore,
        *,
        profiles_dir: Path,
        registry: EvaluatorRegistry | None = None,
        observations: ObservationFileStore | None = None,
        feedback: FeedbackGenerator | None = None,
        # 確定根拠の素案を作るもの（#97）。**渡さなければ作らない** ──
        # 素案が無いことは採点の失敗ではない。
        justification: object | None = None,
        worker: str = "worker-1",
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._database = database
        self._store = artifact_store
        self._profiles_dir = profiles_dir
        self._registry = registry or EvaluatorRegistry().load_installed()
        self._observations = observations
        self._feedback = feedback
        self._justification = justification
        self._worker = worker
        self._lease_seconds = lease_seconds
        self._clock = clock
        self._profiles: dict[str, SubjectProfile] = {}
        # いま採点の最中か。停止の要求で打ち切ってよいのはこの間だけ（#424）。
        self._grading = False
        # 決定的段階のあとに積む AI 段階のジョブ。1 件処理するあいだだけ持つ。
        self._follow_up: tuple[GradingJob, TaskVersion] | None = None
        # 書き起こしの要る提出を回すか（`run_once(lane=DEFAULT)`・#627）。1 件ごとに決める。
        self._hands_off = False

    # -- 1 件処理 ----------------------------------------------------------

    def run_once(
        self,
        *,
        subject_profile: str | None = None,
        phase: GradingPhase | None = None,
        lane: JobLane | None = None,
    ) -> WorkResult | None:
        """ジョブを 1 つ処理する。無ければ None。

        `phase` を渡すとその段階のジョブだけを取る。**決定的評価専用の
        ワーカーを立てるためにある** ── 立てないと、テスト実行が終わって
        いる提出の結果が、前に並んだ他人の LLM 待ちの後ろで止まる。

        `lane` を渡すとその列のジョブだけを取る（#627）。**DEFAULT を渡した
        ワーカーは、書き起こしの要る決定的段階を自分では採点せず、
        TRANSCRIPTION の列へ回す。** 回した先を取るワーカー
        （`lane=TRANSCRIPTION`）が立っている構成でだけ DEFAULT を渡すこと ──
        渡さなければ（None）列を問わず全部を自分で採点する（従来どおり）。
        """
        now = self._clock()

        # --- 予約。ここで commit してリースを他のワーカーに見せる。 -------
        with self._database.unit_of_work() as uow:
            job = uow.jobs.reserve(
                now,
                worker=self._worker,
                lease_seconds=self._lease_seconds,
                subject_profile=subject_profile,
                phase=phase,
                lane=lane,
            )
            self._hands_off = lane is JobLane.DEFAULT
            # **渡すジョブが無くても commit する。** 探す途中で、試行を使い
            # 切ったリース切れを FAILED にしている（#398）。捨てると次の周回で
            # また同じ行を見つけ、永久に FAILED にならない。
            uow.commit()
            if job is None:
                return None

        # ここから先のログには提出の識別子が載る。**web 側のログとの結び目は
        # `submission_id`** ── #60 / #80 では、画面から見えるのは「採点が遅い」
        # だけで、失敗はワーカーのログにしか出ず、両者を突き合わせる鍵が
        # 無かった（`docs/RUNNING.md`、ADR 0016）。
        with bind(
            job_id=str(job.id),
            submission_id=str(job.submission_id),
            subject_profile=job.subject_profile,
            phase=job.phase.value,
            attempt=job.attempts,
        ):
            started = time.monotonic()
            logger.info("grading started")
            try:
                self._grading = True
                try:
                    with self._keeping_lease(job):
                        run = self._grade(job)
                finally:
                    self._grading = False
            except HandOff as hand_off:
                logger.info("handing off", extra={"lane": hand_off.lane.value})
                return self._record_hand_off(job, hand_off.lane)
            except WorkerStopping:
                logger.info("stopping; returning the job to the queue")
                return self._record_release(job)
            except PermanentGradingError as exc:
                logger.warning("grading rejected the submission: %s", exc)
                return self._record_failure(job, str(exc), permanent=True)
            except Exception as exc:  # 一時的な失敗として扱い、上限までリトライする
                logger.exception("grading failed")
                return self._record_failure(job, f"{type(exc).__name__}: {exc}")

            result = self._record_success(job, run)
            if not result.graded:
                return result
            logger.info(
                "grading finished",
                extra={"duration_ms": round((time.monotonic() - started) * 1000, 1)},
            )
            return result

    def run_until_empty(
        self,
        *,
        subject_profile: str | None = None,
        phase: GradingPhase | None = None,
        lane: JobLane | None = None,
        limit: int = 1000,
    ) -> tuple[int, tuple[str, ...]]:
        """キューが空になるまで処理する。

        1 件の失敗で止めない。締切前に 1 件の異常提出で全員の採点が
        止まるのは受け入れられない。
        """
        graded = 0
        errors: list[str] = []
        for _ in range(limit):
            result = self.run_once(subject_profile=subject_profile, phase=phase, lane=lane)
            if result is None:
                break
            if result.graded:
                graded += 1
            elif result.handed_off:
                continue
            else:
                errors.append(f"{result.job.submission_id}: {result.error}")
        return graded, tuple(errors)

    # -- internals ---------------------------------------------------------

    def _grade(self, job: GradingJob) -> GradingRun:
        with self._database.unit_of_work() as uow:
            submission = uow.submissions.get(job.submission_id)
            if submission is None:
                raise PermanentGradingError(f"提出が見つかりません: {job.submission_id}")
            task_version = uow.tasks.get_version(job.task_version_id)
            if task_version is None:
                raise PermanentGradingError(f"課題版が見つかりません: {job.task_version_id}")
            # 遅延の減点に要る。**採点には渡さない** ── 評価器も採点エンジンも
            # 締切を知らないままにする（評価は遅延と独立、ADR 0013）。
            task = uow.tasks.get_task(task_version.task_id)
            course = None if task is None else uow.identity.get_course(task.course_id)
            # 提出者の学籍番号。**「提出物に本人の学籍番号が書いてあるか」を
            # 見る観点にだけ要る**（`image_text_check`）。解決はここでやる ──
            # パイプラインは利用者表を引かない（集約の指定と同じ形）。
            learner = uow.identity.get_user(submission.learner_id)

        base: GradingRun | None = None
        if job.phase is GradingPhase.AI:
            with self._database.unit_of_work() as uow:
                base = uow.runs.get(job.base_run_id)
            if base is None:
                raise PermanentGradingError(f"土台の採点が見つかりません: {job.base_run_id}")

        # **コースの上書きを重ねる。** 雛形はファイル、差分はコース
        # （`aijudge_grading.overrides`）。上書きが無ければ雛形そのもので、
        # 今までと同じ挙動になる。
        profile = self._profile(job.subject_profile, course)
        # **課題の実行上限を重ねる**（#491）。数値計算のように時間のかかる問題だけ
        # 上限を延ばす。IDE の試し実行（`aijudge_runner`）も同じ関数を通す。
        profile = with_task_case_timeout(
            profile, None if task is None else task.case_timeout_seconds
        )
        # 観点の畳み方（AND / OR）。**課題の指定がコースの既定を上書きする。**
        # 解決はここでやる ── パイプラインはコースを知らない（締切と同じで、
        # 採点エンジンに運用値を持ち込まない）。
        aggregation = effective_aggregation(
            task_version.aggregation,
            None if course is None else course.rubric_aggregation,
        )
        pipeline = GradingPipeline(self._registry, profile)
        if (
            self._hands_off
            and job.phase is GradingPhase.DETERMINISTIC
            and pipeline.needs_transcription(task_version, submission)
        ):
            # **成果物を読む前に回す。** 判定は成果物の種類だけで決まり、
            # プロファイル（コースの上書き込み）と課題版はここでしか揃わない。
            raise HandOff(JobLane.TRANSCRIPTION)
        contents = gradable_contents(submission, self._store)
        run = pipeline.run(
            task_version,
            submission,
            # 動画などストリーム種別は `contents` に無い。評価器に渡さないので
            # 空で扱う（`gradable_contents` の説明を参照）。
            lambda artifact: contents.get(artifact.id, b""),
            phase=job.phase,
            base=base,
            aggregation=aggregation,
            learner_reference=None if learner is None else learner.login,
        )
        run = self._with_feedback(run, task_version, contents)
        run = self._with_justification_draft(run, task_version)
        run = self._with_late_penalty(
            run,
            submission=submission,
            task=task,
            course=course,
            task_version=task_version,
        )
        if task is not None and task.results_after_review:
            # **教員が読むまで返さない回は、必ず人のレビューへ回す**（ADR 0033）。
            # 確信度の高い判定まで `AUTO` のままだと、教員の仕事の一覧から「自動確定を
            # 待っている」ものとして消える。
            run = run.model_copy(update={"routing": Routing.REVIEW_REQUIRED})

        if job.phase is GradingPhase.DETERMINISTIC and pipeline.has_ai_work(
            task_version, run, aggregation=aggregation
        ):
            # AI 段階を積む。**決定的段階の結果を保存してから**（`_record_success`）
            # にしないと、土台がまだ無いジョブが走りうる。ここでは印だけ付ける。
            self._follow_up = (job, task_version)
        else:
            self._follow_up = None
        return run

    def _with_late_penalty(
        self,
        run: GradingRun,
        *,
        submission: Submission,
        task: Task | None,
        course: Course | None,
        task_version: TaskVersion,
    ) -> GradingRun:
        """遅延の減点を付ける。**採点したあとに、採点の外から当てる。**

        ここに置くのは、ワーカーが S3（提出・締切）と S5（採点）を束ねる
        唯一の場所だからである。採点エンジンに締切を渡すと、評価が遅延を
        知ってしまう（ADR 0013）。

        **保存前に確定させて記録する**（`GradingRun` は保存後不変、P8）。
        表示のたびに計算し直す作りにすると、教員が学期の途中で規則を変えた
        瞬間に過去の成績が黙って動く。
        """
        if task is None or course is None:
            return run
        # **受付終了時の自動提出は減点しない**（2026-10-02）。出したのは本人ではなく
        # サーバで、時刻は自動保存の時刻 ── 締切と受付終了のあいだに書き続けた分が
        # 受付を閉じただけで遅れた提出になっていた。本人が押した提出は、これまで
        # 通り提出時刻で判定する。
        if submission.auto_closed:
            return run
        # **課題（ユニット）の指定があればそれを使う。** 無ければコースの段。
        steps = effective_late_penalty_steps(task.late_penalty_steps, course.late_penalty_steps)
        penalty = late_penalty_for(task.due_at, submission.deadline_timestamp, steps)
        if penalty is None:
            return run

        # **減点では振り分けを変えない**（2026-11-05・ADR 0013 §5）。振り分けは評価だけで
        # 決まる。免除したい提出は、教員が開いて `penalty_waived` を付ける。
        return run.model_copy(update={"penalty": penalty})

    def _with_feedback(
        self, run: GradingRun, task_version: TaskVersion, contents: dict
    ) -> GradingRun:
        """フィードバックを付ける。

        保存前に付けるのが要点。`GradingRun` は保存後不変（P8）なので、
        あとから書き足す経路を作らない。

        **失敗しても採点は成立させる。** フィードバックが出ないことは
        採点の失敗ではない。
        """
        if self._feedback is None:
            return run
        try:
            source = next((payload.decode("utf-8", "replace") for payload in contents.values()), "")
            result = self._feedback.generate(run, task_version, source)
        except Exception:
            logger.warning("could not generate feedback", exc_info=True)
            return run
        if result is None:
            return run
        if result.redundant:
            # 観点の説明をそのまま並べただけのものは付けない。学習者の画面で
            # 同じ文章が 2 度出る（実測で確認）。LLM が使える環境では
            # `redundant` が立たないので、そのときは付く。
            return run
        return run.model_copy(update={"feedback": result.message})

    def _with_justification_draft(self, run: GradingRun, task_version: TaskVersion) -> GradingRun:
        """確定根拠の素案を付ける（#97）。**根拠そのものではない。**

        教員が空欄から書き始めずに済むよう、AI の判定を読める文にして
        置いておく。材料は**この提出について AI が出した観点別の判定と根拠
        だけ**で、そこに無い理由は作らせない（ADR 0009 §4）。

        **AI の判定が 1 つも無ければ作らない。** 人採点のみの課題がそれで、
        材料が無いのに素案を作れば必ず作文になる ── 根拠欄は空のままにする。

        保存前に付ける（`_with_feedback` と同じ。`GradingRun` は保存後不変・P8）。
        **失敗しても採点は成立させる** ── 素案が無いことは採点の失敗ではなく、
        S6 が止まっていれば当然そうなる（設計原則 P2）。
        """
        if self._justification is None or run.justification_draft:
            return run
        criteria = {c.id: c for c in task_version.criteria}
        judged = []
        for score in run.criterion_scores:
            if score.kind is not EvaluatorKind.AI:
                continue
            criterion = criteria.get(score.criterion_id)
            if criterion is None or score.level is None:
                continue
            label = criterion.level_for(score.level).label
            reason = f"（{score.rationale}）" if score.rationale else ""
            judged.append(f"- {criterion.title}: {label}{reason}")
        if not judged:
            return run
        try:
            return run.model_copy(
                update={"justification_draft": self._justification.draft("\n".join(judged))}
            )
        except Exception:
            logger.warning("could not draft a justification", exc_info=True)
            return run

    def _profile(self, name: str, course: Course | None = None) -> SubjectProfile:
        """このコースに効く採点設定。

        雛形（`subjects/*.yaml`）はキャッシュしてよいが、**上書きを重ねた
        結果はキャッシュしない** ── コースごとに違い、教員が学期中に変える。
        重ねる処理は辞書の合成だけで、ファイル読み込みのような費用は無い。
        """
        if name not in self._profiles:
            path = self._profiles_dir / f"{name}.yaml"
            if not path.is_file():
                raise PermanentGradingError(f"科目プロファイルがありません: {path}")
            try:
                profile = load_profile(path, self._registry)
                _require_local_judge_hosts(profile)
                self._profiles[name] = profile
            except Exception as exc:
                # 存在しない評価器名が書いてある等。人間が直すまで直らない。
                raise PermanentGradingError(f"科目プロファイルが不正です: {exc}") from exc
        base = self._profiles[name]
        if course is None or not course.grading_overrides:
            return base
        try:
            return effective_profile(base, course.grading_overrides, self._registry)
        except OverrideError as exc:
            # 保存時に検査しているので普通は起きない。起きたら人間が直すまで
            # 直らないので、恒久的な失敗として扱う（再試行しても同じ）。
            raise PermanentGradingError(f"コースの採点設定が不正です: {exc}") from exc

    def interrupt(self) -> None:
        """停止の要求。**採点の最中なら打ち切る**（シグナルハンドラから呼ぶ）。

        止まるのを採点の終わりまで待つと、AI 段階は数分かかるので systemd の
        停止の待ち時間を超えて SIGKILL され、ジョブは RUNNING のままリースが
        切れるまで 15 分止まり、試行も 1 回失う（#424）。打ち切って、数えずに
        戻す。結果の保存中（`_record_success`）には打ち切らない。
        """
        if self._grading:
            raise WorkerStopping

    def _record_release(self, job: GradingJob) -> WorkResult:
        now = self._clock()
        with self._database.unit_of_work() as uow:
            current = uow.jobs.lock(job.id)
            if current is None or not current.held_by(job):
                return self._lease_lost(job, current)
            released = current.released(now)
            uow.jobs.update(released)
            uow.commit()
        return WorkResult(job=released, error=STOPPED)

    def _record_hand_off(self, job: GradingJob, lane: JobLane) -> WorkResult:
        now = self._clock()
        with self._database.unit_of_work() as uow:
            current = uow.jobs.lock(job.id)
            if current is None or not current.held_by(job):
                return self._lease_lost(job, current)
            moved = current.moved_to(lane, now)
            uow.jobs.update(moved)
            uow.commit()
        return WorkResult(job=moved, error=HANDED_OFF, handed_off=True)

    # -- リース ------------------------------------------------------------

    @contextmanager
    def _keeping_lease(self, job: GradingJob) -> Iterator[None]:
        """採点のあいだ、別スレッドでリースを延ばし続ける（#399）。

        AI 段階は観点ごとに LLM を何度も呼ぶ（1 回 120 秒まで・再試行あり）ので、
        S6 が遅いと固定のリースを超える。超えると別のワーカーが同じジョブを
        取り、二重に採点する。延長を止めるのはこのワーカーが死んだときだけ
        ── それがリースの本来の意味である。
        """
        stop = threading.Event()
        interval = self._lease_seconds * LEASE_RENEWAL_FRACTION

        def renew() -> None:
            while not stop.wait(interval):
                try:
                    if not self.renew_lease(job):
                        return
                except Exception:
                    # 延長の失敗で採点を止めない。次の周回でもう一度試す。
                    logger.warning("could not renew the lease", exc_info=True)

        keeper = threading.Thread(target=renew, name=f"lease-{job.id}", daemon=True)
        keeper.start()
        try:
            yield
        finally:
            stop.set()
            keeper.join(timeout=interval)

    def renew_lease(self, job: GradingJob) -> bool:
        """リースを 1 回延ばす。**まだ持っていなければ延ばさず False。**"""
        with self._database.unit_of_work() as uow:
            current = uow.jobs.lock(job.id)
            if current is None or not current.held_by(job):
                return False
            uow.jobs.update(current.lease_extended(self._clock(), self._lease_seconds))
            uow.commit()
        return True

    def _lease_lost(self, job: GradingJob, current: GradingJob | None) -> WorkResult:
        """持ち主でなくなったワーカーは**何も書かずに**引き下がる（#399）。

        リースが切れて別のワーカーが取り直した後に結果や失敗を書くと、
        同じ提出が二重に採点され、先に終わった側の DONE を後の失敗が
        QUEUED へ戻す。取り直した側が責任を持って終える。
        """
        logger.warning(
            "lease lost before the result was recorded",
            extra={"held_by": None if current is None else current.worker},
        )
        return WorkResult(job=current or job, error=LEASE_LOST)

    # -- 記録 --------------------------------------------------------------

    def _record_success(self, job: GradingJob, run: GradingRun) -> WorkResult:
        now = self._clock()
        with self._database.unit_of_work() as uow:
            current = uow.jobs.lock(job.id)
            if current is None or not current.held_by(job):
                return self._lease_lost(job, current)
            previous = uow.runs.latest_for(job.submission_id)
            uow.runs.save(run)
            if previous is not None and previous.superseded_by is None:
                # 再採点。過去の採点は消さず、置き換わったことだけ記す（P8）。
                uow.runs.supersede(previous.id, run.id)
                # **置き換わった採点への再確認の依頼は「再採点により終了」として閉じる**
                # （2026-11-13）。依頼はその採点への申し立てで、新しい採点を読んだ
                # 教員の確認で答えるのは筋が違う。閉じずに残すと、待ち行列に残り
                # 続け、確定しても対応済みにならない（確定は最新の採点の依頼しか
                # 見ない）。学習者は新しい採点に改めて依頼できる。同じ UnitOfWork に
                # 置くので、置き換えだけが入って依頼が開いたままになることはない。
                uow.reviews.close_request_for_superseded_run(previous.id, run.id, now)

            submission = uow.submissions.get(job.submission_id)
            if submission is not None:
                # 習熟度を課題ごとの最終提出で数え、試験を重く見るための事実（ADR 0032）。
                version = uow.tasks.get_version(submission.task_version_id)
                task = None if version is None else uow.tasks.get_task(version.task_id)
                event = grading_completed_event(
                    run,
                    submission,
                    tenant_id=job.tenant_id,
                    task_id=None if version is None else version.task_id,
                    exam=task is not None and task.exam,
                )
                if task is not None and task.results_after_review:
                    # **教員が読む前の判定で習熟度を動かさない**（ADR 0033）。動くと、
                    # 伏せた結果が習熟度の画面から透ける。教員が直しても習熟度を
                    # 畳み直す経路が無いので、この回は習熟度に数えない。
                    event = event.model_copy(update={"kc_outcomes": ()})
                uow.outbox.append(event)
            done = job.completed(now, run.id)
            uow.jobs.update(done)

            follow_up = self._follow_up
            if follow_up is not None and follow_up[0].id == job.id:
                # AI 段階を同じトランザクションで積む。別にすると、決定的評価
                # だけ保存されて AI が永久に来ない提出ができる。
                uow.jobs.enqueue(self._ai_job(job, run, now))
            uow.commit()

        # 観測は採点の外側。失敗しても採点は成立させる（ADR 0007）。
        #
        # **暫定の採点では書かない。** 決定的段階の run は AI 観点が未採点
        # なので、それを測定に入れると「AI が判定しなかった」という記録が
        # 一致度の標本に混ざる。AI 段階が続くならその後で書く。
        if self._follow_up is None:
            self._record_observations(job, run)
        return WorkResult(job=done, run=run)

    def _ai_job(self, job: GradingJob, base: GradingRun, now: datetime) -> GradingJob:
        """決定的評価の結果の上に積む AI 段階のジョブ。"""
        return GradingJob(
            id=GradingJobId(new_id("job")),
            tenant_id=job.tenant_id,
            submission_id=job.submission_id,
            task_version_id=job.task_version_id,
            subject_profile=job.subject_profile,
            reason=job.reason,
            phase=GradingPhase.AI,
            base_run_id=base.id,
            # 元のジョブのキーから作る。再採点の区別（課題の版）が落ちると、
            # 2 回目の再採点の AI 段階が 1 回目の DONE に吸収される（#397）。
            idempotency_key=follow_up_idempotency_key(job, GradingPhase.AI),
            available_at=now,
            created_at=now,
            updated_at=now,
        )

    def _record_failure(
        self, job: GradingJob, error: str, *, permanent: bool = False
    ) -> WorkResult:
        now = self._clock()
        with self._database.unit_of_work() as uow:
            current = uow.jobs.lock(job.id)
            if current is None or not current.held_by(job):
                return self._lease_lost(job, current)
            updated = job.failed(now, error, permanent=permanent)
            uow.jobs.update(updated)
            uow.commit()
        return WorkResult(job=updated, error=error)

    def _record_observations(self, job: GradingJob, run: GradingRun) -> None:
        if self._observations is None:
            return
        try:
            with self._database.unit_of_work() as uow:
                submission = uow.submissions.get(job.submission_id)
                task_version = uow.tasks.get_version(job.task_version_id)
                # **記録済みの blind 採点（訂正込み）を読む**（#693）。観測は 1 提出 1 ファイルで
                # 書き直されるので、人の採点を渡さずに書くと、再採点や後から終わる AI 段階の
                # たびに、blind 採点の標本が黙って「人の採点なし」に戻り、一致度の標本数が
                # 理由の表示もなく減る（ADR 0005）。`BlindMark` は提出単位なので再採点のあとも
                # 残っている。人の確認（`HumanReview`）は採点記録に付くので、新しい採点には
                # 効かない（旧採点に付いたまま）── 渡すのは blind 採点だけでよい。
                mark = uow.reviews.find_blind_mark(job.submission_id)
                corrections = uow.reviews.blind_corrections(job.submission_id) if mark else ()
            if submission is None or task_version is None:  # pragma: no cover - 直前に読めている
                return
            if submission.is_trial:
                # 動作確認の提出は κ の標本に入れない（#108・#197・ADR 0005）。
                # **採点はする** ── 採点されない確認は確認にならない。
                # 数えないのは測定のほうである。
                #
                # ここは提出を手元に持っているので、イベントを介さず直接
                # 訊いてよい（S7 との違いはそこ）。
                return
            codes = {criterion.id: criterion.code for criterion in task_version.criteria}
            marked, blind_corrected = (
                (None, False) if mark is None else corrected_mark(mark, corrections)
            )
            self._observations.save(
                project_observations(
                    run,
                    task_version,
                    subject_profile=job.subject_profile,
                    task_name=str(task_version.task_id),
                    submission=str(submission.id),
                    observed_at=self._clock(),
                    human_levels=(
                        None
                        if marked is None
                        else {
                            codes[criterion_id]: level
                            for criterion_id, level in marked.levels.items()
                            if criterion_id in codes
                        }
                    ),
                    blind=marked is not None,
                    marker=None if marked is None else str(marked.grader_id),
                    blind_corrected=blind_corrected,
                )
            )
        except Exception:
            # 測定の都合で採点を落とさない。書けなかったことは次の採点や
            # レビュー確定のタイミングで補われる。
            logger.warning("could not record observations for job %s", job.id, exc_info=True)


def import_task_version(
    database: Database, task_version: TaskVersion, task: object | None = None
) -> None:
    """課題を保存する。取り込みスクリプトと UI から使う。

    同じ内容の再取り込みは冪等（決定的 ID の経路で普通に起きる）。
    """
    with database.unit_of_work() as uow:
        if task is not None:
            uow.tasks.save_task(task)  # type: ignore[arg-type]
        try:
            uow.tasks.save_version(task_version)
        except TaskStoreError:
            raise
        uow.commit()


def latest_run_for(database: Database, submission: Submission) -> GradingRun | None:
    with database.unit_of_work() as uow:
        return uow.runs.latest_for(submission.id)


def regrade_reason(job: GradingJob) -> bool:
    return job.reason is JobReason.REGRADE
