"""確認後に返す回では、学習者ごとに最終の提出だけを評価する（ADR 0035）。

確認後に返す回（`Task.results_after_review`・ADR 0033）はレポートのための設定で、
レポートは最後に出したものを評価する。出し直す前の提出まで教員の確認に並べると、
読む手間が無駄になるうえ、同じ学習者に違う評価が返りうる。

「最終」の規則は `aijudge_core.final_submission_ids` の 1 か所にあり、ここは
課題 1 つぶんの最終の提出を引いて、確定処理・教員の画面が同じ判定を使えるように
するだけである。ほかの回はこれまでどおり全部の提出を評価する。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from aijudge_authoring import TaskRepository
from aijudge_core import Task
from aijudge_core.ids import SubmissionId
from aijudge_submission import SubmissionRepository


class _Reads(Protocol):
    @property
    def tasks(self) -> TaskRepository: ...

    @property
    def submissions(self) -> SubmissionRepository: ...


@dataclass(frozen=True)
class EvaluatedSubmissions:
    """課題 1 つで、評価する提出。`finals` が None なら全部を評価する。"""

    finals: frozenset[SubmissionId] | None = None

    def includes(self, submission_id: SubmissionId) -> bool:
        """この提出を評価するか。偽なら、後に出し直された（評価しない）提出。"""
        return self.finals is None or submission_id in self.finals


EVERY_SUBMISSION = EvaluatedSubmissions()


def evaluated_submissions(uow: _Reads, task: Task | None) -> EvaluatedSubmissions:
    """この課題で評価する提出。確認後に返す回だけ、学習者ごとの最終の提出に絞る。"""
    if task is None or not task.results_after_review:
        return EVERY_SUBMISSION
    versions = [version.id for version in uow.tasks.list_versions(task.id)]
    return EvaluatedSubmissions(finals=uow.submissions.final_for_task(versions))


__all__ = ["EVERY_SUBMISSION", "EvaluatedSubmissions", "evaluated_submissions"]
