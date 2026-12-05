"""学習者向けの短い説明を書かせる設定（`learner_feedback`・ADR 0035）。

固定したいのは 3 つ。

- **設定しなければ何も変わらない。** プロンプトの版・文面・スキーマ・出力の上限・
  保存する説明が今までと同じ（P8 ── 他の科目の採点を動かさない）
- 設定すれば、教員向けの詳しい説明と学習者向けの短い説明を**同じ応答で**書かせ、両方を残す
- 自己一貫性で残した段階と、学習者向けの説明が同じ標本から来る
"""

from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import ValidationError
from test_source_selection import _request

from aijudge_core import ArtifactKind
from aijudge_eval_rubric_ai_judge import (
    LEARNER_FEEDBACK_MAX_CHARS,
    PROMPT,
    PROMPT_WITH_LEARNER_FEEDBACK,
    EvidenceSpan,
    LearnerVerdict,
    RubricAiJudge,
    Verdict,
    learner_feedback_enabled,
)
from aijudge_llm_gateway import LlmGateway, ScriptedProvider

SUBMISSION = "1. 目的\n2. 考察: 測定条件の限界を述べた。\n".encode()

#: 版 5 の文面のハッシュ。**変わったら版を上げること**（P8）。この機能は版 5 を
#: 動かさずに変種を足すもので、ここが変わるなら既存の科目の採点が動いている。
PROMPT_V5_SHA256 = "7ae883b86caa648cd644482e7c2669e435cb8fe0fb36e3281bb9160d256e13e0"


def _verdict(level: int = 3, rationale: str = "1 つ上の段階は無い。") -> str:
    return Verdict(
        observation="考察の節で測定条件の限界を述べている。",
        level=level,
        evidence=[EvidenceSpan(start_line=2, end_line=2, quote="2. 考察")],
        rationale=rationale,
    ).model_dump_json()


def _learner_verdict(level: int = 3, tag: str = "") -> str:
    return LearnerVerdict(
        observation="考察の節で測定条件の限界を述べている。",
        level=level,
        evidence=[EvidenceSpan(start_line=2, end_line=2, quote="2. 考察")],
        rationale=f"教員向け{tag}: L2 で限界を述べているので達成。未達ではない。",
        learner_feedback=f"学習者向け{tag}: 限界まで書けています。次は原因も考えましょう。",
    ).model_dump_json()


def _judge(responses: list[str], *, samples: int = 1, **options: object):
    provider = ScriptedProvider(responses)
    request = _request(ArtifactKind.CODE, SUBMISSION).model_copy(update={"options": options})
    outcome = RubricAiJudge(LlmGateway(provider), model="stub", samples=samples).evaluate(request)
    return provider, outcome


def test_the_version_5_prompt_is_unchanged() -> None:
    assert PROMPT.id == "rubric_criterion_judge_ja@5"
    digest = hashlib.sha256(f"{PROMPT.system}\x00{PROMPT.template}".encode()).hexdigest()
    assert digest == PROMPT_V5_SHA256


@pytest.mark.parametrize("options", [{}, {"learner_feedback": False}, {"learner_feedback": "no"}])
def test_without_the_option_nothing_changes(options: dict[str, object]) -> None:
    provider, outcome = _judge([_verdict()], **options)
    (call,) = provider.calls
    assert outcome.prompt_id == "rubric_criterion_judge_ja@5"
    assert call.max_tokens == 1200
    assert call.json_schema == Verdict.model_json_schema()
    assert "learner_feedback" not in call.messages[-1].content
    (score,) = outcome.scores
    assert score.rationale == "考察の節で測定条件の限界を述べている。 — 1 つ上の段階は無い。"
    assert score.learner_rationale is None


@pytest.mark.parametrize("value", [True, "true", "on", "1"])
def test_the_option_accepts_yaml_and_form_values(value: object) -> None:
    assert learner_feedback_enabled({"learner_feedback": value})


@pytest.mark.parametrize("value", [None, 0, 1, "maybe", ""])
def test_an_unclear_value_keeps_the_option_off(value: object) -> None:
    assert not learner_feedback_enabled({"learner_feedback": value})


def test_with_the_option_both_explanations_are_kept() -> None:
    provider, outcome = _judge([_learner_verdict()], learner_feedback=True)
    (call,) = provider.calls
    assert outcome.prompt_id == "rubric_criterion_judge_ja@5-learner"
    assert outcome.prompt_id == PROMPT_WITH_LEARNER_FEEDBACK.id
    # 学習者向けの欄のぶん上限を上げる（切れると観点が未採点になる）
    assert call.max_tokens > 1200
    assert "learner_feedback" in call.json_schema["required"]
    assert "learner_feedback" in call.messages[-1].content
    (score,) = outcome.scores
    assert score.rationale.startswith("考察の節で測定条件の限界を述べている。 — 教員向け")
    assert score.learner_rationale == ("学習者向け: 限界まで書けています。次は原因も考えましょう。")


def test_the_variant_only_changes_the_rationale_rules_and_the_output_shape() -> None:
    """段階の選び方は動かさない ── 版 5 の行は全部残っている。"""
    variant = PROMPT_WITH_LEARNER_FEEDBACK.template.splitlines()
    removed = [line for line in PROMPT.template.splitlines() if line not in variant]
    assert removed == ['  "rationale": "1 つ上にしなかった理由を含む日本語の説明"}}']
    assert PROMPT_WITH_LEARNER_FEEDBACK.system == PROMPT.system


def test_a_long_learner_text_is_rejected_by_the_schema() -> None:
    data = json.loads(_learner_verdict())
    data["learner_feedback"] = "あ" * (LEARNER_FEEDBACK_MAX_CHARS + 1)
    with pytest.raises(ValidationError):
        LearnerVerdict.model_validate(data)


def test_a_missing_learner_text_is_asked_for_again() -> None:
    """必須の欄。書かなかった応答は Gateway が誤りを添えて書き直させる。"""
    provider, outcome = _judge([_verdict(), _learner_verdict()], learner_feedback=True)
    assert len(provider.calls) == 2
    (score,) = outcome.scores
    assert score.learner_rationale is not None


def test_the_learner_text_comes_from_the_sample_whose_level_is_kept() -> None:
    """自己一貫性で残した判定と、学習者向けの説明が食い違わない。"""
    _provider, outcome = _judge(
        [
            _learner_verdict(level=0, tag="A"),
            _learner_verdict(level=3, tag="B"),
            _learner_verdict(level=3, tag="C"),
        ],
        samples=3,
        learner_feedback=True,
    )
    (score,) = outcome.scores
    assert score.level == 3
    assert "教員向けB" in score.rationale
    assert score.learner_rationale is not None
    assert score.learner_rationale.startswith("学習者向けB")
