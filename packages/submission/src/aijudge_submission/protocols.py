"""S3 が要求する外部との境界。

保存先とキューの実装をここから追い出すのが目的。Phase 0 は
インメモリとファイルで動かし、PostgreSQL / MinIO へは実装を差し替えるだけで
移れるようにする。S4（サンドボックス）で同じやり方を採ったのと同じ理由で、
「動く実装」と「本番の実装」を型で揃えておく。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import IO, Protocol, runtime_checkable

from aijudge_core import (
    Artifact,
    BlindMark,
    BlindMarkCorrection,
    Finalization,
    GradingPhase,
    GradingRun,
    HumanReview,
    ReviewRequest,
    Submission,
)
from aijudge_core.events import DomainEvent
from aijudge_core.ids import (
    ArtifactId,
    CourseId,
    GradingRunId,
    HumanReviewId,
    ReviewRequestId,
    SubmissionId,
    TaskId,
    TaskVersionId,
    TenantId,
    UserId,
)

from .jobs import GradingJob, JobLane, QueueLoad


class SubmissionStoreError(Exception):
    """保存先の不整合。呼び出し側の誤りと区別するため専用の型にする。"""


class ImmutabilityViolation(SubmissionStoreError):
    """不変であるべき記録を書き換えようとした（設計原則 P8）。"""


@dataclass(frozen=True)
class AttentionCounts:
    """このコースで**人が動かないと先へ進まないもの**の件数（#189）。

    左の帯が全ページで出す数である。**参考の数え上げは持たない** ── 提出の
    総数や受講者数は「どこに用があるか」を教えないので、帯に数字として
    載せる価値がない（載せる分だけ全ページがクエリを払う）。

    `contested` は学習者が再確認を依頼して、まだ答えていないもの。
    `unfinalized` は最新の採点が確定していない提出で、**教員・TA 自身の
    試行は数えない**（#108）── 数えると自動確定が「まだ閉じていない成績が
    ある」と言い続ける。ここは一括確定の画面と同じ数でなければならない。
    """

    contested: int
    unfinalized: int
    #: 未確定の内訳（2026-09-25）。`(課題 ID, 振り分け, 件数)`。帯が「手動の確定が
    #: 必要」と「自動確定を待っている」を分けるのに使う ── 分けるには課題ごとの猶予
    #: （`auto_finalize_after_minutes`）が要り、それは課題の文書にあるので呼ぶ側で畳む。
    unfinalized_by_task: tuple[tuple[str, str, int], ...] = ()


@dataclass(frozen=True)
class RunDecision:
    """1 つの採点に付いた人間側の記録。一覧画面のための読み取り専用の束。

    3 つは別々の表に載っているが、**1 つの採点について 3 つとも見ないと
    段階が決まらない**（ADR 0010）。確定は `finalization`、教員が読んだ事実は
    `review`、学習者の異議は `request` で、どれか 1 つだけを引くと「誰も
    読んでいない自動確定」が「教員が確認した成績」に見える。まとめて返す。
    """

    review: HumanReview | None = None
    request: ReviewRequest | None = None
    finalization: Finalization | None = None


@runtime_checkable
class ArtifactStore(Protocol):
    """提出物の中身の置き場所。

    メタデータ（`Artifact`）と中身を分けるのは、置き場所が別々でありうる
    ため。`storage_key` が両者を繋ぐ。

    **いまはファイルシステムの実装しか無い**（`FilesystemArtifactStore`）。
    当初はオブジェクトストレージ（MinIO）を置く想定だったが、1 台で動かす
    設計では足す理由が無く、開発の compose に立てたまま一度も使われて
    いなかった（#248）。

    **要るのは機械を分けたときで、扱う媒体の種類ではない。** 動画は既に
    ファイルシステムで受けて Range 配信しており（`/work` の別ディスク）、
    OCR が増やすのはテキストである。web とワーカーを別の機械に置くとき、
    あるいは複数ノードで機関を分けるときに、この Protocol の実装を足す。
    """

    def put(self, key: str, payload: bytes) -> None: ...

    def get(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...


class StoredBlobLike(Protocol):
    """`put_stream` の戻り値。サイズと 16 進 SHA-256（接頭辞なし）。"""

    byte_size: int
    sha256: str


@runtime_checkable
class StreamingArtifactStore(Protocol):
    """メモリに全体を載せずに読み書きできるストア（動画向け）。

    `ArtifactStore` とは別の Protocol にしてある ── S3 実装や
    インメモリ実装に一斉にストリーム対応を強いないため。動画の受付・配信は
    この Protocol を要求する（`FilesystemArtifactStore` が両方を満たす）。
    """

    def put_stream(self, key: str, chunks: Iterable[bytes]) -> StoredBlobLike: ...

    def open_read(self, key: str) -> IO[bytes]: ...

    def size(self, key: str) -> int: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...


@dataclass(frozen=True)
class SubmissionCounts:
    """コースの提出の内訳（#219）。

    **数だけを返す。** 消してよいかの判断も画面の件数も数しか要らず、
    提出の文書を数千件持ってくる理由が無い。
    """

    #: 成績にも測定にも数える提出。**1 件でもあればコースは消せない。**
    learner: int
    #: 動作確認とデモ（`Submission.is_trial`）。
    trial: int


@dataclass(frozen=True)
class ScoredRow:
    """得点の分布を描くのに要る値だけ（#253）。

    **提出の文書は持ってこない。** 図は棒 11 本で、そのために 1 行 650 バイトの
    文書を数千件運ぶ理由が無い ── ここにあるのは列から直に引ける値だけで、
    1 行あたり数十バイトに収まる。

    **集計（`GROUP BY`）にしない理由。** 一覧の絞り込みは 6 つあり、SQL に
    載るのは 3 つだけである（#247）。残る状態・役割・採用提出まで集計で
    扱うと、**絞り込みの規則が SQL と Python の 2 か所に増える** ── 図と
    一覧が食い違う原因を、この issue が直そうとしている形のまま作り直す
    ことになる。規則は `Filters` の 1 か所に置き、そこへ渡す材料を細くする。

    **点は `final_ratio` から来る**（#253）。`score_ratio` は評価そのもので、
    画面に出ている点ではない。`None` は「数えない」── 保留（#235）と、
    課題版が引けない採点。
    """

    submission_id: SubmissionId
    learner_id: UserId
    task_id: TaskId
    #: 画面に出ている点。`None` は数えない。
    final_ratio: float | None
    #: 成績にも統計にも数えない提出（#108）。
    is_trial: bool
    # **採用提出を決めるのに要る**（#256）。同点なら後に出した方を採るので、
    # 点だけでは決まらない。時刻だけでも決まらない（同じ時刻に入りうる）。
    submitted_at: datetime
    attempt: int
    # 一覧の「状態」を組み立てるのに要る事実（`Row.state_label`）。**同じ
    # 絞り込みを図にも効かせるため**にここまで持つ ── 状態で絞った一覧と、
    # 絞っていない図が並ぶと、読み手はその図を絞った結果だと読む。
    #: 採点が 1 件でもあるか。無ければ「採点中」。
    graded: bool = False
    #: 教員がこの採点を読んだか（`HumanReview`）。確定の出所になる。
    reviewed: bool = False
    #: 何らかの経路で成績が閉じたか（`Finalization`）。
    finalized: bool = False
    #: 未対応の再確認の依頼があるか。
    contested: bool = False
    #: 提出が指す課題の版（配点 `max_score` を引くのに要る・2026-09-25）。採用は
    #: 版をまたいで**点数**で比べるので、割合だけでは決まらない。
    task_version_id: TaskVersionId | None = None


@runtime_checkable
class SubmissionRepository(Protocol):
    """提出のメタデータ。"""

    def save(self, submission: Submission) -> None: ...

    def get(self, submission_id: SubmissionId) -> Submission | None: ...

    def find_by_idempotency_key(self, tenant_id: TenantId, key: str) -> Submission | None:
        """冪等キーで既存の提出を引く。

        二重投入は事故ではなく日常（POST のリトライ、ブラウザの二度押し）。
        新しい提出を作る前に必ずここを見る。
        """
        ...

    def list_for_learner(
        self, tenant_id: TenantId, learner_id: UserId, task_version_id: TaskVersionId | None = None
    ) -> tuple[Submission, ...]: ...

    def list_for_course(
        self,
        course_id: CourseId,
        *,
        limit: int = 5000,
        offset: int = 0,
        task_ids: Sequence[TaskId] | None = None,
        learner_ids: Sequence[UserId] | None = None,
    ) -> tuple[Submission, ...]:
        """このコースの提出を**新しい順**に返す。**教員の一覧のためにある。**

        提出は課題版を指しており、コースを直接持たない（持たせると課題の
        移動で片方だけ古くなる）ので、課題 → コースの経路で絞る。

        **上限に当たったら古い側が落ちる**（#233）。以前は古い順に切って
        いたので、落ちるのは最近の提出だった ── 一覧は「実際に何が出ている
        か」を見る場所なので、それは目的と逆である。

        **絞り込みは読む前に効かせる**（#247）。以前は上限まで読んでから
        Python で絞っていたので、「第 3 回だけ」を見ても読み込み量は
        コース全体のままだった ── 上限に当たれば、絞り込みは**切られた
        後ろの範囲**を探すことになる。`task_ids` と `learner_ids` は
        課題と学習者で先に絞る。空の列（`()`）は「該当なし」であって
        「絞らない」ではないので、絞らないときは `None` を渡す。

        **課題で絞る。課題版ではない。** 提出は出したときの版を指しており、
        課題を直したあとの一覧には複数の版への提出が並ぶ ── 最新版だけで
        絞ると、直す前に出した提出が一覧から消える。

        `offset` は頁送りのため（#255）。**並びが定まっているからこそ
        使える** ── 新しい順（#233）でなければ、同じ頁を二度開いて違う行が
        出る。

        **判断にはこれを使わない。** 上限がある以上、ここで数えたものは
        「全部」ではない（`count_for_course` / `list_for_versions`）。
        """
        ...

    def list_for_versions(self, version_ids: Sequence[TaskVersionId]) -> tuple[Submission, ...]:
        """この課題版たちへの提出（#230）。

        **問題セット単位の操作はこれを使う。** コース全件を引いてから課題版
        で絞ると、絞り込みが `list_for_course` の上限の**後ろ**に来る ──
        コースが大きいほど問題セットの取りこぼしが増え、落ちるのは古い順に
        切るぶん**いちばん新しい提出**になる。一括採点がまさにその形だった。
        """
        ...

    def final_for_task(self, version_ids: Sequence[TaskVersionId]) -> frozenset[SubmissionId]:
        """1 つの課題の版たちへの提出のうち、学習者ごとの**最終の提出**（ADR 0035）。

        `version_ids` は**同じ課題の版を全部**渡す（版をまたいで数える）。動作確認の
        提出（`is_trial`）は数えない。規則は `aijudge_core.final_submission_ids`。
        """
        ...

    def scored_for_course(
        self,
        course_id: CourseId,
        *,
        task_ids: Sequence[TaskId] | None = None,
        learner_ids: Sequence[UserId] | None = None,
    ) -> tuple[ScoredRow, ...]:
        """得点の分布のための細い読み出し（#253）。**打ち切らない。**

        一覧には上限が要る ── **描く**からである。図に上限は要らない
        ── 数えるだけなので件数に依らない。同じ行から作っている限り、
        描画側の制約が数える側に伝染し、切られた母数の図がコース全体の
        図として読まれる（#233）。一覧を頁送りにすると同じことが起きる
        （#255）ので、先にここを切り離す。

        絞り込みの引数は `list_for_course` と同じものを取る ── 図は一覧と
        同じ範囲を描かなければならない。SQL に載らない条件（状態・役割・
        採用提出）は呼び手が `Filters` で絞る。
        """
        ...

    def count_for_course(self, course_id: CourseId) -> SubmissionCounts:
        """このコースの提出の内訳を数える（#219）。

        **判断はここで訊く。** `list_for_course` の上限は画面のためのもので、
        それを数に使うと古い側だけを見て決めることになる。
        """
        ...

    def iter_for_course(self, course_id: CourseId, *, chunk: int = 1000) -> Iterator[Submission]:
        """このコースの全提出を、古い順に流す。**打ち切らない。**

        `list_for_course` の上限は画面のためのもので、**判断に使ってはいけない**
        （#219）。コースを消してよいかは「学習者の提出が 1 件でもあるか」で
        決まるのに、切り詰めた一覧を数えると、古い側 5000 件がすべて動作確認
        だったコースで学習者の提出を見落とし、**成績ごと消える**。

        一度に全部持たずに区切って読む ── 判断する側は最初の 1 件で止められる
        ので、大きなコースでも読み切らずに済む。
        """
        ...

    def next_attempt(
        self, tenant_id: TenantId, learner_id: UserId, task_version_id: TaskVersionId
    ) -> int:
        """この学習者のこの課題に対する次の提出回数。"""
        ...

    def delete(self, submission_ids: Sequence[SubmissionId]) -> None:
        """提出と、それを指す記録を消す（#156）。

        **提出を消すのはコースを丸ごと消すときだけ。** 学習者の提出が
        1 件でもあるコースは消せない（規則は `aijudge_course_admin.courses`）ので、
        ここに届くのは教員の動作確認（trial、#108）だけになる。

        採点結果・確定・再確認の依頼・blind 採点・キューの行も一緒に消す
        ── 残すと、存在しない提出を指す行が溜まる。**規則は書かない。**
        保存層は言われたものを消す（`delete_task` と同じ分担）。
        """
        ...

    def mark_artifacts_purged(
        self, artifacts: Sequence[tuple[SubmissionId, ArtifactId]], *, purged_at: datetime
    ) -> int:
        """保存期間を過ぎて実体を消した成果物に、その時刻を書く（ADR 0020）。

        **提出は SUBMITTED 以降不変という規則の例外ではない。** 変えるのは
        提出の内容ではなく、**保管の事実**である ── `storage_key` も
        `content_hash` も `byte_size` もそのまま残り、その採点が何を見て
        付いたかは読めるままになる。`save` が不変を守る相手は提出の中身で、
        ここはそこを触らない。

        **既に印の付いたものは書き換えない。** 二度目の消去で時刻が後ろに
        ずれると、いつ消したかが分からなくなる。戻り値は実際に印を付けた数。

        提出 ID を一緒に受けるのは、**成果物が提出の JSON の中にいる**ため
        である（`submissions.document`）。ID だけで受けると、保存実装は
        JSON を検索することになり、SQLite と PostgreSQL で書き方が割れる。
        呼び手は提出を辿って成果物に着いているので、組で渡せる。
        """
        ...

    def remember_idempotency_key(
        self, tenant_id: TenantId, key: str, submission_id: SubmissionId
    ) -> None:
        """冪等キーと提出の対応を記録する。

        提出の保存と同じトランザクションで行う。ここが別トランザクション
        だと、保存できたのにキーが残らず、次の再送で提出が二重に増える。
        """
        ...


@runtime_checkable
class GradingRunRepository(Protocol):
    """採点結果。**追記のみ。**"""

    def save(self, run: GradingRun) -> None:
        """新しい採点を保存する。既存の run と同じ ID なら拒否する（P8）。"""
        ...

    def get(self, run_id: GradingRunId) -> GradingRun | None: ...

    def latest_for(self, submission_id: SubmissionId) -> GradingRun | None:
        """最新の採点。再採点していれば新しい方。"""
        ...

    def latest_for_many(
        self, submission_ids: Sequence[SubmissionId]
    ) -> dict[SubmissionId, GradingRun]:
        """複数の提出の最新採点をまとめて引く。一覧画面のためにある。

        提出 1 件ずつ `latest_for` を呼ぶと、課題数 × 提出回数のクエリに
        なる。**採点が無い提出は結果に現れない**（None を詰めない）ので、
        呼び出し側は `.get()` で受ける。
        """
        ...

    def list_for(self, submission_id: SubmissionId) -> tuple[GradingRun, ...]:
        """この提出の全採点。古い順。過去の採点も消さない（P8）。"""
        ...

    def supersede(self, old_id: GradingRunId, new_id: GradingRunId) -> None:
        """旧採点に「これに置き換わった」と記す。

        **保存済みの GradingRun に許される唯一の変更。** `superseded_by` は
        新しい採点が生まれて初めて確定する値で、旧採点の側に書くしかない。
        既に設定済みなら拒否する（二度書き換えられるなら不変ではない）。
        """
        ...


@runtime_checkable
class ReviewRepository(Protocol):
    """教員の確認・修正、blind 採点、そして成績の確定。

    **`Finalization` の存在が成績の確定を意味する**（`HumanReview` ではない）。
    確定は教員の個別レビューからも、課題単位の一括操作からも、締切経過による
    自動確定からも起きる。`HumanReview` はそのうち「教員が 1 件を読んだ」
    場合にだけ生まれる記録で、一致度の測定が使えるのはこちらだけ
    （ADR 0010）。確定が無いうちは AI の判定は暫定で、学習者に示す範囲は
    上位層が決める（設計原則 P5）。

    `BlindMark` は測定用の正解データ（ADR 0005）。抽出された提出にしか
    存在しないので、無いのは正常な状態である。
    """

    def save_review(self, review: HumanReview) -> None: ...

    def get_review(self, review_id: HumanReviewId) -> HumanReview | None: ...

    def find_review_for_run(self, run_id: GradingRunId) -> HumanReview | None: ...

    def reviews_for_run(self, run_id: GradingRunId) -> tuple[HumanReview, ...]:
        """この採点の確認を**古い順に全部**（#275）。訂正の履歴を画面に出すため。"""
        ...

    def save_blind_mark(self, mark: BlindMark) -> None:
        """blind 採点を保存する。既にあれば拒否する。

        二度目を受け付けると、AI を見たあとの段階で上書きできてしまい、
        正解データが汚れる（ADR 0005）。
        """
        ...

    def find_blind_mark(self, submission_id: SubmissionId) -> BlindMark | None: ...

    def save_blind_correction(self, correction: BlindMarkCorrection) -> None:
        """blind 採点の訂正を**追記**する（ADR 0031）。元の blind 採点には触らない。

        同じ ID の二度目は拒否する（追記のみ・P8）。
        """
        ...

    def blind_corrections(self, submission_id: SubmissionId) -> tuple[BlindMarkCorrection, ...]:
        """この提出の blind 採点の訂正を**古い順に全部**。最新が効く（`corrected_mark`）。"""
        ...

    # -- 学習者からの再確認の依頼 --

    def save_request(self, request: ReviewRequest) -> None:
        """レビュー依頼を保存する。同じ採点に二重に出させない。"""
        ...

    def find_request_for_run(self, run_id: GradingRunId) -> ReviewRequest | None: ...

    def get_request(self, request_id: ReviewRequestId) -> ReviewRequest | None: ...

    def resolve_request(self, request_id: ReviewRequestId, review_id: HumanReviewId) -> None:
        """依頼に対応した教員レビューを結びつける。"""
        ...

    def close_request_for_superseded_run(
        self, old_run_id: GradingRunId, new_run_id: GradingRunId, at: datetime
    ) -> ReviewRequest | None:
        """置き換わった採点に付いた**未対応の**依頼を「再採点により終了」として閉じる。

        閉じた依頼を返す（閉じるものが無ければ None）。教員が答えた依頼と、既に
        閉じた依頼には触れない（追記のみ・P8）。採点を置き換えるのと**同じ
        UnitOfWork** で呼ぶ ── 別にすると、置き換えだけが入って依頼が待ち行列に
        残り、確定しても対応済みにならない状態ができる（2026-11-13）。
        """
        ...

    def request_closed_by(self, run_id: GradingRunId) -> ReviewRequest | None:
        """この採点が置き換えたことで終了した依頼。学習者に案内を出すために引く。"""
        ...

    # -- 成績の確定 --

    def save_finalization(self, finalization: Finalization) -> None:
        """確定を保存する。同じ採点に二度目は拒否する。

        二度確定できると成績が二つ存在する。やり直しは再採点から。
        """
        ...

    def find_finalization_for_run(self, run_id: GradingRunId) -> Finalization | None: ...

    def decisions_for_runs(
        self, run_ids: Sequence[GradingRunId]
    ) -> dict[GradingRunId, RunDecision]:
        """複数の採点について、レビュー・依頼・確定をまとめて引く。

        一覧画面のためにある。1 件ずつ 3 回引くと採点数 × 3 のクエリになる。
        何も付いていない採点は結果に現れない。
        """
        ...


@runtime_checkable
class CourseReviewQueries(Protocol):
    """コース・課題を単位にした読み取り（#435）。**保存層だけが実装する。**

    どれも提出を課題 → コースの経路で絞るので、課題の表と結合する。課題は
    別のサブシステム（`aijudge_authoring`）の記録で、インメモリの
    `ReviewRepository` はそれを持たない ── 以前はこれらを `ReviewRepository`
    に置いていたので、インメモリ実装は `@runtime_checkable` の Protocol を
    満たしておらず（`isinstance` が偽）、画面は SQL の具象メソッドを直接
    呼んでいた。分けて、どちらが何を約束するかを型に言わせる。
    """

    def pending_for_course(
        self, course_id: CourseId, *, include_decided: bool = False, limit: int | None = 200
    ) -> tuple[tuple[Submission, GradingRun], ...]:
        """このコースで教員の確認を待っている提出（最新の採点 1 件につき 1 行）。

        並びは提出の古い順。`limit=None` で全件 ── **後から絞り込む呼び出し側は
        必ず None を渡す**（上限で先に切ると、新しい提出が絞り込みの前に消える）。
        """
        ...

    def requested_for_course(
        self, course_id: CourseId, *, include_resolved: bool = False, limit: int = 200
    ) -> tuple[tuple[Submission, GradingRun, ReviewRequest], ...]:
        """学習者が再確認を依頼した提出。教員の待ち行列。"""
        ...

    def attention_counts_for_course(self, course_id: CourseId) -> AttentionCounts:
        """このコースの「人待ち」の件数（#189）。

        **数だけを引く。** 左の帯は全ページに出るので、行を持ってきて
        `len()` を取ると 1 ページごとに提出の件数ぶんの転送を払う。
        一括確定の画面が使う `pending_counts` は課題ごとに 1 回引くので
        課題 41 問のコースでは 42 クエリになる ── 帯にそれは置けない。

        **一括確定の画面と同じ数を返すこと。** 帯の数字と、開いた先の
        件数が違うと、帯は数字を出す意味を失う（どちらが本当か分からない
        なら、確かめに開くことになる）。
        """
        ...

    def blind_candidates_for_course(self, course_id: CourseId) -> tuple[tuple[str, str], ...]:
        """blind 採点の候補になる提出の ID（2026-10-01）。

        採点が届いていて、まだ blind 採点が無い、**学習者の**提出（試行は除く・#108）。
        **（提出 ID, 最新の採点の課題版 ID）だけを返す。** 版 ID は「AI が判定する課題か」を
        採点した版で決めるため（AI の判定が無い課題は抽出しない）。
        抽出は提出 ID のハッシュで決まり（ADR 0005）SQL では
        絞れないので、呼ぶ側がハッシュで絞る ── 左の帯が全ページで数えるため、
        提出の文書は運ばない。blind 採点の一覧（`_blind_rows`）と同じ数になること。
        """
        ...

    def unfinalized_for_task(
        self, task_id: TaskId, *, limit: int | None = None
    ) -> tuple[tuple[Submission, GradingRun, ReviewRequest | None], ...]:
        """この課題でまだ確定していない提出。一括確定と自動確定が読む。

        提出のたびに 1 行ではなく、**最新の採点 1 件につき 1 行**。
        未対応の異議申立を判定できるよう、依頼も一緒に返す。
        """
        ...


@runtime_checkable
class ReviewStore(ReviewRepository, CourseReviewQueries, Protocol):
    """保存層のレビューの記録が満たすもの（1 件ずつの操作 + コース単位の読み取り）。

    コース単位の読み取りを使う処理（一括確定・自動確定・画面の一覧）はこれを
    受け取る。インメモリの `ReviewRepository` は渡せない ── 渡せないことが
    型で分かるのが、分けた目的である（#435）。
    """


@runtime_checkable
class JobQueue(Protocol):
    """採点ジョブのキュー。

    Phase 0 はインメモリ／DB のポーリング。Redis Streams に載せ替えても
    この形は変わらない。
    """

    def enqueue(self, job: GradingJob) -> GradingJob:
        """投入する。同じ冪等キーのジョブがあれば**それを返す**（新規作成しない）。"""
        ...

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
        """実行可能なジョブを 1 つ取る。無ければ None。

        リースの切れた RUNNING も取り直しの対象にする。ただし試行を使い
        切ったものは渡さず FAILED にする（`GradingJob.taken`・#398）。

        `lane` が None なら列を問わない（ワーカー 1 本の構成。書き起こしの
        列を立てていない環境で、付け替えたジョブが誰にも取られないことを防ぐ）。
        """
        ...

    def update(self, job: GradingJob) -> None: ...

    def lock(self, job_id: str) -> GradingJob | None:
        """現在値を読み、**トランザクションが終わるまで他の書き手を待たせる。**

        完了・失敗・リース延長の前に「まだ自分が持っているか」を確かめる
        ために使う（#399）。確かめてから書くまでの間に別のワーカーが
        取り直すと、確かめた意味が無い。
        """
        ...

    def get(self, job_id: str) -> GradingJob | None: ...

    def find_by_idempotency_key(self, key: str) -> GradingJob | None: ...

    def awaiting(self, submission_id: SubmissionId, phase: GradingPhase) -> bool:
        """この提出にその段階の未了ジョブがあるか。

        「AI 評価がまだ来ていない」と「AI 評価が失敗して観点が空のまま」を
        画面で区別するために要る。前者は待てばよく、後者は教員が埋める。
        """
        ...

    def pending_count(
        self,
        subject_profile: str | None = None,
        phase: GradingPhase | None = None,
        lane: JobLane | None = None,
    ) -> int:
        """待ち行列の長さ。締切前の滞留を見るのに使う。"""
        ...

    def load(self, now: datetime) -> tuple[QueueLoad, ...]:
        """段階と列ごとの、処理中・待ち・寝かせの件数（全コース）。

        **ワーカーはコースをまたいで共有している**ので、混雑はキュー全体で
        見るしかない。件数だけを返し、どのコースのジョブかは返さない。
        1 件も無い組は返さない。並びは段階・列の名前順。
        """
        ...

    def position_in_queue(
        self, submission_id: SubmissionId, phase: GradingPhase, now: datetime
    ) -> int | None:
        """この提出の当該段階ジョブが、ワーカーに取られるまでに前に何件あるか。

        **学習者への待ち表示のため**（「あなたの前に N 件」）。
        RUNNING（別ワーカーが処理中）は 1 件として数える。まだ動いていない
        提出（`awaiting` が偽）や、時刻まで寝かせてあるジョブは `None`。
        `reserve` と同じ順序（`available_at, created_at, id`）で数える。
        **数えるのは自分と同じ列（`lane`）だけ**（#627）。別の列のジョブは
        別のワーカーが取るので、前に並んでいない。
        """
        ...

    def release_waiting(self, submission_ids: Sequence[SubmissionId], now: datetime) -> int:
        """採点開始時刻まで寝かせてあるジョブを、いま取れる状態にする。

        試験の一括採点（#67）。**すでに取れるジョブは触らない** ── 触ると
        走っている最中のリースを巻き戻す。変えた件数を返す。
        """
        ...

    def reschedule_waiting(
        self, submission_ids: Sequence[SubmissionId], starts_at: datetime | None, now: datetime
    ) -> int:
        """採点開始時刻まで寝かせてあるジョブを、新しい開始時刻に合わせる。

        開始時刻が過去か `None` なら、いま取れる状態にする。**再試行の待ちは
        動かさない**（`attempts` が 1 以上）── 時刻を変えると間隔の制御が崩れる。
        変えた件数を返す。
        """
        ...

    def waiting_count(self, submission_ids: Sequence[SubmissionId], now: datetime) -> int:
        """まだ寝かせてあるジョブの件数。押す前に「何件動くか」を出すため。"""
        ...

    def failed_for(self, submission_ids: Sequence[SubmissionId]) -> tuple[GradingJob, ...]:
        """リトライ上限まで落ちたジョブ。

        一括採点で一部が落ちたとき、**気づけないと成績が欠けたまま確定する**。
        """
        ...


@runtime_checkable
class Outbox(Protocol):
    """ドメインイベントの送信箱（Outbox パターン）。

    提出の保存とイベントの記録を同じトランザクションに入れるためにある。
    保存できたのにイベントが出ない、あるいは逆が起きると、採点されない提出か
    存在しない提出の採点が生まれる。
    """

    def append(self, event: DomainEvent) -> None: ...

    def unpublished(self, limit: int = 100) -> tuple[DomainEvent, ...]: ...

    def mark_published(self, event_ids: Sequence[str]) -> None: ...


@runtime_checkable
class UnitOfWork(Protocol):
    """1 つのトランザクション境界。

    提出・ジョブ・イベントは同時に成立しなければならない。インメモリ実装では
    何もしないが、境界を型で持っておかないと DB 実装で後から入れられない。
    """

    submissions: SubmissionRepository
    runs: GradingRunRepository
    reviews: ReviewRepository
    jobs: JobQueue
    outbox: Outbox

    def __enter__(self) -> UnitOfWork: ...

    def __exit__(self, *exc: object) -> None: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...


def artifact_storage_key(
    tenant_id: TenantId, submission_id: SubmissionId, artifact_id: ArtifactId, filename: str | None
) -> str:
    """オブジェクトストレージ上のキー。

    テナントを先頭に置くのは、後からテナント単位で移動・削除・容量計算を
    するときにプレフィックス走査で済むため（Phase 8 で効く）。
    """
    suffix = f"/{filename}" if filename else ""
    return f"{tenant_id}/{submission_id}/{artifact_id}{suffix}"


def gradable_contents(submission: Submission, store: ArtifactStore) -> dict[ArtifactId, bytes]:
    """採点対象 Artifact の中身を読む。

    採点パイプラインの `ContentLoader` に渡す形に揃える。
    書き起こしは学習者が確定させたものだけが対象になる（core 側の規則）。

    **ストリーム種別（動画）は読まない。** 中身は別ストアにあり、評価器に
    渡す経路も無い（観点は `HUMAN_SCORED` で宣言し教員が採点する）。
    ここに入れると `store.get` が別ストアのキーを引いて失敗する。
    ContentLoader 側は欠けたキーを空バイト列として扱う。
    """
    return {
        artifact.id: store.get(artifact.storage_key)
        for artifact in submission.gradable_artifacts
        if not artifact.kind.is_streamed
    }


def artifact_for(
    submission: Submission, artifact_id: ArtifactId
) -> Artifact | None:  # pragma: no cover - 補助
    return next((a for a in submission.artifacts if a.id == artifact_id), None)
