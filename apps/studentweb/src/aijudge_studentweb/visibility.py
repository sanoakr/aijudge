"""学習者に何を見せるか。

**AI の判定は採点直後に見せる。** 教員の確認を待たせない。

以前は待たせていた（設計原則 P5「教員が最終権限を持つ」を、そのまま
「教員が見るまで示さない」と読んでいた）。だが P5 が要求するのは
**最終権限が教員にあること**であって、途中経過を伏せることではない。
待たせると次のことが起きる。

- 学習者は締切前に自分の到達点を知れない。速く返せることが AI 採点の
  価値の中心なのに、その価値が教員の作業速度で消える
- 教員は全件を見るまで誰にも結果を返せない。受講 91 名で現実的でない

代わりに**異議申し立ての導線**を置く（設計方針 §9.4 が求めているもの）。
学習者は結果画面から再確認を依頼でき、そのとき**根拠説明を必須**にする。

    採点 → AI の判定を提示 → （学習者が疑えば）依頼 → 教員が確定

そして**期限を示す**。締切を過ぎた採点は「仮確定」として、いつ確定するかを
学習者に告げる（`GradeWindow`）。

    締切      仮確定。「MM/DD HH:MM に確定します」と示し、異議を受け付ける
    締切+n    確定。依頼はここで締め切る

期限を示さずに静かに確定させると、確定したこと自体が事後にしか分からない。
逆に期限を示した以上、そこで締め切ってよい ── 締め切らないと、教員の待ち行列は
学期末まで新しい依頼を受け続ける。確定後の申し出は画面の外（担当教員）に回す。

**採点できなかった観点があるときは、総合点を出さない。**

S6 が止まっていれば AI 評価器は飛ばされ、その観点は `unscored_criteria` に
残る（P2 の劣化動作）。このとき決定的評価の結果は**そのまま返す** ── テスト
実行の合否は確定した事実で、伏せる理由が無いし、学習者が次に直すものはそこから
分かる。

伏せるのは**全体の仮評価**である。残った観点だけを比例配分した合計は、
「読みやすさが未評価のまま 100%」のように、欠けている観点を知らない学習者に
到達度として読まれる。観点の一覧には「確認中」と出ているが、大きく出る数字の
方が先に目に入る。部分的な合計は、正しい数字より誤読される数字である。

**伏せるのは「機械の判定が無い」ことではなく「点がまだ定まっていない」ことによる**
（`GradingRun.is_provisional`）。集約のゲートで打ち切った観点にも判定は無いが、
そちらは確定した 0% なので合計は出す ── 判定の有無だけで伏せると、打ち切りが
仕様どおりに働いた提出まで、いつまでも点の出ない画面になる（Issue #10）。

教員には出す。欠けを埋めて確定させるのが教員の仕事で、決定的評価が何を返した
かはその判断材料になる。

確定した成績は区別して見せる。**確定の出所まで区別する。** 教員が読んで
確定したものと、締切後に機械が確定したものを同じ「確認済み」で出すのは
学習者に対する嘘になる（ADR 0010）。前者は人が根拠を書いており、後者は
まだ誰も読んでいない ── 学習者が異議を申し立てるかどうかの判断が変わる。

**落ちたテストケースの入力は見せる。期待出力は見せない**（2026-10-18）。
「不一致: case1」だけでは、非公開のケースでどの入力のときに間違えたのかが
分からず、直しようがない。期待出力まで見せると答えそのものになる。いつ
見せるかは問題セットの設定（`Task.failed_inputs`）で、既定はすぐ。

**例外: 問題セットが「教員の確認後に返す」なら、確認まで何も見せない**（ADR 0033・
`Task.results_after_review`）。上の判断を覆すのではなく、レポートのように教員が読んで
から返したい回に限って選べるようにしたものである。隠すのではなく**結果を持たせない**
（`ResultView.criteria` が空）── テンプレートの分岐を 1 つ忘れても、出す値が無い。

**この判断は UI ではなくここに置く。** テンプレートの `{% if %}` に散らすと、
画面を 1 つ足したときに漏れる。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from aijudge_core import (
    CriterionScore,
    EvaluatorKind,
    FailedInputs,
    Finalization,
    FinalizationSource,
    GradeWindow,
    GradingRun,
    HumanReview,
    LatePenalty,
    RubricCriterion,
    TaskVersion,
    final_score,
    grade_window,
    score_withheld,
    settles_at,
)

# 見せる入力の件数と長さの上限。**全部は出さない** ── 1 観点に数十件のケースが
# あると画面が入力で埋まり、肝心の根拠が読めなくなる。最初に落ちたものから見れば、
# 直す糸口には足りる。
MAX_FAILED_INPUTS = 3
MAX_FAILED_INPUT_CHARS = 1000


@dataclass(frozen=True)
class FailedInput:
    """落ちたテストケース 1 件の入力。期待出力は持たない（答えになる）。"""

    name: str
    input: str
    truncated: bool = False


@dataclass(frozen=True)
class CriterionView:
    """学習者に見せる観点 1 つ。"""

    criterion: RubricCriterion
    level: int | None
    rationale: str | None
    evidence_lines: tuple[int, ...]
    # 採点されていない、または確定を待っている。
    pending: bool
    # 集約のゲートで打ち切られた観点。**保留ではなく確定した 0%。**
    gated: bool = False
    # 評価器を割り当てていない観点（人が採点する）。**壊れているのではない。**
    by_human: bool = False
    # 教員が AI の判定を変えた。
    adjusted: bool = False
    # AI が判定した観点か。決定的評価（テスト実行）と区別して見せる。
    by_ai: bool = False
    # 落ちたテストケースの入力（最初の `MAX_FAILED_INPUTS` 件）。
    failed_inputs: tuple[FailedInput, ...] = ()
    # 落ちたケースが見せた件数より多いか。
    more_failed: bool = False

    @property
    def source(self) -> str:
        """この観点を誰が採点するか: `test`（テスト実行）・`ai`・`human`（担当教員）・`gated`。

        **点が付くまで分からないものは、機械の判定が無い観点として `ai` とみなす**
        （人の採点は `by_human` で分かる）。決定的段階の run で未採点の観点は、あとの
        AI 段階で採点されるものだから ── 評価器が落ちて点の付かなかった観点もここに入る。
        """
        if self.gated:
            return "gated"
        if self.by_human:
            return "human"
        if self.by_ai or self.pending:
            return "ai"
        return "test"

    @property
    def ratio(self) -> float | None:
        """この観点の段階の得点率（0〜1）。まだ決まっていなければ None。教員の調整後の段階。"""
        if self.gated:
            return 0.0
        if self.level is None:
            return None
        return self.criterion.level_for(self.level).score_ratio

    @property
    def label(self) -> str:
        if self.gated:
            # 打ち切りは仕様どおりの結果なので「確認中」ではない。0% である
            # ことと、なぜ評価されなかったのかを同じ行で示す。
            return "評価していません（前の観点が 0% のため・0%）"
        if self.pending:
            # 「確認中」だと機械が動いている最中に読める。人の採点を待って
            # いる観点は、待っている相手が違う。
            #
            # **待っているあいだだけの言い方である**（#236）。以前はここが
            # `pending` より先にあり、教員が段階を付けたあとも「採点します」
            # と出続けていた ── 総合点は動くのに、その内訳が出なかった。
            return "担当教員が採点します" if self.by_human else "確認中"
        if self.level is None:
            return "採点できませんでした"
        return self.criterion.level_for(self.level).label


SOURCE_LABELS = {
    "test": "テスト実行",
    "ai": "AI",
    "human": "担当教員",
    "gated": "評価していません",
}


@dataclass(frozen=True)
class SourceShare:
    """総合点のうち、1 つの採点者（テスト実行・AI・担当教員）が決める分。

    **合計を作る場所ではない。** 合計は `aijudge_core.final_score` に 1 つだけある。
    これは「合計のうち誰がどれだけ決める分か」を見せるための内訳で、満点の割合
    （0〜1）で持つ。`possible` は観点の重みの和、`earned` は点が決まった観点の
    重み × 段階の得点率の和。**待っている観点の分は `earned` に入れない**（分母の
    `possible` には入っている）ので、「70 / 70」と「― / 30」が並び、途中の数字が
    完成した合計に見えない。
    """

    source: str
    possible: float
    earned: float
    #: 点がまだ決まっていない観点があるか。
    pending: bool
    #: 教員が段階を調整した観点を含むか。
    adjusted: bool
    #: 観点の数。
    count: int

    @property
    def label(self) -> str:
        return SOURCE_LABELS[self.source]


@dataclass(frozen=True)
class ResultView:
    """1 採点ぶんの表示内容。"""

    criteria: tuple[CriterionView, ...]
    # 総合点（遅延の減点を引いたあと）。AI の判定に基づく暫定値でも見せる
    # （`confirmed` で区別する）。ただし**採点できなかった観点があるあいだは
    # None**（保留）。
    score_ratio: float | None
    confirmed: bool
    # 遅延の減点。**評価点と分けて見せる**（P4）。合計だけを出すと、
    # 何点引かれたのかが学習者にも異議申立にも分からない。
    penalty: LatePenalty | None = None
    # 減点前の評価点。減点があるときだけ意味を持つ。
    evaluation_ratio: float | None = None
    # 教員が減点を免除したか。
    penalty_waived: bool = False
    feedback: str | None = None
    # 確定の出所。確定していなければ None。
    finalized_by: FinalizationSource | None = None
    # いまどの段階か（締切前 / 仮確定 / 期限経過）。
    window: GradeWindow = GradeWindow.OPEN
    # 確定する（した）予定時刻。自動確定を設定していないコースでは None。
    settles_at: datetime | None = None
    # 根拠説明（確定済みのとき）。教員が書いたものか、自動確定の定型文。
    review_comment: str | None = None
    #: 確定したあとに担当教員が直したか（#275）。**直したことは伝える** ──
    #: 一度示した点が動くので、黙って差し替えると「前に見た点は何だったのか」
    #: に答えられない。**誰が直したかは出さない**（役割で足りる・スタッフ側で
    #: は login が辿れる）。
    corrected: bool = False
    # 再確認の依頼を出せるか。出せないなら理由。
    can_request_review: bool = False
    #: 確定後の依頼を受けている期限（`Task.review_requests_until`）。受けていなければ None。
    review_window_until: datetime | None = None
    request_reason: str | None = None
    requested: bool = False
    #: 前の採点に出した依頼が、再採点で置き換わって終了したか（2026-11-13）。
    #: 欄は新しい採点に対して開いている ── 終わったことと、改めて出せることを伝える。
    request_closed_by_regrade: bool = False
    # 教員の確認を待っていて、結果を何も持っていないか（ADR 0033）。
    held_for_review: bool = False
    #: 確認後に返す回で、後に出し直した提出か（ADR 0035）。評価するのは最終の提出だけ
    #: なので、この提出の結果は（確認済みでも）返さない。`held_for_review` も真になる。
    superseded: bool = False

    @property
    def has_pending(self) -> bool:
        return any(view.pending for view in self.criteria)

    @property
    def shares(self) -> tuple[SourceShare, ...]:
        """総合点の内訳（テスト実行・AI・担当教員・打ち切り）。観点が無い採点者は出さない。

        機械の採点と AI の採点は届く時刻が違う（ADR 0011）。合計だけを見せると、
        AI の分が届いたときに点が「上がった」ように読まれる。**誰の分がいま決まって
        いて、誰の分を待っているか**を分けて見せる。
        """
        groups: dict[str, list[CriterionView]] = {}
        for view in self.criteria:
            groups.setdefault(view.source, []).append(view)
        out: list[SourceShare] = []
        for source in ("test", "ai", "human", "gated"):
            rows = groups.get(source)
            if not rows:
                continue
            out.append(
                SourceShare(
                    source=source,
                    possible=sum(row.criterion.weight for row in rows),
                    earned=sum(
                        row.criterion.weight * row.ratio for row in rows if row.ratio is not None
                    ),
                    pending=any(row.pending for row in rows),
                    adjusted=any(row.adjusted for row in rows),
                    count=len(rows),
                )
            )
        return tuple(out)

    @property
    def penalized(self) -> bool:
        """遅延の減点が実際に効いているか。免除されていれば偽。"""
        return self.penalty is not None and not self.penalty_waived

    @property
    def score_withheld(self) -> bool:
        """総合点を保留しているか。

        観点ごとの結果は出ているのに合計だけが無い状態なので、**なぜ無いのかを
        必ず添える**（テンプレートの責務）。黙って空にすると、採点が壊れたのか
        点が 0 なのか学習者に区別できない。
        """
        return self.score_ratio is None and bool(self.criteria)

    @property
    def provisional(self) -> bool:
        """まだ確定していない点数か。"""
        return not self.confirmed

    @property
    def reviewed_individually(self) -> bool:
        """教員がこの提出を実際に読んだか。

        確定していても偽になりうる（一括確定・自動確定）。**この区別を
        表示から落とさない。** 落とすと、誰も読んでいない成績が「教員が
        確認しました」として学習者に出る。
        """
        return self.finalized_by is FinalizationSource.INSTRUCTOR_REVIEW

    @property
    def provisional_pending(self) -> bool:
        """仮確定か ── 締切を過ぎ、確定の予定時刻が示されていて、まだ確定していない。"""
        return not self.confirmed and self.window is GradeWindow.PROVISIONAL

    @property
    def confirmation_label(self) -> str:
        """確定の状態を 1 行で表す。テンプレートはこれを出す。"""
        if self.finalized_by is None:
            return "AI の判定（確定前）"
        if self.finalized_by is FinalizationSource.INSTRUCTOR_REVIEW:
            return "担当教員が確認した成績"
        if self.finalized_by is FinalizationSource.INSTRUCTOR_BULK:
            return "担当教員が確定した成績（個別の確認は経ていません）"
        return "締切後に自動で確定した成績（個別の確認は経ていません）"


def build_result_view(
    run: GradingRun,
    task_version: TaskVersion,
    review: HumanReview | None,
    *,
    request: object | None = None,
    closed_request: object | None = None,
    finalization: Finalization | None = None,
    auto_finalize_after_minutes: int | None = None,
    #: この採点に付いた確認の件数（#275）。2 件以上なら訂正されている。
    #: **件数だけ渡す** ── 学習者に必要なのは「直された」という事実で、
    #: 誰がいつ何を書いたかではない（それはスタッフ側で辿れる）。
    reviews: int = 1,
    now: datetime | None = None,
    #: 落ちたケースの入力を見せるか（`Task.failed_inputs`）と、そのときの締切。
    #: **渡されなければ見せない** ── 呼ぶ側が課題を知らない経路で漏らさない。
    failed_inputs: FailedInputs | None = None,
    deadline: datetime | None = None,
    #: 教員が確認するまで結果を見せない回か（`Task.results_after_review`・ADR 0033）。
    results_after_review: bool = False,
    #: この提出の後に、同じ学習者が同じ課題へ出し直しているか（ADR 0035）。
    #: 効くのは確認後に返す回だけ。
    superseded: bool = False,
    #: 確定したあとも依頼できる期限（`Task.review_requests_until`・2026-11-17）。
    #: 過ぎていれば（または無ければ）従来どおり、確定で欄を閉じる。
    review_requests_until: datetime | None = None,
) -> ResultView:
    """採点結果を学習者向けの表示に畳む。

    `request` はこの採点に対する再確認の依頼（`ReviewRequest`）。既に出して
    いれば二重に出させない。

    仮確定の窓は**この採点が終わった時刻**（`run.created_at`）と
    `auto_finalize_after_minutes` から出す。**締切は起点にしない** ── 締切
    起点だと、締切前に出した学習者は自分の点が確定するまで何日も待つ。
    採点は提出直後に終わるので、そこから n 分で閉じれば締切前に確定し、
    締切前に出し直せる（出し直しは確定に妨げられない）。

    猶予が設定されていなければ確定の予定は無く、窓は開いたまま（期限を
    示していないので締め切れない）。

    `finalization` が成績の確定である。`review` はそのうち「教員が読んだ」
    場合にだけ在り、段階の修正を持つ（ADR 0010）。片方だけを見て確定を
    判断すると、一括確定・自動確定した成績が暫定のまま学習者に出続ける。

    **`review` は `finalization` より後から来ることがある。** 自動確定した
    成績に学習者が異議を申し立て、教員が読んで修正する経路がそれで、
    そのとき確定の記録は最初のもの（自動確定）のままである（追記のみ、P8）。
    学習者に見せる顔は教員が読んだ方を採る ── 後から人が読んだのなら、
    それがその成績について言える一番強いことだから。
    """
    # **確認後に返す回は、最終の提出だけを評価する**（ADR 0035）。出し直す前の提出は、
    # 確認済みでも結果を返さない ── 返すと、同じ課題に評価が 2 つ並ぶ。
    if results_after_review and superseded:
        return ResultView(
            criteria=(),
            score_ratio=None,
            confirmed=False,
            request_reason="この問題セットは、最後に出した提出だけを評価します。",
            held_for_review=True,
            superseded=True,
        )
    # **確定済みの成績は伏せ直さない。** 確認後に返す回は自動でも一括でも閉じないので、
    # 確定だけがあるのは、この設定を入れる前に閉じたものである。一度返した成績を
    # 設定の変更で消さない。
    if results_after_review and review is None and finalization is None:
        return ResultView(
            criteria=(),
            score_ratio=None,
            confirmed=False,
            request_reason="担当教員が確認してから結果をお返しします。",
            held_for_review=True,
        )

    by_criterion: dict[str, CriterionScore] = {
        str(score.criterion_id): score for score in run.criterion_scores
    }
    # 機械の判定が無い理由。**理由で見え方が変わる**（Issue #10）。
    gated = set(run.skipped_criteria)
    by_human = set(run.awaiting_human)
    confirmed = finalization is not None or review is not None
    show_inputs = _shows_failed_inputs(failed_inputs, deadline, now or datetime.now(UTC))

    views: list[CriterionView] = []
    # 教員の段階で打ち切った観点（#675）。**機械の判定より先に見る** ── 教員が
    # 上位を 0% に下げたのなら、機械が付けた下位の段階はもう成績ではない。
    reviewed_gated = set() if review is None else set(review.gated_criteria)
    for criterion in task_version.criteria:
        if criterion.id in reviewed_gated:
            views.append(
                CriterionView(
                    criterion=criterion,
                    level=None,
                    rationale=None,
                    evidence_lines=(),
                    pending=False,
                    gated=True,
                )
            )
            continue
        score = by_criterion.get(str(criterion.id))
        reviewed_level = None if review is None else review.adjusted_levels.get(criterion.id)
        if score is None and reviewed_level is not None:
            # **人が採点した観点**（#236）。機械の判定は最初から無いので、
            # 段階は教員の記録からしか来ない ── ここを空のままにすると、
            # 総合点だけが動いて内訳が出ない（P4 は判定に根拠を求める）。
            views.append(
                CriterionView(
                    criterion=criterion,
                    level=reviewed_level,
                    rationale=None,
                    evidence_lines=(),
                    pending=False,
                    by_human=True,
                )
            )
            continue
        if score is None:
            # 判定の無い観点。評価器が落ちた・人の採点を待っている場合は
            # 暫定であることを隠さず「確認中」、ゲートで打ち切った場合は
            # 確定した 0% として出す。
            views.append(
                CriterionView(
                    criterion=criterion,
                    level=None,
                    rationale=None,
                    evidence_lines=(),
                    pending=criterion.id not in gated,
                    gated=criterion.id in gated,
                    by_human=criterion.id in by_human,
                )
            )
            continue

        level = score.level
        adjusted = False
        if review is not None:
            level = review.level_for(criterion.id, score.level)
            adjusted = criterion.id in review.adjusted_levels

        failed = _failed_inputs(run, task_version, score) if show_inputs else ()
        views.append(
            CriterionView(
                criterion=criterion,
                level=level,
                # **学習者向けの説明があればそれだけを見せる**（ADR 0035）。教員向けの
                # 詳しい説明は段階の上下の境目や評価基準に触れるので、学習者には出さない。
                # 無ければ（他の評価器・この欄より前の採点）従来どおり。
                rationale=score.learner_rationale or score.rationale,
                evidence_lines=_evidence_lines(score),
                pending=False,
                adjusted=adjusted,
                # AI の判定か、決定的評価か。学習者が区別できるようにする。
                by_ai=score.kind is EvaluatorKind.AI,
                failed_inputs=failed[:MAX_FAILED_INPUTS],
                more_failed=len(failed) > MAX_FAILED_INPUTS,
            )
        )

    # **点が定まっていないか。** 判定の有無ではなく理由で決める。
    unscored = run.is_provisional
    window = grade_window(run.created_at, auto_finalize_after_minutes, now or datetime.now(UTC))
    closes_at = settles_at(run.created_at, auto_finalize_after_minutes)
    # 教員が読んだ証拠は `HumanReview` の存在。確定の出所ではない
    # （自動確定のあとに教員が読むことがある）。
    reviewed = review is not None

    # **期限が来たら締め切る。** 締切と同時に「いつ確定するか」を示し、
    # n 時間の窓を与えてある。締め切らないと、教員の待ち行列は学期末まで
    # 新しい依頼を受け続ける。確定後の申し出は画面の外（担当教員）に回す。
    #
    # 締め切りは**時刻で**決め、確定の有無では決めない。自動確定は定期実行
    # なので期限と実際の確定の間に隙があり、そこで出された依頼は自動確定を
    # 恒久的に止める（誰も気づかないまま学期末まで残る）。
    elapsed = window is GradeWindow.ELAPSED
    # **期限つきで確定後にも開ける**（2026-11-17）。担当教員が読んだ成績は開けない
    # （読んだ上での確定で、もう一度は教員への直接の申し出）。点が定まっていない
    # ものも開けない（教員が確認する側）。可否はここ 1 か所で、POST も同じ値を見る。
    after_window = (
        review_requests_until is not None
        and (now or datetime.now(UTC)) < review_requests_until
        and review is None
        and (confirmed or elapsed)
    )
    can_request = (
        request is None and not unscored and ((not confirmed and not elapsed) or after_window)
    )

    reason: str | None = None
    if reviewed:
        reason = "担当教員が確認した成績です。"
    elif request is not None and after_window:
        # 確定済みでも、依頼が出ているなら「確定済み」より先に依頼の状態を言う。
        reason = "再確認を依頼済みです。担当教員の対応をお待ちください。"
    elif confirmed or elapsed:
        reason = "確定済みの成績です。申し出は担当教員に直接お願いします。"
    elif request is not None:
        reason = "再確認を依頼済みです。担当教員の対応をお待ちください。"
    elif run.awaiting_human:
        reason = "担当教員が採点する観点があります。採点をお待ちください。"
    elif unscored:
        reason = "採点できなかった観点があります。担当教員が確認します。"

    # 点が定まっていないあいだは総合点を出さない（モジュール冒頭）。
    # 教員が確認して欠けを埋めれば出す。**判定は `aijudge_core` に 1 つ**
    # ── ここに書き写していたせいで、教員の一覧が別の答え（0%）を出していた
    # （#235）。
    withhold = score_withheld(run, review)
    score = final_score(run, task_version, review)

    return ResultView(
        criteria=tuple(views),
        score_ratio=None if withhold else score.final,
        penalty=run.penalty,
        evaluation_ratio=None if withhold else score.evaluation,
        penalty_waived=score.waived,
        confirmed=confirmed,
        feedback=run.feedback,
        finalized_by=_finalized_by(finalization, review),
        window=window,
        settles_at=closes_at,
        review_comment=_justification(finalization, review),
        corrected=reviews > 1,
        can_request_review=can_request,
        review_window_until=review_requests_until if after_window else None,
        request_reason=reason,
        requested=request is not None,
        # この採点にまだ依頼が無いときだけ出す。新しい採点に改めて出したら、
        # そちらの状態（依頼済み・回答済み）を見せる。
        request_closed_by_regrade=closed_request is not None and request is None,
    )


def _finalized_by(
    finalization: Finalization | None, review: HumanReview | None
) -> FinalizationSource | None:
    """学習者に示す確定の出所。

    教員が読んでいれば、確定の記録が自動確定であってもそう示す。読んだ人が
    居るという事実の方が、いつ確定したかより学習者にとって重い。
    """
    if review is not None:
        return FinalizationSource.INSTRUCTOR_REVIEW
    return None if finalization is None else finalization.source


def _justification(finalization: Finalization | None, review: HumanReview | None) -> str | None:
    """根拠説明。教員が読んでいればその言葉を出す。"""
    if review is not None:
        return review.comment
    return None if finalization is None else finalization.justification


def _evidence_lines(score: CriterionScore) -> tuple[int, ...]:
    lines: set[int] = set()
    for evidence in score.evidence:
        span = evidence.span
        if span.kind == "line":
            lines.update(range(span.start_line, span.end_line + 1))
    return tuple(sorted(lines))


def _shows_failed_inputs(
    setting: FailedInputs | None, deadline: datetime | None, now: datetime
) -> bool:
    """落ちたケースの入力を、いま見せてよいか。

    「締切後」で締切が無い課題には見せない ── 過ぎる時刻が無いのだから、
    「すぐ」と同じに倒すと、締切後にしたかった設定が黙って効かなくなる。
    """
    if setting is None or setting is FailedInputs.NEVER:
        return False
    if setting is FailedInputs.IMMEDIATELY:
        return True
    return deadline is not None and now >= deadline


def _failed_inputs(
    run: GradingRun, task_version: TaskVersion, score: CriterionScore
) -> tuple[FailedInput, ...]:
    """この観点を判定した評価器が落としたケースの入力。

    入力は**採点に使った版**の検証データから引く（`task_version`）── 評価器の
    生の出力は入力を持たない。名前と評価器の両方で突き合わせる。入力の形を
    持たない検証データ（項目表・関数の検査）は何も出さない。
    """
    result = next(
        (item for item in run.evaluator_results if item.id == score.evaluator_result_id), None
    )
    if result is None:
        return ()
    cases = result.raw_output.get("cases")
    if not isinstance(cases, list | tuple):
        return ()
    inputs = {
        case.name: case.payload.get("input")
        for case in task_version.test_cases
        if case.evaluator_id == result.evaluator_id
    }
    out: list[FailedInput] = []
    for entry in cases:
        if not isinstance(entry, dict) or entry.get("passed") is not False:
            continue
        name = str(entry.get("name", ""))
        text = inputs.get(name)
        if not isinstance(text, str):
            continue
        out.append(
            FailedInput(
                name=name,
                input=text[:MAX_FAILED_INPUT_CHARS],
                truncated=len(text) > MAX_FAILED_INPUT_CHARS,
            )
        )
    return tuple(out)
