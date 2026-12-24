"""教員コンソール（レビューと管理）。

**この画面は採点しない。** 採点は提出時にワーカーが走らせ（`aijudge-worker`）、
ここは届いた結果を読んで教員が確定させる場所である。レビューが採点を
起動していた頃は、測定用データの入力が採点の前提条件になっていた。これは
手段と目的が逆で、測定を必須機能にしない方針に反する（ADR 0007）。

通常の経路（大多数の提出）:

    待ち行列 → [AI の判定を見て確定] → 成績

blind 抽出に当たった提出だけ、教員の段階を先に取る:

    待ち行列 → [blind 採点] → [AI の判定を開示] → [確定]
                     ↓                              ↓
              測定用の正解データ                  成績

順序を逆にすると教員の採点は AI に引きずられる（アンカリング）。そうして
集めたデータで κ を測れば、実力より高い一致度が出る。だが全件に課すと
レビュー 1 件ごとに 2 段階の入力を強制するので、抽出に留める（`sampling.py`）。

blind 画面のレスポンスには AI の判定を一切含めない。CSS で隠すのでは
不十分（ページのソースを見れば分かる）。これはテストで固定してある。

`/manage` にコース・課題・受講の管理を載せている（`manage/`）。学期中に
発生する作業（締切の設定、受講者の追加、課題の追加）を教員がターミナルで
行うのは現実的でないため。**科目プロファイルは表示だけで編集させない。**
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

import aijudge_webapp as webapp
import aijudge_webui as webui
from aijudge_audit import AuditAction, AuditRecorder
from aijudge_authoring import images, render_statement
from aijudge_core import (
    DEFAULT_AUTO_FINALIZE_MINUTES,
    DIVISIONS,
    HUMAN_SCORED,
    MIN_JUSTIFICATION_LENGTH,
    PURGED_MESSAGE,
    Aggregation,
    ArtifactKind,
    BlindMark,
    BlindMarkCorrection,
    Course,
    Finalization,
    FinalizationSource,
    GradingPhase,
    GradingRun,
    HumanReview,
    Role,
    Routing,
    RubricCriterion,
    Submission,
    Task,
    TaskVersion,
    blocks_finalization,
    content_disposition,
    content_type_for,
    corrected_mark,
    effective_aggregation,
    effective_max_score,
    final_score,
    grace_minutes,
    may_see,
    new_id,
    offered_years,
    reviewed_gate,
    score_withheld,
    settles_at,
)
from aijudge_core.ids import (
    BlindMarkCorrectionId,
    CourseId,
    CriterionId,
    FinalizationId,
    HumanReviewId,
    SubmissionId,
    TenantId,
)
from aijudge_course_admin.final_submission import (
    EVERY_SUBMISSION,
    EvaluatedSubmissions,
    evaluated_submissions,
)
from aijudge_course_admin.finalization import pending_breakdown, pending_counts
from aijudge_course_admin.rubric_text import (
    LEAD as JUSTIFICATION_LEAD,
)
from aijudge_course_admin.rubric_text import (
    criterion_block,
    machine_notes,
    rubric_justification,
)
from aijudge_grading import (
    EvaluatorRegistry,
    effective_profile,
    load_profile,
    project_observations,
)
from aijudge_identity import (
    DEFAULT_LOGIN_LABEL,
    INSTRUCTOR_ROLES,
    ActiveUsers,
    AuthenticationFailed,
    AuthService,
    GoogleOidcProvider,
    PermissionDenied,
    Principal,
    demo_course_from_env,
    session_cookie_kwargs,
)
from aijudge_identity.origin_check import SameOriginMiddleware
from aijudge_persistence import Database, ObservationFileStore
from aijudge_submission import (
    ArtifactStore,
    ImmutabilityViolation,
    StreamingArtifactStore,
)
from aijudge_telemetry import RequestContextMiddleware

from . import access, notices
from .audit_context import recorder_for, request_id_of, source_ip_of
from .io_results import io_results
from .live_poll import LivePollMiddleware
from .notices import Notices
from .overview import digests_for, load_units
from .rail_context import RAIL_COURSE_ID, rail_context, rail_for
from .sampling import is_blind_sample, judged_by_ai
from .submissions import (
    STATE_LABELS,
    Filters,
    attempt_numbers,
    distribution_for,
    load_adoption,
    load_rows,
    load_scored,
    submission_counts_for,
    timeline_for,
)
from .urls import RedirectResponse, prefixed, root_prefix

APP_VERSION = webapp.read_app_version()


# 見た目は `packages/webui` が 1 か所で持つ（#184）。テンプレートの探索先に
# 共有の断片（`_theme_boot.html` / `_theme_switch.html`）を足す ── 自分の
# `templates/` を先に見るので、同名を置けばアプリ側で上書きできる。
def _is_demo_course(course_id: object) -> bool:
    """このコースはデモか（#194）。**テンプレートから呼ぶ純関数。**

    環境変数を読むだけで、DB は引かない ── `root_prefix()` と同じ形である
    （ADR 0017 で「描画中に DB を引かない」と決めた線の内側）。

    **呼び出しのたびに読む。** 値を起動時に固定すると、指名を変えたあとも
    再起動まで古い判定が残る。
    """
    demo = demo_course_from_env()
    return demo is not None and str(demo.course_id) == str(course_id)


TEMPLATES = Jinja2Templates(
    directory=[str(Path(__file__).parent / "templates"), str(webui.TEMPLATES_DIR)],
    # 左の帯を全ページに配る（#189・ADR 0017 §2）。**ハンドラには渡させない**
    # ── 34 経路あるので、引数にすると渡し忘れる場所が 34 できる。
    context_processors=[rail_context],
)
TEMPLATES.env.globals["app_version"] = APP_VERSION
# 日時は UTC で保存し、表示だけ機関の時刻に直す（`aijudge_webui.local_filter`）。
# テンプレートで `strftime` を直に呼ばない ── 呼ぶと UTC のまま出る。
TEMPLATES.env.filters["local"] = webui.local_filter
TEMPLATES.env.globals["copyright_notice"] = webapp.read_copyright_notice()


def _static_url(name: str) -> str:
    """CSS への URL。

    **接頭辞を呼び出しのたびに読む** ── `root_prefix()` は環境変数を見る
    関数で、値をここで固定すると `/console` の下で 404 になる（#165 で同じ
    忘れ方を出荷している）。版を付けるのはキャッシュを外すため。
    """
    return webui.asset_url(name, version=APP_VERSION, prefix=root_prefix())


TEMPLATES.env.globals["static_url"] = _static_url
# テンプレート側の絶対リンクに接頭辞を足すのに使う（`{{ root_prefix() }}/foo`）。
# 関数そのものを渡す（呼び出し時に評価する） ── 値をここで固定してしまうと、
# `RedirectResponse`（呼び出しごとに環境変数を読む）とずれる。
TEMPLATES.env.globals["root_prefix"] = root_prefix
# 「人が採点する」を表す評価器の名前。**画面に値を書き写さない** ── 書き写すと、
# 模型の側で変えたときに画面だけが古い値を送り続ける。
TEMPLATES.env.globals["HUMAN_SCORED"] = HUMAN_SCORED
# 猶予の既定（ADR 0034）。設定画面の「空欄なら」の説明に出す。同じく書き写さない。
TEMPLATES.env.globals["default_grace"] = DEFAULT_AUTO_FINALIZE_MINUTES
# デモコースの帯を出すのに使う（#194）。環境変数を読むだけの純関数で、
# DB は引かない ── ADR 0017 で引いた線の内側である。
TEMPLATES.env.globals["is_demo_course"] = _is_demo_course
# 学習者側と同じ文面（ADR 0020）。
TEMPLATES.env.globals["purged_message"] = lambda: PURGED_MESSAGE
# 利用ガイド（#327）。**索引へ送る** ── この画面は TA と教員の両方が使い、
# どちらの頁を読むべきかは画面の側からは決められない。
TEMPLATES.env.globals["guide_url"] = webui.guide_url


def _learner_link(request: Request, course: object = None) -> str:
    """学生の画面への入口（2026-09-25）。コースの中ならそのコースの画面、外ならトップ。

    場所は受講しているコースの一覧と**同じ関数**（`counterpart_url`）で決める ──
    ホスト名の扱い（Cookie が付いていくか・ヘッダの検査 #116）を写さない。
    """
    console = getattr(request.app.state, "aijudge", None)
    if console is None:
        return ""
    base = webapp.counterpart_url(
        request, configured=console.learner_url, port=console.learner_port
    )
    if not base:
        return ""
    course_id = getattr(course, "id", None)
    return f"{base}/courses/{course_id}" if course_id else f"{base}/"


TEMPLATES.env.globals["learner_link"] = _learner_link


def _online_users(request: Request) -> ActiveUsers | None:
    """上部バーに出す「いま使っている人数」。**数えられなくても画面は出す**（None）。"""
    console = getattr(request.app.state, "aijudge", None)
    principal = getattr(request.state, webapp.PRINCIPAL_STATE, None)
    if console is None or principal is None:
        return None
    try:
        return console.active_users(principal.tenant_id)  # type: ignore[no-any-return]
    except Exception:
        logging.getLogger(__name__).warning("active users unavailable", exc_info=True)
        return None


TEMPLATES.env.globals["online_users"] = _online_users

# 提出の一覧の自動更新の間隔（ミリ秒）。`live.js` の既定（30 秒）より短くする画面。
SUBMISSIONS_LIVE_INTERVAL_MS = 5000

# 画面に埋め込んでよい種別。それ以外はダウンロードさせる（#75）。
INLINE_KINDS = (ArtifactKind.IMAGE, ArtifactKind.PDF, ArtifactKind.VIDEO)

# blind 採点の二度目を断るときの文面。保存前の門と保存層の拒否（競合で門を
# すり抜けた場合）の 2 か所から返すので、文面を 1 つにしておく（#272）。
BLIND_ALREADY_MARKED = "この提出のブラインド採点は既に記録されています（やり直せません）。"


# **学習者アプリと同じ名前**（#103）。セッションは前から同じ表を
# `AuthService` 経由で共有していて、違うのは Cookie の名前だけだった ──
# そのために同じ人が同じ機械で 2 回ログインしていた。
#
# 入れ替えの日、教員コンソールに入っていた人は 1 度だけログインし直す
# （古い名前の Cookie は誰も読まない）。セッション自体は残っている。
# 受け付ける `Host`（#116）。コンマ区切り。既定は素通し（`*`）。
ENV_ALLOWED_HOSTS = "AIJUDGE_ALLOWED_HOSTS"
# アクセスログに残さない経路。課題文中の画像だけ ── 教員の操作は数が少なく、
# **誰がどの提出を開いたかは残す方に価値がある**（盲検の抽出や再確認の経緯）。
# CSS も残さない ── 1 ページ 1 行増えるだけで、内容は毎回同じ。
QUIET_PATHS = ("/images/", "/static/")
# 「いま使っている人数」を使い回す秒数（画面ごとの再集計を避ける）。
ACTIVE_USERS_CACHE_SECONDS = 10.0

SESSION_COOKIE = "aijudge_session"
DEFAULT_TENANT = "ten_" + "0" * 32
# Google の認可コードフローの間だけ生きる短命 Cookie（#124・#125）。
# state・nonce の突き合わせにセッションを使わない ── まだ利用者が
# 誰かも決まっていない段階だから。
OIDC_STATE_COOKIE = "aijudge_oidc_state"


def _login_label(state) -> str:
    """ログインボタンの文言を引く（#209）。

    **失敗の画面でも同じ文言を出す。** ここで既定に落とすと、認証に失敗した
    ときだけボタンの名前が変わり、利用者には「別のログイン」に見える。
    """
    with state.database.unit_of_work() as uow:
        settings = uow.identity.get_oidc_settings(TenantId(DEFAULT_TENANT))
    return settings.login_label if settings else DEFAULT_LOGIN_LABEL


def _external_url(request: Request, path: str) -> str:
    """逆プロキシ越しでも正しい絶対 URL を作る（#125）。

    Google に渡す redirect_uri は、事前に登録した値と完全一致しなければ
    ならない。`X-Forwarded-*` はクライアントが決められる値だが、`Host` の
    検査（#116）と同じ前提 ── 学内などの届く先を絞った経路にこのアプリを
    置く運用なので、ここでも同じだけ信じる。
    """
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (
        (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
        )
        .split(",")[0]
        .strip()
    )
    return f"{scheme}://{host}{prefixed(path)}"


class Console:
    """コンソールの状態。

    **採点機能を持たない。** 採点はワーカーの仕事で、ここからは呼べない。
    呼べるようにしておくと、いつかどこかの経路でレビューが採点を起動し、
    測定用データの入力が採点の前提条件に戻る（ADR 0007）。
    """

    def __init__(
        self,
        database: Database,
        artifact_store: ArtifactStore,
        *,
        profiles_dir: Path,
        video_store: StreamingArtifactStore | None = None,
        observations: ObservationFileStore | None = None,
        learner_url: str = "",
        learner_port: int = 8766,
    ) -> None:
        self.database = database
        self.store = artifact_store
        # 動画の置き場所（学習者アプリと同じディレクトリを指す）。
        self.video_store = video_store
        self.profiles_dir = profiles_dir
        self.observations = observations
        # 学習者アプリの場所（#103）。**空なら、開いているホスト名のまま
        # ポートだけ変えて渡す**（#114）── 決め打ちの名前へ渡すと、その名前で
        # 開いていない人の Cookie が付いていかない。
        self.learner_url = learner_url.rstrip("/")
        self.learner_port = learner_port
        self._rates: dict[str, float] = {}
        # 課題版 → 確認後に返す回か（`returned_after_review`）。
        self._held_versions: dict[str, bool] = {}
        self._registry: EvaluatorRegistry | None = None
        self._ai_judged: dict[tuple[str, str], bool] = {}
        # 保存のあとに一度だけ出す知らせ（`aijudge_reviewconsole.notices`）。
        # 以前は `last_*` の 8 属性でコース単位に持ち、読んでも消さなかったので、
        # 同じコースの別の教員にも出て、開き直すたびに出続けた。
        self.notices = Notices()
        # 「いま使っている人数」の使い回し。**画面を開くたびに DB を数えない** ──
        # 教員の画面は 1 ページごとに上部バーでこれを出し、自動更新も取り直す。
        self._active_users: dict[str, tuple[float, ActiveUsers]] = {}
        self._active_users_lock = threading.Lock()

    def active_users(self, tenant_id: TenantId) -> ActiveUsers:
        """いま使っている人数（直近の操作があった利用者）。短い間だけ使い回す。"""
        key = str(tenant_id)
        now = time.monotonic()
        with self._active_users_lock:
            cached = self._active_users.get(key)
            if cached is not None and now - cached[0] < ACTIVE_USERS_CACHE_SECONDS:
                return cached[1]
        with self.database.unit_of_work() as uow:
            counted = AuthService(uow.identity, audit=uow.audit).active_users(tenant_id)
        with self._active_users_lock:
            self._active_users[key] = (now, counted)
        return counted

    def blind_sample_rate(self, subject_profile: str) -> float:
        """科目プロファイルが宣言した blind 抽出率。

        読めない場合は 0 とする。**測定のためにレビューを止めない。**
        抽出されないだけで運用は続く。
        """
        if subject_profile not in self._rates:
            try:
                rate = load_profile(
                    self.profiles_dir / f"{subject_profile}.yaml"
                ).measurement.blind_sample_rate
            except Exception:
                rate = 0.0
            self._rates[subject_profile] = rate
        return self._rates[subject_profile]

    def _evaluator_registry(self) -> EvaluatorRegistry:
        """上書きの検査に使う評価器の登録簿。初めて要るときに一度だけ読む。"""
        if self._registry is None:
            self._registry = EvaluatorRegistry().load_installed()
        return self._registry

    def judged_by_ai(self, course: Course, task_version_id: object, uow: Any = None) -> bool:
        """この課題版の採点で、AI が判定する観点があるか（実効設定で見る）。

        **AI が何も判定しない課題は blind 採点の母集団に入れない**（決定的評価器
        だけのアンケート等）。blind は AI と人の一致度を測るためのもので（ADR 0005）、
        測る相手が無い提出に求めても手間が増えるだけである。`uow` が無ければ
        自分で開く。結果は課題版（不変）とコースの上書きごとに覚える ── 一覧の
        1 頁・帯の数え上げのどちらも、課題版の数だけ引けば済む。
        読めないとき（課題版・プロファイル）は True ── **今までどおり抽出する**側に倒す。
        """
        key = (str(task_version_id), json.dumps(course.grading_overrides or {}, sort_keys=True))
        cached = self._ai_judged.get(key)
        if cached is not None:
            return cached
        if uow is None:
            with self.database.unit_of_work() as opened:
                return self.judged_by_ai(course, task_version_id, opened)
        version = uow.tasks.get_version(task_version_id)
        judged = True
        if version is not None:
            try:
                base = load_profile(self.profiles_dir / f"{version.subject_profile}.yaml")
                profile = (
                    effective_profile(base, course.grading_overrides, self._evaluator_registry())
                    if course.grading_overrides
                    else base
                )
                judged = judged_by_ai(version.criteria, profile.ai_evaluators)
            except Exception:
                judged = True
        self._ai_judged[key] = judged
        return judged

    def needs_blind_mark(
        self,
        submission: Submission,
        course: Course,
        *,
        task_version_id: object = None,
        uow: Any = None,
    ) -> bool:
        """blind 採点の対象か。**抽出は提出 ID のハッシュで決める**（教員の
        選択ではない・ADR 0005）。

        教員・TA 自身の試行は母集団から外す（#108）。一致度は「AI の判定が
        学習者の提出に対してどれだけ人と合うか」であって、教員が動作確認で
        通した入力は測りたいものではない。AI が何も判定しない課題も外す
        （`judged_by_ai`）。`task_version_id` は採点した版（提出の版と違うとき）。
        """
        if submission.is_trial:
            return False
        if not is_blind_sample(str(submission.id), self.blind_sample_rate(course.subject_profile)):
            return False
        version_id = task_version_id or submission.task_version_id
        if self.returned_after_review(version_id, uow):
            return False
        return self.judged_by_ai(course, version_id, uow)

    def returned_after_review(self, task_version_id: object, uow: Any = None) -> bool:
        """この課題版の課題が、確認後に結果を返す回か（ADR 0033）。

        **こうした回は blind 採点の母集団に入れない**（ADR 0037）。教員が全件を読んで
        から返すので、AI を見る前に段階を付ける手順を前に置いても、手間が増えるだけで
        確認は省けない。課題（`Task`）の設定なので版の数だけ引けば済むが、版から
        課題を引く手間を一覧の行ごとに払わないよう、版 ID ごとに覚える。設定を
        変えたら再起動まで古い値が残るが、回の途中で切り替えるものではない。
        読めないときは偽 ── **今までどおり抽出する**側に倒す。
        """
        key = str(task_version_id)
        cached = self._held_versions.get(key)
        if cached is not None:
            return cached
        if uow is None:
            with self.database.unit_of_work() as opened:
                return self.returned_after_review(task_version_id, opened)
        held = False
        version = uow.tasks.get_version(task_version_id)
        if version is not None:
            task = uow.tasks.get_task(version.task_id)
            held = bool(task is not None and task.results_after_review)
        self._held_versions[key] = held
        return held

    def source_of(self, submission: Submission) -> str:
        """提出物を本文として読む。**読めるものだけ**（#75）。

        以前は種別を見ずに `decode` していたので、画像や PDF の提出は化けた
        バイナリとして並んだ。**人が採点する画像・PDF 課題では、中身が
        見られないと採点そのものができない。**
        """
        for artifact in submission.gradable_artifacts:
            if artifact.kind in INLINE_KINDS or artifact.kind is ArtifactKind.DOCX:
                return ""
            try:
                return self.store.get(artifact.storage_key).decode("utf-8", "replace")
            except Exception:  # pragma: no cover - ストアが読めない状況
                return ""
        return ""

    def files_of(self, submission: Submission) -> tuple[dict[str, object], ...]:
        """提出物を画面に出すための行。種別が出し方を決める。"""
        return tuple(
            {
                "id": str(artifact.id),
                "filename": artifact.filename or "提出物",
                "is_image": artifact.kind is ArtifactKind.IMAGE,
                "is_pdf": artifact.kind is ArtifactKind.PDF,
                "is_video": artifact.kind is ArtifactKind.VIDEO,
                # 保存期間を過ぎて消した動画（ADR 0020）。**教員にも同じ事実を
                # 出す。** 学生と違うことを言われると、どちらが本当か確かめる
                # ことになる（デモの帯と同じ理由）。
                "is_purged": artifact.is_purged,
            }
            for artifact in submission.gradable_artifacts
        )

    def transcripts_of(
        self, submission: Submission, run: GradingRun | None
    ) -> dict[str, dict[str, object]]:
        """原本ごとの書き起こし（#354）。**原本の隣に出すために要る。**

        画像も PDF も、採点が読んだのは**書き起こした本文**であって原本では
        ない（`_apply` が中身を差し替える）。教員が見ているのは原本なので、
        **採点の根拠と目の前のものが別物**になる ── 名前を読み違えた、図の
        キャプションが落ちた、といった食い違いは、両方を並べない限り見つけ
        ようがない。

        出所も添える（`engine` と `model_id`）。どの模型のどの版が起こした
        本文かは再現性の一部である（P8）。

        **取り出せなかったものも出す。** 失敗は `failed_reason` に入って
        いるので、空欄ではなく理由が読める。
        """
        if run is None:
            return {}
        known = {str(artifact.id) for artifact in submission.artifacts}
        rows: dict[str, dict[str, object]] = {}
        for extraction in run.extractions:
            if extraction.artifact_id not in known:
                continue
            rows[extraction.artifact_id] = {
                "text": extraction.text.decode("utf-8", "replace"),
                "engine": extraction.engine,
                "model_id": extraction.model_id,
                "failed_reason": extraction.failed_reason,
            }
        return rows

    def refresh_observations(
        self,
        submission: Submission,
        run: GradingRun,
        task_version: TaskVersion,
        *,
        subject_profile: str,
        mark: BlindMark | None,
        review: HumanReview | None,
        blind_corrected: bool = False,
    ) -> None:
        """観測を書き直す。**失敗してもレビューは成立させる。**

        観測は投影であって記録の正本ではない（正本は DB 側）。測定の都合で
        レビューを落とさない（ADR 0007）。
        """
        if self.observations is None:
            return
        # 教員・TA 自身の試行は測定に入れない（#108）。観測は κ の証拠なので、
        # 学習者の提出でないものが混ざると、測った一致度がその分だけ嘘になる
        # （ADR 0005 が `Finalization` と `HumanReview` を分けたのと同じ理由）。
        if submission.is_trial:
            return
        try:
            codes = {criterion.id: criterion.code for criterion in task_version.criteria}
            human_levels = (
                None
                if mark is None
                else {
                    codes[criterion_id]: level
                    for criterion_id, level in mark.levels.items()
                    if criterion_id in codes
                }
            )
            self.observations.save(
                project_observations(
                    run,
                    task_version,
                    subject_profile=subject_profile,
                    task_name=str(task_version.task_id),
                    submission=str(submission.id),
                    observed_at=datetime.now(UTC),
                    human_levels=human_levels,
                    blind=mark is not None,
                    marker=None if mark is None else str(mark.grader_id),
                    # 訂正した blind 採点（ADR 0031）。`mark` は訂正を当てた後の値。
                    blind_corrected=blind_corrected,
                    # 「教員が機械の判定を直したか」。blind からの移動ではない。
                    machine_corrected=(None if review is None else not review.agreed),
                )
            )
        except Exception:
            return


def _state(request: Request) -> Console:
    return request.app.state.aijudge  # type: ignore[no-any-return]


def current_principal(request: Request) -> Principal | None:
    """Cookie のセッションから主体を引く。1 要求につき 1 回（`aijudge_webapp`）。"""
    return webapp.current_principal(
        request, cookie=SESSION_COOKIE, resolve=partial(_resolve_session, request)
    )


def _resolve_session(request: Request, token: str) -> Principal | None:
    with _state(request).database.unit_of_work() as uow:
        # **自動更新の取得（`X-Aijudge-Live`）は「操作」に数えない。** 数えると、開いたままの
        # 画面が全員「使用中」に見える（「いま使っている人数」・`AuthService.active_users`）。
        principal = AuthService(uow.identity, audit=uow.audit).resolve(
            token, touch=not notices.live_poll.get()
        )
        uow.commit()
        return principal


def require_principal(request: Request) -> Principal:
    principal = current_principal(request)
    if principal is None:
        raise webapp.LoginRequired()
    return principal


Me = Annotated[Principal, Depends(require_principal)]


def _page_href(base: str, filters: Filters) -> Callable[[int], str]:
    """頁の行き先を作る（#255）。**いまの絞り込みをそのまま載せる。**

    絞り込みは URL に載っている（`submissions.py`）ので、頁を送るときも
    落とさずに運ぶ ── 落とすと、2 頁目でコース全体に戻る。
    """
    carried = {
        "unit": filters.unit,
        "task": filters.task,
        "learner": filters.learner,
        "role": filters.role,
        "state": filters.state,
        "adopted": "1" if filters.adopted else "",
    }

    def href(number: int) -> str:
        query = {key: value for key, value in carried.items() if value}
        query["page"] = str(number)
        return f"{base}?{urlencode(query)}"

    return href


#: 採点の待ちの見出し（段階・列 → 画面の呼び名）。知らない組は段階の名前のまま出す。
_QUEUE_LABELS: dict[tuple[str, str], str] = {
    ("deterministic", "default"): "テスト実行",
    ("deterministic", "transcription"): "書き起こし",
    ("ai", "default"): "AI 評価",
}


def create_app(console: Console, *, min_sample_size: int = 30) -> FastAPI:
    # **API の説明ページを出さない**（2026-09-27）。FastAPI の既定では `/docs`・`/redoc`・
    # `/openapi.json` がログインなしで開き、全ルートと各経路の入力の形が誰にでも読めた
    # （運用機で 200 を返していた）。使っている人はいない ── API を使う人にはリポジトリの
    # 文書がある。ルートの写し（`tests/routes_*.txt`）が、戻ったときに落とす。
    app = FastAPI(
        title="aiJudge instructor console", docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.aijudge = console

    # 共有の CSS（#184）。**mount 先に接頭辞は付けない** ── 逆プロキシが
    # 接頭辞を落として渡すので、アプリ自身は常にルート直下で受ける
    # （リンク側だけが `root_prefix()` を足す・`urls.py` と同じ考え方）。
    app.mount(webui.STATIC_MOUNT, StaticFiles(directory=webui.ASSETS_DIR), name="static")

    # セッションが切れたページは、JSON の 401 ではなくログイン画面へ送り、
    # ログイン後に元のページへ戻す（`aijudge_webapp.login_return`）。戻り先は
    # 接頭辞なしで持ち、`Location` を作るときに接頭辞を足す。
    webapp.install_login_return(app, prefix=root_prefix)

    # **`Host` を 1 か所で検査する**（#116）。`Host` も `X-Forwarded-*` も
    # クライアントが決められるので、通してしまうと、それを読む全ての処理が
    # 同じ穴を持つ（相手側へのリンク・絶対 URL の生成）。
    #
    # 既定は素通し（`*`）。**間違った既定は運用を黙って壊す** ── 名前が
    # 分かるのは運用者だけなので、逆プロキシを前に立てるときに設定する
    # （`docs/RUNNING.md`）。
    allowed = [h.strip() for h in os.environ.get(ENV_ALLOWED_HOSTS, "*").split(",") if h.strip()]
    if allowed and allowed != ["*"]:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed)

    # 状態を変える要求は同じオリジンからだけ（#413）。SameSite=Lax は同じ
    # サイトの別ホストからの POST を止めない。
    app.add_middleware(SameOriginMiddleware)

    # 自動更新の取得（`X-Aijudge-Live`）は、一度だけ出す知らせを消さない（`live_poll.py`）。
    app.add_middleware(LivePollMiddleware)

    # アクセスログと相関 ID（ADR 0016）。**一番外側に置く** ── `add_middleware`
    # は後から足した方が外になるので、Host 検査より後に書く。弾かれた要求も
    # 記録に残す必要がある。
    #
    # これが無かったので、web の提出とワーカーの失敗を突き合わせられなかった
    # （#60 / #80、`docs/RUNNING.md`）。
    app.add_middleware(RequestContextMiddleware, quiet_paths=QUIET_PATHS)

    # 管理画面（コース・課題・受講）。再確認の依頼とは別の関心事だが、
    # 教員に 2 つの Web アプリを使わせないため同じアプリに載せる。
    from .manage import register as register_manage

    app.include_router(register_manage(TEMPLATES))

    # 課題を足す API。非対話の呼び出し元（移行のエージェント）のための入口で、
    # 認証は API トークン。**Cookie を見ない**ので CSRF の経路が無い。
    from .api import register as register_api

    app.include_router(register_api())

    # IDE の作業の記録（ADR 0023）。**教員だけ**が見られ、見たことは監査に残る。
    # **問題セット・問題の入口を先に載せる。** 後にすると `/activity/units` が
    # 学習者の画面（`/activity/{learner_id}`）に先に当たって 404 になる。
    from .activity import register as register_activity
    from .activity_by_problem import register as register_activity_by_problem

    app.include_router(register_activity_by_problem(TEMPLATES))
    app.include_router(register_activity(TEMPLATES))

    # 提出どうしの類似（#203・ADR 0029）。**教員だけ**が見られ、見たことは監査に残る。
    from .similarity import register as register_similarity

    app.include_router(register_similarity(TEMPLATES))

    # 成績の一覧と CSV（2026-10-26）。画面は TA も、CSV は教員だけ（書き出しは監査に残る）。
    from .grades import register as register_grades

    app.include_router(register_grades(TEMPLATES))

    @app.get("/online-users")
    def online_users(request: Request) -> JSONResponse:
        """上部バーの「オンライン N 人」を取り直す（`live.js`）。**人数だけ** ── 名前は出さない。

        `live.js` は `X-Aijudge-Live` を付けて呼ぶので、この取得自体は「操作」に数えない
        （数えると、画面を開いているだけで自分が使用中になり続ける）。
        """
        principal = require_principal(request)
        counted = console.active_users(principal.tenant_id)
        return JSONResponse(
            {
                "total": counted.total,
                "staff": counted.staff,
                "learners": counted.learners,
                "window_minutes": counted.window_minutes,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/rail-fragment", response_class=HTMLResponse)
    def rail_fragment(request: Request, course_id: str = "", path: str = "") -> HTMLResponse:
        """左の帯だけを返す（`live.js` が件数を取り直す）。

        ページ全体を取り直さない ── `/review/…` のような、開くだけで状態が動きうる画面を
        定期的に描き直さずに、どの画面でも帯の件数を新しくできる。組み立ては
        `rail_context` と同じ（`rail_for`）で、認可も帯が自分で確かめる。
        """
        require_principal(request)
        rail = rail_for(request, course_id=course_id or None, path=path)
        if rail is None:
            return HTMLResponse("", status_code=204)
        html = TEMPLATES.get_template("_rail.html").render({"rail": rail})
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    # -- ログイン ----------------------------------------------------------
    #
    # **既定の導線は Google（#121・#125）。** ローカルパスワードは
    # `/auth/local` の隠し経路にのみ残す（`admin` 専用、#127）。トップの
    # ログイン画面（このページ）からはリンクしない。

    @app.get("/login", response_class=HTMLResponse)
    def login_form(
        request: Request,
        changed: str = "",
        error: str = "",
        next_: str = Query("", alias="next"),
    ) -> HTMLResponse:
        with console.database.unit_of_work() as uow:
            settings = uow.identity.get_oidc_settings(TenantId(DEFAULT_TENANT))
        return TEMPLATES.TemplateResponse(
            request,
            "login.html",
            {
                "error": error or None,
                "changed": bool(changed),
                "google_configured": settings is not None,
                # 機関ごとの呼び名（#209）。未設定なら既定が出る。
                "login_label": settings.login_label if settings else DEFAULT_LOGIN_LABEL,
                "next": webapp.safe_next(next_),
            },
        )

    @app.get("/auth/login")
    def auth_login(request: Request, next_: str = Query("", alias="next")) -> Response:
        """Google の認可エンドポイントへ渡す（#124・#125）。"""
        with console.database.unit_of_work() as uow:
            settings = uow.identity.get_oidc_settings(TenantId(DEFAULT_TENANT))
        if settings is None:
            # ボタンは未設定なら出していないはずだが、URL を直接叩かれても
            # 静かに戻すだけにする（エラー画面にするほどのことではない）。
            return RedirectResponse("/login", status_code=303)
        url, state, nonce = GoogleOidcProvider().authorization_url(
            settings, redirect_uri=_external_url(request, "/auth/callback")
        )
        response = RedirectResponse(url, status_code=303)
        cookie_kwargs = session_cookie_kwargs(
            forwarded_proto=request.headers.get("x-forwarded-proto")
        )
        response.set_cookie(OIDC_STATE_COOKIE, f"{state}:{nonce}", max_age=600, **cookie_kwargs)
        webapp.keep_next(response, webapp.safe_next(next_), cookie_kwargs)
        return response

    @app.get("/auth/callback", response_class=HTMLResponse)
    def auth_callback(
        request: Request, code: str = "", state: str = "", error: str = ""
    ) -> Response:
        # **文言はここで一度だけ引く**（#212）。`failed()` の中で引くと、
        # 呼び出し口の多くは既に unit_of_work を開いており、その内側で
        # もう 1 つ開くことになる ── SQLite は接続を 1 本しか持たない
        # （`StaticPool`）ので、内側を閉じた時点で外側の取引が終わる。
        # いまは失敗の経路に書き込みが無いので害は出ていないが、
        # 次に書き込みを足した人が踏む。
        label = _login_label(console)

        def failed(message: str) -> Response:
            response = TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {
                    "error": message,
                    "changed": False,
                    "google_configured": True,
                    "login_label": label,
                    # 押し直したときにも元のページへ戻れるように、預かりを画面へ戻す。
                    "next": webapp.kept_next(request),
                },
                status_code=401,
            )
            response.delete_cookie(OIDC_STATE_COOKIE, path="/")
            response.delete_cookie(webapp.NEXT_COOKIE, path="/")
            return response

        if error:
            return failed("Google 側でログインできませんでした。もう一度お試しください")

        expected_state, _, expected_nonce = request.cookies.get(OIDC_STATE_COOKIE, "").partition(
            ":"
        )
        if not code or not expected_state:
            return failed("ログインの状態を確認できませんでした")

        with console.database.unit_of_work() as uow:
            settings = uow.identity.get_oidc_settings(TenantId(DEFAULT_TENANT))
            if settings is None:
                return failed("Google ログインは設定されていません")
            try:
                identity = GoogleOidcProvider().exchange_code(
                    settings,
                    code=code,
                    redirect_uri=_external_url(request, "/auth/callback"),
                    expected_state=expected_state,
                    actual_state=state,
                    expected_nonce=expected_nonce,
                )
            except AuthenticationFailed as exc:
                return failed(str(exc))

            _, token = AuthService(
                uow.identity,
                audit=uow.audit,
                request_id=request_id_of(request),
                source_ip=source_ip_of(request),
            ).login_with_google(tenant_id=TenantId(DEFAULT_TENANT), identity=identity)
            uow.commit()

        # ログインし直した人は、開いていたページへ戻す（`aijudge_webapp.login_return`）。
        response = RedirectResponse(webapp.kept_next(request) or "/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            **session_cookie_kwargs(forwarded_proto=request.headers.get("x-forwarded-proto")),
        )
        response.delete_cookie(OIDC_STATE_COOKIE, path="/")
        response.delete_cookie(webapp.NEXT_COOKIE, path="/")
        return response

    # -- ローカルパスワードログイン（隠し経路。#121・#125）-------------------
    #
    # `admin`（#127）専用の抜け道。URL を知っている人だけが辿り着く ──
    # トップのログイン画面（`/login`）からは意図的にリンクしない。

    @app.get("/auth/local", response_class=HTMLResponse)
    def local_login_form(
        request: Request, changed: str = "", next_: str = Query("", alias="next")
    ) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "login_local.html",
            {"error": None, "changed": bool(changed), "next": webapp.safe_next(next_)},
        )

    @app.post("/auth/local")
    def local_login(
        request: Request,
        login: Annotated[str, Form()],
        password: Annotated[str, Form()],
        next_: Annotated[str, Form(alias="next")] = "",
    ) -> Response:
        back = webapp.safe_next(next_)
        with console.database.unit_of_work() as uow:
            try:
                _, token = AuthService(
                    uow.identity,
                    audit=uow.audit,
                    request_id=request_id_of(request),
                    source_ip=source_ip_of(request),
                ).login(tenant_id=TenantId(DEFAULT_TENANT), login=login, password=password)
            except AuthenticationFailed as exc:
                # **失敗も commit する。** 監査行は操作と同じトランザクションに
                # 載っているので、ここで巻き戻すと失敗の記録ごと消える ──
                # そして失敗の記録こそ、総当たりに気づくための行である
                # （ADR 0016）。巻き戻すべき「操作」はここには無い。
                uow.commit()
                return TEMPLATES.TemplateResponse(
                    request,
                    "login_local.html",
                    {"error": str(exc), "next": back},
                    status_code=401,
                )
            uow.commit()
        response = RedirectResponse(back or "/", status_code=303)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            **session_cookie_kwargs(forwarded_proto=request.headers.get("x-forwarded-proto")),
        )
        return response

    @app.post("/logout")
    def logout(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            with console.database.unit_of_work() as uow:
                AuthService(
                    uow.identity,
                    audit=uow.audit,
                    request_id=request_id_of(request),
                    source_ip=source_ip_of(request),
                ).logout(token)
                uow.commit()
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # -- 担当コースとコースのメニュー ----------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> Response:
        """担当コースの一覧。**開かずに判断できるだけの情報を出す**（`overview.py`）。

        コード・コース名・学期の 3 列だけでは、どのコースに用があるのかを
        全部開くまで判断できない。
        """
        principal = current_principal(request)
        if principal is None:
            return RedirectResponse("/login", status_code=303)
        with console.database.unit_of_work() as uow:
            auth = AuthService(uow.identity, audit=uow.audit)
            courses = []
            attending = []
            # テナント管理者かはコースの受講に頼らず利用者自身の属性で決まる
            # （#128）。`courses_for` も管理者には全コースを返すので、下の
            # ループは受講登録の無いコースも普通に回す。
            is_admin = principal.is_tenant_admin
            for course in auth.courses_for(principal.tenant_id, principal.user_id):
                enrollment = uow.identity.find_enrollment(course.id, principal.user_id)
                if _can_grade(auth, course.id, principal):
                    courses.append(course)
                else:
                    # **受講しているコースも出す**（#103）。役割はコースごとに
                    # 決まるので、同じ人が「A では学習者・B では教員」になる。
                    # 出さないと、その人は入口が 2 つあること自体に気づけない。
                    attending.append(
                        {"course": course, "role": None if enrollment is None else enrollment.role}
                    )
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            {
                "me": principal,
                "digests": digests_for(
                    console.database,
                    courses,
                    blind_rate=console.blind_sample_rate,
                    judged_by_ai=console.judged_by_ai,
                ),
                # 採点しないコース（学習者として取っているもの）。
                "attending": attending,
                # 学習者アプリの場所。**設定されていなければ案内だけ出す** ──
                # 1 台で両方動かしている運用では相手の URL を機械は知らない。
                "learner_url": webapp.counterpart_url(
                    request, configured=console.learner_url, port=console.learner_port
                ),
                # コースを作れるのは管理者だけ。作る口をここに置くのは、
                # 入口が 2 つあること自体が分かりにくさの元だったから。
                "is_admin": is_admin,
                "profiles": sorted(path.stem for path in console.profiles_dir.glob("*.yaml")),
                # 学期の選択肢（#167）。**画面で並べる値をコードから取る** ──
                # 書き写すと、区分を増やした日に画面だけが古い一覧を出す。
                # 年度は今年度から 3 つ（`offered_years`）。
                "term_years": offered_years(),
                "term_divisions": DIVISIONS,
            },
        )

    @app.get("/courses/{course_id}", response_class=HTMLResponse)
    def course_menu(request: Request, course_id: str, me: Me) -> HTMLResponse:
        """コースの入口 ──**問題セットの一覧**（#300）。

        見出しも帯の項目名も「問題セット」で揃える。一覧はここ 1 か所にしか
        無く、日程も確定の進み具合もこの行で読む。

        1 枚に全部（自動確定・受講者・プロファイル）を積むと、教員は
        「第 3 回の締切を直す」ために縦に長い画面を目で探すことになる ──
        共通設定と、問題セットごとの設定は、それぞれの画面に分けてある。
        """
        # **この画面はコースの状態だけを持つ**（#189・ADR 0017）。行き先が
        # 左の帯へ移ったので、その行に添えていた数え上げ ── 提出の総数・
        # 異議の件数・blind の待ち・未承認の課題・受講者数・知識要素の数 ──
        # はここでは要らなくなった。**引かない分は払わない。**
        # 止まっている件数も引く ── 「要対応」は待ちを数えない（2026-10-01）。
        breakdown = pending_breakdown(console.database, CourseId(course_id))
        with console.database.unit_of_work() as uow:
            # **採点を担当していない人には開かせない。** 以前はこの検査が
            # `_queue_rows`（異議の件数を数えるついで）に載っていたので、
            # 数え上げを外した拍子に一緒に消えかけた ── 認可は数え上げの
            # 副産物にしない。**存在しないふりをする**（403 ではなく 404）
            # ── 担当していないコースについては、あることも知らせない。
            auth = AuthService(uow.identity, audit=uow.audit)
            try:
                viewer = auth.require_grader(CourseId(course_id), me.user_id)
            except PermissionDenied as exc:
                raise HTTPException(status_code=404, detail="コースが見つかりません") from exc
            course = uow.identity.get_course(CourseId(course_id))
            if course is None:
                raise HTTPException(status_code=404, detail="コースが見つかりません")
            units = load_units(
                uow,
                course,
                pending=breakdown.total,
                stalled=breakdown.stalled,
                viewer=viewer,
            )
            enrollment = uow.identity.find_enrollment(course.id, me.user_id)
        return TEMPLATES.TemplateResponse(
            request,
            "course_menu.html",
            {
                "me": me,
                "course": course,
                "units": units,
                # 直前に片付けた問題セットの内訳（#59・#82）。**件数の合計では
                # 足りない** ── 1 回の操作で課題ごとに削除と取り下げに
                # 分かれるので、何がどちらになったのかが言えなくなる。
                # 片付けた直後の着地点がこの画面なので、ここに出す。
                "last_clear": console.notices.take(me.user_id, course.id, notices.UNIT_CLEARED),
                # TA にはコースの設定を開かせない（`manage/` の権限と揃える）。
                # **テナント管理者は受講登録が無くても管理できる**（#128）。
                "can_manage": me.is_tenant_admin
                or (enrollment is not None and enrollment.role in INSTRUCTOR_ROLES),
            },
        )

    # -- 待ち行列 ----------------------------------------------------------

    @app.get("/courses/{course_id}/queue", response_class=HTMLResponse)
    def queue(request: Request, course_id: str, me: Me) -> HTMLResponse:
        course, rows, marked_count = _queue_rows(console, me, CourseId(course_id))
        with console.database.unit_of_work() as uow:
            # 対応済みの依頼も出す（#102）。**待ち行列の下に置く** ── 上に
            # 混ぜると、手を動かす必要があるものが埋もれる（ADR 0009）。
            resolved = _resolved_rows(uow, course.id)
        return TEMPLATES.TemplateResponse(
            request,
            "queue.html",
            {
                "me": me,
                "course": course,
                "section": {"label": "再確認の依頼", "href": f"/courses/{course.id}/queue"},
                "rows": rows,
                "resolved": resolved,
                "marked_count": marked_count,
                "min_sample_size": min_sample_size,
            },
        )

    @app.get("/courses/{course_id}/submissions", response_class=HTMLResponse)
    def submissions_page(
        request: Request,
        course_id: str,
        me: Me,
        unit: str = "",
        task: str = "",
        learner: str = "",
        role: str = "",
        state: str = "",
        adopted: int = 0,
        page: int = 1,
    ) -> HTMLResponse:
        """提出の一覧。**実際に何が出ているかを見る場所**（`submissions.py`）。

        待ち行列と確定処理は手を動かす必要があるものだけを出すので、全提出は
        そこに混ぜない。絞り込みは URL に載せる ── 絞った結果をそのまま TA や
        学生に渡せる。
        """
        course, _rows, _marked = _queue_rows(console, me, CourseId(course_id))
        viewer = _grader_role(console, me, course.id)
        moment = datetime.now(UTC)
        with console.database.unit_of_work() as uow:
            units = load_units(uow, course, now=moment, viewer=viewer)
            # 見せない課題（TA にとっての公開前の試験）。問題セットの選択肢から
            # 外すだけでは、課題 ID を URL に載せれば一覧に出てしまう。
            hidden_tasks = frozenset(
                str(task_obj.id)
                for task_obj in uow.tasks.list_for_course(course.id)
                if not may_see(task_obj, viewer, now=moment)
            )
        # **問題セットを選んだら、問題の選択肢もそのセットに絞る。** 全課題を
        # 並べたままにすると、選んだセットに無い問題を選べてしまい、結果が
        # 常に空になる（教員には絞り込みが壊れたように見える）。
        #
        # 問題セットの選択肢そのものは絞らない ── 絞ると別のセットに移れなくなる。
        choices = tuple(group for group in units if not unit or group.key == unit)
        if unit:
            known = {str(task_obj.id) for group in choices for task_obj, _v in group.tasks}
            if task not in known:
                task = ""
        filters = Filters(
            unit=unit,
            task=task,
            learner=learner.strip(),
            role=role,
            state=state,
            adopted=bool(adopted),
            hidden_tasks=hidden_tasks,
        )
        # **絞り込んでから読む**（#247）。問題セット・問題・学習者は問い合わせに
        # 載るので、普段の表示は数十〜数百行になり上限にはまず当たらない。
        # 載らない条件（状態・採用・役割）はここで絞る ── **何を出すかを
        # 決めるのはこの 1 行**で、保存層の絞り込みは読む量を減らすだけである
        # （模型の実装は課題で絞れないが、それでも結果は変わらない）。
        with console.database.unit_of_work() as uow:
            # **全件は数えて訊く**（#219）。読んだ行から数えると、絞り込んだ
            # 表示では「全 N 件」が絞り込み後の数に化ける。
            counts = uow.submissions.count_for_course(course.id)
            # **図は一覧とは別に読む**（#253）。一覧に上限が要るのは描くから
            # で、図に上限は要らない ── 同じ行から作っている限り、切られた
            # 分布がコース全体の分布として読まれる（#233）。
            scored = load_scored(uow, course, filters)
            # **図の読み出しを一覧にも渡す。** 採用提出はコース全体で決まる
            # ので、頁の中だけ見て決めると「この頁でいちばん高い提出」に
            # なる（#255・#256）。同じものを二度読まない。
            adoption = load_adoption(uow, course, scored)
            listing = load_rows(uow, course, filters, scored=scored, adoption=adoption, page=page)
        # SQL で頁を切れたときは既に絞れている（`load_rows`）。切れなかった
        # ときも `load_rows` の中で絞って頁にしてある。
        shown = listing.rows
        # **blind 抽出に当たった提出は隠さずに印を付ける**。一覧の
        # 「確認する」は `reveal` へ飛ぶが、抽出済みで blind 採点がまだ無い
        # 提出は `/blind` へ回されるので、印が無いと TA には「なぜか AI の
        # 判定が無い別の画面に飛ばされた」と見える。一覧から外す案は取らない
        # ── 一覧は「実際に何が出ているか」を見る場所で、抽出は提出 ID の
        # ハッシュで決まるので、消えた行の理由を誰にも説明できない。しかも
        # blind は任意の作業なので、誰も付けなければその提出は永久に出ない。
        # 判定は表示する頁ぶんだけ（1 頁の行数は `PAGE_SIZE`）。
        with console.database.unit_of_work() as uow:
            blind_pending = {
                str(row.submission.id)
                for row in shown
                if console.needs_blind_mark(row.submission, course, uow=uow)
                and uow.reviews.find_blind_mark(row.submission.id) is None
            }
            # IDE からの提出の出どころ（設計書 §9）。**受付終了時の自動提出は
            # 本人が押した提出ではない**ので、一覧で見分けられるようにする。
            ide_origins = {
                str(row.submission.id): link.origin.value
                for row in shown
                if (link := uow.ide_links.for_submission(row.submission.id)) is not None
            }
            # **いまの採点の待ち（全コース・2026-11-13）。** ワーカーはコースを
            # またいで共有しているので、混んでいるかはキュー全体で見るしかない。
            # 件数だけを出し、どのコースのジョブかは出さない。
            queue_load = [
                (_QUEUE_LABELS.get((row.phase.value, row.lane.value), row.phase.value), row)
                for row in uow.jobs.load(datetime.now(UTC))
            ]
        return TEMPLATES.TemplateResponse(
            request,
            "submissions.html",
            {
                "queue_load": queue_load,
                # 提出の一覧は 5 秒ごとに取り直す（2026-11-14）。試験・演習の最中に
                # 教員が提出の届き方と採点の進み具合を見張る画面で、既定の 30 秒では
                # 出したはずの提出が一覧に出るまで待たされる。ほかの画面は既定のまま。
                "live_interval_ms": SUBMISSIONS_LIVE_INTERVAL_MS,
                "me": me,
                "course": course,
                "section": {"label": "提出", "href": f"/courses/{course.id}/submissions"},
                "rows": shown,
                "page": listing.page,
                # **頁の行き先は絞り込みを持ち歩く**（#255）。条件を落として
                # 送ると、2 頁目を開いた瞬間に絞り込みが消える。
                "page_href": _page_href(
                    f"{root_prefix()}/courses/{course.id}/submissions", filters
                ),
                "total": counts.learner + counts.trial,
                "filters": filters,
                # 問題セットの選択肢は全部、問題の選択肢は選んだセットの中だけ。
                "units": units,
                "task_choices": choices,
                "roles": [role.value for role in Role],
                "states": STATE_LABELS,
                # **デモコースでは試行も数える**（#273）。そこには守るべき
                # 到達度が無く、分布もまた試す対象である。ただし役割で絞って
                # いるあいだは従来どおり ── 細い行は `submitted_as` を持たず、
                # 役割で絞れないので、数えると図と一覧の範囲がずれる。
                "chart": distribution_for(
                    scored,
                    filters,
                    adoption=adoption,
                    count_trials=_is_demo_course(course.id) and not filters.role,
                ),
                # 問題セットごと（絞っていれば問題ごと）の提出数（2026-12-24）。
                "submission_counts": submission_counts_for(
                    scored,
                    filters,
                    units,
                    adoption=adoption,
                    count_trials=_is_demo_course(course.id) and not filters.role,
                ),
                # **いつ提出されたか**（2026-10-22）。数える行は得点の分布と同じ
                # （試行の扱いも同じ）。公開と締切は問題か問題セットで絞ったときだけ
                # 渡す ── 絞っていなければ回ごとに違い、1 本の線では言えない。
                "timeline": timeline_for(
                    scored,
                    filters,
                    adoption=adoption,
                    count_trials=_is_demo_course(course.id) and not filters.role,
                    **_filtered_window(choices, filters),
                ),
                # **切れたことを画面が言う**（#233）。分布も同じ行から
                # 作るので、母数が全部でないことは図の側にも要る。
                "truncated": listing.truncated,
                "listing_limit": listing.limit,
                "blind_pending": blind_pending,
                "ide_origins": ide_origins,
                # 作業の記録は教員だけが開ける（TA にはリンクを出さない）。
                "can_view_activity": viewer in INSTRUCTOR_ROLES,
            },
        )

    def _filtered_window(choices: tuple, filters: Filters) -> dict[str, datetime | None]:
        """絞り込んだ問題（なければ問題セット）の公開と締切。選んでいなければ両方 None。

        公開が空なら提出開始で代える（どちらも学習者に出始める時刻）。
        """
        for group in choices:
            if filters.task:
                for task_obj, _version in group.tasks:
                    if str(task_obj.id) == filters.task:
                        return {
                            "opens_at": task_obj.opens_at or task_obj.submissions_open_at,
                            "due_at": task_obj.due_at,
                        }
            elif filters.unit and group.key == filters.unit:
                return {
                    "opens_at": group.opens_at or group.submissions_open_at,
                    "due_at": group.due_at,
                }
        return {"opens_at": None, "due_at": None}

    @app.get("/courses/{course_id}/read", response_class=HTMLResponse)
    def reading_queue(request: Request, course_id: str, me: Me) -> HTMLResponse:
        """人が読む（2026-11-14）。**blind 採点と手動確定の推奨を 1 つの画面に並べる。**

        手動確定が必須でなくなった（ADR 0034）ので、どちらも「教員が任意で 1 件ずつ
        読む提出の列」になった。仕事の場所を 1 つにまとめるが、**まとめるのは画面だけ**
        である。行ごとの開き先・記録・測定は分けたまま ── blind は AI を見ずに付ける
        画面へ、推奨は確定の画面へ開き、一致度に数えるのはハッシュで抽出した blind
        採点だけ（ADR 0005）。

        並べるものは 1 件の画面の帯と同じ関数で作る（`_blind_rows`・`_finalize_rows`）。
        両方に当たる提出は、確定の画面を開いても blind へ回される（抽出の門）ので、
        推奨の側でも blind へつなぐ。
        """
        course, blind_rows, marked_count = _blind_rows(console, me, CourseId(course_id))
        _course, manual_rows, _marked = _finalize_rows(console, me, CourseId(course_id))
        blind_ids = {str(row["submission"].id) for row in blind_rows}
        rows = [
            {**row, "kind": "blind", "href": work_href(WORK_BLIND, row["submission"].id)}
            for row in blind_rows
        ] + [
            {
                **row,
                "kind": "manual",
                "blind_first": str(row["submission"].id) in blind_ids,
                "href": work_href(
                    WORK_BLIND if str(row["submission"].id) in blind_ids else WORK_FINALIZE,
                    row["submission"].id,
                ),
            }
            for row in manual_rows
        ]
        # 課題の順に並べ直す。`sorted` は安定なので、同じ課題の中では blind が先に
        # 来る ── AI を見ずに読む方を先に済ませないと、推奨の側で判定を読んでしまう。
        ordered = _in_task_order(rows)
        return TEMPLATES.TemplateResponse(
            request,
            "reading_queue.html",
            {
                "me": me,
                "course": course,
                "section": {"label": "人が読む", "href": f"/courses/{course.id}/read"},
                "rows": ordered,
                "groups": _task_groups(ordered),
                "blind_rows": blind_rows,
                "manual_rows": manual_rows,
                # 最後の 1 件が blind の一致で確定したときは、ここに戻ってくる。
                "agreed": console.notices.take(me.user_id, course.id, notices.BLIND_AGREED),
                "marked_count": marked_count,
                "min_sample_size": min_sample_size,
            },
        )

    @app.get("/courses/{course_id}/manual")
    def manual_queue(course_id: str, me: Me) -> Response:
        """手動確定の一覧は「人が読む」にまとめた（2026-11-14）。古い URL は転送する。"""
        del me  # 権限は転送先で確かめる。
        return RedirectResponse(f"/courses/{course_id}/read", status_code=303)

    @app.get("/courses/{course_id}/finalize", response_class=HTMLResponse)
    def finalize_queue(request: Request, course_id: str, me: Me) -> HTMLResponse:
        """確定処理。**依頼が出なかった提出を閉じる導線**（ADR 0010）。

        再確認の依頼は学習者の申し出に答える仕事で、こちらは残りを閉じる
        仕事である。学期末に成績が閉じるには後者が要る（依頼はごく一部に
        しか出ない）。粒度は 3 つ ── 提出ごと・問題ごと・問題セットごと。
        """
        course, rows, _marked = _queue_rows(console, me, CourseId(course_id))
        pending = pending_counts(console.database, course.id)
        viewer = _grader_role(console, me, course.id)
        with console.database.unit_of_work() as uow:
            units = load_units(uow, course, pending=pending, viewer=viewer)
            enrollment = uow.identity.find_enrollment(course.id, me.user_id)
        open_rows = list(_open_rows(console, course))
        # 課題ごとの内訳（手動・自動確定待ち）。問題セットと問題の行に出す。
        split: dict[str, list[int]] = {}
        for row in open_rows:
            if row["task"] is None:
                continue
            counts_of = split.setdefault(str(row["task"].id), [0, 0])
            counts_of[0 if row["manual"] else 1] += 1
        return TEMPLATES.TemplateResponse(
            request,
            "finalize.html",
            {
                "me": me,
                "course": course,
                "section": {"label": "確定処理", "href": f"/courses/{course.id}/finalize"},
                "rows": open_rows,
                # 下の一覧は自動確定待ちだけ（手動の分は「人が読む」の画面に並ぶ）。
                "waiting_groups": _task_groups(
                    tuple(row for row in open_rows if not row["manual"])
                ),
                "units": [unit for unit in units if unit.unfinalized],
                "pending": pending,
                "split": split,
                "manual_total": sum(1 for row in open_rows if row["manual"]),
                "waiting_total": sum(1 for row in open_rows if not row["manual"]),
                "contested": len(rows),
                # 一括確定は担当教員以上（`manage/` の権限と揃える）。
                # **テナント管理者は受講登録が無くても管理できる**（#128）。
                "can_manage": me.is_tenant_admin
                or (enrollment is not None and enrollment.role in INSTRUCTOR_ROLES),
                "min_reason": MIN_JUSTIFICATION_LENGTH,
                "last_finalize": console.notices.take(me.user_id, course.id, notices.FINALIZED),
            },
        )

    @app.get("/courses/{course_id}/blind")
    def blind_queue(course_id: str, me: Me) -> Response:
        """blind 採点の一覧は「人が読む」にまとめた（2026-11-14）。古い URL は転送する。"""
        del me  # 権限は転送先で確かめる。
        return RedirectResponse(f"/courses/{course_id}/read", status_code=303)

    @app.get("/review/{submission_id}/blind", response_class=HTMLResponse)
    def blind(
        request: Request, submission_id: str, me: Me, from_: str = Query("", alias="from")
    ) -> Response:
        mode = _work_mode(from_)
        context = _load(console, me, SubmissionId(submission_id), request)
        if not context.needs_blind:
            return RedirectResponse(
                _with_mode(f"/review/{submission_id}/reveal", mode), status_code=303
            )
        return TEMPLATES.TemplateResponse(
            request,
            "blind.html",
            {
                "me": me,
                # **既に採点済みなら押せなくする**（#272）。押しても 409 が
                # 返るだけで、画面は「押したのに何も起きない」ようにしか
                # 見えない。誰が採点したかも出す ── 「済み」だけでは、
                # 自分が済ませたのか他の人かが分からない。
                "marked_by": _actor_login_of(console, context.mark),
                "submission": context.submission,
                "task": context.task_version,
                "lines": _numbered(console.source_of(context.submission)),
                # 提出物そのもの（#75）。**人が採点する画像・PDF 課題では、
                # これが見えないと採点できない。**
                "files": console.files_of(context.submission),
                # 採点が読んだ本文（#354）。**原本の隣に出す** ── 採点が
                # 読んだのは書き起こしで、教員が見ているのは原本なので、
                # 両方を並べない限り食い違いに気づけない。
                # 判定は出さない（この画面の性質・盲検）。
                "transcripts": console.transcripts_of(context.submission, context.run),
                # 全観点が人採点なら、そもそも書き起こさない（費用の門・
                # ADR 0011）。**無いことの理由を出す** ── 何も書かないと、
                # 書き起こしに失敗したのか、初めから走っていないのかが
                # 読み取れない。
                "transcription_skipped": all(
                    criterion.scored_by_human for criterion in context.task_version.criteria
                ),
                "criteria": context.task_version.criteria,
                # コード実行の突き合わせ（決定的な評価の結果）。**AI の判定は
                # 含まない** ── 入出力セットで判定した観点にだけ入る。
                "io_results": io_results(context.task_version, context.run),
                "course": context.course,
                "section": {
                    "label": "再確認の依頼",
                    "href": f"/courses/{context.course.id}/queue",
                },
                "task_meta": context.task,
                "learner": context.learner,
                "statement_html": render_statement(context.task_version.statement),
                # 課題の中での回数（版をまたぐ）。見出しとパンくずに出す。
                "attempt_no": _attempt_no_of(console, context),
                # 順に処理する帯（2026-09-25）。一覧から開いたときだけ出る。
                "work_mode": mode,
                "strip": _work_strip(console, me, context.course.id, mode, submission_id),
            },
        )

    @app.post("/review/{submission_id}/blind")
    async def submit_blind(
        request: Request, submission_id: str, me: Me, from_: str = Query("", alias="from")
    ) -> Response:
        """blind 採点を保存する。**採点は起動しない。**

        フォーム全体を読む。段階の項目名が観点ごとに違うため
        （`level_<code>`）、宣言された引数では受け取れない。
        """
        form = await request.form()
        context = _load(console, me, SubmissionId(submission_id), request)
        # **抽出の門は保存の側にも置く**（ADR 0005・0007 §5）。GET だけが
        # `needs_blind` を見ていたため、抽出外の提出（確定画面で AI の判定を
        # 読める）にも手で組んだ POST で blind 採点が記録でき、AI に引きずられた
        # 段階が `blind=true` の観測として κ の標本に入り、一致すれば
        # `blind_agreement` で `HumanReview` と確定まで書かれていた。
        # `needs_blind` は「blind 採点が無く、かつ抽出に当たっている」なので、
        # 偽なら既に採点済みか抽出外のどちらか。どちらも何も保存せずに断る。
        # 抽出外を GET のように reveal へ 303 で流さないのは、送った段階が
        # 黙って捨てられ、保存されたように見えるため。
        if not context.needs_blind:
            if context.mark is not None:
                raise HTTPException(status_code=409, detail=BLIND_ALREADY_MARKED)
            raise HTTPException(
                status_code=409,
                detail="この提出はブラインド採点の対象ではありません（抽出に当たっていません）。",
            )
        parsed = _parse_levels(context.task_version.criteria, form)
        notes = str(form.get("notes", ""))
        # 一致して確定したときに進む先。**保存の前に決める** ── 保存するとこの 1 件が
        # 待ち行列から抜け、どこにいたのかが分からなくなる（並びは課題の順）。
        next_after = _next_blind(console, me, context.course.id, str(submission_id))

        with console.database.unit_of_work() as uow:
            try:
                uow.reviews.save_blind_mark(
                    BlindMark(
                        submission_id=context.submission.id,
                        grader_id=me.user_id,
                        levels=parsed,
                        marked_at=datetime.now(UTC),
                        notes=notes.strip() or None,
                    )
                )
            except ImmutabilityViolation as exc:
                # 二度目を受け付けると、AI を見たあとの段階で上書きできる。
                # **文面は画面の側で書く**（#272）── 例外の文面は開発者向け。
                raise HTTPException(status_code=409, detail=BLIND_ALREADY_MARKED) from exc
            uow.commit()

        fresh = _load(console, me, SubmissionId(submission_id), request)
        # **一致したら、ここで確定まで済ませる**（ADR 0030）。教員は AI を見る前に
        # 自分で段階を付けており、それが AI と全観点で同じなら、確定の画面で
        # 同じ段階を選び直して根拠を打つのは手間でしかない。教員はこの 1 件を
        # 実際に読んでいるので、`HumanReview` として記録してよい（ADR 0010 の
        # 区別は保たれる ── 一致度の標本は blind の側で、ここでは増えも減りもしない）。
        # 出し直す前の提出（ADR 0036）は一致しても確定しない ── 評価しない提出である。
        agreed = (
            _blind_agrees(fresh, parsed)
            and _may_return_result(console, me, fresh)
            and not _superseded(console, fresh)
        )
        if agreed:
            _save_review(
                console,
                request,
                me,
                fresh,
                adjusted={},
                machine=dict(parsed),
                waived=False,
                text=_justification(console, fresh, parsed, agreed=True),
                via="blind_agreement",
            )
            fresh = _load(console, me, SubmissionId(submission_id), request)
        console.refresh_observations(
            fresh.submission,
            fresh.run,
            fresh.task_version,
            # **採点したときと同じプロファイルで投影する**（#195・ADR 0005）。
            # ここがコース側を見ていると、課題ごとにプロファイルを変えた
            # 瞬間に観測レコードの `subject_profile` が採点時のものとずれ、
            # 測定の標本が黙って混ざる。
            subject_profile=fresh.task_version.subject_profile,
            mark=fresh.mark,
            review=fresh.review,
            blind_corrected=bool(fresh.blind_corrections),
        )
        mode = _work_mode(from_)
        if not agreed:
            return RedirectResponse(
                _with_mode(f"/review/{submission_id}/reveal", mode), status_code=303
            )
        # **何が起きたかを次の画面で一度だけ言う。** 確定の画面を飛ばすので、
        # 言わなければ教員はこの 1 件が確定したことを知らないまま次へ進む。
        console.notices.put(
            me.user_id,
            fresh.course.id,
            notices.BLIND_AGREED,
            {"submission_id": str(submission_id), "learner": _login_of(fresh)},
        )
        # **一致したら確定の画面を出さない**（ADR 0030）。どこから開いた blind でも
        # 同じ ── 以前は帯から順に進めていないとき確定の画面へ戻しており、一致して
        # 確定済みの成績と確定の欄が出て、まだ操作が要るように読めた。順に進めて
        # いれば次の 1 件、そうでなければ blind の一覧へ（知らせはそこで出す）。
        if mode == WORK_BLIND and next_after:
            return RedirectResponse(
                f"/review/{next_after}/blind?from={WORK_BLIND}", status_code=303
            )
        return RedirectResponse(f"/courses/{fresh.course.id}/read", status_code=303)

    @app.post("/review/{submission_id}/blind/correct")
    async def correct_blind(
        request: Request, submission_id: str, me: Me, from_: str = Query("", alias="from")
    ) -> Response:
        """blind 採点を訂正する（ADR 0031）。**元の blind 採点は残し、訂正を追記する。**

        人の採点には押し間違いがあり、AI の判定と食い違って初めて気づくことが多い。
        訂正は AI を見たあとに起きるので AI に近づく方向に偏る ── だから理由を必須に
        し、測定は訂正の件数を並べて報告する（`blind_corrected`）。

        **直せるのは採点した本人と担当教員。** 押し間違いは本人がいちばんよく分かり、
        TA の採点は教員も直せる。
        """
        form = await request.form()
        context = _load(console, me, SubmissionId(submission_id), request)
        if context.mark is None:
            raise HTTPException(status_code=409, detail="この提出には blind 採点がありません。")
        if context.mark.grader_id != me.user_id and not _is_course_instructor(
            console, me, context.course.id
        ):
            raise HTTPException(
                status_code=403,
                detail="blind 採点を訂正できるのは、採点した本人と担当教員だけです。",
            )
        levels = _parse_levels(context.task_version.criteria, form)
        reason = str(form.get("reason", "")).strip()
        if len(reason) < MIN_JUSTIFICATION_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"訂正の理由を {MIN_JUSTIFICATION_LENGTH} 文字以上で書いてください",
            )
        previous = dict(context.mark.levels)
        if levels == previous:
            raise HTTPException(status_code=400, detail="段階が変わっていません。")

        now = datetime.now(UTC)
        with console.database.unit_of_work() as uow:
            correction = BlindMarkCorrection(
                id=BlindMarkCorrectionId(new_id("bmc")),
                submission_id=context.submission.id,
                corrected_by=me.user_id,
                levels=levels,
                previous_levels=previous,
                reason=reason,
                corrected_at=now,
            )
            uow.reviews.save_blind_correction(correction)
            recorder_for(uow, request, me).record(
                AuditAction.BLIND_MARK_CORRECTED,
                target_type="submission",
                target_id=str(context.submission.id),
                summary="blind 採点を訂正した",
                detail={
                    "correction_id": str(correction.id),
                    # 観点ごとの前後。**理由の本文は入れない**（監査は操作の事実・P7）。
                    "levels": {
                        str(criterion_id): {"before": previous.get(criterion_id), "after": level}
                        for criterion_id, level in levels.items()
                        if previous.get(criterion_id) != level
                    },
                },
            )
            uow.commit()

        fresh = _load(console, me, SubmissionId(submission_id), request)
        # 訂正して AI と一致し、ほかに決めることが無ければ、blind の保存と同じく
        # その場で確認まで済ませる（ADR 0030）。
        if (
            _blind_agrees(fresh, fresh.mark.levels if fresh.mark else {})
            and _may_return_result(console, me, fresh)
            and not _superseded(console, fresh)
        ):
            _save_review(
                console,
                request,
                me,
                fresh,
                adjusted={},
                machine=dict(fresh.mark.levels),
                waived=False,
                text=_justification(console, fresh, fresh.mark.levels, agreed=True),
                via="blind_correction_agreement",
            )
            fresh = _load(console, me, SubmissionId(submission_id), request)
        console.refresh_observations(
            fresh.submission,
            fresh.run,
            fresh.task_version,
            subject_profile=fresh.task_version.subject_profile,
            mark=fresh.mark,
            review=fresh.review,
            blind_corrected=True,
        )
        return RedirectResponse(
            _with_mode(f"/review/{submission_id}/reveal", _work_mode(from_)), status_code=303
        )

    @app.get("/images/{course_id}/{name}")
    def statement_image(request: Request, course_id: str, name: str, me: Me) -> Response:
        """課題文に貼られた画像（#111）。

        **課題文が指す経路をそのまま持つ。** 貼り付ける 1 行は
        `![](/images/<course>/<name>)` で（`aijudge_authoring.images`）、
        絶対 URL を埋め込まないのは、課題文が学習者と教員の両方の画面に
        出るからである ── 相対パスなら、開いている側が自分で返す。

        **返す側がこれまで居なかった。** 経路は `/manage` 接頭辞の付いた
        ルータの中で宣言されていたので、実際には
        `/manage/courses/<id>/images/<name>` にしか無く、課題文が指す
        `/images/...` は 404 だった。プレビュー・採点画面・blind・TA の
        課題ページで、画像が全部欠けていた。

        **採点できる人に見せる。** 課題文の一部なので、TA が読む画面
        （#102）でも要る。
        """
        with console.database.unit_of_work() as uow:
            auth = AuthService(uow.identity, audit=uow.audit)
            if not _can_grade(auth, CourseId(course_id), me):
                # 採点できないコースの画像は「無い」と答える（提出物と同じ）。
                raise HTTPException(status_code=404, detail="画像が見つかりません")
        try:
            payload = console.store.get(images.storage_key(course_id, name))
        except Exception as exc:
            raise HTTPException(status_code=404, detail="画像が見つかりません") from exc
        return Response(
            content=payload,
            media_type=images.content_type(name),
            headers=images.response_headers(),
        )

    @app.get("/review/{submission_id}/artifacts/{artifact_id}")
    def submitted_file(request: Request, submission_id: str, artifact_id: str, me: Me) -> Response:
        """提出されたファイルそのものを返す（#75）。

        **担当教員だけ。** `_load` が受講と役割を確かめている（他人のコースの
        提出は 404）ので、そこを通す。

        `Content-Type` は拡張子から引き、分からなければ
        `application/octet-stream` にする ── 学習者が出したファイルを返す
        経路なので、ブラウザに解釈させる余地を作らない。
        """
        context = _load(console, me, SubmissionId(submission_id), request)
        artifact = next((a for a in context.submission.artifacts if str(a.id) == artifact_id), None)
        if artifact is None:
            raise HTTPException(status_code=404, detail="提出物が見つかりません")
        if artifact.is_purged:
            # 学習者側と同じ文面・同じ状態コード（ADR 0020）。
            raise HTTPException(status_code=410, detail=PURGED_MESSAGE)
        if artifact.kind is ArtifactKind.VIDEO:
            return webapp.serve_video(console.video_store, request, artifact, artifact_id)
        try:
            payload = console.store.get(artifact.storage_key)
        except Exception as exc:
            raise HTTPException(status_code=404, detail="提出物が見つかりません") from exc
        return Response(
            content=payload,
            media_type=content_type_for(artifact.filename),
            headers={
                "Cache-Control": "private, max-age=300",
                # 非 ASCII の名前（macOS の日本語スクリーンショット）は
                # そのままヘッダに入らない ── `content_disposition` が畳む。
                "Content-Disposition": content_disposition(
                    "inline" if artifact.kind in INLINE_KINDS else "attachment",
                    artifact.filename,
                    artifact_id,
                ),
                "X-Content-Type-Options": "nosniff",
            },
        )

    # -- 開示と確定 --------------------------------------------------------

    @app.get("/review/{submission_id}/reveal", response_class=HTMLResponse)
    def reveal(
        request: Request, submission_id: str, me: Me, from_: str = Query("", alias="from")
    ) -> Response:
        mode = _work_mode(from_)
        context = _load(console, me, SubmissionId(submission_id), request)
        if context.needs_blind:
            return RedirectResponse(
                _with_mode(f"/review/{submission_id}/blind", mode), status_code=303
            )

        source = console.source_of(context.submission)
        return TEMPLATES.TemplateResponse(
            request,
            "reveal.html",
            {
                "me": me,
                # **誰が確定したかを出す**（#102・#272）。日時だけでは、自分が
                # 確定したのか他の教員かが分からない。
                "finalized_by_login": _actor_login_of(console, context.review),
                # **教員なら直せる**（#275）。TA も 1 件ずつなら確定できるので、
                # そこでの判断ちがいを直せる人が要る。1 件目は誰でもよい。
                "can_correct": _is_course_instructor(console, me, context.course.id),
                # 確認後に返す回の確定は教員だけ（ADR 0033 §6）。経路の側でも断る。
                "can_return_result": _may_return_result(console, me, context),
                # 確認後に返す回で、後に出し直された提出か（ADR 0036）。確定させない。
                "superseded": _superseded(console, context),
                # AI の採点・確定済みの成績・配点（2026-12-11）。段階を選び直したときの
                # 合計は画面の側で計算し直す（同じ規則を `reveal.html` が持つ）。
                "totals": _score_totals(console, context),
                # エディタからの提出なら、その学習者の作業の記録へのリンク（ADR 0023）。
                # **教員だけ**に出す（作業の記録は TA には開けない）。
                "activity_href": _activity_href(console, me, context),
                # 訂正の履歴。**何がどう変わったかを出す** ── 「直された」と
                # だけ言われても、読み手は納得のしようがない。
                "review_history": _review_history(console, context.run),
                # **観点どうしの畳み方をこの場に出す**（ADR 0013 の隣の判断）。
                # 重みだけでは判断できない ── AND では 1 つでも 0% になった
                # 時点で以降が 0% になるので、段階を下げる意味がまるで違う。
                "aggregation": effective_aggregation(
                    context.task_version.aggregation, context.course.rubric_aggregation
                ),
                "submission": context.submission,
                "course": context.course,
                "task": context.task_version,
                "run": context.run,
                "lines": _numbered(source),
                "files": console.files_of(context.submission),
                # 採点が読んだ本文（#354）。原本と並べて出す。
                "transcripts": console.transcripts_of(context.submission, context.run),
                "transcription_skipped": all(
                    criterion.scored_by_human for criterion in context.task_version.criteria
                ),
                "rows": _comparison_rows(context.task_version, context.run, context.mark),
                # 根拠の欄に最初から入れる文（2026-10-01）。**最初に選ばれている段階**
                # （blind があればそれ、無ければ AI）の記述を並べる。段階を選び直すと
                # 画面の側で入れ替える（教員が書き足したあとは触らない）。
                "default_comment": _justification(console, context, _preselected_levels(context)),
                # 段階を選び直したときに画面が組み直す塊（2026-12-11）。観点 → 段階 → 文。
                # 文はサーバで作る ── 書式を画面と 2 か所に書くと食い違う。
                "rubric_blocks": _rubric_blocks(console, context),
                "justification_lead": JUSTIFICATION_LEAD,
                # 入出力セットとの突き合わせ。段階を決める人が、**何が違ったのか**を
                # この画面で見られるように（根拠の文だけでは「書式だけ違う」と
                # 「まるで違う」が同じに見える）。
                "io_results": io_results(context.task_version, context.run),
                "highlights": _highlighted_lines(context.run),
                "review": context.review,
                "was_blind": context.mark is not None,
                # blind 採点の訂正（ADR 0031）。直せるのは採点した本人と担当教員。
                "blind_corrections": context.blind_corrections,
                "can_correct_blind": context.mark is not None
                and (
                    context.mark.grader_id == me.user_id
                    or _is_course_instructor(console, me, context.course.id)
                ),
                "blind_levels": {} if context.mark is None else context.mark.levels,
                "review_request": context.request,
                "finalization": context.finalization,
                "awaiting_ai": context.awaiting_ai,
                "learner": context.learner,
                "task_meta": context.task,
                # 出題文（#105）。**採点している人が問題を読めないのはおかしい。**
                # blind の画面には最初から出ていて、確定を決めるこの画面だけが
                # 持っていなかった。描画は学習者と同じ関数を通す ── 別の
                # 描画を当てると、数式や画像の食い違いがここでは見えない。
                "statement_html": render_statement(context.task_version.statement),
                "section": {
                    "label": "再確認の依頼",
                    "href": f"/courses/{context.course.id}/queue",
                },
                "min_reason": MIN_JUSTIFICATION_LENGTH,
                # 課題の中での回数（版をまたぐ）。見出しとパンくずに出す。
                "attempt_no": _attempt_no_of(console, context),
                # 順に処理する帯（2026-09-25）。一覧から開いたときだけ出る。
                "work_mode": mode,
                "strip": _work_strip(console, me, context.course.id, mode, submission_id),
            },
        )

    @app.post("/review/{submission_id}/finalize")
    async def finalize(
        request: Request, submission_id: str, me: Me, from_: str = Query("", alias="from")
    ) -> Response:
        form = await request.form()
        context = _load(console, me, SubmissionId(submission_id), request)
        shown_run = str(form.get("run_id", ""))
        if shown_run and shown_run != str(context.run.id):
            # **教員が読んだ採点に対してだけ記録する**（#405）。ページを開いた
            # あとに再採点や AI 段階の採点が届くと、最新の採点は教員が
            # 読んでいないものになる。そこへ HumanReview を付けると、読んで
            # いない判定が一致度の証拠になる（ADR 0010）。
            raise HTTPException(
                status_code=409,
                detail="このページを開いたあとに採点が更新されました。読み直してから確定してください。",
            )
        if context.awaiting_ai:
            # **AI 評価の到着前に確定させない。** 確定すると、直後に届く
            # AI 段階の採点が確定済みの成績を追い越すことになる。
            raise HTTPException(
                status_code=409,
                detail="AI 評価がまだ届いていません。届いてから確定してください。",
            )
        # **訂正は教員だけ**（#275）。TA も 1 件ずつなら確定できるので
        # （`require_grader`）、そこでの判断ちがいを直せる人が要る。ただし
        # 直せる人まで TA にすると、**同じ判断を同じ権限で往復できる**ように
        # なり、誰の判断が最終なのかが決まらない。
        #
        # **1 件目は誰でもよい。** 直すときだけ教員を求める ── 分担して採点
        # すること自体は妨げない。
        if context.review is not None:
            _require_course_instructor(console, me, context.course.id)
        # **確認後に返す回は 1 件目から教員だけ**（ADR 0033 §6）。保存がそのまま
        # 学習者への返却になるので、TA に分担させない。
        # **出し直す前の提出は確定しない**（ADR 0036）。評価するのは最終の提出だけで、
        # ここで確定すると学習者に 2 つの評価が並ぶ。
        if _superseded(console, context):
            raise HTTPException(
                status_code=409,
                detail="後に出し直された提出です。この問題セットは最後の提出だけを評価します。",
            )
        if not _may_return_result(console, me, context):
            access.require_instructor(
                console,
                me,
                context.course.id,
                not_found="提出が見つかりません",
                forbidden="この問題セットの結果を学習者に返せるのは担当教員だけです。",
            )

        mode = _work_mode(from_)
        # **次の 1 件は保存の前に決める。** 確定した 1 件は待ち行列から抜けるので、
        # 保存のあとでは「いまの 1 件の次」が引けない。
        next_after = (
            _next_finalize(console, me, context.course.id, str(submission_id))
            if mode == WORK_FINALIZE
            else None
        )
        final, gated = _parse_final_levels(
            context.task_version.criteria,
            form,
            effective_aggregation(
                context.task_version.aggregation, context.course.rubric_aggregation
            ),
        )
        comment = str(form.get("comment", ""))
        # 遅延の減点の免除。**評価の修正とは別物**（ADR 0013）。減点の無い
        # 採点で送られてきても害は無いが、意味を持つのは減点があるときだけ。
        waived = context.run.penalty is not None and form.get("waive_penalty") is not None

        # 変更した観点だけを持つ。触っていない観点は AI に同意した意味。
        machine = {score.criterion_id: score.level for score in context.run.criterion_scores}
        adjusted = {
            criterion_id: level
            for criterion_id, level in final.items()
            if machine.get(criterion_id) != level
        }

        text = comment.strip()
        if len(text) < MIN_JUSTIFICATION_LENGTH:
            # **根拠説明を必須にする。** 学習者には AI の判定が既に示されて
            # おり、覆すなら理由が要る。覆さない場合も「確認した」だけでは
            # 学習者に何も返らない（設計原則 P4 を人間の判定にも適用する）。
            raise HTTPException(
                status_code=400,
                detail=(
                    f"確定の根拠を {MIN_JUSTIFICATION_LENGTH} 文字以上で書いてください"
                    "（学習者に表示されます）"
                ),
            )

        _save_review(
            console,
            request,
            me,
            context,
            adjusted=adjusted,
            machine=machine,
            waived=waived,
            text=text,
            gated=gated,
        )

        fresh = _load(console, me, SubmissionId(submission_id), request)
        console.refresh_observations(
            fresh.submission,
            fresh.run,
            fresh.task_version,
            # **採点したときと同じプロファイルで投影する**（#195・ADR 0005）。
            # ここがコース側を見ていると、課題ごとにプロファイルを変えた
            # 瞬間に観測レコードの `subject_profile` が採点時のものとずれ、
            # 測定の標本が黙って混ざる。
            subject_profile=fresh.task_version.subject_profile,
            mark=fresh.mark,
            review=fresh.review,
            blind_corrected=bool(fresh.blind_corrections),
        )
        # **同じ画面に戻す。** 確定したらコースのメニューへ飛んでいたので、
        # 押した結果が画面から消え、確定できたのかどうかを確かめるには
        # 戻って開き直すしかなかった。戻せば、確定済みとして描き直され、
        # ボタンは押せなくなる（`reveal.html`）── 結果がその場に出る。
        # 順に処理している途中なら帯を付けたまま戻す（上の帯から次へ進める）。
        #
        # **確定処理で順に進めているときは、確定済みの画面を挟まず次の 1 件へ進む**
        # （2026-10-02）。同じ画面に戻すと、確定のたびに「確定済み」を読んでから
        # 帯の「次へ」を押すことになり、数十件を順に確定する作業では 1 件ごとに
        # 1 手余計だった。次が無ければ手動確定の一覧へ戻す（残りが無いことがそこで分かる。
        # 2026-11-13 に確定処理から分けた画面）。
        if mode == WORK_FINALIZE:
            if next_after:
                return RedirectResponse(work_href(WORK_FINALIZE, next_after), status_code=303)
            return RedirectResponse(f"/courses/{context.course.id}/read", status_code=303)
        return RedirectResponse(
            _with_mode(f"/review/{submission_id}/reveal", mode), status_code=303
        )

    return app


def _preselected_levels(context: _Context) -> dict:
    """確定の画面で最初に選ばれている段階。blind があればそれ、無ければ AI の段階。

    `reveal.html` のラジオの `checked` と同じ規則 ── 根拠の欄の初期値がこれと
    食い違うと、選ばれている段階と違う記述が学習者に出る。
    """
    levels = {score.criterion_id: score.level for score in context.run.criterion_scores}
    if context.mark is not None:
        levels.update(context.mark.levels)
    return levels


def _blind_agrees(context: _Context, levels: dict) -> bool:
    """blind の段階が AI と全観点で一致し、**ほかに人が決めることが無い**か（2026-10-01）。

    一致しても確定の画面へ回すもの:

    - 人が採点する観点・採点できなかった観点がある（AI の段階が無い）
    - AI 段階がまだ届いていない（届けば判定が変わりうる・#400）
    - 遅延の減点が付いている ── 免除するかどうかは教員の判断（ADR 0013 §4）
    - 再確認の依頼が出ている、既に教員の確認がある

    **既に確定している提出は外さない**（2026-10-01）。自動確定は採点の猶予
    （prog2・network は 2 時間）で閉じるので、blind を付けるころには確定済みの
    ことが多い。外していたため一致しても確定の画面へ回り、確定のボタンが出て
    まだ操作が要るように読めた。確定の記録は最初のもの（自動確定）を残し、教員の
    確認だけを足す（`_save_review` が確定の有無を見る・P8）。
    """
    run = context.run
    if context.awaiting_ai or context.review is not None:
        return False
    if context.request is not None or run.penalty is not None:
        return False
    if run.unscored_criteria or run.awaiting_human:
        return False
    machine = {score.criterion_id: score.level for score in run.criterion_scores}
    criteria = context.task_version.criteria
    return bool(criteria) and all(
        criterion.id in machine and levels.get(criterion.id) == machine[criterion.id]
        for criterion in criteria
    )


def _next_blind(console: Console, me: Principal, course_id: CourseId, current: str) -> str | None:
    """blind の待ち行列で、いまの 1 件の次（無ければ先頭・自分しかなければ None）。"""
    _course, rows, _marked = _blind_rows(console, me, course_id)
    return _next_id([str(row["submission"].id) for row in rows], current)


def _next_finalize(
    console: Console, me: Principal, course_id: CourseId, current: str
) -> str | None:
    """確定処理の待ち行列で、いまの 1 件の次（無ければ先頭・自分しかなければ None）。"""
    _course, rows, _marked = _finalize_rows(console, me, course_id)
    return _next_id([str(row["submission"].id) for row in rows], current)


def _next_id(ids: list[str], current: str) -> str | None:
    if current in ids:
        after = ids[ids.index(current) + 1 :]
        if after:
            return after[0]
    others = [i for i in ids if i != current]
    return others[0] if others else None


def _login_of(context: _Context) -> str:
    learner = context.learner
    return getattr(learner, "login", "") or "—"


def _save_review(
    console: Console,
    request: Request,
    me: Principal,
    context: _Context,
    *,
    adjusted: dict,
    machine: dict,
    waived: bool,
    text: str,
    via: str | None = None,
    gated: tuple[CriterionId, ...] = (),
) -> None:
    """教員の確認（`HumanReview`）と確定（`Finalization`）を書く。監査も同じ単位で。

    確定画面の保存と、blind が AI と一致したときの確定（2026-10-01）が通る。
    **書き方を 1 か所に置く** ── 片方だけ監査や依頼の解決を書き忘れると、同じ
    「教員が読んで確定した」が経路によって違う記録になる。

    `via` は監査に残す経路の名前（blind の一致なら `blind_agreement`）。記録の
    中身は経路によらず同じなので、どこから確定したかは監査からしか読めない。
    """
    review_id = HumanReviewId(new_id("hrv"))
    now = datetime.now(UTC)
    # 下の `request` は学習者からの再確認の依頼で、HTTP の要求ではない。
    # 監査に載せる文脈は取り違えないよう先に取っておく。
    audit_request_id = request_id_of(request)
    audit_source_ip = source_ip_of(request)
    with console.database.unit_of_work() as uow:
        # **`request` という名前にしない** ── ハンドラの引数（HTTP の
        # 要求）を潰す。潰したまま下で `request` を使うと、
        # ReviewRequest が HTTP の要求のふりをして渡っていく。
        review_request = uow.reviews.find_request_for_run(context.run.id)
        try:
            # 2 つの記録を書く。**別物である**（ADR 0010）。
            # HumanReview は「教員がこの 1 件を読んだ」── 一致度の測定が
            # 証拠に使える唯一の記録。Finalization は「成績が確定した」──
            # 一括確定や自動確定でも起きる事実。
            uow.reviews.save_review(
                HumanReview(
                    id=review_id,
                    grading_run_id=context.run.id,
                    grader_id=me.user_id,
                    adjusted_levels=adjusted,
                    penalty_waived=waived,
                    gated_criteria=gated,
                    comment=text,
                    request_id=None if review_request is None else review_request.id,
                    reviewed_at=now,
                )
            )
            if context.finalization is None:
                uow.reviews.save_finalization(
                    Finalization(
                        id=FinalizationId(new_id("fin")),
                        grading_run_id=context.run.id,
                        source=FinalizationSource.INSTRUCTOR_REVIEW,
                        actor_id=me.user_id,
                        review_id=review_id,
                        justification=text,
                        finalized_at=now,
                    )
                )
            # 既に確定済みのことがある。**自動確定した成績に学習者が
            # 異議を申し立て、教員が読む経路。** 確定の記録は最初の
            # ものを残す（追記のみ、P8）。教員が読んだ事実は
            # `HumanReview` の側に付き、学習者にはそちらが出る。
            if review_request is not None:
                uow.reviews.resolve_request(review_request.id, review_id)

            # 監査記録（ADR 0016）。**`HumanReview` の代わりではない。**
            # `HumanReview` は「教員がこの提出を読んだ」という採点側の
            # 事実で、一致度の証拠になる唯一の記録である。監査行は
            # 「その操作が行われた」という別の事実で、κ には使わない
            # ── 2 つを畳んで一致度を壊した前例が ADR 0010 にある。
            #
            # 同じ UnitOfWork に載せてあるので、採点の保存が
            # `ImmutabilityViolation` で落ちれば監査行も一緒に消える。
            # 起きなかった確定を記録しない。
            # 操作時点の役割を焼き込む。あとで役割が変わっても、そのときの
            # 権限で読めるようにするため（監査行を後から解釈し直さない）。
            # コース所属を持たないテナント管理者では None になり、
            # **それが事実である**（役割ではなく管理権限で入っている）。
            acting_role = AuthService(uow.identity, audit=uow.audit).role_in(
                context.course.id, me.user_id
            )
            audit = AuditRecorder.for_user(
                uow.audit,
                tenant_id=context.course.tenant_id,
                user_id=me.user_id,
                role=None if acting_role is None else acting_role.value,
                request_id=audit_request_id,
                source_ip=audit_source_ip,
                clock=lambda: now,
            )
            audit.record(
                AuditAction.REVIEW_RECORDED,
                target_type="submission",
                target_id=str(context.submission.id),
                summary=f"採点を確認した（変更 {len(adjusted)} 観点）",
                detail={
                    "grading_run_id": str(context.run.id),
                    "human_review_id": str(review_id),
                    # 観点ごとの前後の値。**本文は入れない**（P7）。
                    "adjusted_levels": {
                        str(criterion_id): {
                            "machine": machine.get(criterion_id),
                            "instructor": level,
                        }
                        for criterion_id, level in adjusted.items()
                    },
                    "penalty_waived": waived,
                    # 教員の段階で打ち切った観点（#675）。0% で確定した観点で、
                    # 段階の変更ではないので上の `adjusted_levels` には入らない。
                    **({"gated_criteria": [str(c) for c in gated]} if gated else {}),
                    **({"via": via} if via else {}),
                },
            )
            if context.finalization is None:
                audit.record(
                    AuditAction.GRADE_FINALIZED,
                    target_type="submission",
                    target_id=str(context.submission.id),
                    summary="成績を確定した（教員のレビュー）",
                    detail={
                        "grading_run_id": str(context.run.id),
                        "source": FinalizationSource.INSTRUCTOR_REVIEW.value,
                    },
                )
        except ImmutabilityViolation as exc:
            # 二度確定できると成績が二つ存在する。やり直しは再採点から。
            # **文面は画面の側で書く**（#272）── 例外の文面は開発者向けで、
            # 内部 ID と利用者 ID がそのまま出ていた。
            raise HTTPException(
                status_code=409, detail=_already_finalised(console, context.submission.id)
            ) from exc
        uow.commit()


# -- 権限つきの読み出し ------------------------------------------------------


class _Context:
    """1 件のレビューに必要なもの一式。

    文脈（どの回のどの課題か、誰の何回目の提出か）も含める。すべての画面に
    出すため、読み出しを 1 か所にまとめてある。
    """

    __slots__ = (
        "awaiting_ai",
        "blind_corrections",
        "course",
        "finalization",
        "learner",
        "mark",
        "needs_blind",
        "request",
        "review",
        "run",
        "submission",
        "task",
        "task_version",
    )

    def __init__(
        self,
        submission: Submission,
        run: GradingRun,
        task_version: TaskVersion,
        course: Course,
        mark: BlindMark | None,
        review: HumanReview | None,
        needs_blind: bool,
        task: object | None = None,
        learner: object | None = None,
        request: object | None = None,
        finalization: Finalization | None = None,
        awaiting_ai: bool = False,
        blind_corrections: tuple = (),
    ) -> None:
        self.submission = submission
        self.run = run
        self.task_version = task_version
        self.course = course
        self.mark = mark
        self.review = review
        self.needs_blind = needs_blind
        self.task = task
        self.learner = learner
        self.request = request
        self.finalization = finalization
        self.awaiting_ai = awaiting_ai
        # blind 採点の訂正（ADR 0031）。`mark` には最新の訂正を当ててある。
        self.blind_corrections = blind_corrections


def _can_grade(auth: AuthService, course_id: CourseId, me: Principal) -> bool:
    try:
        auth.require_grader(course_id, me.user_id)
    except PermissionDenied:
        return False
    return True


def _load(
    console: Console, me: Principal, submission_id: SubmissionId, request: Request
) -> _Context:
    """提出とその課題・コースをまとめて引く。

    **帯にコースを教えるのはここ**（#189・ADR 0017 §2）。`/review/…` の経路は
    パスに `course_id` を持たないが、この関数がコースを引いている ── 帯の
    ために `submission → task_version → task → course` を引き直すのは、手元に
    ある値を捨ててもう一度買うことになる。

    ハンドラごとに書かず**この 1 か所に置く**ので、`/review/…` に経路を
    足す人は何も覚えなくてよい。
    """
    with console.database.unit_of_work() as uow:
        submission = uow.submissions.get(submission_id)
        if submission is None:
            raise HTTPException(status_code=404, detail="提出が見つかりません")
        task_version = uow.tasks.get_version(submission.task_version_id)
        task = None if task_version is None else uow.tasks.get_task(task_version.task_id)
        if task_version is None or task is None:
            raise HTTPException(status_code=404, detail="課題が見つかりません")
        course = uow.identity.get_course(task.course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="コースが見つかりません")
        setattr(request.state, RAIL_COURSE_ID, course.id)

        auth = AuthService(uow.identity, audit=uow.audit)
        try:
            viewer = auth.require_grader(task.course_id, me.user_id)
        except PermissionDenied as exc:
            # 採点できないコースの提出は「無い」と答える。存在を伝えると、
            # 提出 ID の存在自体が漏れる。
            raise HTTPException(status_code=404, detail="提出が見つかりません") from exc
        # **見せてよい課題の提出か**（`aijudge_core.may_see`）。公開前の試験に
        # 教員が試しに出した提出は模範解答に近い ── TA には「無い」と答える。
        # `/review/…` の経路はすべてここを通る（上の docstring）。
        if not may_see(task, viewer, now=datetime.now(UTC)):
            raise HTTPException(status_code=404, detail="提出が見つかりません")

        run = uow.runs.latest_for(submission_id)
        if run is None:
            # 採点が届いていない。**ここで採点しない**（ADR 0007）。
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{submission_id} はまだ採点されていません。"
                    "`uv run aijudge-worker --once` で採点してください。"
                ),
            )
        # **観点は、確認している採点記録の版から取る**（2026-11-13）。課題を直したあとの
        # 再採点は今の版で走る（`task_ops.regrade_task`）ので、提出が指す版と採点の版が
        # 違うことがある。提出の版で段階を出すと、画面では選べる段階（例: 版 1 の
        # fix_scope の 2）が、確定の計算（`_final_ratio` は記録の版を引く）には無く、
        # exam08 p5 の確定が KeyError で 500 になった。点・根拠・確定の計算がすべて
        # 記録の版を見ているので、画面と受け取る段階もそれに揃える。
        if run.context.task_version_id != task_version.id:
            graded_on = uow.tasks.get_version(run.context.task_version_id)
            if graded_on is not None:
                task_version = graded_on
        mark = uow.reviews.find_blind_mark(submission_id)
        # **訂正を当てた blind 採点を使う**（ADR 0031）。画面・一致の判定・観測が
        # 同じ値を見るよう、読み出しの 1 か所で当てる。元の値は訂正の記録が持つ。
        corrections = uow.reviews.blind_corrections(submission_id) if mark is not None else ()
        if mark is not None:
            mark, _ = corrected_mark(mark, corrections)
        review = uow.reviews.find_review_for_run(run.id)
        request = uow.reviews.find_request_for_run(run.id)
        finalization = uow.reviews.find_finalization_for_run(run.id)
        # AI 評価がまだ来ていないだけなのか、来たが判定できなかったのかを
        # 区別する。前者は待てばよく、後者は教員が観点を埋める。
        awaiting_ai = uow.jobs.awaiting(submission_id, GradingPhase.AI)
        learner = uow.identity.get_user(submission.learner_id)

    needs_blind = mark is None and console.needs_blind_mark(
        submission, course, task_version_id=run.context.task_version_id
    )
    return _Context(
        submission,
        run,
        task_version,
        course,
        mark,
        review,
        needs_blind,
        task=task,
        learner=learner,
        request=request,
        finalization=finalization,
        awaiting_ai=awaiting_ai,
        blind_corrections=corrections,
    )


def _resolved_rows(uow, course_id: CourseId) -> tuple[dict, ...]:
    """対応済みの再確認の依頼。**答えた人とともに残す**（#102）。

    以前は対応した瞬間に画面から消えていた。学習者の申し出も、それに誰が
    どう答えたかも、コンソールからは辿れない ── 同じ学習者が「前も同じ
    ことを聞いた」と言ってきたとき、教員には確かめる手段が無かった。

    記録そのものは前からある（`ReviewRequest.resolved_by` → `HumanReview`）。
    足りていなかったのは出す場所だけである。
    """
    rows = []
    for submission, run, request in uow.reviews.requested_for_course(
        course_id, include_resolved=True
    ):
        if not request.resolved:
            continue
        review = uow.reviews.find_review_for_run(run.id)
        version = uow.tasks.get_version(submission.task_version_id)
        task = None if version is None else uow.tasks.get_task(version.task_id)
        rows.append(
            {
                "submission": submission,
                "run": run,
                "request": request,
                "task": task,
                "learner": uow.identity.get_user(submission.learner_id),
                # 答えた人。**居ないことがある** ── 依頼が解決済みなのに
                # レビューが引けないなら、そう出す（居ない人の名前を作らない）。
                "answered_by": (
                    None if review is None else uow.identity.get_user(review.grader_id)
                ),
                "review": review,
            }
        )
    rows.sort(
        key=lambda row: row["review"].reviewed_at if row["review"] else row["request"].requested_at,
        reverse=True,
    )
    return tuple(rows)


def _queue_rows(
    console: Console, me: Principal, course_id: CourseId
) -> tuple[Course, tuple[dict, ...], int]:
    with console.database.unit_of_work() as uow:
        auth = AuthService(uow.identity, audit=uow.audit)
        try:
            auth.require_grader(course_id, me.user_id)
        except PermissionDenied as exc:
            raise HTTPException(status_code=404, detail="コースが見つかりません") from exc
        course = uow.identity.get_course(course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="コースが見つかりません")

        # **待ち行列は学習者からの再確認の依頼**（ADR 0009）。
        # 全提出を並べると受講 91 名 × 課題数になり、何から見ればよいか
        # 分からない。AI の判定は採点直後に学習者へ示しているので、
        # 疑いが出たものだけが人間の判断を要する。
        requested = uow.reviews.requested_for_course(course_id)
        rows = []
        marked = 0
        for submission, run, request in requested:
            mark = uow.reviews.find_blind_mark(submission.id)
            if mark is not None:
                marked += 1
            version = uow.tasks.get_version(submission.task_version_id)
            task = None if version is None else uow.tasks.get_task(version.task_id)
            learner = uow.identity.get_user(submission.learner_id)
            rows.append(
                {
                    "submission": submission,
                    "run": run,
                    "request": request,
                    "task": task,
                    "learner": learner,
                    "marked": mark is not None,
                    "needs_blind": mark is None
                    and console.needs_blind_mark(
                        submission, course, task_version_id=run.context.task_version_id, uow=uow
                    ),
                }
            )
        _number_rows(uow, course.id, rows)
    return course, tuple(rows), marked


def _blind_rows(
    console: Console, me: Principal, course_id: CourseId
) -> tuple[Course, tuple[dict, ...], int]:
    """blind 採点がまだ付いていない、抽出された提出。

    **再確認の依頼とは別の仕事である。** あちらは学習者からの申し出に
    答えるもので、こちらは一致度を測るための正解データ作り（ADR 0005）。
    混ぜて並べると、教員はどちらの理由でその行が出ているのか分からない。
    """
    with console.database.unit_of_work() as uow:
        auth = AuthService(uow.identity, audit=uow.audit)
        try:
            auth.require_grader(course_id, me.user_id)
        except PermissionDenied as exc:
            raise HTTPException(status_code=404, detail="コースが見つかりません") from exc
        course = uow.identity.get_course(course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="コースが見つかりません")

        rows = []
        marked = 0
        evaluated: dict[str, EvaluatedSubmissions] = {}
        # **上限を付けない。** 確定済みも含めるので件数はコースの提出数に近く、
        # 古い順の 200 件で切ると、それより新しい抽出済みの提出が一覧に出ない
        # （2026-10-01、prog2 で実際に起きた）。抽出は提出 ID の hash なので
        # SQL では絞れない ── 全件読んでここで絞る。
        for submission, run in uow.reviews.pending_for_course(
            course_id, include_decided=True, limit=None
        ):
            # 付いている blind 採点は、AI が判定しない課題の分も「済み」として数える
            # （消さない・P8）。新しく求めるのは抽出に当たる提出だけ。
            if uow.reviews.find_blind_mark(submission.id) is not None:
                marked += 1
                continue
            if not console.needs_blind_mark(
                submission, course, task_version_id=run.context.task_version_id, uow=uow
            ):
                continue
            version = uow.tasks.get_version(submission.task_version_id)
            task = None if version is None else uow.tasks.get_task(version.task_id)
            # 確認後に返す回の、出し直す前の提出は求めない（ADR 0036・帯と同じ）。
            if not _evaluated(uow, task, evaluated).includes(submission.id):
                continue
            rows.append(
                {
                    "submission": submission,
                    "run": run,
                    "task": task,
                    "learner": uow.identity.get_user(submission.learner_id),
                }
            )
        _number_rows(uow, course.id, rows)
    return course, _in_task_order(rows), marked


def _in_task_order(rows: list[dict]) -> tuple[dict, ...]:
    """行を課題の順（`Task.sort_key`）に並べ直す。課題の中は提出の古い順のまま。

    **同じ問題を続けて処理するため**（2026-10-01）。提出の古い順に 1 列で並べると、
    1 件ずつ進む帯の「次へ」が課題をまたいで行き来し、採点の基準を問題ごとに
    持ち替えることになる。帯は一覧と同じ関数で行を作るので、並べ直しはここ 1 か所で
    済む（`_work_strip`）。課題の引けない行は最後に回す。

    `sorted` は安定なので、`pending_for_course` が返した提出の順は課題の中で残る。
    """
    return tuple(
        sorted(rows, key=lambda row: (0, row["task"].sort_key) if row["task"] else (1, ()))
    )


def _task_groups(rows: tuple[dict, ...]) -> list[dict]:
    """課題の順に並んだ行（`_in_task_order`）を、課題ごとのまとまりに切る。"""
    groups: list[dict] = []
    for row in rows:
        task = row["task"]
        # **ID で比べる。** 課題は行ごとに引き直しているので、同じ課題でも別の物になる。
        key = None if task is None else task.id
        if not groups or groups[-1]["key"] != key:
            groups.append({"key": key, "task": task, "rows": []})
        groups[-1]["rows"].append(row)
    return groups


def _number_rows(uow, course_id: CourseId, rows: list[dict]) -> None:
    """行に課題の中での回数（`attempt_no`・版をまたぐ）を足す。"""
    numbers = attempt_numbers(uow, course_id, [row["submission"] for row in rows])
    for row in rows:
        row["attempt_no"] = numbers.get(row["submission"].id, row["submission"].attempt)


def _attempt_no_of(console: Console, context) -> int:
    """1 件の画面の見出しとパンくずに出す回数（版をまたぐ）。"""
    with console.database.unit_of_work() as uow:
        numbers = attempt_numbers(uow, context.course.id, [context.submission])
    return numbers.get(context.submission.id, context.submission.attempt)


def _open_rows(console: Console, course: Course) -> tuple[dict, ...]:
    """確定していない提出（教員・TA の試行を除く）。確定処理の一覧と帯が同じものを読む。"""
    rows = []
    evaluated: dict[str, EvaluatedSubmissions] = {}
    with console.database.unit_of_work() as uow:
        # 上限を付けない ── 未確定が 200 件を超えると、新しいものが確定処理の
        # 一覧から消える（blind の一覧と同じ理由・2026-10-01）。
        for submission, run in uow.reviews.pending_for_course(course.id, limit=None):
            # 教員・TA 自身の試行は成績ではない（#108）。閉じる対象に
            # 出すと、いつまでも減らない未確定として残り続ける。
            if submission.is_trial:
                continue
            version = uow.tasks.get_version(submission.task_version_id)
            task = None if version is None else uow.tasks.get_task(version.task_id)
            # 確認後に返す回は、学習者ごとの最終の提出だけを並べる（ADR 0036）。
            # 出し直す前の提出は評価しないので、読むことも閉じることも求めない。
            if not _evaluated(uow, task, evaluated).includes(submission.id):
                continue
            request_row = uow.reviews.find_request_for_run(run.id)
            rows.append(
                {
                    "submission": submission,
                    "run": run,
                    "task": task,
                    "learner": uow.identity.get_user(submission.learner_id),
                    # 未対応の異議申立があるものは一括では閉じない。
                    # **1 件ずつ読むもの**として印を付ける。
                    "contested": blocks_finalization(request_row),
                    # blind 採点がまだ無い抽出済みの提出か（#695）。一覧に総合点を出さない
                    # 目印。抽出は ID のハッシュで決まるので、先にそれで絞ってから記録を引く。
                    "needs_blind": console.needs_blind_mark(
                        submission, course, task_version_id=run.context.task_version_id, uow=uow
                    )
                    and uow.reviews.find_blind_mark(submission.id) is None,
                    # 手動確定の画面に並べるか（2026-09-25）。レビュー方針が人の確認を
                    # 求めた採点は**推奨**で、猶予が明ければ自動で閉じる（ADR 0034）。
                    "manual": _needs_manual_finalization(course, task, run),
                    # 放っておいても閉じないか（確認後に返す回・点の欠けた採点）。
                    # 手動確定の画面で「自動確定されません」と言い分ける。
                    "never_auto": _never_auto_finalized(task, run),
                    # 自動確定される時刻（2026-11-13）。起点は採点の完了で、自動確定の
                    # 巡回（`aijudge-finalize`）が時刻を過ぎた最初の回に閉じる。
                    "settles_at": settles_at(
                        run.created_at,
                        grace_minutes(
                            task.auto_finalize_after_minutes if task is not None else None,
                            course.auto_finalize_after_minutes,
                        ),
                    ),
                }
            )
        _number_rows(uow, course.id, rows)
    return _in_task_order(rows)


def _evaluated(
    uow, task: Task | None, cache: dict[str, EvaluatedSubmissions]
) -> EvaluatedSubmissions:
    """課題ごとの評価する提出（ADR 0036）。一覧 1 回のあいだ課題ごとに 1 度だけ引く。"""
    if task is None:
        return EVERY_SUBMISSION
    key = str(task.id)
    if key not in cache:
        cache[key] = evaluated_submissions(uow, task)
    return cache[key]


def _finalize_rows(
    console: Console, me: Principal, course_id: CourseId
) -> tuple[Course, tuple[dict, ...], int]:
    """確定処理の帯に並べるもの ── **手動の確定が必要で、依頼の出ていない**提出。

    自動確定を待っているものは放っておけば閉じるので並べない。依頼が出ているものは
    再確認の依頼の帯で読む（二重に並べると、どちらで処理したのか分からなくなる）。
    権限の確かめは `_queue_rows` と同じ（採点できる人だけ）。
    """
    course, _requests, _marked = _queue_rows(console, me, course_id)
    rows = tuple(
        row for row in _open_rows(console, course) if row["manual"] and not row["contested"]
    )
    return course, rows, 0


def _needs_manual_finalization(course: Course, task: Task | None, run: GradingRun) -> bool:
    """この未確定の提出を、手動確定の画面に並べるか（2026-09-25・2026-11-14）。

    並べるのは、レビュー方針が人の目を求めた採点（`Routing.REVIEW_REQUIRED`）と
    確認後に返す回（ADR 0033）。**前者は推奨であって必須ではない** ── 猶予の
    あいだに確定しなければ AI の判定のまま自動確定される（ADR 0034）。放って
    おいても閉じないものは `_never_auto_finalized` で言い分ける。左の帯
    （`rail_context._split_unfinalized`）と同じ規則。
    """
    del course  # 猶予は必ずある（既定 24 時間）ので、コースの設定では分かれない。
    if task is not None and task.results_after_review:
        return True
    return run.routing is Routing.REVIEW_REQUIRED


def _never_auto_finalized(task: Task | None, run: GradingRun) -> bool:
    """放っておいても自動確定されないか。

    自動確定（`aijudge_core.auto_finalizable` と `aijudge_course_admin.finalization`）が
    見送るもの ── 確認後に返す回と、点が定まっていない採点（採点できなかった観点・
    人が採点する観点）。異議申立は再確認の依頼の画面で扱うのでここでは見ない。
    """
    if task is not None and task.results_after_review:
        return True
    return run.is_provisional


# -- 順に処理する帯（2026-09-25） --------------------------------------------
#
# blind 採点と再確認の依頼は、1 件ずつ開いて処理する仕事である。以前は 1 件を
# 終えるたびに一覧へ戻る必要があり、どこまで進んだかも画面から消えた。1 件の
# 画面の上部に待ち行列の一部を出し、そこから次へ進めるようにする。

# 帯を出す仕事の種類（`?from=`）。**これ以外の値は無視する**（帯を出さない）。
WORK_QUEUE = "queue"
WORK_BLIND = "blind"
# 確定処理（2026-09-25）。手動の確定が必要な提出を 1 件ずつ閉じる。
WORK_FINALIZE = "finalize"
WORK_MODES = frozenset({WORK_QUEUE, WORK_BLIND, WORK_FINALIZE})
WORK_LABELS = {WORK_QUEUE: "再確認の依頼", WORK_BLIND: "blind 採点", WORK_FINALIZE: "手動確定"}
# 帯の「一覧へ」の行き先。blind 採点と手動確定は「人が読む」の 1 画面に並ぶ（2026-11-14）。
WORK_LIST_PAGES = {WORK_QUEUE: "queue", WORK_BLIND: "read", WORK_FINALIZE: "read"}
# 帯に並べる件数。全部並べると作業の画面が下へ押し出される（一部だけを出す）。
WORK_STRIP_ROWS = 8


def work_href(mode: str, submission_id: object) -> str:
    """帯から開く 1 件の画面。blind は自分で採点する画面、依頼は確定の画面。"""
    page = "blind" if mode == WORK_BLIND else "reveal"
    return f"/review/{submission_id}/{page}?from={mode}"


def _work_strip(console: Console, me: Principal, course_id: CourseId, mode: str, current: str):
    """1 件の画面の上に出す帯。`mode` が知らない値なら None（帯を出さない）。

    **待ち行列は一覧と同じ関数で作る**（`_queue_rows`・`_blind_rows`）── 帯と一覧で
    待っているものが食い違わない。いま開いている 1 件が処理済みなら、それを
    「対応済み」として先頭に残し、次の 1 件を指す。
    """
    if mode not in WORK_MODES:
        return None
    builder = {WORK_QUEUE: _queue_rows, WORK_BLIND: _blind_rows, WORK_FINALIZE: _finalize_rows}[
        mode
    ]
    course, rows, _marked = builder(console, me, course_id)
    ids = [str(row["submission"].id) for row in rows]
    position = ids.index(current) if current in ids else -1
    # 次は「いまの 1 件の後ろ」、無ければ先頭（処理済みで行列から抜けたとき）。
    following = [i for i in ids[position + 1 :] if i != current] or [i for i in ids if i != current]
    start = max(0, position - 2) if position >= 0 else 0
    shown = rows[start : start + WORK_STRIP_ROWS]
    return {
        "mode": mode,
        "label": WORK_LABELS[mode],
        # 直前の 1 件が blind の一致で確定した知らせ（2026-10-01）。確定の画面を
        # 飛ばしたので、ここで言わないと教員は確定したことを知らない。
        "agreed": (
            console.notices.take(me.user_id, course.id, notices.BLIND_AGREED)
            if mode == WORK_BLIND
            else None
        ),
        "list_href": f"/courses/{course.id}/{WORK_LIST_PAGES[mode]}",
        "pending": len(ids),
        "current_pending": position >= 0,
        "next_href": work_href(mode, following[0]) if following else None,
        # `items` にしない ── テンプレートでは辞書の `items` メソッドと衝突する。
        "rows": [
            {
                "href": work_href(mode, row["submission"].id),
                "current": str(row["submission"].id) == current,
                "learner": row["learner"].login if row["learner"] else "—",
                "task": row["task"].title if row["task"] else "—",
                "unit": row["task"].unit_label if row["task"] else "",
                "when": (
                    row["request"].requested_at
                    if mode == WORK_QUEUE
                    else row["submission"].submitted_at
                ),
            }
            for row in shown
        ],
        "hidden_before": start,
        "hidden_after": max(0, len(rows) - start - len(shown)),
    }


def _work_mode(value: str | None) -> str:
    """`?from=` を受ける。知らない値は空（帯を出さない・リダイレクトにも載せない）。"""
    return value if value in WORK_MODES else ""


def _with_mode(path: str, mode: str) -> str:
    return f"{path}?from={mode}" if mode else path


# -- 表示用のヘルパ ----------------------------------------------------------


LEVEL_FIELD_PREFIX = "level_"


def level_field(code: str) -> str:
    """観点 1 つ分のフォーム項目名。

    **観点ごとに変える。** 共有すると、ブラウザは全観点を 1 つのラジオ
    グループとして扱い、観点をまたいで 1 つしか選べなくなる。実際にそう
    なっていた（テストがフォームを経由せず直接 POST していたので、
    画面を見るまで分からなかった）。
    """
    return f"{LEVEL_FIELD_PREFIX}{code}"


def _require_course_instructor(console, me: Principal, course_id: CourseId) -> None:
    """そのコースの教員であること（#275）。**TA には許さない。**

    判定と応答の規則は `access.require_instructor`（段階的な立て直し 1-1）。
    この経路は確定の画面から来るので、一員でないときは提出の側から言う。
    """
    access.require_instructor(
        console,
        me,
        course_id,
        not_found="提出が見つかりません",
        forbidden="確定済みの成績を直せるのは担当教員だけです。",
    )


def _grader_role(console, me: Principal, course_id: CourseId) -> Role:
    """このコースでの採点者としての役割。**見せる範囲を決めるために引く。**

    採点者であることの検査は呼ぶ側で済んでいる前提（`_queue_rows` など）。
    ここで改めて弾くのは、その前提が崩れたときに黙って広く見せないため。
    """
    with console.database.unit_of_work() as uow:
        auth = AuthService(uow.identity, audit=uow.audit)
        try:
            return auth.require_grader(course_id, me.user_id)
        except PermissionDenied as exc:
            raise HTTPException(status_code=404, detail="コースが見つかりません") from exc


def _is_course_instructor(console, me: Principal, course_id: CourseId) -> bool:
    """そのコースの教員か（#275）。**拒むのではなく、出し分けに使う。**"""
    return access.is_instructor(console, me, course_id)


def _superseded(console, context: _Context) -> bool:
    """確認後に返す回で、この提出の後に同じ学習者が出し直しているか（ADR 0036）。"""
    task = context.task
    if task is None or not task.results_after_review or context.submission.is_trial:
        return False
    with console.database.unit_of_work() as uow:
        return not evaluated_submissions(uow, task).includes(context.submission.id)


def _max_score(console, version: TaskVersion) -> float | None:
    """この版の提出を数える配点。**どの版にも配点が書かれていなければ None。**

    配点を書いていない課題の `max_score` は既定の 100 で、点として使われたことが
    無い（`TaskVersion.points_declared`）。それを点として見せると、割合を点と
    読み違える。
    """
    with console.database.unit_of_work() as uow:
        history = uow.tasks.list_versions(version.task_id)
    if not (version.points_declared or any(v.points_declared for v in history)):
        return None
    return effective_max_score(version, history)


def _machine_levels(run: GradingRun) -> dict:
    """観点 → (機械の段階, 学習者向けの説明)。根拠の文に所見を添えるために使う。"""
    return {
        score.criterion_id: (score.level, score.learner_rationale) for score in run.criterion_scores
    }


def _justification(console, context: _Context, levels: dict, *, agreed: bool = False) -> str:
    """確定の根拠の文（2026-12-11）。段階が機械と同じ観点には、機械の学習者向けの
    説明を添える。配点のある課題では観点ごとの得点を点数で書く（`rubric_text`）。"""
    return rubric_justification(
        context.task_version.criteria,
        levels,
        agreed=agreed,
        notes=machine_notes(_machine_levels(context.run), levels),
        max_score=_max_score(console, context.task_version),
    )


def _rubric_blocks(console, context: _Context) -> dict:
    """観点 → 段階 → 根拠の塊。確定の画面で段階を選び直したときに使う。

    **所見は機械と同じ段階にだけ付く**（`machine_notes` と同じ規則）── 教員が段階を
    変えた観点に、退けた判定の説明を残さない。
    """
    machine = _machine_levels(context.run)
    max_score = _max_score(console, context.task_version)
    blocks: dict = {}
    for criterion in context.task_version.criteria:
        level_ai, note = machine.get(criterion.id, (None, None))
        blocks[criterion.id] = {
            level.level: criterion_block(
                criterion,
                level,
                note=note if level.level == level_ai else None,
                max_score=max_score,
            )
            for level in criterion.levels
        }
    return blocks


def _score_totals(console, context: _Context) -> dict[str, Any]:
    """確認画面に出す合計点。AI の採点と、確定済みならその成績（2026-12-11）。

    **点は `final_score` から作る**（評価 → 教員の修正 → 遅延の減点）。画面で
    別に足し合わせると、学習者の画面や一覧と食い違う。以前この画面は
    `run.score_ratio`（減点前の AI の評価）を割合で 1 つ出すだけで、教員が段階を
    直したあとの点も、配点に直した点も分からなかった。

    配点は版の履歴から決まる（`effective_max_score`）。どの版にも配点が
    書かれていない課題は点数に直さず、割合だけを出す（既定の 100 を点と
    して見せない）。
    """
    run = context.run
    version = context.task_version
    ai = final_score(run, version, None)
    confirmed = None if context.review is None else final_score(run, version, context.review)
    return {
        "max_score": _max_score(console, version),
        "ai": ai,
        # 人が採点する観点・採点できなかった観点が残っていれば、AI の合計は暫定。
        "ai_provisional": score_withheld(run, None),
        "confirmed": confirmed,
        "confirmed_withheld": context.review is not None and score_withheld(run, context.review),
        "penalty_ratio": 0.0 if run.penalty is None else run.penalty.ratio,
    }


def _may_return_result(console, me: Principal, context: _Context) -> bool:
    """この人の確認で、この提出の結果を学習者に返してよいか（ADR 0033 §6）。

    確認後に返す回だけ教員に限る。ほかの回は 1 件目なら TA も確定できる（#275）。
    """
    task = context.task
    if task is None or not task.results_after_review:
        return True
    return _is_course_instructor(console, me, context.course.id)


def _review_history(console, run) -> tuple:
    """この採点の確認を古い順に、誰が付けたかを添えて（#275）。

    **1 件のときは出さない。** 訂正が無いのに履歴を出すと、何かが起きた
    ように読める。
    """
    if run is None:
        return ()
    with console.database.unit_of_work() as uow:
        reviews = uow.reviews.reviews_for_run(run.id)
        if len(reviews) < 2:
            return ()
        out = []
        for review in reviews:
            user = uow.identity.get_user(review.grader_id)
            out.append((review, getattr(user, "login", "") or ""))
    return tuple(out)


def _activity_href(console, me, context) -> str | None:
    """この提出がエディタから来ていれば、作業の記録の場所。教員でなければ None。"""
    if not _is_course_instructor(console, me, context.course.id):
        return None
    with console.database.unit_of_work() as uow:
        link = uow.ide_links.for_submission(context.submission.id)
    if link is None:
        return None
    return f"/courses/{context.course.id}/activity/{context.submission.learner_id}"


def _actor_login_of(console, record) -> str:
    """記録した人の login（#102・#272）。**ID では誰か分からない。**

    一覧では既に login を出している（`finalized_by_login`）のに、確認と
    ブラインドの画面では出していなかった。同じ事実を、片方は読める形で、
    片方は読めない形で出していた。
    """
    if record is None:
        return ""
    actor = getattr(record, "grader_id", None)
    if actor is None:
        return ""
    with console.database.unit_of_work() as uow:
        user = uow.identity.get_user(actor)
    return getattr(user, "login", "") or ""


def _already_finalised(console, submission_id: SubmissionId) -> str:
    """既に確定している提出への文面（#272）。

    **例外の文面をそのまま出さない。** `ImmutabilityViolation` は開発者に
    向けて書かれたもので、`GradingRun grn_… is already finalised by usr_…`
    が画面に出ていた ── 内部 ID も利用者 ID も、教員には意味が無い。

    **誰が確定したかは login で言う**（#102）。一覧では既にそうしている
    （`finalized_by_login`）のに、ここだけ ID のままだった。同じ事実を
    片方では読める形で、片方では読めない形で出していた。

    引けなかったときは名前を省く ── 「不明な誰か」と書いても情報は増えない。
    """
    who = ""
    with console.database.unit_of_work() as uow:
        run = uow.runs.latest_for(submission_id)
        review = None if run is None else uow.reviews.find_review_for_run(run.id)
        if review is not None:
            user = uow.identity.get_user(review.grader_id)
            who = getattr(user, "login", "") or ""
    by = f"（{who} が確認済み）" if who else ""
    return (
        f"この提出は既に確定しています{by}。"
        "確定は取り消せません ── 直すなら再採点からやり直してください。"
    )


def _parse_levels(
    criteria: tuple[RubricCriterion, ...], form: Mapping[str, object]
) -> dict[CriterionId, int]:
    """フォームから観点ごとの段階を読む。

    観点の取りこぼしは拒否する。欠けたまま確定すると、誰も見ていない観点が
    成績に入る。
    """
    parsed, missing = _read_levels(criteria, form)
    if missing:
        raise HTTPException(status_code=400, detail=f"missing marks for: {sorted(missing)}")
    return parsed


def _parse_final_levels(
    criteria: tuple[RubricCriterion, ...],
    form: Mapping[str, object],
    aggregation: Aggregation,
) -> tuple[dict[CriterionId, int], tuple[CriterionId, ...]]:
    """確定のフォームから段階を読み、**教員の段階で** AND の打ち切りを決める（#675）。

    以前は `_parse_levels` で全観点を必須にしていた。打ち切った観点にも段階を
    求め、入れた段階はそのまま点になった ── 上位が 0% のままでも下位に点が
    付き、AND の意味が崩れていた。

    - 上位の観点が 0% なら、以降は打ち切り。**入力を求めず、送られても採らない。**
    - 上位を 0% から引き上げたら打ち切りは消え、以降は段階が要る（欠ければ断る）。

    画面も同じ判定で入力欄を出し分けるが、境界はこちらである（#146 と同じ ──
    画面の出し分けだけでは守りにならない）。
    """
    parsed, missing = _read_levels(criteria, form)
    gated = reviewed_gate(criteria, parsed, aggregation)
    cut = set(gated)
    codes = {criterion.id: criterion.code for criterion in criteria}
    unanswered = [code for code in missing if code not in {codes[c] for c in cut}]
    if unanswered:
        raise HTTPException(status_code=400, detail=f"missing marks for: {sorted(unanswered)}")
    return {cid: level for cid, level in parsed.items() if cid not in cut}, gated


def _read_levels(
    criteria: tuple[RubricCriterion, ...], form: Mapping[str, object]
) -> tuple[dict[CriterionId, int], list[str]]:
    """フォームの段階と、段階の無い観点のコード。段階の形と範囲はここで断る。"""
    parsed: dict[CriterionId, int] = {}
    missing: list[str] = []
    for criterion in criteria:
        raw = form.get(level_field(criterion.code))
        if raw is None or str(raw).strip() == "":
            missing.append(criterion.code)
            continue
        try:
            level = int(str(raw))
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"{criterion.code}: malformed level {raw!r}"
            ) from None
        allowed = {candidate.level for candidate in criterion.levels}
        if level not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"{criterion.code}: level {level} is not in {sorted(allowed)}",
            )
        parsed[criterion.id] = level
    return parsed, missing


def _comparison_rows(
    task: TaskVersion, run: GradingRun, mark: BlindMark | None
) -> list[dict[str, object]]:
    """観点ごとに「教員 vs AI」を並べる。"""
    by_id = {score.criterion_id: score for score in run.criterion_scores}
    marks = {} if mark is None else mark.levels
    rows: list[dict[str, object]] = []
    for criterion in task.criteria:
        score = by_id.get(criterion.id)
        human = marks.get(criterion.id)
        rows.append(
            {
                "criterion": criterion,
                "human_level": human,
                "ai_level": None if score is None else score.level,
                # blind 採点が無い提出では突き合わせるものが無い。
                # None は「不一致」ではなく「比べていない」を表す。
                "agrees": None if (human is None or score is None) else human == score.level,
                "score": score,
                "unscored": criterion.id in run.unscored_criteria,
                # **人が採点する観点は「採点できず」ではない。** 評価器を
                # 割り当てていないので、機械の判定が無いのが正しい状態で、
                # 教員が段階を入れて初めて埋まる（Issue #7）。
                "awaiting_human": criterion.id in run.awaiting_human,
                # AND のゲートで打ち切った観点。**「採点できず」ではない** ──
                # 0% は確定した結果で、人が埋めるものは何も無い（ADR 0015）。
                "gated": criterion.id in run.skipped_criteria,
            }
        )
    return rows


def _highlighted_lines(run: GradingRun) -> set[int]:
    lines: set[int] = set()
    for score in run.criterion_scores:
        for evidence in score.evidence:
            span = evidence.span
            if span.kind == "line":
                lines.update(range(span.start_line, span.end_line + 1))
    return lines


def _numbered(source: str) -> list[tuple[int, str]]:
    return list(enumerate(source.replace("\r\n", "\n").split("\n"), 1))
