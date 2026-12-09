"""IDE の行動記録を教員が見る画面（ADR 0023 §5・設計書 §7）。

**見られるのはそのコースの教員だけ**（TA には開けない）。学習者本人のデータ
なので、**見たことを監査ログに残す**（`AuditAction.ACTIVITY_VIEWED`）。

画面が出すのは**事実だけ**である。数字（外からの貼り付けの字数、画面を離れて
いた時間）と、記録の欠け・組み立て直しの食い違いを並べ、経過を再生できるように
する。**判定はしない**（設計書 §7）── 誤検知の不利益が大きすぎる。成績にも
つながない（`grading-does-not-know-ide`）。

ここにある画面は 3 つで、学習者から入る道である。問題セットと問題から入る道は
`activity_by_problem.py` にある（2026-11-06）。

- コース全体の一覧（`/courses/{id}/activity`）: **索引だけで作る**（本体を読まない）。
  受講者全員について、エディタを開いた回数・最後に開いた時刻・送信の欠け。
  提出していない学習者にもここから辿れる
- 学習者ごと（`/courses/{id}/activity/{learner}`）: **問題ごとに分ける**。教員が
  知りたいのは「この問題をどう書いたか」で、1 回のセッションで複数の問題を行き
  来するので、セッションの合計では読めない（2026-09-24 決定）
- 再生（`/courses/{id}/activity/{learner}/{session}?tab=N`）
"""

from __future__ import annotations

import json
import logging
import os
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from aijudge_audit import AuditAction
from aijudge_core import Role, attempt_ordinals
from aijudge_core.ids import CourseId, SubmissionId, TaskId, TaskVersionId, UserId
from aijudge_ide import (
    ActivityFiles,
    ActivitySummary,
    ActivityTampered,
    EventBatch,
    IdeSession,
    IdeSessionId,
    IntegrityReport,
    check_session,
    summarize_by_tab,
)
from aijudge_ide.flags import Flag, flag_events, shared_paste_flags, submission_mismatches

from .audit_context import recorder_for
from .submissions import adopted_ids, final_only_tasks, version_max_scores
from .urls import root_prefix

logger = logging.getLogger(__name__)

# 行動記録の本体の置き場所（web と同じ変数・`aijudge_studentweb.cli`）。
ENV_ACTIVITY_DIR = "AIJUDGE_ACTIVITY_DIR"
# 問題が分からないタブ（hello に課題の一覧が無い古い記録）をまとめる鍵。
UNKNOWN_TASK = "?"


def activity_root() -> Path | None:
    """本体の置き場所。**無ければ None**（画面は「設定されていない」と言う）。"""
    configured = os.environ.get(ENV_ACTIVITY_DIR)
    return Path(configured).expanduser() if configured else None


def _read(
    files: ActivityFiles, session: IdeSession, batches: tuple[EventBatch, ...]
) -> tuple[list[tuple[EventBatch, list[dict[str, Any]]]], int]:
    loaded: list[tuple[EventBatch, list[dict[str, Any]]]] = []
    unreadable = 0
    for batch in batches:
        try:
            # 索引の指紋と照合する（2026-11-14）。受け取った後に置き換えられた本体は
            # `ActivityTampered`（ValueError）になり、本物として時系列に並べず
            # 「読めない記録」に数える。受け口は既存の本体を置き換えないので、
            # 食い違うのは置き場所を直接書き換えられたときだけである。
            loaded.append((batch, files.read_batch(batch.path, batch.sha256)))
        except ActivityTampered:
            logger.warning(
                "an activity batch does not match its index",
                extra={"ide_session_id": session.id, "seq": batch.seq},
            )
            unreadable += 1
        # 壊れた gzip は OSError だけでなく、途中で切れていれば EOFError、中身が
        # 壊れていれば zlib.error を投げる。
        except (OSError, ValueError, EOFError, zlib.error):
            unreadable += 1
    return loaded, unreadable


def _missing(size: tuple[int, int] | None) -> int:
    """索引だけで数える送信の欠け（seq の飛び）。`size` は `batch_sizes` の 1 件。"""
    if size is None:
        return 0
    count, last_seq = size
    return (last_seq + 1) - count


def _flags(console, events: list[dict[str, Any]], session: IdeSession) -> list[Flag]:
    """印を付ける。提出の食い違いは、実際の提出の指紋（出どころの記録）と比べる。

    **ほかの学生と同じ内容の貼り付け**（2026-09-25）は、貼り付けの指紋の索引
    （`ide_paste_marks`）で同じコースのほかの学習者を数える。この学習者自身は数えない。
    """
    submitted: dict[str, str] = {}
    hashes = [
        str(event["hash"])
        for event in events
        if event.get("type") == "paste" and event.get("origin") != "internal" and event.get("hash")
    ]
    with console.database.unit_of_work() as uow:
        for event in events:
            if event.get("type") == "submit" and event.get("submission_id"):
                link = uow.ide_links.for_submission(SubmissionId(str(event["submission_id"])))
                if link is not None:
                    submitted[str(link.submission_id)] = link.content_hash
        sharing = uow.ide_activity.learners_sharing(session.course_id, hashes) if hashes else {}
    others = {digest: len(learners - {session.learner_id}) for digest, learners in sharing.items()}
    flags = (
        flag_events(events)
        + submission_mismatches(events, submitted)
        + shared_paste_flags(events, others)
    )
    return sorted(flags, key=lambda flag: flag.t)


def _add(a: ActivitySummary, b: ActivitySummary) -> ActivitySummary:
    """2 つの要約を足す（最大の貼り付けだけは大きい方）。"""
    total = ActivitySummary()
    for item in fields(ActivitySummary):
        left, right = getattr(a, item.name), getattr(b, item.name)
        value = max(left, right) if item.name == "largest_external_paste" else left + right
        setattr(total, item.name, value)
    return total


def _worked(summary: ActivitySummary) -> bool:
    """その問題で手を動かしたか（打鍵・貼り付け・読み込み・実行・提出のどれか）。"""
    return bool(
        summary.edits
        or summary.pastes_external
        or summary.pastes_internal
        or summary.file_loads
        or summary.runs
        or summary.submits
    )


def _tab_tasks(console, events: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """タブ番号 → (課題 ID, 課題名)。hello に載った課題版から引く。

    消えた課題は ID のまま出す（記録は課題より長く残りうる）。
    """
    hello = next((e for e in events if e.get("type") == "hello"), None)
    version_ids = [] if hello is None else list(hello.get("tasks") or [])
    tabs: list[tuple[str, str]] = []
    with console.database.unit_of_work() as uow:
        for version_id in version_ids:
            version = uow.tasks.get_version(TaskVersionId(str(version_id)))
            task = None if version is None else uow.tasks.get_task(version.task_id)
            if task is None:
                tabs.append((str(version_id), str(version_id)))
            else:
                tabs.append((str(task.id), task.title))
    return tabs


@dataclass
class SessionPart:
    """1 回のセッションのうち、1 つの問題の分。"""

    session: IdeSession
    tab: int
    summary: ActivitySummary
    integrity: IntegrityReport
    unreadable: int


@dataclass
class ProblemView:
    """1 つの問題について、この学習者の作業と提出。"""

    task_id: str
    title: str
    summary: ActivitySummary = field(default_factory=ActivitySummary)
    parts: list[SessionPart] = field(default_factory=list)
    flags: list[tuple[IdeSession, Flag]] = field(default_factory=list)
    submissions: list[dict[str, Any]] = field(default_factory=list)


def _unit_groups(problems, tasks: dict) -> list[dict[str, Any]]:
    """学習者の画面の並び（2026-11-13）。**問題セットごとにまとめ、新しいセットから。**

    セットの中は問題番号（`Task.position`）の順。新しさは、そのセットの問題の公開
    （無ければ締切）の遅いほうで決める。問題が分からない記録・いまはコースに無い
    問題は最後の「その他」にまとめる。
    """
    groups: dict[str, dict[str, Any]] = {}
    for view in problems:
        task = tasks.get(view.task_id)
        key = (task.unit or task.unit_label) if task is not None else ""
        group = groups.setdefault(
            key,
            {
                "key": key or "other",
                "label": (task.unit_label if task is not None else "その他"),
                "unit": task.unit if task is not None else None,
                "problems": [],
                "newest": None,
            },
        )
        group["problems"].append(view)
        when = None if task is None else (task.opens_at or task.due_at)
        if when is not None and (group["newest"] is None or when > group["newest"]):
            group["newest"] = when

    def problem_order(view) -> tuple:
        task = tasks.get(view.task_id)
        return (task.sort_key if task is not None else (_LAST, "", _LAST, ""), view.title)

    for group in groups.values():
        group["problems"].sort(key=problem_order)
    # 新しいセットから。時刻の分からないセット（その他・日程の無いセット）は最後。
    return sorted(
        groups.values(),
        key=lambda g: (
            g["key"] == "other",
            g["newest"] is None,
            -(g["newest"].timestamp()) if g["newest"] is not None else 0.0,
            g["label"],
        ),
    )


#: 位置の分からない問題を最後に回すための大きな数（`Task.sort_key` と同じ考え）。
_LAST = 10**9


def _submissions(
    console,
    course,
    learner_id: UserId | None = None,
    *,
    task_ids: Sequence[TaskId] | None = None,
) -> dict[str, dict[str, Any]]:
    """提出。提出 ID → 学習者・回数・得点・採用・出どころ・確認画面の場所。

    この学習者の分（学習者の画面）か、これらの課題の全員の分（問題の画面）を返す。

    採用は提出一覧と**同じ規則**（`adopted_ids`）で決める ── 画面によって
    採用が違えば、教員は問い合わせに答えられない。
    """
    learner_ids = None if learner_id is None else [learner_id]
    with console.database.unit_of_work() as uow:
        rows = uow.submissions.scored_for_course(
            course.id, learner_ids=learner_ids, task_ids=task_ids
        )
        adopted = adopted_ids(
            rows,
            version_max_scores(uow, rows),
            final_only=final_only_tasks(uow, course.id),
        )
        numbers = attempt_ordinals(
            (row.submission_id, row.learner_id, row.task_id, row.submitted_at, row.attempt)
            for row in rows
        )
        origins = {
            str(row.submission_id): link.origin.value
            for row in rows
            if (link := uow.ide_links.for_submission(row.submission_id)) is not None
        }
    return {
        str(row.submission_id): {
            "id": str(row.submission_id),
            "learner_id": str(row.learner_id),
            "task_id": str(row.task_id),
            # 課題の中での回数（版をまたぐ）。`row.attempt` は版ごとの番号。
            "attempt": numbers.get(row.submission_id, row.attempt),
            "ratio": row.final_ratio,
            "adopted": row.submission_id in adopted,
            "origin": origins.get(str(row.submission_id)),
            "submitted_at": row.submitted_at,
            "href": f"/review/{row.submission_id}/reveal",
        }
        for row in rows
    }


def _instructor(request: Request, course_id: str):
    # 管理画面と同じ「教員だけ」の判定を使う（TA には開けない）。
    from .app import require_principal
    from .manage.common import _require_instructor

    me = require_principal(request)
    course = _require_instructor(request, me, CourseId(course_id))
    return me, course


def _audit(request: Request, me, course_id: str, target: str, what: str, detail: dict) -> None:
    console = request.app.state.aijudge
    with console.database.unit_of_work() as uow:
        recorder_for(uow, request, me, role="instructor").record(
            AuditAction.ACTIVITY_VIEWED,
            target_type="learner" if ":" in target else "course",
            target_id=target,
            summary=f"エディタの作業記録を見た（{what}）",
            detail={"course_id": course_id, **detail},
        )
        uow.commit()


def register(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/courses/{course_id}/activity", response_class=HTMLResponse)
    def course_activity(request: Request, course_id: str) -> HTMLResponse:
        """コース全体の一覧。**索引だけで作る**（150 名分の本体を読まない）。

        受講者全員を並べる ── 提出していない学習者の記録にも、ここから辿れる。
        """
        me, course = _instructor(request, course_id)
        console = request.app.state.aijudge
        rows = []
        with console.database.unit_of_work() as uow:
            enrolments = [
                e for e in uow.identity.list_enrollments(course.id) if e.role is Role.LEARNER
            ]
            for enrolment in enrolments:
                user = uow.identity.get_user(enrolment.user_id)
                sessions = uow.ide_activity.sessions_for(enrolment.user_id, course.id)
                sizes = uow.ide_activity.batch_sizes([s.id for s in sessions])
                rows.append(
                    {
                        "user_id": str(enrolment.user_id),
                        "login": user.login if user else str(enrolment.user_id),
                        "name": user.display_name if user else "",
                        "sessions": len(sessions),
                        "last": max((s.started_at for s in sessions), default=None),
                        "missing": sum(_missing(size) for size in sizes.values()),
                    }
                )
        # **学籍番号（ログイン名）の順**（2026-11-13）。記録の有無で前後に分けると、
        # 名簿と突き合わせて目当ての学生を探すときに 2 か所を見ることになる。
        rows.sort(key=lambda r: r["login"])
        _audit(request, me, str(course.id), str(course.id), "コースの一覧", {})
        return templates.TemplateResponse(
            request,
            "activity_course.html",
            {
                "me": me,
                "course": course,
                "section": {"label": "作業の記録", "href": f"/courses/{course.id}/activity"},
                "rows": rows,
                "with_record": sum(1 for r in rows if r["sessions"]),
            },
        )

    @router.get("/courses/{course_id}/activity/{learner_id}", response_class=HTMLResponse)
    def learner_activity(request: Request, course_id: str, learner_id: str) -> HTMLResponse:
        """この学習者のエディタでの作業を、**問題ごとに**並べる。"""
        me, course = _instructor(request, course_id)
        console = request.app.state.aijudge
        root = activity_root()
        with console.database.unit_of_work() as uow:
            learner = uow.identity.get_user(UserId(learner_id))
            enrolled = uow.identity.find_enrollment(course.id, UserId(learner_id))
            sessions = uow.ide_activity.sessions_for(UserId(learner_id), course.id)
            indexed = {s.id: uow.ide_activity.batches(s.id) for s in sessions}
            course_tasks = {str(t.id): t for t in uow.tasks.list_for_course(course.id)}
            titles = {task_id: t.title for task_id, t in course_tasks.items()}
        # 受講していない人の記録は、このコースの画面からは見せない。
        if learner is None or enrolled is None:
            raise HTTPException(status_code=404, detail="学習者が見つかりません")

        problems: dict[str, ProblemView] = {}

        def problem(task_id: str, title: str) -> ProblemView:
            if task_id not in problems:
                problems[task_id] = ProblemView(task_id=task_id, title=title)
            return problems[task_id]

        if root is not None:
            files = ActivityFiles(root)
            for session in sessions:
                loaded, unreadable = _read(files, session, indexed[session.id])
                events = [e for _b, batch_events in loaded for e in batch_events]
                integrity = check_session(
                    loaded, lambda name, s=session: files.read_snapshot(s, name)
                )
                tabs = _tab_tasks(console, events)
                flags = _flags(console, events, session)
                for tab, summary in summarize_by_tab(events).items():
                    # **その問題で何もしていない回は並べない。** 開いただけの回や、
                    # 切り替えずに離れた回でも、ハートビートは開いていたタブに
                    # 振り分けられる ── 並べると「0 字・なし」の行が埋め尽くす。
                    if not _worked(summary):
                        continue
                    task_id, title = (
                        tabs[tab] if tab < len(tabs) else (UNKNOWN_TASK, "問題が分からない記録")
                    )
                    view = problem(task_id, title)
                    view.summary = _add(view.summary, summary)
                    view.parts.append(SessionPart(session, tab, summary, integrity, unreadable))
                    view.flags.extend((session, f) for f in flags if f.tab == tab)

        # 提出は、作業の記録が無い問題（ファイルで出した）の分も並べる。
        for row in _submissions(console, course, UserId(learner_id)).values():
            problem(row["task_id"], titles.get(row["task_id"], row["task_id"])).submissions.append(
                row
            )
        for view in problems.values():
            # 提出日時の順。回数は課題の版ごとに数えるので、版が上がると 1 から
            # 数え直す ── 回数で並べると 1・1・2・2 のように混ざる。
            view.submissions.sort(key=lambda r: r["submitted_at"])

        _audit(
            request,
            me,
            str(course.id),
            f"{course.id}:{learner_id}",
            "一覧",
            {"sessions": len(sessions)},
        )
        return templates.TemplateResponse(
            request,
            "activity_learner.html",
            {
                "me": me,
                "course": course,
                "section": {"label": "作業の記録", "href": f"/courses/{course.id}/activity"},
                "learner": learner,
                "unit_groups": _unit_groups(problems.values(), course_tasks),
                "configured": root is not None,
                "session_count": len(sessions),
            },
        )

    @router.get(
        "/courses/{course_id}/activity/{learner_id}/{session_id}", response_class=HTMLResponse
    )
    def session_replay(
        request: Request, course_id: str, learner_id: str, session_id: str, tab: int = 0
    ) -> HTMLResponse:
        """1 回のセッションを時刻順に再生する。`tab` は最初に見せる問題。"""
        me, course = _instructor(request, course_id)
        console = request.app.state.aijudge
        root = activity_root()
        with console.database.unit_of_work() as uow:
            session = uow.ide_activity.get_session(IdeSessionId(session_id))
            if (
                session is None
                or str(session.learner_id) != learner_id
                or session.course_id != course.id
            ):
                raise HTTPException(status_code=404, detail="記録が見つかりません")
            batches = uow.ide_activity.batches(session.id)
            learner = uow.identity.get_user(session.learner_id)
        if root is None:
            raise HTTPException(status_code=503, detail="記録の置き場所が設定されていません")

        files = ActivityFiles(root)
        loaded, unreadable = _read(files, session, batches)
        events = [dict(e, seq=b.seq) for b, batch_events in loaded for e in batch_events]
        # 再生に要る全文: 開いたときの各タブ、読み込んだファイル、束の末尾の指紋。
        wanted: set[str] = set()
        for event in events:
            kind = event.get("type")
            if kind in ("hello", "tabs"):
                wanted.update(h for h in event.get("hashes") or [] if h)
            elif kind == "file_load" and event.get("hash"):
                wanted.add(str(event["hash"]))
        snapshots = {
            name: text
            for name in wanted
            if (text := files.read_snapshot(session, name)) is not None
        }
        tabs = _tab_tasks(console, events)
        integrity = check_session(loaded, lambda name: files.read_snapshot(session, name))
        flags = [
            {"t": flag.t, "label": flag.label, "detail": flag.detail, "tab": flag.tab}
            for flag in _flags(console, events, session)
        ]
        # 提出は「何回目・得点・採用」を添え、確認画面へのリンクを付ける。
        submissions = _submissions(console, course, session.learner_id)
        submitted = {
            str(e["submission_id"]): {
                key: value
                for key, value in submissions[str(e["submission_id"])].items()
                if key in ("attempt", "ratio", "adopted", "href")
            }
            for e in events
            if e.get("type") == "submit" and str(e.get("submission_id")) in submissions
        }
        # 試験中の画面の静止画（ADR 0027）。本体は 1 枚ずつ別の経路で配る。
        prefix = root_prefix()
        stills = [
            {
                "t": still.t,
                "kind": still.kind,
                # **経路は短く**。要求のパスはログの文脈に載り、128 文字を超えると
                # 要求ごと落ちる（コースと学習者を入れると 177 文字になった）。
                "url": f"{prefix}/activity/stills/{session.id}/{still.name}",
            }
            for still in files.stills(session)
        ]
        _audit(
            request,
            me,
            str(course.id),
            f"{course.id}:{learner_id}",
            "再生",
            # 静止画を見せたときは枚数も残す（撮らない課題では今までと同じ行）。
            {"session_id": str(session.id)} | ({"stills": len(stills)} if stills else {}),
        )
        return templates.TemplateResponse(
            request,
            "activity_session.html",
            {
                "me": me,
                "course": course,
                "section": {"label": "作業の記録", "href": f"/courses/{course.id}/activity"},
                "learner": learner,
                "session": session,
                "integrity": integrity,
                "unreadable": unreadable,
                "flag_count": len(flags),
                # **`<` をすべて逃がす**（`\\u003c`、JSON としてはそのまま読める）。
                # 学習者のコードに `</script>` があると埋め込みから抜け出せ、
                # `<!--` や `<script` でも HTML の読み取りが崩れる。教員の画面で、
                # 教員の権限で動くスクリプトを差し込ませない。
                "replay_json": json.dumps(
                    {
                        "events": events,
                        "snapshots": snapshots,
                        "titles": [title for _task_id, title in tabs],
                        "flags": flags,
                        "submissions": submitted,
                        "stills": stills,
                        "tab": tab,
                    },
                    ensure_ascii=False,
                    default=str,
                ).replace("<", "\\u003c"),
            },
        )

    @router.get("/activity/stills/{session_id}/{name}")
    def session_still(request: Request, session_id: str, name: str) -> Response:
        """静止画を 1 枚配る（ADR 0027 §4）。**そのコースの担当教員だけ**（TA には開けない）。

        コースはセッションから引く（経路を短く保つため）。閲覧の監査は再生の画面を
        開いたときに残す（1 枚ごとに残すと、1 回の閲覧で数百行になる）。
        """
        console = request.app.state.aijudge
        root = activity_root()
        with console.database.unit_of_work() as uow:
            session = uow.ide_activity.get_session(IdeSessionId(session_id))
        if root is None or session is None:
            raise HTTPException(status_code=404, detail="画像が見つかりません")
        _instructor(request, str(session.course_id))
        payload = ActivityFiles(root).read_still(session, name)
        if payload is None:
            raise HTTPException(status_code=404, detail="画像が見つかりません")
        return Response(
            content=payload,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    return router
