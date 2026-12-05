"""重さが名指すホスト（`JudgeModel.base_url`・2026-12-05）の、採点（S5）の側。

学内かどうかを決めるのは S6 の規則（`is_local_url`）で、採点は S6 を import しない
（ADR 0001）。ここで確かめるのは、形の検査と、評価器への受け渡しと、出所の記録（P8）。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from test_human_scored_criteria import CORRECTNESS, DIAGRAM, _criterion
from test_judge_model_per_criterion import _heavy, _profile, _run

from aijudge_grading import JudgeModel

HOST = "http://llm.example.ac.jp:11434"


@pytest.mark.parametrize(
    "url",
    ["llm.example.ac.jp:11434", "ftp://llm.example.ac.jp", "http://", "/api/chat"],
)
def test_a_base_url_must_be_an_http_url_naming_a_host(url: str) -> None:
    with pytest.raises(ValidationError):
        JudgeModel(model="large-model", base_url=url)


def test_a_base_url_is_optional_and_kept_as_written() -> None:
    assert JudgeModel(model="large-model").base_url is None
    assert JudgeModel(model="large-model", base_url=HOST).base_url == HOST


def test_a_profile_reads_a_judge_model_with_a_host() -> None:
    profile = _profile(judge_models={"large": {"model": "large-model", "base_url": HOST}})
    judge_model = profile.judge_model_for("large")
    assert judge_model is not None and judge_model.base_url == HOST


def test_the_evaluator_is_told_the_host_and_the_run_records_it() -> None:
    large = JudgeModel(model="large-model", fallback_model="small-model", base_url=HOST)
    ai, run = _run(
        _profile(judge_models={"large": large}),
        _criterion(CORRECTNESS, "answer", 0.5, None),
        _heavy(_criterion(DIAGRAM, "comments", 0.5, None)),
    )
    by_code = {request.criterion.code: request for request in ai.requests if request.criterion}
    assert by_code["answer"].judge_host() is None
    assert by_code["comments"].judge_host() == HOST
    # どのホストを主系にしたかが出所に残る（P8）
    recorded = run.context.model_params["rubric_ai_judge@large"]["judge_model"]
    assert recorded["base_url"] == HOST
    assert "rubric_ai_judge" not in run.context.model_params or (
        "judge_model" not in run.context.model_params["rubric_ai_judge"]
    )
