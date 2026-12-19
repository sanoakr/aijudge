"""コースの定義（YAML）を読んで投入する。

`demo seed` が `subjects/demo/course.yaml` でやっていることの一般化で、
どのコースも 1 つのファイルから作れるようにする（`course apply`）。

学期初めの手順は「コースを作り、課題を取り込み、日程を入れる」だが、
`course create` ＋ `task import` では画像で出す課題（認定証のスクリーン
ショット・環境構築の画面）が作れず、日程はブラウザで回ごとに入れ直す
ことになる。定義がファイルにあれば、次の年度はそのファイルを写して日付を
直すだけで済み、何を出したかの記録にもなる。

    course:
      code: network
      title: ネットワーク及び演習
      term: 2026-後期
      subject_profile: cs_network_python
      description: ...                      # 任意
      knowledge_components: [cs.loops.control.basic, ...]   # 任意。課題が問うものは自動で入る
    units:                                  # 任意。回ごとの日程の既定
      ex1: {opens_at: 2026-09-18T13:00:00+09:00, due_at: 2026-09-25T23:59:00+09:00}
      ex2: {opens_at: 2026-09-25T16:00:00+09:00,           # 課題文は先に配り、
            submissions_open_at: 2026-09-25T16:30:00+09:00,  # 提出は演習時間から
            due_at: 2026-10-02T12:00:00+09:00}
      test2: {grading_starts_at: 2026-09-25T16:45:00+09:00,    # 試験の採点開始と
              accepts_until: 2026-09-25T16:45:00+09:00}        # 受付終了
      ex5: {answer_mode: editor, editor_completion: true}   # 答え方（ADR 0026）
      ex3: {answer_mode: editor, file_upload: false}        # エディタだけ（試験）
      test3: {confidential_until_open: true}                # 公開まで教員だけ（TA にも見せない）
      test4: {campus_only: true}                            # 学内からだけ受け付ける（試験）
      ex4: {clear_points: 60}                               # 合計 60 点でクリア
      ex6: {late_penalty: [{after_hours: 0, percent: 50}]}  # 締切後は総合点から 50% を引く
      ex7: {failed_inputs: after_deadline}  # 落ちたケースの入力は締切後に見せる
      report: {results_after_review: true}  # 教員が確認してから結果を返す（ADR 0033）
    tasks:
      - key: ex1/cert                       # TaskSpec のフィールドをそのまま書く
        unit: ex1
        position: 1
        statement: |
          ## [必須] 認定証を提出する ##
          ...
        accepted_suffixes: [.png, .jpg, .jpeg, .pdf]
        criteria: [...]
      - problem_dir: ex1/p1                 # Sharif Judge 形式の問題ディレクトリ
        readability_weight: 0.3             # （YAML からの相対パス）

`answer_mode`・`editor_completion`・`file_upload`・`confidential_until_open`・`campus_only`・`exam`・
`clear_points`・`late_penalty`・`failed_inputs`・`results_after_review` は**問題セットの値**で、
`/manage` の切り替えと同じく回の全課題に入れる（課題ごとには書けない）。書いた回だけを変え、
書かない回は画面で切り替えた値を残す。
`editor` にできない課題（提出形式に `.c`・`.py`・`.md` が無い）があれば投入を止める。

`problem_dir` を書いた課題は、`desc.md` を問題文、`in/` `out/` をテスト
ケース、`<name>.c` / `.py` を参照解答として読む（`importers/sharif_judge`
と同じ規則）。`check/`（`driver.c` と `out/`）があれば関数の検査として
`c_function_check` あてに読む（2026-10-11・観点の名指しが要る）。`check-<観点の code>/`
はその観点だけにあたる検査で、通った割合を点にする（`out/` が無ければ問題の
`in/` `out/` を使う。2026-12-20）。
`key` `unit` `position` `session` はディレクトリ名から決まる。
YAML に同じフィールドがあればそちらが勝つ。**既存の課題ディレクトリを
そのまま使えること**が、この定義形式を移行元と同じ木に置ける条件である。

**何度流しても増えない。** `ensure_course` と `save_task` が冪等なので、
定義を直して流し直せば差分だけが入る。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from aijudge_authoring import TaskSpec
from aijudge_authoring.importers import companion, sharif_judge
from aijudge_core import HUMAN_SCORED, AnswerMode, Course, FailedInputs, LatePenaltyStep, Task
from aijudge_core.ids import TenantId, UserId
from aijudge_course_admin.answer_mode import editor_blockers, file_upload_required
from aijudge_course_admin.authoring import save_task
from aijudge_course_admin.errors import AdminError
from aijudge_course_admin.late_penalty import parse_steps
from aijudge_course_admin.operations import ensure_course
from aijudge_grading import OverrideError, effective_profile, load_profile
from aijudge_unit_of_work import Store

__all__ = [
    "AppliedCourse",
    "CourseDefinition",
    "apply_course_definition",
    "course_template",
    "load_course_definition",
]

# 教員に渡すひな形。**説明のコメントごと配る** ── 形式の説明はこのファイル
# 冒頭にあるが、教員はリポジトリを開かない。画面からダウンロードして埋め、
# 管理者に渡す（`course apply` を流すのは管理者）。
TEMPLATE_PATH = Path(__file__).with_name("course_template.yaml")


def course_template() -> str:
    return TEMPLATE_PATH.read_text(encoding="utf-8")


# `course:` に書けるもののうち、`ensure_course` が受け取らない運用値。
_COURSE_REQUIRED = ("code", "title", "term", "subject_profile")
_COURSE_OPTIONAL = ("description", "upload_suffixes", "knowledge_components")
# 回ごとの既定として書ける日程。課題側に無ければここから埋める。
# 提出開始・採点開始・受付終了も同じ扱い（`TaskSpec` の同名の欄）。
UNIT_SCHEDULE_KEYS = (
    "opens_at",
    "submissions_open_at",
    "due_at",
    "grading_starts_at",
    "accepts_until",
)
# 回（問題セット）の値として書けるもの。**課題ごとには書けない** ──
# `/manage` と同じく回の全課題に入れる。同じ回で答え方が混ざると、学習者は
# 課題ごとに画面を行き来することになる（ADR 0026）。
#
# `confidential_until_open`（公開まで教員だけに見せる・試験）もここに置く。画面でしか
# 入れられないと、`course apply` で課題を作ってからコンソールで切り替えるまでの間、
# **公開前の課題が TA に見えている**（`docs/design/task-visibility.md` の B が塞ぎたい
# 漏洩そのもの）。定義から入れれば、課題の保存と同じ実行の中で入る。
#
# `clear_points`（問題セットのクリア点・2026-09-25）も同じ。合計の点数で書く。
#
# `campus_only`（学内からだけ受け付ける・#333）も同じ（2026-10-01）。画面でしか
# 入れられないと、`demo reset` のように定義から作り直すコースでは、作り直すたびに
# 学内限定が外れて学外から出せる試験になる。何を学内と見なすかはテナント管理者の
# 設定のままで、ここが決めるのは「この回に制限を掛けるか」だけである。
_UNIT_SETTING_KEYS = (
    "answer_mode",
    "editor_completion",
    "file_upload",
    "confidential_until_open",
    "campus_only",
    # 監督のある試験か（ADR 0032）。習熟度の重みを分けるための値。
    "exam",
    "clear_points",
    # 遅延の減点（2026-10-08）。`[{after_hours: 0, percent: 50}]` の形で書く。
    # 書かなければコースの設定に従い、`[]` は「この回は減点しない」。
    "late_penalty",
    # 落ちたテストケースの入力を学習者に見せるか（2026-10-18）。
    # `immediately`（既定）・`after_deadline`・`never`。
    "failed_inputs",
    # 教員が確認するまで結果を見せないか（ADR 0033）。
    "results_after_review",
)
# 定義側だけの語彙。`TaskSpec` に渡す前に解決して消す。
_PROBLEM_DIR = "problem_dir"
_STATEMENT_FILE = "statement_file"
# エディタの初期内容（`Task.editor_template`）を別ファイルに置くとき。問題文と同じく
# 定義ファイルからの相対パスで、定義ファイルの外は指せない。
_EDITOR_TEMPLATE_FILE = "editor_template_file"
# **評価器あての宣言を、問題ディレクトリのテストに足す**（2026-11-13）。`test_cases` を
# 書くと `in/` `out/` を読まなくなる（書いたものがすべて）ので、入出力のテストを残した
# まま決定的評価器の設定（`line_diff_check` の上限など）だけを足す口が要る。
_EXTRA_TEST_CASES = "extra_test_cases"


@dataclass(frozen=True)
class CourseDefinition:
    course: dict[str, Any]
    tasks: tuple[TaskSpec, ...]
    # 回 → 問題セットの値（`_UNIT_SETTING_KEYS`）。書かれた回だけが入る。
    unit_settings: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class AppliedCourse:
    course: Course
    tasks: int
    created: bool


def load_course_definition(path: Path) -> CourseDefinition:
    """YAML を読み、課題を `TaskSpec` の並びにする。**まだ何も保存しない。**"""
    if not path.is_file():
        raise AdminError(f"コースの定義がありません: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise AdminError(f"コースの定義が対応表ではありません: {path}")

    spec = data.get("course") or {}
    for key in _COURSE_REQUIRED:
        if not spec.get(key):
            raise AdminError(f"コースの定義に {key} がありません: {path}")
    unknown = set(spec) - set(_COURSE_REQUIRED) - set(_COURSE_OPTIONAL)
    if unknown:
        raise AdminError(f"course に書けないフィールドです: {sorted(unknown)}（{path}）")

    units = data.get("units") or {}
    if not isinstance(units, dict):
        raise AdminError(f"units は回の名前を鍵にした対応表です: {path}")
    unit_settings: dict[str, dict[str, Any]] = {}
    for unit, schedule in units.items():
        bad = set(schedule or {}) - set(UNIT_SCHEDULE_KEYS) - set(_UNIT_SETTING_KEYS)
        if bad:
            raise AdminError(f"units.{unit} に書けないフィールドです: {sorted(bad)}（{path}）")
        settings = _unit_settings(str(unit), schedule or {}, path)
        if settings:
            unit_settings[str(unit)] = settings

    tasks = []
    for raw in data.get("tasks") or []:
        if not isinstance(raw, dict):
            raise AdminError(f"tasks の要素が対応表ではありません: {raw!r}（{path}）")
        tasks.append(_task_spec(dict(raw), base=path.parent, units=units))
    return CourseDefinition(course=dict(spec), tasks=tuple(tasks), unit_settings=unit_settings)


def _unit_settings(unit: str, raw: dict[str, Any], path: Path) -> dict[str, Any]:
    """回の値を型に直す。**読む段で落とす** ── 課題を入れてから不正と分かると、
    半分だけ入った定義が残る。"""
    settings: dict[str, Any] = {}
    if "answer_mode" in raw:
        try:
            settings["answer_mode"] = AnswerMode(str(raw["answer_mode"]))
        except ValueError:
            wanted = "・".join(mode.value for mode in AnswerMode)
            raise AdminError(
                f"units.{unit}.answer_mode は {wanted} のどれかです"
                f": {raw['answer_mode']!r}（{path}）"
            ) from None
    if "clear_points" in raw:
        value = raw["clear_points"]
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int | float) or value <= 0
        ):
            raise AdminError(f"units.{unit}.clear_points は正の数か null です: {value!r}（{path}）")
        settings["clear_points"] = None if value is None else float(value)
    if "late_penalty" in raw:
        settings["late_penalty_steps"] = _late_penalty_steps(unit, raw["late_penalty"], path)
    if "failed_inputs" in raw:
        try:
            settings["failed_inputs"] = FailedInputs(str(raw["failed_inputs"]))
        except ValueError:
            wanted = "・".join(choice.value for choice in FailedInputs)
            raise AdminError(
                f"units.{unit}.failed_inputs は {wanted} のどれかです"
                f": {raw['failed_inputs']!r}（{path}）"
            ) from None
    for flag in (
        "editor_completion",
        "file_upload",
        "confidential_until_open",
        "campus_only",
        "exam",
        "results_after_review",
    ):
        if flag not in raw:
            continue
        if not isinstance(raw[flag], bool):
            raise AdminError(f"units.{unit}.{flag} は true か false です: {raw[flag]!r}（{path}）")
        settings[flag] = raw[flag]
    if (
        settings.get("file_upload") is False
        and settings.get("answer_mode") is not AnswerMode.EDITOR
    ):
        # エディタも無くファイルも断ると誰も提出できない（`Task._check_answer_paths`）。
        raise AdminError(
            f"units.{unit}.file_upload: false はエディタの回（answer_mode: editor）にだけ"
            f"書けます（{path}）"
        )
    return settings


def _late_penalty_steps(unit: str, value: Any, path: Path) -> tuple[LatePenaltyStep, ...] | None:
    """`late_penalty` を段に直す。**画面と同じ規則**（`parse_steps`）を通す。

    `null` は「コースの設定に従う」、`[]` は「この回は減点しない」。
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise AdminError(
            f"units.{unit}.late_penalty は [{{after_hours: 0, percent: 50}}] の形です（{path}）"
        )
    rows: list[tuple[str, str]] = []
    for row in value:
        if not isinstance(row, dict) or set(row) - {"after_hours", "percent"}:
            raise AdminError(
                f"units.{unit}.late_penalty の各行は after_hours と percent だけです"
                f": {row!r}（{path}）"
            )
        rows.append((str(row.get("after_hours", "")), str(row.get("percent", ""))))
    try:
        return parse_steps(rows)
    except AdminError as exc:
        raise AdminError(f"units.{unit}.late_penalty: {exc}（{path}）") from exc


def _task_spec(raw: dict[str, Any], *, base: Path, units: dict[Any, Any]) -> TaskSpec:
    problem_dir = raw.pop(_PROBLEM_DIR, None)
    statement_file = raw.pop(_STATEMENT_FILE, None)
    template_file = raw.pop(_EDITOR_TEMPLATE_FILE, None)
    extra_cases = raw.pop(_EXTRA_TEST_CASES, None) or []
    if problem_dir is not None:
        raw = _from_problem_dir(raw, _under(base, problem_dir))
    if extra_cases:
        if not isinstance(extra_cases, list):
            raise AdminError(
                f"課題 {raw.get('key', '?')}: {_EXTRA_TEST_CASES} は並びで書いてください"
            )
        raw["test_cases"] = [*(raw.get("test_cases") or []), *extra_cases]
    if statement_file is not None:
        raw.setdefault("statement", _under(base, statement_file).read_text(encoding="utf-8"))
    if template_file is not None:
        if "editor_template" in raw:
            raise AdminError(
                f"課題 {raw.get('key', '?')}: editor_template と editor_template_file は"
                "どちらか一方だけ書いてください"
            )
        template = _under(base, template_file)
        if not template.is_file():
            raise AdminError(f"エディタの初期内容のファイルがありません: {template}")
        raw["editor_template"] = template.read_text(encoding="utf-8")

    # 回ごとの日程の既定。**課題側の指定が勝つ。**
    schedule = units.get(raw.get("unit")) or {}
    for key in UNIT_SCHEDULE_KEYS:
        if raw.get(key) is None and schedule.get(key) is not None:
            raw[key] = schedule[key]

    try:
        return TaskSpec.model_validate(raw)
    except ValueError as exc:
        raise AdminError(f"課題 {raw.get('key', '?')} の定義が不正です: {exc}") from exc


def _under(base: Path, relative: str) -> Path:
    """定義ファイルの下だけを指せる。上に抜ける相対パスは受け付けない。"""
    target = (base / relative).resolve()
    if base.resolve() not in target.parents and target != base.resolve():
        raise AdminError(f"{relative!r} は定義ファイルの外を指しています")
    return target


def _from_problem_dir(raw: dict[str, Any], problem_dir: Path) -> dict[str, Any]:
    """Sharif Judge 形式の問題ディレクトリから、YAML に無いものを埋める。"""
    if not problem_dir.is_dir():
        raise AdminError(f"問題ディレクトリがありません: {problem_dir}")
    desc = problem_dir / "desc.md"
    if "statement" not in raw:
        if not desc.is_file():
            raise AdminError(f"{problem_dir} に desc.md がありません")
        raw["statement"] = desc.read_text(encoding="utf-8")

    unit, session, position = sharif_judge.parse_unit(problem_dir)
    raw.setdefault("key", f"{unit}/{problem_dir.name}")
    raw.setdefault("unit", unit)
    if session is not None:
        raw.setdefault("session", session)
    if position is not None:
        raw.setdefault("position", position)

    if "reference_solution" not in raw:
        reference = sharif_judge.find_reference_solution(problem_dir)
        if reference is not None:
            raw["reference_solution"] = reference

    if "test_cases" not in raw and companion.has_companion(problem_dir):
        # **クライアント・サーバの課題**（`companion.yaml`・ADR 0008）。`task import` と
        # 同じく `in/` `out/` より先に見る（2026-10-02）。以前はここで読まず、宣言が
        # あっても入出力の 0 件として取り込まれ、正しさの観点が AI 判定に落ちていた。
        return _from_companion(raw, problem_dir)

    if "test_cases" not in raw:
        try:
            cases = sharif_judge.collect_test_cases(problem_dir)
        except sharif_judge.ImportError_ as exc:
            raise AdminError(f"{problem_dir} のテストケースが壊れています: {exc}") from exc
        raw["test_cases"] = [
            {
                "name": case.name,
                "input": case.payload["input"],
                "expected": case.payload["expected"],
                "hidden": case.hidden,
                "weight": case.weight,
            }
            for case in cases
        ]
        raw["test_cases"] += _function_checks(raw, problem_dir)
    return raw


def _function_checks(raw: dict[str, Any], problem_dir: Path) -> list[dict[str, Any]]:
    """`check/` の関数の検査（2026-10-11）を、評価器と payload ごと定義に入れる。

    **観点が `c_function_check` を名指ししていなければ断る**（`_from_companion` と同じ
    理由）── 誰も読まないケースは保存のときに外れ、検査を書いたのに関数を確かめない
    課題が黙ってできる。
    """
    try:
        checks = sharif_judge.collect_function_checks(problem_dir)
    except sharif_judge.ImportError_ as exc:
        raise AdminError(f"{problem_dir} の関数の検査が壊れています: {exc}") from exc
    if not checks:
        return []
    declared = raw.get("criteria") or []
    function_codes = [
        str(item.get("code"))
        for item in declared
        if isinstance(item, dict) and item.get("evaluator") == sharif_judge.FUNCTION_CHECK_EVALUATOR
    ]
    if not function_codes:
        raise AdminError(
            f"{problem_dir} には {sharif_judge.FUNCTION_CHECK_DIR}/ がありますが、課題 "
            f"{raw.get('key', '?')} の観点がどれも {sharif_judge.FUNCTION_CHECK_EVALUATOR} を"
            f"指していません。関数の観点に evaluator: {sharif_judge.FUNCTION_CHECK_EVALUATOR} を"
            "書いてください"
        )
    # **名指しした観点が無い・関数の観点でない検査は断る。** 評価器は知らない観点の
    # 検査を採点できず、黙って外すと書いた検査が効かない課題ができる。
    named = sorted(
        {
            str(case.payload[sharif_judge.FUNCTION_CHECK_CRITERION_KEY])
            for case in checks
            if sharif_judge.FUNCTION_CHECK_CRITERION_KEY in case.payload
        }
    )
    for code in named:
        if code not in function_codes:
            raise AdminError(
                f"{problem_dir} の {sharif_judge.FUNCTION_CHECK_NAMED_PREFIX}{code}/ は"
                f"観点 {code} にあたりますが、課題 {raw.get('key', '?')} に evaluator: "
                f"{sharif_judge.FUNCTION_CHECK_EVALUATOR} の観点 {code} がありません"
            )
    return [
        {
            "name": case.name,
            "evaluator": case.evaluator_id,
            "payload": dict(case.payload),
            "hidden": case.hidden,
            "weight": case.weight,
        }
        for case in checks
    ]


def _from_companion(raw: dict[str, Any], problem_dir: Path) -> dict[str, Any]:
    """`companion.yaml` のケースを、評価器と payload ごと定義に入れる。

    **ケースを読む評価器を明示する**（#402）。課題の既定（`code_test_runner`）に倒すと、
    ポートや伴走ソースを持ったまま入出力のケースとして扱われる。観点を書いていない
    課題は正しさの観点の担当も `network_test_runner` にする（`task import` と同じ）。
    観点を書いていて、どれも読まないなら**断る** ── 誰も読まないケースは保存のときに
    外れ（`_prune_unused`）、宣言を書いたのに自動採点されない課題が黙ってできる。
    """
    try:
        cases = companion.load_companion_cases(problem_dir)
    except companion.CompanionError as exc:
        raise AdminError(f"{problem_dir} の companion.yaml が壊れています: {exc}") from exc
    declared = raw.get("criteria") or []
    if declared and not any(
        isinstance(item, dict) and item.get("evaluator") == companion.EVALUATOR_ID
        for item in declared
    ):
        raise AdminError(
            f"{problem_dir} には companion.yaml がありますが、課題 {raw.get('key', '?')} の"
            f"観点がどれも {companion.EVALUATOR_ID} を指していません。"
            f"正しさの観点に evaluator: {companion.EVALUATOR_ID} を書いてください"
        )
    raw.setdefault("evaluator", companion.EVALUATOR_ID)
    raw["test_cases"] = [
        {
            "name": case.name,
            "evaluator": companion.EVALUATOR_ID,
            "payload": dict(case.payload),
            "hidden": case.hidden,
            "weight": case.weight,
        }
        for case in cases
    ]
    return raw


def apply_course_definition(
    database: Store,
    path: Path,
    *,
    tenant_id: TenantId,
    profiles_dir: Path,
    authored_by: UserId,
    revise: bool = False,
) -> AppliedCourse:
    """定義を読んでコースと課題を作る。**何度走らせても増えない。**

    `revise` は**訂正**。出題済みの課題の内容を変えるときに要る ── 既定では
    **最新の版**と内容が違えば拒む（過去の採点がどの基準で付いたか辿れなくなる
    ため・P8）。最新の版と同じなら、版を重ねた課題でも止まらない（2026-10-08 まで
    は版 1 と比べていた）。訂正では版を 1 つ上げた `TaskVersion` を作る。

    **既存の提出と採点は動かない。** 提出は自分が出された版を指しており、
    新しい版はそれ以降の提出にだけ効く。内容が変わっていない課題は版を
    上げないので、`--revise` を付けても増えるのは実際に直した課題だけである。
    """
    definition = load_course_definition(path)
    spec = definition.course

    course, created = ensure_course(
        database,
        tenant_id=tenant_id,
        code=spec["code"],
        title=spec["title"],
        term=spec["term"],
        subject_profile=spec["subject_profile"],
        profiles_dir=profiles_dir,
    )

    # 運用値（概要・提出できる形式）は `ensure_course` の外で入れる。
    # あちらはコースの同一性と採点の器を用意する関数で、ブラウザからも
    # 編集される値は、定義が書いたときだけ上書きする。
    updates: dict[str, Any] = {}
    if spec.get("description") is not None:
        updates["description"] = spec["description"]
    if spec.get("upload_suffixes"):
        updates["upload_suffixes"] = tuple(spec["upload_suffixes"])
    # **コースが使う知識要素は、定義が書いたものと課題が問うものの和**（#289）。
    # 課題は範囲にある知識要素しか名指しできない（`kc.assert_registered`）ので、
    # 定義に課題側の KC だけを書いても通るように、先に範囲へ入れる。既存の
    # 範囲は残す ── 流し直しで教員が画面から足したものを消さない。
    declared = {str(key) for key in spec.get("knowledge_components") or ()}
    declared |= {key for task in definition.tasks for key in task.knowledge_components}
    if declared - set(course.knowledge_components):
        updates["knowledge_components"] = tuple(sorted(set(course.knowledge_components) | declared))
    if updates:
        with database.unit_of_work() as uow:
            stored = uow.identity.get_course(course.id)
            course = (stored or course).model_copy(update=updates)
            uow.identity.save_course(course)
            uow.commit()

    _refuse_unrun_evaluators(course, definition.tasks, profiles_dir)
    try:
        for task in definition.tasks:
            save_task(
                database,
                course_id=course.id,
                spec=task,
                # 課題が自分のプロファイルを持つ（#195）。ここで渡すのは既定で、
                # 定義が `subject_profile` を書いていればそちらが勝つ。
                subject_profile=course.subject_profile,
                authored_by=authored_by,
                revise=revise,
            )
    except AdminError:
        # **途中で断られても、ここまでに保存した課題の見せ方の制限は入れておく**（#709）。
        # 課題は 1 件ずつ別の作業単位で保存するので、後ろの課題（内容が違うのに `--revise`
        # なし、未登録の KC など）で断られると、先に保存した新しい試験の課題が「秘匿なし・
        # 学内限定なし・試験でない」のまま残り、TA に見えた。断る理由は変えない（そのまま投げる）。
        _apply_protective_unit_settings(database, course, definition.unit_settings)
        raise
    _apply_unit_settings(database, course, definition.unit_settings)
    return AppliedCourse(course=course, tasks=len(definition.tasks), created=created)


def _refuse_unrun_evaluators(course: Course, tasks: Sequence[TaskSpec], profiles_dir: Path) -> None:
    """課題の観点が、このコースで走らない評価器を指していたら**投入しない**（2026-10-11）。

    走る評価器は、課題のプロファイルにコースの上書きを重ねたもの（採点ワーカーと
    同じ・`effective_profile`）。コースが評価器の一覧を上書きしていると、雛形に
    足した評価器はそのコースでは走らない。走らない評価器の観点は誰にも採点されず、
    提出ごとに採点が失敗する ── 画面から観点を保存する経路は同じ理由で断っている
    （`_refuse_undeclared`・prog2 ex01-2）が、定義から入れる経路は素通りしていた。

    課題を 1 件も保存する前に断る。直し方はコースの採点設定で評価器を足すこと。

    **観点が名指すモデルの重さ（`judge_model`）も同じ扱い**（2026-11-13）。科目
    プロファイルの `judge_models` に無い名前を入れると、その観点は採点のたびに
    失敗して人に回る。採点の時点で初めて分かる形にしない。
    """
    missing: list[str] = []
    unknown_models: list[str] = []
    profiles: dict[str, set[str]] = {}
    judge_models: dict[str, set[str]] = {}
    for task in tasks:
        name = task.subject_profile or course.subject_profile
        if name not in profiles:
            try:
                base = load_profile(profiles_dir / f"{name}.yaml")
                applied = effective_profile(base, course.grading_overrides)
            except (OSError, ValueError, OverrideError):
                # 読めない雛形・壊れた上書きは、ここでは判断しない（保存側と採点側が言う）。
                profiles[name] = set()
                continue
            profiles[name] = set(applied.deterministic) | set(applied.ai_evaluators)
            judge_models[name] = set(applied.judge_models)
        run = profiles[name]
        if not run:
            continue
        for criterion in task.criteria:
            evaluator = criterion.evaluator or ""
            if evaluator and evaluator != HUMAN_SCORED and evaluator not in run:
                missing.append(f"{task.key or '?'} の観点「{criterion.code}」（{evaluator}）")
            if criterion.judge_model and criterion.judge_model not in judge_models[name]:
                unknown_models.append(
                    f"{task.key or '?'} の観点「{criterion.code}」"
                    f"（judge_model: {criterion.judge_model}）"
                )
    if unknown_models:
        shown = "、".join(unknown_models[:5]) + (
            f" ほか {len(unknown_models) - 5} 件" if len(unknown_models) > 5 else ""
        )
        raise AdminError(
            f"科目プロファイルの judge_models に無いモデルの重さを指す観点があります: {shown}。"
            "このまま入れると、その観点は採点のたびに失敗して人に回ります。"
            "運用機の科目プロファイルに judge_models を足してから入れてください"
        )
    if missing:
        shown = "、".join(missing[:5]) + (
            f" ほか {len(missing) - 5} 件" if len(missing) > 5 else ""
        )
        raise AdminError(
            f"このコースで走らない評価器を指す観点があります: {shown}。"
            "このまま入れると、その観点は誰も採点せず提出が失敗します。"
            "コースの採点設定（deterministic / ai_evaluators）にその評価器を足してください"
        )


# 検査を要さず、**入れ忘れると課題が見えてしまう・制限が外れる**回の値。課題の保存と同じ実行の
# 中で、ほかの値より先に・単独で入れる（`_apply_protective_unit_settings`）。
_PROTECTIVE_UNIT_KEYS = ("confidential_until_open", "campus_only", "exam")


def _apply_protective_unit_settings(
    database: Store, course: Course, unit_settings: dict[str, dict[str, Any]]
) -> None:
    """公開まで秘匿・学内限定・試験の印を、その回の全課題に入れる（検査なしの値だけ）。"""
    protective = {
        unit: {key: settings[key] for key in _PROTECTIVE_UNIT_KEYS if key in settings}
        for unit, settings in unit_settings.items()
    }
    protective = {unit: values for unit, values in protective.items() if values}
    if not protective:
        return
    with database.unit_of_work() as uow:
        tasks = uow.tasks.list_for_course(course.id)
        for unit, values in protective.items():
            for task in tasks:
                if task.unit == unit:
                    uow.tasks.save_task(Task.model_validate(task.model_dump() | values))
        uow.commit()


def _apply_unit_settings(
    database: Store, course: Course, unit_settings: dict[str, dict[str, Any]]
) -> None:
    """回の値を、その回の全課題に入れる（`/manage` の切り替えと同じ）。

    **`editor` の検査は画面と同じ関数**（`editor_blockers`）で行う。定義から
    入れる経路だけ検査を抜けると、学習者が何も提出できない課題ができる。

    検査は課題を保存した後に走る（提出形式は保存済みの値で決まる）。断った
    ときは課題だけが入り、答え方は変わらない ── 定義を直して流し直せば
    冪等に揃う。
    """
    if not unit_settings:
        return
    # **秘匿は先に、単独で入れる。** 下の `editor` の検査で断ると同じ作業単位が
    # 丸ごと巻き戻る ── 課題は保存済みなので、秘匿だけが入らないまま TA に
    # 見える課題が残る。秘匿は検査を要しない値なので、断られうる値と束ねない。
    _apply_protective_unit_settings(database, course, unit_settings)
    with database.unit_of_work() as uow:
        tasks = uow.tasks.list_for_course(course.id)
        for unit, settings in unit_settings.items():
            members = [task for task in tasks if task.unit == unit]
            pairs = []
            for task in members:
                version = uow.tasks.latest_version(task.id)
                if version is not None:
                    pairs.append((task, version))
            if settings.get("answer_mode") is AnswerMode.EDITOR:
                blockers = editor_blockers(pairs, course)
                if blockers:
                    raise AdminError(f"units.{unit}: エディタにできません: " + "／".join(blockers))
            if settings.get("file_upload") is False:
                # 動画を受ける課題があると、ファイル選択を止めた瞬間に動画を出す道が無くなる。
                required = file_upload_required(pairs, course)
                if required:
                    raise AdminError(
                        f"units.{unit}: ファイル選択での提出を止められません: "
                        + "／".join(required)
                    )
            for task in members:
                # **検査を通して作り直す**（`model_copy` は検証しない）。
                try:
                    updated = Task.model_validate(task.model_dump() | settings)
                except ValueError as exc:
                    raise AdminError(f"units.{unit}: {exc}") from exc
                uow.tasks.save_task(updated)
        uow.commit()
