"""確認画面の合計点と、確定の根拠の書式（2026-12-11）。

以前の確認画面は `run.score_ratio`（減点前の AI の評価）を割合で 1 つ出すだけで、
教員が段階を直したあとの合計も、配点に直した点も分からなかった。確定の根拠は
「観点: 段階 ── 記述」を改行でつないだだけで、学習者の画面では 1 段落につながり、
その提出について何を見たかも書かれていなかった。固定したいのは次のこと。

合計を並べる     AI の採点・確定済みの成績・選んでいる段階での合計を出す
配点で書く       配点のある課題は点数で、無い課題は割合だけ（既定の 100 を点にしない）
塊で書く         根拠は観点ごとの塊で、塊の間を空ける
所見を添える     機械と同じ段階の観点にだけ、機械の学習者向けの説明を添える
改行を保つ       学習者の画面で根拠の改行が消えない
"""

from __future__ import annotations

from pathlib import Path

from test_console import World, _agree_form, _instructor_and_submission
from test_console import world as world  # フィクスチャを借りる

from aijudge_core import RubricCriterion, RubricLevel, final_score
from aijudge_core.ids import CriterionId, TaskVersionId
from aijudge_course_admin.rubric_text import (
    LEAD,
    criterion_block,
    machine_notes,
    rubric_justification,
)

ROOT = Path(__file__).resolve().parents[3]

ORIGINALITY = RubricCriterion(
    id=CriterionId("crt_" + "7" * 32),
    code="originality",
    title="独自性",
    description="自分で決めた条件か",
    weight=0.35,
    levels=(
        RubricLevel(level=0, label="0", descriptor="スライドの手順のまま", score_ratio=0.0),
        RubricLevel(level=1, label="1", descriptor="要因を 1 つ足した", score_ratio=0.5),
        RubricLevel(level=2, label="2", descriptor="目的から条件を立てた", score_ratio=1.0),
    ),
)
FORMAT = RubricCriterion(
    id=CriterionId("crt_" + "8" * 32),
    code="format",
    title="体裁",
    description="必要な項目があるか",
    weight=0.65,
    levels=(
        RubricLevel(level=0, label="不足", descriptor="項目が欠けている", score_ratio=0.0),
        RubricLevel(level=1, label="揃う", descriptor="全項目がある", score_ratio=1.0),
    ),
)


# -- 根拠の書式（純粋な関数） ------------------------------------------------


def test_each_criterion_is_a_block_with_points_when_the_task_has_points() -> None:
    text = rubric_justification(
        [ORIGINALITY, FORMAT],
        {ORIGINALITY.id: 1, FORMAT.id: 1},
        max_score=20,
    )

    assert text == (
        f"{LEAD}\n\n"
        "■ 独自性: 1（3.5 / 7 点）\n　要因を 1 つ足した\n\n"
        "■ 体裁: 揃う（13 / 13 点）\n　全項目がある"
    )


def test_a_task_without_points_writes_percentages() -> None:
    block = criterion_block(ORIGINALITY, ORIGINALITY.levels[1])

    assert block == "■ 独自性: 1（50%）\n　要因を 1 つ足した"


def test_the_machine_note_follows_only_an_unchanged_level() -> None:
    machine = {
        ORIGINALITY.id: (1, "listen の引数を変えて比べている。"),
        FORMAT.id: (1, "項目は揃っている。"),
    }
    # 教員は独自性を 2 に上げ、体裁は機械のまま。
    chosen = {ORIGINALITY.id: 2, FORMAT.id: 1}

    notes = machine_notes(machine, chosen)
    text = rubric_justification([ORIGINALITY, FORMAT], chosen, notes=notes)

    assert notes == {FORMAT.id: "項目は揃っている。"}
    # 退けた判定の説明は、教員の根拠として学習者に届かない。
    assert "listen の引数" not in text
    assert "■ 体裁: 揃う（100%）\n　全項目がある\n　項目は揃っている。" in text


# -- 確認画面 ----------------------------------------------------------------


def _reveal(world: World) -> tuple[str, object]:
    _, accepted = _instructor_and_submission(world)
    world.worker.run_until_empty()
    sid = accepted.submission.id
    return world.client.get(f"/review/{sid}/reveal").text, sid


def _run(world: World, sid):
    with world.database.unit_of_work() as uow:
        run = uow.runs.latest_for(sid)
        review = uow.reviews.find_review_for_run(run.id)
    return run, review


def test_the_reveal_page_shows_the_ai_total_and_a_live_total(world: World) -> None:
    body, sid = _reveal(world)
    run, _ = _run(world, sid)
    ai = final_score(run, world.task_version, None)

    assert "AI の採点" in body
    assert f"{ai.final * 100:.1f}%" in body
    assert "選んでいる段階での合計" in body
    # 段階を選び直したときに画面が使う材料。
    assert "data-live-total" in body
    assert "data-weight=" in body
    assert "data-rubric-block=" in body
    # 配点を書いていない課題では、既定の 100 を点として見せない。
    assert "/ 100 点" not in body
    assert "確定済みの成績" not in body


def test_points_are_shown_when_the_task_declares_them(world: World) -> None:
    # 配点を書いた版を足し、その版に提出させる。
    version = world.task_version
    prefix = str(version.id).split("_")[0]
    declared = version.model_copy(
        update={
            "id": TaskVersionId(f"{prefix}_" + "9" * 32),
            "version": version.version + 1,
            "max_score": 20.0,
            "points_declared": True,
        }
    )
    with world.database.unit_of_work() as uow:
        uow.tasks.save_version(declared)
        uow.commit()
    world.task_version = declared

    body, _sid = _reveal(world)

    assert "/ 20 点" in body
    assert 'data-max-score="20.0"' in body
    # 根拠の初期値も観点ごとの点で書く。
    assert " 点）" in body


def test_the_confirmed_total_appears_after_finalizing(world: World) -> None:
    _body, sid = _reveal(world)
    run, _ = _run(world, sid)
    machine = {score.criterion_id: score.level for score in run.criterion_scores}

    response = world.client.post(f"/review/{sid}/finalize", data=_agree_form(world, machine))
    assert response.status_code in (200, 303)

    body = world.client.get(f"/review/{sid}/reveal").text
    run, review = _run(world, sid)
    confirmed = final_score(run, world.task_version, review)

    assert "確定済みの成績" in body
    assert f"{confirmed.final * 100:.1f}%" in body


def test_the_default_justification_is_written_in_blocks(world: World) -> None:
    body, _sid = _reveal(world)

    assert LEAD in body
    assert "■ " in body


# -- 学習者の画面 ------------------------------------------------------------


def test_the_learner_page_keeps_the_line_breaks_of_the_justification() -> None:
    template = (
        ROOT / "apps/studentweb/src/aijudge_studentweb/templates/submission.html"
    ).read_text()
    css = (ROOT / "packages/webui/src/aijudge_webui/assets/learner.css").read_text()

    assert 'class="card review-comment">{{ view.review_comment }}' in template
    assert ".review-comment{white-space:pre-line}" in css
