"""帯を全ページに配る（#189・ADR 0017 §2）。

**ハンドラには渡させない。** 教員コンソールの画面は 34 経路あり、帯のデータを
引数として渡す形にすると渡し忘れる場所が 34 できる。忘れると帯が消えるか、
数字だけ消える ── どちらも画面を見ただけでは「そういう画面なのか」と
区別できない。

解決は 2 段。

    request.state.rail_course_id   3 経路（/review/{submission_id}/…）
    request.path_params            17 経路（/courses/{course_id}/… など）
    どちらも無ければテナントの帯   14 経路

`request.state` を先に見るのは、`/review/…` の 3 経路が**既にコースを読んで
いる**から（`reveal` は問題文と課題を出すのに要る）。帯のために
`submission → task_version → task → course` を引き直すのは、手元にある値を
捨ててもう一度買うことになる。

**数えられなくても画面は出す**（ADR 0017 §3）。帯は成績を読む・付ける機能の
前提ではないので、集計の不調がレビューの画面を巻き込んではいけない（P2）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request

import aijudge_webapp as webapp
from aijudge_core import Role, Routing
from aijudge_core.ids import CourseId
from aijudge_course_admin.final_submission import evaluated_submissions
from aijudge_course_admin.finalization import rows_to_close
from aijudge_identity import INSTRUCTOR_ROLES

from .rail import Rail, RailGroup, RailItem, course_rail, tenant_rail
from .sampling import is_blind_sample
from .urls import root_prefix

logger = logging.getLogger(__name__)

#: ハンドラが帯にコースを教えるための場所。パスから解決できない経路で使う。
RAIL_COURSE_ID = "rail_course_id"


def _course_id_of(request: Request) -> CourseId | None:
    """この要求がどのコースの下にあるか。**引かずに分かる範囲だけ**で答える。"""
    from_state = getattr(request.state, RAIL_COURSE_ID, None)
    if from_state:
        return CourseId(str(from_state))
    raw = request.path_params.get("course_id")
    return CourseId(str(raw)) if raw else None


def rail_context(request: Request):
    """`Jinja2Templates(context_processors=[...])` に渡す。

    **返す鍵は `rail` 1 つだけ。** Starlette は context processor の結果で
    ハンドラの context を上書きするので（`context.update(...)`）、名前が
    衝突するとハンドラが渡した値が黙って消える。
    """
    console = getattr(request.app.state, "aijudge", None)
    principal = getattr(request.state, webapp.PRINCIPAL_STATE, None)
    if console is None or principal is None:
        # ログイン前の画面（`/login`・`/auth/…`）。**帯を出すものが無い** ──
        # 誰の担当コースかも決まっていない。
        return {}

    try:
        rail = _build(console, request, principal)
        # 接頭辞を外した経路で突き合わせる（帯の href はまだ素の形）。
        path = request.url.path.removeprefix(root_prefix())
        return {"rail": _resolved(rail, path)}
    except Exception:
        # **握って画面を出す**（ADR 0017 §3）。ここで例外を上げると、集計の
        # 不調が採点の画面ごと落とす。記録は残す ── 黙って消えると、帯が
        # 出ない理由を追う手がかりが無くなる。
        logger.warning("rail unavailable", exc_info=True)
        return {}


def _resolved(rail: Rail, path: str) -> Rail:
    """行き先に接頭辞を当て、現在地に印を付ける。

    接頭辞（`AIJUDGE_CONSOLE_ROOT_PREFIX`）は**要求のたびに解決する**

    **要求のたびに解決する** ── `root_prefix()` は環境変数を読む関数で、
    ── `root_prefix()` は環境変数を読む関数で、値を組み立て時に固定すると
    `RedirectResponse` とずれる（`urls.py`）。忘れると `/console` の下で帯の
    リンクが全部 404 になる（#165 で同じ忘れ方を出荷している）。

    現在地は**いま見ているパスと突き合わせて**決める。画面ごとに鍵を書く
    取り決めにすると、書き忘れた画面だけ現在地が出ない ── 見ただけでは
    「そういう画面なのか」と区別できない壊れ方になる。
    """
    prefix = root_prefix()
    groups = tuple(
        RailGroup(
            title=g.title,
            meta=g.meta,
            items=tuple(
                RailItem(
                    label=i.label,
                    href=f"{prefix}{i.href}",
                    count=i.count,
                    attention=i.attention,
                    note=i.note,
                    current=i.href == path,
                )
                for i in g.items
            ),
        )
        for g in rail.groups
    )
    return Rail(
        title=rail.title,
        subtitle=rail.subtitle,
        groups=groups,
        href=f"{prefix}{rail.href}",
        counts_unavailable=rail.counts_unavailable,
        course_id=rail.course_id,
        refresh_url=f"{prefix}/rail-fragment",
    )


def rail_for(request: Request, *, course_id: str | None, path: str) -> Rail | None:
    """帯だけを組む（`live.js` が件数を取り直す経路）。ページ全体は描かない。

    `rail_context` と同じ組み立て（`_build`）と同じ現在地の照合を通す ── 別々に書くと、
    取り直した帯と最初に描いた帯が食い違う。`path` は接頭辞つきの `location.pathname`。
    """
    console = getattr(request.app.state, "aijudge", None)
    principal = getattr(request.state, webapp.PRINCIPAL_STATE, None)
    if console is None or principal is None:
        return None
    if course_id:
        setattr(request.state, RAIL_COURSE_ID, course_id)
    try:
        return _resolved(_build(console, request, principal), path.removeprefix(root_prefix()))
    except Exception:
        logger.warning("rail unavailable", exc_info=True)
        return None


def _build(console, request: Request, principal) -> Rail:
    course_id = _course_id_of(request)
    is_admin = bool(getattr(principal, "is_tenant_admin", False))
    if course_id is None:
        return tenant_rail(is_admin=is_admin)

    with console.database.unit_of_work() as uow:
        course = uow.identity.get_course(course_id)
        if course is None:
            return tenant_rail(is_admin=is_admin)
        enrollment = uow.identity.find_enrollment(course_id, principal.user_id)
        # **帯も自分で確かめる。** 経路のハンドラが認可するのが本筋だが、
        # ここはパスの `course_id` をそのまま信じて全ページで走る ── 認可を
        # 忘れたハンドラが 1 つあれば、帯がコース名と件数を漏らす。
        # 引き直しはしない（受講登録はこの下でどのみち要る）。
        grades = is_admin or (
            enrollment is not None
            and enrollment.role in (Role.INSTRUCTOR, Role.ADMIN, Role.ASSISTANT)
        )
        if not grades:
            return tenant_rail(is_admin=is_admin)

        # TA にはコースの設定を出さない（`manage/` の権限と揃える）。
        # **テナント管理者は受講登録が無くても管理できる**（#128）。
        can_manage = is_admin or (enrollment is not None and enrollment.role in INSTRUCTOR_ROLES)
        attention = course_attention(
            uow,
            course,
            blind_rate=console.blind_sample_rate(course.subject_profile),
            judged_by_ai=console.judged_by_ai,
        )

    return course_rail(
        course,
        contested=attention.contested,
        unfinalized=attention.manual,
        finalize_waiting=attention.waiting,
        blind=attention.blind,
        can_manage=can_manage,
    )


@dataclass(frozen=True)
class CourseAttention:
    """コースで人が動かないと進まないものの件数（帯の数字そのもの）。

    `waiting` は自動確定を待っている未確定で、放っておけば閉じる ── 数えるが、
    対応の要るものには入れない。
    """

    contested: int
    manual: int
    waiting: int
    blind: int

    @property
    def needs_attention(self) -> bool:
        return self.contested > 0 or self.manual > 0 or self.blind > 0


def course_attention(
    uow,
    course,
    *,
    blind_rate: float,
    judged_by_ai: Callable[[Any, Any, Any], bool] | None = None,
) -> CourseAttention:
    """帯と担当コースの一覧が**同じ数え方**で読む件数（2026-10-19）。

    一覧に別の数え方を書くと、一覧で「要対応」と出たコースを開いても帯に
    数字が無い、という食い違いが起きる。どちらもここから取る。
    """
    counts = uow.reviews.attention_counts_for_course(course.id)
    tasks = {str(task.id): task for task in uow.tasks.list_for_course(course.id)}
    # blind 採点の残り（2026-10-01）。**抽出率が 0 の科目では引かない。**
    # AI が何も判定しない課題の提出は数えない（`Console.judged_by_ai`）。
    # `judged_by_ai` が無ければ絞らない（`(コース, 課題版 ID, uow)` を受ける）。
    candidates = uow.reviews.blind_candidates_for_course(course.id) if blind_rate > 0 else ()
    # 確認後に返す回は、学習者ごとの最終の提出だけを数える（ADR 0035）。SQL の内訳は
    # 出し直す前の提出も数えているので、この回だけ確定処理と同じ行（`rows_to_close`）で
    # 数え直す。こうした回はコースに数個なので、引く回数は増えても少ない。
    held = [task for task in tasks.values() if task.results_after_review]
    held_open = {str(task.id): len(rows_to_close(uow, task)) for task in held}
    superseded = _superseded_blind(uow, held)
    manual, waiting = _split_unfinalized(course, tasks, counts, held_open)
    return CourseAttention(
        contested=counts.contested,
        manual=manual,
        waiting=waiting,
        blind=sum(
            1
            for submission_id, version_id in candidates
            if is_blind_sample(submission_id, blind_rate)
            and not superseded(submission_id, version_id)
            and (judged_by_ai is None or judged_by_ai(course, version_id, uow))
        ),
    )


def _superseded_blind(uow, held: list) -> Callable[[str, str], bool]:
    """blind 採点の候補 `(提出 ID, 課題版 ID)` が、出し直す前の提出か（ADR 0035）。

    確認後に返す回では最終の提出だけを評価するので、それより前の提出に blind 採点を
    付けても使い道が無い。手動確定と同じく候補から外す。
    """
    versions: dict[str, Any] = {}
    for task in held:
        evaluated = evaluated_submissions(uow, task)
        for version in uow.tasks.list_versions(task.id):
            versions[str(version.id)] = evaluated

    def check(submission_id: str, version_id: str) -> bool:
        evaluated = versions.get(str(version_id))
        return evaluated is not None and not evaluated.includes(submission_id)

    return check


def _split_unfinalized(
    course, tasks: dict, counts, held_open: dict[str, int] | None = None
) -> tuple[int, int]:
    """未確定を「手動確定を推奨」と「自動確定を待っている」に分ける（2026-09-25）。

    手動確定の画面に並ぶのは、レビュー方針が人の目を求めた採点
    （`Routing.REVIEW_REQUIRED`）と確認後に返す回（ADR 0033）。前者は猶予が
    明ければ自動で閉じる（ADR 0034）が、人が読むことを勧めるものとして数える。
    規則は手動確定の画面（`app._needs_manual_finalization`）と同じ。

    `held_open` は確認後に返す回の、数え直した件数（課題 ID → 件数・ADR 0035）。
    渡されたら、その回は SQL の内訳を使わずこちらを手動に数える。内訳が
    無い（古い実装）ときは全部を手動として数える ── 待ちを手動と言う方が、
    手動を待ちと言うより安全である。
    """
    del course  # 猶予は必ずある（既定 24 時間）ので、コースの設定では分かれない。
    if not counts.unfinalized_by_task:
        return counts.unfinalized, 0
    recounted = held_open or {}
    manual = sum(recounted.values())
    waiting = 0
    for task_id, routing, number in counts.unfinalized_by_task:
        if task_id in recounted:
            continue
        task = tasks.get(task_id)
        held = task is not None and task.results_after_review
        if held or routing == Routing.REVIEW_REQUIRED.value:
            manual += number
        else:
            waiting += number
    return manual, waiting
