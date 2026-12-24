"""提出の一覧と絞り込み。

**教員が「実際に何が出ているか」を見る場所。** 待ち行列（再確認の依頼）と
確定処理は、手を動かす必要があるものだけを出す ── そこに全提出を混ぜると、
どちらの画面も使えなくなる（ADR 0009）。一方で、授業の途中で「第 3 回の
p2 はどのくらい通っているか」を見たいことは常にあり、その入口がここである。

**絞り込みは URL に載せる。** 状態をサーバに持たない ── 教員は絞った結果を
そのまま学生や TA に渡すことがあり、リンクで渡せないと画面の説明から
始めることになる。

`adopted`（採用提出だけ）は、学習者に見えている成績と同じ見方をするための
ものである。同じ課題に何度も出すのが学習の形なので、全提出を平らに数えた
分布は「何度も試した人ほど低い点が多い」という形になり、到達度としては
読めない（`aijudge_studentweb.progress` が同じ規則を学習者側で使っている）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import aijudge_webui as webui
from aijudge_core import (
    Course,
    Finalization,
    FinalizationSource,
    GradingRun,
    HumanReview,
    ReviewRequest,
    ReviewState,
    Role,
    Submission,
    Task,
    TaskVersion,
    attempt_ordinals,
    final_score,
    max_scores_by_version,
    score_withheld,
)
from aijudge_core.ids import SubmissionId, TaskVersionId
from aijudge_submission.protocols import ScoredRow

from .overview import UnitGroup, unit_key

# 分布の階級。0-9, 10-19, …, 100 の 11 本。**100% は独立させる** ──
# 満点かどうかは教員が最初に見るところで、90 台に混ぜると読めない。
BUCKETS = 11


#: 一覧の 1 頁に出す件数（#255）。実測は 1 行あたり 0.65 KB・0.4 ミリ秒なので、
#: 100 件で 65 KB・0.04 秒 ── いまの 3.19 MB・2.1 秒とは桁が 2 つ違う。
#:
#: **200 にしない。** PC では 6 画面ぶんだが、畳んだ表では 1 件 1 枚（約 100px）
#: なので、携帯の 1 頁が 2 万ピクセルになる（#231）。
#: **50 にもしない。** 「先週の第 3 回」を見るのに何度も送ることになる。
#:
#: 頁数が増えることは問題にならない ── 一覧は新しい順なので、ほしいものは
#: ほぼ常に 1 頁目である。探すときは絞り込みを使う（#247）。
PAGE_SIZE = 100


@dataclass(frozen=True)
class Page:
    """いま何頁目を見ているか（#255）。

    **総数は頁に追従しない。** 「全 N 件」が 1 頁ぶんの数になると、
    コースの大きさが頁送りのたびに変わって見える。
    """

    number: int
    # **その場で読む。** 既定値に `PAGE_SIZE` を直接書くと、クラスを作った
    # 時点の値で固まる ── 件数を差し替えて試せなくなる。
    size: int = field(default_factory=lambda: PAGE_SIZE)
    #: 絞り込みに合う提出の総数。
    total: int = 0

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.size))

    @property
    def first(self) -> int:
        """この頁の先頭が何件目か（1 起点・画面に出す）。"""
        return 0 if not self.total else (self.number - 1) * self.size + 1

    @property
    def last(self) -> int:
        return min(self.number * self.size, self.total)

    @property
    def has_prev(self) -> bool:
        return self.number > 1

    @property
    def has_next(self) -> bool:
        return self.number < self.pages


@dataclass(frozen=True)
class Listing:
    """一覧に出す行と、**それが全部かどうか**（#233）。

    上限に当たったことを持ち回るのは、画面がそれを言う必要があるから
    ── 数の話ではなく、読み手が「これで全部」と思ってよいかの話である。
    """

    rows: list[Row]
    truncated: bool
    limit: int
    page: Page = field(default_factory=lambda: Page(number=1))


@dataclass(frozen=True)
class Row:
    """一覧の 1 行。"""

    submission: Submission
    run: GradingRun | None
    task: Task
    version: TaskVersion
    learner: object | None
    # **提出したときの役割**（#108）。いまの受講から引かない ── 学生が TA に
    # なった瞬間に、その人の過去の提出が絞り込みから消える（ADR 0013 の轍）。
    role: Role
    score: float | None
    finalized_by: FinalizationSource | None
    # **誰が閉じたか**（#102）。自動確定では空。出所（`finalized_by`）だけでは
    # 「誰の判断で成績が閉じたのか」に答えられない ── 記録はあった
    # （`Finalization.actor_id`）が、画面に出ていなかった。
    finalized_by_login: str
    contested: bool
    # この学習者のこの課題で、いちばん点の高い提出か（＝成績に採用される）。
    adopted: bool = False
    #: 総合点を保留しているか（#235）。`score` が `None` になる理由は
    #: 「保留」と「まだ採点が無い」の 2 つあり、**画面はそれを区別する**。
    withheld: bool = False
    #: 課題の中で何回目か（版をまたぐ・`aijudge_core.attempt_ordinals`）。0 は数えられなかった。
    #: `Submission.attempt` は版ごとに 1 から数えるので、そのまま出すと重なる。
    attempt_no: int = 0
    #: 採点のジョブが再試行の上限まで落ちたか（2026-10-11）。採点が無い提出を一律に
    #: 「採点中」と出していたので、採点が止まっていても一覧からは待っているように見えた。
    grading_failed: bool = False
    #: 学習者にいま出ている版の番号（2026-09-25）。提出の版と違えば一覧に並べて出す。
    current_version: int | None = None

    @property
    def shown_attempt(self) -> int:
        return self.attempt_no or self.submission.attempt

    @property
    def outdated(self) -> bool:
        """いまの版より前の版への提出か。"""
        return self.current_version is not None and self.version.version < self.current_version

    @property
    def is_trial(self) -> bool:
        """成績にも統計にも数えない提出か（#108）。"""
        return self.submission.is_trial

    @property
    def unit(self) -> str:
        return unit_key(self.task)

    @property
    def login(self) -> str:
        return getattr(self.learner, "login", "") or str(self.submission.learner_id)

    @property
    def state_label(self) -> str:
        if self.run is None:
            return "採点に失敗" if self.grading_failed else "採点中"
        if self.finalized_by is FinalizationSource.INSTRUCTOR_REVIEW:
            return "確定（教員が確認）"
        if self.finalized_by is FinalizationSource.INSTRUCTOR_BULK:
            return "確定（一括）"
        if self.finalized_by is FinalizationSource.AUTOMATIC:
            return "確定（自動）"
        if self.contested:
            return "再確認の依頼あり"
        return "確定前"


@dataclass(frozen=True)
class Filters:
    """絞り込みの条件。**URL の問い合わせ文字列がそのまま入る。**"""

    unit: str = ""
    task: str = ""
    learner: str = ""
    role: str = ""
    state: str = ""
    adopted: bool = False
    # 見る人に見せない課題（`aijudge_core.may_see` の外）。**URL からは入らない**
    # ── 画面が見る人の役割から決めて渡す。TA に、公開前の秘匿の課題（試験）
    # への教員の試しの提出を出さないためにある。試しの提出は模範解答に近い。
    hidden_tasks: frozenset[str] = frozenset()

    def matches(self, row: Row) -> bool:
        if str(row.task.id) in self.hidden_tasks:
            return False
        if self.unit and row.unit != self.unit:
            return False
        if self.task and str(row.task.id) != self.task:
            return False
        # **前方一致。** 受講 91 名の学籍番号を選択肢に並べても選べない。
        if self.learner and not row.login.lower().startswith(self.learner.lower()):
            return False
        if self.role and row.role.value != self.role:
            return False
        if self.state and _state_key(row) != self.state:
            return False
        return not (self.adopted and not row.adopted)

    def matches_scored(self, row: ScoredRow, *, adopted: bool) -> bool:
        """細い行（#253）に同じ絞り込みを効かせる。

        **規則を書き写さない。** 問題セット・問題・学習者は SQL で既に
        絞られている（`scored_for_course` へ同じ引数を渡す）ので、ここに
        残るのは状態・役割・採用提出の 3 つだけである。

        **役割は数える前に決着する。** 図は試行を数えない（#108）ので、
        母数は `is_trial` が偽の提出だけになる。`is_trial` は「学習者以外が
        出した、または デモ」なので、**学習者以外の役割で絞れば母数は必ず
        空**であり、学習者で絞ることは母数を変えない。近似ではなく、
        `Submission.is_trial` の定義からそうなる。

        **この理屈はデモコースでは成り立たない**（#273）。あちらでは試行も
        数えるので、`is_trial` が偽であることを前提にできない ── そして
        `ScoredRow` は `submitted_as` を持たないので、役割では絞れない。
        だから役割で絞っているあいだは試行を数えない（呼び手が決める）。
        """
        if self.role and self.role != Role.LEARNER.value:
            return False
        if self.state and _scored_state(row) != self.state:
            return False
        return not (self.adopted and not adopted)


def _scored_state(row: ScoredRow) -> str:
    """細い行の状態。**`_state_key` と同じ順で判定する。**"""
    if not row.graded:
        return "grading"
    if row.reviewed or row.finalized:
        return "finalized"
    return "contested" if row.contested else "open"


STATE_LABELS: dict[str, str] = {
    "grading": "採点中",
    "open": "確定前",
    "contested": "再確認の依頼あり",
    "finalized": "確定済み",
}


def _state_key(row: Row) -> str:
    if row.run is None:
        return "grading"
    if row.finalized_by is not None:
        return "finalized"
    return "contested" if row.contested else "open"


@dataclass
class Distribution:
    """絞り込んだ結果の分布。**画面に出すのは数字ではなく形である。**

    平均だけを出すと、二山（できた人とまったく手が付かなかった人）が
    片方の数字に潰れる。実際の演習ではそれが最も見たい形なので、階級で
    持つ。
    """

    counts: list[int] = field(default_factory=lambda: [0] * BUCKETS)
    scored: int = 0
    total: int = 0
    #: 試行として落とした件数（#108・#273）。**落とした数を持ち回る。**
    #: 持たないと、画面は「提出が無い」「採点待ち」「全部試行」を同じ
    #: 文言で出すことになる ── 前の 2 つは待てば変わり、最後は変わらない。
    trials: int = 0

    @property
    def peak(self) -> int:
        return max(self.counts) if self.counts else 0

    @property
    def mean(self) -> float | None:
        if not self.scored:
            return None
        return sum(index * 10 * count for index, count in enumerate(self.counts)) / self.scored

    def label(self, index: int) -> str:
        return "100" if index == BUCKETS - 1 else f"{index * 10}"


def distribution_of(rows: list[Row]) -> Distribution:
    """得点の分布。**教員・TA 自身の試行は数えない**（#108）。

    動作確認で通した入力は到達度ではない。混ぜると「この課題は正答率が低い」
    が、実は教員が壊れた入力を試した結果、という形で現れる。
    """
    rows = [row for row in rows if not row.is_trial]
    result = Distribution(total=len(rows))
    for row in rows:
        if row.score is None:
            continue
        result.scored += 1
        percent = max(0.0, min(1.0, row.score)) * 100
        index = BUCKETS - 1 if percent >= 100 else int(percent // 10)
        result.counts[index] += 1
    return result


@dataclass(frozen=True)
class AdoptionRule:
    """採用提出を決めるのに要る、行の外にある事実（`adopted_ids` の引数）。"""

    #: 版 → 配点。採用は割合ではなく点数で比べる。
    max_scores: Mapping[TaskVersionId, float] = field(default_factory=dict)
    #: 最終の提出を採る課題（ADR 0036）。
    final_only: Collection[str] = ()


def load_adoption(uow: object, course: Course, rows: tuple[ScoredRow, ...]) -> AdoptionRule:
    """一覧と図に同じ規則を渡すための読み出し。**画面ごとに 1 回だけ引く。**"""
    return AdoptionRule(
        max_scores=version_max_scores(uow, rows),
        final_only=final_only_tasks(uow, course.id),
    )


def load_scored(uow: object, course: Course, filters: Filters) -> tuple[ScoredRow, ...]:
    """図のための細い読み出し（#253）。**一覧とは別の経路。**

    絞り込みは一覧とまったく同じものを渡す ── 図と一覧が違う範囲を描けば、
    読み手はその図を一覧の範囲だと読む。SQL に載らない条件は
    `Filters.matches_scored` が後で絞る。
    """
    return uow.submissions.scored_for_course(  # type: ignore[attr-defined]
        course.id,
        task_ids=_task_ids(uow, course, filters),
        learner_ids=_learner_ids(uow, course, filters),
    )


def distribution_for(
    rows: tuple[ScoredRow, ...],
    filters: Filters,
    *,
    adoption: AdoptionRule | None = None,
    count_trials: bool = False,
) -> Distribution:
    """得点の分布を、一覧とは別の読み出しから作る（#253）。

    **一覧に上限が要るのは描くからで、図に上限は要らない**（数えるだけなので
    件数に依らない）。同じ行から作っている限り、描画側の制約がそのまま図の
    母数になる ── 切られた分布がコース全体の分布として読まれ、一覧を頁送りに
    すれば 1 頁ぶんの分布になる（#233・#255）。

    **教員・TA 自身の試行は数えない**（#108）。動作確認で通した入力は到達度
    ではない ── 混ぜると「この課題は正答率が低い」が、実は教員が壊れた入力を
    試した結果、という形で現れる。

    **デモコースだけは数える**（`count_trials`・#273）。`is_trial` は性質の
    違う 2 つを同じ印にしている ── 実コースでの教員の試行（**除外は必須**）と、
    デモコースへの提出（`is_demo`）である。後者には**守るべき到達度が無い**：
    そこは試すための場所で、分布もまた試す対象である。除外すると「試すための
    画面で、試した結果が見られない」という、目的と逆の形になる。

    **ここは画面のためだけの判断である。** 測定（`packages/observation`）にも
    成績にも影響しない ── あちらは `is_trial` をそのまま見る。

    **採用は `adopted_ids` で決める**（2026-12-24）。以前は「最高点と同じ点の
    行」を図の側で選んでいたので、同じ最高点を 2 回出した人が 2 件に数えられ、
    最終の提出を採る課題（ADR 0036）や版で配点が違う課題では、成績に採用されない
    提出を描いていた。
    """
    counted, trials = _counted(rows, filters, adoption=adoption, count_trials=count_trials)

    result = Distribution(total=len(counted), trials=trials)
    for row in counted:
        if row.final_ratio is None:
            continue
        result.scored += 1
        percent = max(0.0, min(1.0, row.final_ratio)) * 100
        index = BUCKETS - 1 if percent >= 100 else int(percent // 10)
        result.counts[index] += 1
    return result


def _counted(
    rows: tuple[ScoredRow, ...],
    filters: Filters,
    *,
    adoption: AdoptionRule | None,
    count_trials: bool,
) -> tuple[list[ScoredRow], int]:
    """図が数える行と、試行として落とした件数。**図はすべてこれを通す。**

    得点の分布と提出時刻の図（2026-10-22）が違う行を数えると、並んだ 2 枚が
    違う範囲を描くことになる ── 読み手はどちらも一覧と同じ範囲だと読む。
    """
    counted = list(rows) if count_trials else [row for row in rows if not row.is_trial]
    trials = len(rows) - len(counted)

    # 試行を除いてから決める（成績の表 `grades.build_gradebook` と同じ順）。
    rule = adoption or AdoptionRule()
    adopted = adopted_ids(tuple(counted), rule.max_scores, final_only=rule.final_only)
    counted = [
        row for row in counted if filters.matches_scored(row, adopted=row.submission_id in adopted)
    ]
    return counted, trials


@dataclass(frozen=True)
class CountBar:
    """提出数の棒 1 本。問題セット 1 つか、問題 1 つ。"""

    label: str
    #: 延べの提出数（棒の全長）。
    count: int
    #: 出し直しを除いた数。**学習者 × 問題で 1 件**なので、棒が問題なら提出した
    #: 学生の数、問題セットならその中の問題ぶんの合計になる。
    first: int
    #: 1 件でも出した学生の実人数。棒が問題なら `first` と同じ。
    learners: int

    @property
    def repeats(self) -> int:
        """出し直しの件数（積み上げの 2 段目）。"""
        return self.count - self.first


@dataclass(frozen=True)
class SubmissionCounts:
    """提出数の図（2026-12-24）。**単位は絞り込みで決まる。**

    問題セットで絞っていなければ棒 1 本が問題セット、絞っていればその中の
    問題になる。全課題を並べると学期末には 100 本を超えて読めない。
    """

    bars: tuple[CountBar, ...] = ()
    #: 棒 1 本が問題か（偽なら問題セット）。
    by_task: bool = False
    total: int = 0

    @property
    def peak(self) -> int:
        return max((bar.count for bar in self.bars), default=0)


def submission_counts_for(
    rows: tuple[ScoredRow, ...],
    filters: Filters,
    units: tuple[UnitGroup, ...],
    *,
    adoption: AdoptionRule | None = None,
    count_trials: bool = False,
) -> SubmissionCounts:
    """問題セットごと・問題ごとの提出数。数える行は得点の分布と同じ（`_counted`）。

    **学生の数と延べの数を積み上げる。** 棒の全長は延べで、採点待ちも数える
    （分布の「該当 N 件」と棒の合計が一致する）。1 段目は学習者 × 問題で 1 件 ──
    採点が済んでいれば「最高得点だけ」と同じ数え方だが、**点からは決めない**。点で
    選ぶと、採点開始を待つ試験の最中に、提出した学生が 0 人に見える。

    **0 件の棒も出す** ── 誰も出していない問題は、この図でいちばん見たいもの
    である。ただし学生にまだ公開していない問題セットの 0 件は当たり前なので省く。

    問題 1 つに絞ったときは空を返す。棒が 1 本では比べるものが無く、件数は
    分布の「該当 N 件」に出ている。
    """
    if filters.task:
        return SubmissionCounts(by_task=True)
    counted, _trials = _counted(rows, filters, adoption=adoption, count_trials=count_trials)
    per_task = Counter(str(row.task_id) for row in counted)
    who: dict[str, set[str]] = {}
    for row in counted:
        who.setdefault(str(row.task_id), set()).add(str(row.learner_id))

    def bar(label: str, tasks: list[Task]) -> CountBar:
        people = [who.get(str(task.id), set()) for task in tasks]
        return CountBar(
            label=label,
            count=sum(per_task[str(task.id)] for task in tasks),
            first=sum(len(group) for group in people),
            learners=len(set().union(*people)),
        )

    if filters.unit:
        bars = [
            bar(task.title, [task])
            for group in units
            if group.key == filters.unit
            for task, _version in group.tasks
        ]
    else:
        bars = [
            built
            for group in units
            if (built := bar(group.unit or group.label, [task for task, _ in group.tasks])).count
            or group.visibility == "learners"
        ]
    return SubmissionCounts(bars=tuple(bars), by_task=bool(filters.unit), total=len(counted))


#: 推移の棒を 1 時間ごとにする範囲（2026-10-22）。**公開と締切が分からないときだけ
#: 使う**（問題セットか問題で絞っていない）。これより長ければ 1 日ごと。
#: **週にはまとめない**（2026-12-04）── 学期全体でも 1 日ごとに描く。
HOURLY_SPAN = timedelta(hours=48)
#: 横軸に出す目盛りの数の上限。全部の棒に書くと字が重なる。
TIMELINE_LABELS = 8
#: 「締切の直前」とみなす幅。駆け込みがどれだけあるかを数で言う。
DUE_RUSH = timedelta(hours=24)
#: 公開から締切までを 1 時間ごとに描く上限（2026-12-03）。これより長い期間は
#: 棒が 1px を切るので描かない（1 日ごとの図だけにする）。
HOURLY_WINDOW_LIMIT = timedelta(days=31)
#: 1 時間ごとの図で目盛りを書く間隔の候補（時）。日をまたぐ間隔は 24 の倍数。
HOURLY_LABEL_STEPS = (1, 2, 3, 6, 12, 24, 48, 72, 96, 168)
HOURS_PER_DAY = 24
WIDTH_HOUR = "1 時間"
WIDTH_DAY = "1 日"


@dataclass(frozen=True)
class TimeBin:
    """推移の棒 1 本。`start` は表示のタイムゾーンでの区切りの始まり。"""

    start: datetime
    end: datetime
    count: int
    #: 横軸に目盛りを書く棒か（`TIMELINE_LABELS`）。
    labelled: bool = False


@dataclass(frozen=True)
class Timeline:
    """提出がいつ来たか（2026-10-22・2026-12-03 に 3 枚へ）。

    問題セットか問題で絞ると公開と締切が決まるので、**公開から締切までを
    1 日ごと（`bins`）と 1 時間ごと（`hourly`）に描き、締切後の提出は 1 本に
    まとめる**（`after_due`）。絞っていなければ回ごとに締切が違うので、
    提出の範囲に合わせて棒の幅を変えた 1 枚（`bins`）だけを描く。
    時刻帯（`hours`）は日付をまたいだ癖（深夜・授業中）を見せる。

    **採点待ちも数える。** 点の図ではなく、提出が来た時刻の図である。
    """

    bins: tuple[TimeBin, ...] = ()
    #: `bins` の棒 1 本の幅の呼び名（「1 時間」「1 日」）。
    width: str = ""
    #: 公開から締切までを 1 時間ごとに描いた棒。締切が無いか、長すぎれば空。
    hourly: tuple[TimeBin, ...] = ()
    hours: tuple[int, ...] = (0,) * HOURS_PER_DAY
    total: int = 0
    trials: int = 0
    #: 絞り込んだ問題セット・問題の公開と締切。絞っていなければ None（回ごとに違う）。
    opens_at: datetime | None = None
    due_at: datetime | None = None
    #: 締切前 `DUE_RUSH` のうちに来た件数と、締切より後に来た件数。
    before_due: int = 0
    after_due: int = 0

    @property
    def windowed(self) -> bool:
        """公開から締切までの図か（締切後を 1 本にまとめて添える）。"""
        return self.due_at is not None and self.width == WIDTH_DAY

    @property
    def peak(self) -> int:
        late = self.after_due if self.windowed else 0
        return max([b.count for b in self.bins] + [late])

    @property
    def hourly_peak(self) -> int:
        return max([b.count for b in self.hourly] + [self.after_due])

    @property
    def hour_peak(self) -> int:
        return max(self.hours, default=0)


def _floor(moment: datetime, width: str) -> datetime:
    """棒の区切りの始まりへ切り下げる（表示のタイムゾーンで）。"""
    hour = moment.replace(minute=0, second=0, microsecond=0)
    if width == WIDTH_HOUR:
        return hour
    return hour.replace(hour=0)


def _step(start: datetime, width: str) -> datetime:
    """次の区切り。**壁時計で足す** ── 夏時間のある地域で日の区切りがずれない。"""
    delta = timedelta(hours=1) if width == WIDTH_HOUR else timedelta(days=1)
    naive = start.replace(tzinfo=None) + delta
    return naive.replace(tzinfo=start.tzinfo)


def _starts(first: datetime, last: datetime, width: str, *, inclusive: bool) -> list[datetime]:
    """`first` から `last` までの区切りの始まり。`inclusive` でなければ `last` を含む棒で止める。"""
    starts: list[datetime] = []
    cursor = _floor(first, width)
    while cursor <= last if inclusive else cursor < last:
        starts.append(cursor)
        cursor = _step(cursor, width)
    return starts or [_floor(first, width)]


def _count_into(starts: list[datetime], moments: list[datetime]) -> list[int]:
    """整列済みの `moments` を区切りに振り分ける。範囲の外は端の棒に入れる。"""
    counts = [0] * len(starts)
    index = 0
    for moment in moments:
        while index + 1 < len(starts) and starts[index + 1] <= moment:
            index += 1
        counts[index] += 1
    return counts


def _bins(
    starts: list[datetime], counts: list[int], width: str, labelled: list[bool]
) -> tuple[TimeBin, ...]:
    return tuple(
        TimeBin(start=start, end=_step(start, width), count=count, labelled=label)
        for start, count, label in zip(starts, counts, labelled, strict=True)
    )


def _every(starts: list[datetime]) -> list[bool]:
    """目盛りを `TIMELINE_LABELS` 本以下に間引く（等間隔）。"""
    every = max(1, -(-len(starts) // TIMELINE_LABELS))
    return [position % every == 0 for position in range(len(starts))]


def _hourly_labels(starts: list[datetime]) -> list[bool]:
    """1 時間ごとの図の目盛り。**時刻のきりのよい棒に書く**（0 時・6 時など）。"""
    step = next(
        (s for s in HOURLY_LABEL_STEPS if len(starts) / s <= TIMELINE_LABELS),
        HOURLY_LABEL_STEPS[-1],
    )
    if step < HOURS_PER_DAY:
        return [start.hour % step == 0 for start in starts]
    days = step // HOURS_PER_DAY
    origin = starts[0].date()
    return [start.hour == 0 and (start.date() - origin).days % days == 0 for start in starts]


def timeline_for(
    rows: tuple[ScoredRow, ...],
    filters: Filters,
    *,
    adoption: AdoptionRule | None = None,
    count_trials: bool = False,
    opens_at: datetime | None = None,
    due_at: datetime | None = None,
) -> Timeline:
    """提出時刻の図。数える行は得点の分布と同じ（`_counted`）。

    `due_at` があれば公開（`opens_at`、無ければ最初の提出）から締切までを描く。
    公開より前の提出は最初の棒に入れる（落とすと件数が合わなくなる）。
    """
    counted, trials = _counted(rows, filters, adoption=adoption, count_trials=count_trials)
    zone = webui.display_zone()
    moments = sorted(
        local for row in counted if (local := webui.to_local(row.submitted_at)) is not None
    )
    if not moments:
        return Timeline(total=len(counted), trials=trials, opens_at=opens_at, due_at=due_at)

    hours = [0] * HOURS_PER_DAY
    for moment in moments:
        hours[moment.hour] += 1

    base = Timeline(
        hours=tuple(hours), total=len(counted), trials=trials, opens_at=opens_at, due_at=due_at
    )
    if due_at is None:
        span = moments[-1] - moments[0]
        width = WIDTH_HOUR if span <= HOURLY_SPAN else WIDTH_DAY
        starts = _starts(moments[0], moments[-1], width, inclusive=True)
        bins = _bins(starts, _count_into(starts, moments), width, _every(starts))
        return replace(base, bins=bins, width=width)

    due_local = due_at.astimezone(zone)
    opened = moments[0] if opens_at is None else min(opens_at.astimezone(zone), moments[0])
    opened = min(opened, due_local)
    # 締切ちょうどは締切前に数える（`after_due` と同じ境）。
    inside = [m for m in moments if m <= due_local]
    after = len(moments) - len(inside)
    before = sum(1 for m in inside if due_local - DUE_RUSH <= m)

    days = _starts(opened, due_local, WIDTH_DAY, inclusive=False)
    daily = _bins(days, _count_into(days, inside), WIDTH_DAY, _every(days))
    hourly: tuple[TimeBin, ...] = ()
    if due_local - opened <= HOURLY_WINDOW_LIMIT:
        slots = _starts(opened, due_local, WIDTH_HOUR, inclusive=False)
        hourly = _bins(slots, _count_into(slots, inside), WIDTH_HOUR, _hourly_labels(slots))
    return replace(
        base,
        bins=daily,
        width=WIDTH_DAY,
        hourly=hourly,
        before_due=before,
        after_due=after,
    )


#: 一覧が一度に読む上限（#233）。数千件を一度に描かないための仕組みで、
#: **判断には使わない**（`count_for_course` / `list_for_versions`）。
LISTING_LIMIT = 5000


def load_rows(
    uow: object,
    course: Course,
    filters: Filters | None = None,
    *,
    scored: tuple[ScoredRow, ...] | None = None,
    adoption: AdoptionRule | None = None,
    page: int = 1,
) -> Listing:
    """このコースの提出を、採点と人間側の記録まで揃えて読む。

    **1 件ずつ引かない。** 受講 91 名 × 課題十数件 × 再提出で数千件になり、
    提出ごとに 4 回問い合わせると一覧を開くたびにそれを踏む
    （`latest_for_many` / `decisions_for_runs` はそのためにある）。

    **絞り込める条件は読む前に効かせる**（#247）。以前は上限まで読んでから
    すべて Python で絞っていたので、「第 3 回だけ」を見ても読み込み量は
    コース全体のままだった ── しかも上限に当たると、絞り込みは**切り落と
    された後ろ**を探すことになる（教員には「その回の古い提出が無い」と
    見える）。課題版と学習者は行が持っているので、そこは問い合わせに載る。

    載らない条件（`state`・`adopted`・`role`）は読んだ後で絞る形が残るが、
    母数が桁で小さくなるので上限にはまず当たらない。

    **上限に当たったかどうかを返す**（#233）。黙って切ると、教員は「最近の
    提出が無い」のか「切られた」のかを区別できない ── 同じ行から作る得点
    分布も、切られた母数で描いたことが読み手に伝わらない。
    """
    filters = filters or Filters()
    if scored is None:
        scored = load_scored(uow, course, filters)
    adoption = adoption or load_adoption(uow, course, scored)
    adopted = adopted_ids(scored, adoption.max_scores, final_only=adoption.final_only)
    task_ids = _task_ids(uow, course, filters)
    learner_ids = _learner_ids(uow, course, filters)

    # **問い合わせで頁を切れるのは、絞り込みがすべて SQL に載るときだけ**
    # （#255）。状態・役割・採用提出は読んだ後で絞るので、先に頁を切ると
    # 1 頁の件数が絞り込みのぶんだけ減り、頁数も合わなくなる。
    #
    # 載るときが、いちばん効かせたい場合でもある ── 教員が最初に開くのは
    # 絞り込みの無い画面で、そこが 3.19 MB・2.1 秒だった。
    in_sql = not (filters.state or filters.role or filters.adopted)
    number = max(1, page)
    if in_sql:
        # 総数は細い読み出しの長さで足りる ── 図のために既に読んでいるので、
        # 数えるためだけの問い合わせを足さない。
        paging = Page(number=number, total=len(scored))
        number = min(number, paging.pages)
        paging = Page(number=number, total=len(scored))
        submissions = uow.submissions.list_for_course(  # type: ignore[attr-defined]
            course.id,
            limit=paging.size,
            offset=(number - 1) * paging.size,
            task_ids=task_ids,
            learner_ids=learner_ids,
        )
        truncated = False
    else:
        # 1 件多く読んで、上限に当たったかを知る。
        submissions = uow.submissions.list_for_course(  # type: ignore[attr-defined]
            course.id,
            limit=LISTING_LIMIT + 1,
            task_ids=task_ids,
            learner_ids=learner_ids,
        )
        truncated = len(submissions) > LISTING_LIMIT
        submissions = submissions[:LISTING_LIMIT]
        paging = Page(number=number)
    runs = uow.runs.latest_for_many([s.id for s in submissions])  # type: ignore[attr-defined]
    decisions = uow.reviews.decisions_for_runs([r.id for r in runs.values()])  # type: ignore[attr-defined]
    # 採点の無い提出だけ、落ちたジョブがあるかを引く（1 回の問い合わせ）。
    failed = {
        job.submission_id
        for job in uow.jobs.failed_for([s.id for s in submissions if s.id not in runs])  # type: ignore[attr-defined]
    }

    versions: dict[str, TaskVersion] = {}
    tasks: dict[str, Task] = {}
    for task in uow.tasks.list_for_course(course.id):  # type: ignore[attr-defined]
        tasks[str(task.id)] = task
    learners: dict[str, object] = {}
    # 確定者・レビュー者。受講者とは限らない（管理者が閉じることがある）ので
    # 受講の一覧からは引けない。**同じ人を何度も引かない。**
    actors: dict[str, str] = {}

    # 課題の中での回数（版をまたぐ）。**細い行から数える** ── 絞り込みは課題と学習者の
    # 単位なので、1 人の 1 課題の提出は全部そろっている（状態などの絞りは後で掛かる）。
    numbers = attempt_ordinals(
        (row.submission_id, row.learner_id, row.task_id, row.submitted_at, row.attempt)
        for row in scored
    )
    # いま学習者に出ている版（承認済みのうち最新）。提出の版と比べて一覧に出す。
    current: dict[str, int] = {}
    for candidate in uow.tasks.versions_for_tasks(list(tasks)):  # type: ignore[attr-defined]
        if candidate.provenance.review_state is ReviewState.APPROVED:
            key = str(candidate.task_id)
            current[key] = max(current.get(key, 0), candidate.version)
        # 採点し直しの run が指す版を点の計算に使う（下の `final_score`）。
        versions.setdefault(str(candidate.id), candidate)

    rows: list[Row] = []
    for submission in submissions:
        version = versions.get(str(submission.task_version_id))
        if version is None:
            version = uow.tasks.get_version(submission.task_version_id)  # type: ignore[attr-defined]
            if version is None:
                continue
            versions[str(version.id)] = version
        task = tasks.get(str(version.task_id))
        if task is None:
            continue
        learner_id = str(submission.learner_id)
        if learner_id not in learners:
            learners[learner_id] = uow.identity.get_user(submission.learner_id)  # type: ignore[attr-defined]

        run = runs.get(submission.id)
        decision = None if run is None else decisions.get(run.id)
        review: HumanReview | None = None if decision is None else decision.review
        request: ReviewRequest | None = None if decision is None else decision.request
        finalization: Finalization | None = None if decision is None else decision.finalization
        rows.append(
            Row(
                submission=submission,
                run=run,
                task=task,
                version=version,
                learner=learners[learner_id],
                role=submission.submitted_as,
                # **保留は 0% ではない**（#235）。`FinalScore.final` は
                # 保留でも 0.0 を返すので、そのまま出すと学習者に「保留」と
                # 見えている提出が、教員には「0 点の答案」として見える ──
                # しかもこの値は採用提出の選定と得点分布に数として入る。
                score=(
                    None
                    if run is None or score_withheld(run, review)
                    else final_score(
                        run, _scoring_version(run, version, versions, uow), review
                    ).final
                ),
                withheld=run is not None and score_withheld(run, review),
                finalized_by=_finalized_by(finalization, review),
                finalized_by_login=_actor_login(finalization, review, uow, actors),
                contested=request is not None and request.pending,
                attempt_no=numbers.get(submission.id, 0),
                grading_failed=run is None and submission.id in failed,
                current_version=current.get(str(task.id)),
            )
        )
    rows = _apply_adopted(rows, adopted)
    if not in_sql:
        # SQL で頁を切れなかったぶんは、絞ってからここで切る。総数も
        # 絞った後の数で数える ── 頁の数と一覧の中身が食い違わない。
        rows = newest_first([row for row in rows if filters.matches(row)])
        paging = Page(number=number, total=len(rows))
        number = min(number, paging.pages)
        paging = Page(number=number, total=len(rows))
        rows = rows[(number - 1) * paging.size : number * paging.size]
    return Listing(rows=rows, truncated=truncated, limit=LISTING_LIMIT, page=paging)


def _scoring_version(
    run: GradingRun,
    version: TaskVersion,
    versions: dict[str, TaskVersion],
    uow: object,
) -> TaskVersion:
    """点を読む版。**その採点が使った版**（`run.context.task_version_id`）。

    課題を訂正して採点し直すと、採点は提出が指す版より新しい版で付く（#43）。
    提出の版で読むと、増えた段階が見つからずに一覧ごと落ちる。版が引けない
    ときだけ提出の版で読む。
    """
    key = str(run.context.task_version_id)
    if key == str(version.id):
        return version
    scoring = versions.get(key)
    if scoring is None:
        scoring = uow.tasks.get_version(run.context.task_version_id)  # type: ignore[attr-defined]
        if scoring is None:
            return version
        versions[key] = scoring
    return scoring


def _task_ids(uow: object, course: Course, filters: Filters) -> list[object] | None:
    """`unit` / `task` を課題の並びに直す（#247）。

    絞っていなければ `None`（＝絞らない）。**空の列は返しうる**が、それは
    「条件に当たる課題が無い」であって「絞らない」ではない ── 保存層は
    その区別を守る。

    **課題で返す。課題版ではない。** 提出は出したときの版を指すので、
    最新版だけで絞ると、課題を直す前に出した提出が一覧から消える。
    """
    if not filters.unit and not filters.task and not filters.hidden_tasks:
        return None
    # 見せない課題もここで外す。一覧・図・頁数が同じ母数から作られるので、
    # 読んだ後で落とすと頁の件数と総数が食い違う（#255 と同じ理由）。
    return [
        task.id
        for task in uow.tasks.list_for_course(course.id)  # type: ignore[attr-defined]
        if str(task.id) not in filters.hidden_tasks
        and not (filters.task and str(task.id) != filters.task)
        and not (filters.unit and unit_key(task) != filters.unit)
    ]


def _learner_ids(uow: object, course: Course, filters: Filters) -> list[object] | None:
    """学習者の前方一致を利用者の並びに直す（#247）。

    一覧が絞るのは **login の前方一致**で、login は提出ではなく利用者の側に
    ある。テナントの利用者を 1 回読んで突き合わせる ── 受講から引くと、
    学生が TA になった後に過去の提出が消える（#108 と同じ轍）。
    """
    prefix = filters.learner.strip().lower()
    if not prefix:
        return None
    return [
        user.id
        for user in uow.identity.list_all_users(course.tenant_id)  # type: ignore[attr-defined]
        if (user.login or "").lower().startswith(prefix)
    ]


def _actor_login(
    finalization: Finalization | None,
    review: HumanReview | None,
    uow: object,
    cache: dict[str, str],
) -> str:
    """成績を閉じた人の login。**読んだ人を優先する**（ADR 0010）。

    一括確定と自動確定は誰も読んでいない。前者には操作した教員が居るので
    その人を出し、後者は空にする ── 人が居ない確定に人の名前を出すと、
    「その教員が確認した」と読めてしまう。
    """
    actor_id = None
    if review is not None:
        actor_id = review.grader_id
    elif finalization is not None:
        actor_id = finalization.actor_id
    if actor_id is None:
        return ""
    key = str(actor_id)
    if key not in cache:
        user = uow.identity.get_user(actor_id)  # type: ignore[attr-defined]
        cache[key] = getattr(user, "login", "") or key
    return cache[key]


def _finalized_by(
    finalization: Finalization | None, review: HumanReview | None
) -> FinalizationSource | None:
    """確定の出所。**教員が読んでいればそう示す**（ADR 0010）。"""
    if review is not None:
        return FinalizationSource.INSTRUCTOR_REVIEW
    return None if finalization is None else finalization.source


def attempt_numbers(uow: object, course_id: object, submissions: list) -> dict[SubmissionId, int]:
    """提出 → 課題の中での回数（版をまたぐ）。待ち行列など、数件の画面のためにある。

    その学習者のその課題の提出を**全部**細い行で引いてから数える（一部だけでは番号が
    詰まる）。提出の文書は読まない。
    """
    if not submissions:
        return {}
    versions = uow.tasks.get_versions({s.task_version_id for s in submissions})  # type: ignore[attr-defined]
    task_ids = sorted({str(v.task_id) for v in versions.values()})
    learner_ids = sorted({str(s.learner_id) for s in submissions})
    rows = uow.submissions.scored_for_course(  # type: ignore[attr-defined]
        course_id, task_ids=task_ids, learner_ids=learner_ids
    )
    return attempt_ordinals(
        (row.submission_id, row.learner_id, row.task_id, row.submitted_at, row.attempt)
        for row in rows
    )


def version_max_scores(uow: object, rows: tuple[ScoredRow, ...]) -> dict[TaskVersionId, float]:
    """行に現れる課題の、版 → 配点（`max_scores_by_version`）。**1 回で引く。**"""
    task_ids = {row.task_id for row in rows}
    if not task_ids:
        return {}
    versions = uow.tasks.versions_for_tasks(task_ids)  # type: ignore[attr-defined]
    return max_scores_by_version(versions)


def adopted_ids(
    rows: tuple[ScoredRow, ...],
    max_scores: Mapping[TaskVersionId, float] | None = None,
    *,
    final_only: Collection[str] = (),
) -> set[SubmissionId]:
    """学習者・課題ごとに、成績に採用される提出（#256）。

    **規則はここ 1 つだけ。** 学習者側（`aijudge_studentweb.progress`）と
    同じでなければならない ── 成績に採用される提出が画面によって違えば、
    教員は問い合わせに答えられない。

    点がいちばん高いもの。**同点なら後に出した提出**を採る。比べるのは
    (点, 提出時刻, 回数) で、時刻だけでは同じ時刻に入った提出が偶然で決まる。

    **並び順に依存させない。** 以前は「先に見つけた方を後で上書きする」
    書き方で、入力が古い順であることに暗黙に頼っていた ── 一覧を新しい順に
    変えたとき、同点の採用が学習者と逆になった（#233・#256）。

    **細い行から決める**（#253）。頁送りが入ると一覧は 1 頁ぶんしか持たない
    ので、そこから採用を決めると「この頁の中でいちばん高い提出」になる
    （#255）。採用はコース全体で決まる事実である。

    **確認後に返す回は最終の提出を採る**（ADR 0036）。`final_only` はその課題の ID
    （`final_only_tasks`）。レポートは最後に出したものを評価するので、点の高さでは
    選ばない。最終の提出に点がまだ無ければ（採点中・保留）採用は無い ── 出し直す前の
    提出の点で埋めると、教員が読んでいない点が成績に出る。

    **点数で比べる**（2026-09-25）。配点（`max_score`）は版に付くので、版をまたぐと
    割合と点数の大小が食い違う（50 点満点の 100% と 40 点満点の 100%）。`max_scores`
    は版 → 配点（`aijudge_core.max_scores_by_version`）。無い版は割合のまま比べる。
    """
    scale = max_scores or {}

    def rank(row: ScoredRow) -> tuple[float, datetime, int]:
        weight = scale.get(row.task_version_id, 1.0) if row.task_version_id else 1.0
        return ((row.final_ratio or 0.0) * weight, row.submitted_at, row.attempt)

    held = {str(task_id) for task_id in final_only}
    latest: dict[tuple[str, str], ScoredRow] = {}
    best: dict[tuple[str, str], ScoredRow] = {}
    for row in rows:
        key = (str(row.learner_id), str(row.task_id))
        if key[1] in held:
            current = latest.get(key)
            if current is None or _order(row) > _order(current):
                latest[key] = row
            continue
        if row.final_ratio is None:
            # 点の無い提出（採点中・保留）は候補にしない ── 保留を採用として
            # 示すと、点が付いていないことが「0 点が採用された」に見える。
            continue
        current = best.get(key)
        if current is None or rank(row) > rank(current):
            best[key] = row
    adopted = {row.submission_id for row in best.values()}
    adopted |= {row.submission_id for row in latest.values() if row.final_ratio is not None}
    return adopted


def _order(row: ScoredRow) -> tuple[datetime, int, str]:
    """提出の前後（`aijudge_core.attempt_ordinals` と同じ並べ方）。"""
    return (row.submitted_at, row.attempt, str(row.submission_id))


def final_only_tasks(uow: object, course_id: object) -> frozenset[str]:
    """採用に最終の提出を採る課題（確認後に返す回・ADR 0036）の ID。"""
    tasks = uow.tasks.list_for_course(course_id)  # type: ignore[attr-defined]
    return frozenset(str(task.id) for task in tasks if task.results_after_review)


def _apply_adopted(rows: list[Row], adopted: set[SubmissionId]) -> list[Row]:
    """採用の印を付ける。**決めるのは `adopted_ids`、ここは写すだけ。**"""
    for index, row in enumerate(rows):
        if row.submission.id not in adopted:
            continue
        # **写してから変える**（`replace`）。欄を 1 つずつ書き写していたので、欄を足すと
        # 採用された行だけその欄が落ちた（2026-09-25、回数と版で実際に落ちた）。
        rows[index] = replace(row, adopted=True)
    return rows


def newest_first(rows: list[Row]) -> list[Row]:
    return sorted(
        rows,
        key=lambda row: row.submission.submitted_at or row.submission.created_at,
        reverse=True,
    )


def summarize(rows: list[Row]) -> dict[str, object]:
    """コースのメニューに出す 1 行ぶんの概要。

    **試行は数えない**（#108）── ここに出るのは「何人が何件出したか」で、
    教員自身の動作確認はその問いの答えではない。
    """
    rows = [row for row in rows if not row.is_trial]
    latest: datetime | None = None
    for row in rows:
        at = row.submission.submitted_at or row.submission.created_at
        if latest is None or at > latest:
            latest = at
    return {
        "total": len(rows),
        "learners": len({str(row.submission.learner_id) for row in rows}),
        "latest": latest,
    }


__all__ = [
    "BUCKETS",
    "STATE_LABELS",
    "AdoptionRule",
    "CountBar",
    "Distribution",
    "Filters",
    "Row",
    "ScoredRow",
    "SubmissionCounts",
    "TimeBin",
    "Timeline",
    "adopted_ids",
    "distribution_for",
    "distribution_of",
    "final_only_tasks",
    "load_adoption",
    "load_rows",
    "load_scored",
    "newest_first",
    "submission_counts_for",
    "summarize",
    "timeline_for",
]
