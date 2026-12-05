"""2026 年度のレポート課題（テーマ A・B）に共通の部品。

2026 年度の採点表は**教員の実採点ではない**。教員が重視すると決めた観点
（実験・設計の独自性と、考察の妥当性・深さ）でルーブリックを先に書き、
それを Claude Opus に当てた採点を**仮の正解**として、ローカルモデルと
決定的評価器を測る。したがって以下の数字は精度ではなく **Opus との一致度**で、
設計方針 §9.2 Phase 3 の判定（教員の `BlindMark` との QWK）には使えない。

提出物・本文・採点結果は repository に置かない（`data-2026A/`・`data-2026B/` は
.gitignore 済み）。課題文も同じ場所に置く（`statement.md`）。
"""

from __future__ import annotations

import math
from pathlib import Path

HERE = Path(__file__).parent

# 学籍番号の形（運用機から書き出したファイル名は `<学籍番号>.pdf`）。
STUDENT_RE = r"^([YyTt]\d{6})"

HUMAN_LABEL = "Opus"
HUMAN_IS_INSTRUCTOR = False
DESCRIPTOR_SOURCE = (
    "教員が重視する観点（独自性・考察の妥当性と深さ）から書いた 2026 年度のルーブリック"
)
HUMAN_NOTE = (
    "**照合先は Claude Opus の採点（2 回の独立採点の一致したもの）である**（教員の正解では"
    "ない）。以下は採点者間の一致度で、§9.2 Phase 3 の判定には使えない。"
)


# 配点は基本 15 点＋α 5 点（教員の指示・2026-12-05）。+α は人が採点する観点
# （aijudge の `__human__`）にし、AI は付けない。ここで測るのは基本の 15 点だけ。
TOTAL_BASE = 15
BONUS_POINTS = 5
# 点は 0.5 刻みで、端数は切り捨てる（例: 7 点の観点で段階 3/5 → 4.2 → 4.0）。
POINT_STEP = 0.5


def floor_points(level: int, top: int, points: float) -> float:
    """段階を点にする。段階の割合 × 配点を 0.5 刻みで切り捨てる。"""
    return math.floor(level / top * points / POINT_STEP + 1e-9) * POINT_STEP


def levels(items: list[tuple[int, str, str]], points: float) -> list[dict]:
    """段階の記述に点を付ける。score_ratio は切り捨てた点 / 配点。"""
    top = max(level for level, _, _ in items)
    return [
        {
            "level": level,
            "label": label,
            "descriptor": descriptor,
            "score_ratio": floor_points(level, top, points) / points,
        }
        for level, label, descriptor in items
    ]


def points_of(criteria: list[dict], points: dict[str, float], code: str, level: float) -> float:
    """観点の段階から点を出す。段階が x.5（2 回の採点の平均）なら両隣の点の平均。"""
    spec = next(c for c in criteria if c["code"] == code)
    ratio = {lv["level"]: lv["score_ratio"] for lv in spec["levels"]}
    lo, hi = math.floor(level), math.ceil(level)
    return (ratio[lo] + ratio[hi]) / 2 * points[code]


def statement(dataset: str) -> str:
    """課題文。**推測して書かない**ので、置かれていなければ止める。"""
    path = HERE / f"data-{dataset}" / "statement.md"
    if not path.exists():  # pragma: no cover - 準備漏れ
        raise SystemExit(f"{path} がありません（課題文を置いてください）")
    return path.read_text(encoding="utf-8")


def load_human(path: Path) -> dict[str, dict[str, int]]:
    """仮の正解（runs/*.json の形）を {学籍番号: {観点: 段階}} に読む。"""
    import json

    if not Path(path).exists():
        return {}
    out = {}
    for row in json.loads(Path(path).read_text(encoding="utf-8")):
        scores = {code: item["level"] for code, item in row["scores"].items()}
        if scores:
            out[row["login"]] = scores
    return out


# 体裁は 7 項目（6 項目＋口頭試問の候補）の有無を数え、2 点にする。
# **点は小さくする** ── 書いてあるかどうかは教員の重視する点ではない。
# checklist_ai_judge の `level_for` は切り捨てなので、7 項目・3 段では
# 0〜3 → 0、4〜6 → 1、7 → 2 になる。
def format_levels(points: float) -> list[dict]:
    return levels(
        [
            (0, "不足", "含むべき 7 項目のうち 3 項目以下しか書かれていない"),
            (1, "一部", "含むべき 7 項目のうち 4〜6 項目が書かれている"),
            (2, "揃う", "含むべき 7 項目がすべて書かれている"),
        ],
        points,
    )


ORAL = (
    "口頭試問の候補",
    ["口頭試問", "対応可能な日時", "候補"],
)


# 考察の 2 観点はテーマ A・B で同じ形にし、何を根拠にするかだけを変える。
def discussion_validity_levels(points: float) -> list[dict]:
    return levels(
        [
            (0, "無い", "考察が無い、または感想・一般論だけで、自分の結果に触れていない"),
            (
                1,
                "根拠が弱い",
                "自分の結果に触れているが、結果から言えないことを断定している、"
                "結果と食い違う説明がある、または技術的な誤りがある",
            ),
            (
                2,
                "おおむね妥当",
                "主張が自分の結果（数値・実行例）に基づき、大きな誤りは無い。"
                "ただし結果から言えることと言えないことの区別は弱い",
            ),
            (
                3,
                "妥当",
                "主張が自分の結果に基づき、技術的に正しい。結果から言えないこと"
                "（測定の限界・別の原因の可能性）を自分で区別して書いている",
            ),
        ],
        points,
    )


def discussion_depth_levels(points: float) -> list[dict]:
    return levels(
        [
            (0, "無い", "考察が無い、または結果を言い直しているだけ"),
            (
                1,
                "表面的",
                "「速くなった」「エラーが出た」など現象を述べるだけで、理由に踏み込まない",
            ),
            (
                2,
                "理由を述べる",
                "現象の理由を 1 つ挙げているが、講義の説明をなぞる程度で、自分の結果の細部"
                "（どの条件で・どれだけ変わったか）との対応は弱い",
            ),
            (
                3,
                "仕組みで説明",
                "自分の結果の細部を、仕組み（TCP の接続・キュー・スレッド・バッファ・"
                "メッセージの区切りなど）で説明し、複数の要因を比べている",
            ),
            (
                4,
                "検証まで",
                "仕組みによる説明に加え、説明を確かめる追加の実験・試験を行ったか具体的に設計し、"
                "限界と改善の方向を理由つきで示している",
            ),
        ],
        points,
    )
