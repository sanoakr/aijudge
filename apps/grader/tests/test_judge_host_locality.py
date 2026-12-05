"""重さが名指したホスト（`JudgeModel.base_url`）は、プロファイルを読んだ時点で断る（P7）。

ゲートウェイも送る前に断るが、そこで断るとその重さの観点だけが採点のたびに
評価器の失敗になり、決定的評価は通るので気づきにくい。科目ごと止める。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aijudge_grader import GradingWorker
from aijudge_grader.worker import PermanentGradingError
from aijudge_grading import EvaluatorRegistry
from aijudge_llm_gateway.locality import ENV_LOCAL_DOMAINS
from aijudge_persistence import Database
from aijudge_submission import FilesystemArtifactStore

NAME = "host_subject"


def _worker(tmp_path: Path, base_url: str) -> GradingWorker:
    (tmp_path / f"{NAME}.yaml").write_text(
        f"name: {NAME}\n"
        "judge_models:\n"
        "  large:\n"
        "    model: large-model\n"
        f"    base_url: {base_url}\n",
        encoding="utf-8",
    )
    return GradingWorker(
        Database.connect("sqlite+pysqlite:///:memory:", create=True),
        FilesystemArtifactStore(tmp_path / "artifacts"),
        profiles_dir=tmp_path,
        registry=EvaluatorRegistry(),
    )


def test_a_host_outside_the_permitted_domains_stops_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_LOCAL_DOMAINS, raising=False)
    worker = _worker(tmp_path, "http://llm.example.com:11434")
    with pytest.raises(PermanentGradingError, match="not a permitted local host"):
        worker._profile(NAME)


@pytest.mark.parametrize(
    ("base_url", "domains"),
    [
        ("http://llm.example.ac.jp:11434", "example.ac.jp"),
        ("http://127.0.0.1:11434", ""),
        ("http://10.0.0.5:11434", ""),
    ],
)
def test_a_permitted_host_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_url: str, domains: str
) -> None:
    monkeypatch.setenv(ENV_LOCAL_DOMAINS, domains)
    profile = _worker(tmp_path, base_url)._profile(NAME)
    judge_model = profile.judge_model_for("large")
    assert judge_model is not None and judge_model.base_url == base_url
