"""2026 年度 テーマ B（新しいプロトコルの設計と実装）のルーブリック。

教員が重視するのは**設計したプロトコルの独自性**と**考察の妥当性・深さ**である。
20 点のうち 12 点をこの 3 観点に置く。

    体裁 2 / 仕様の明確さ 3 / 実装と試験 3 / 独自性 5 / 考察の妥当性 3 / 考察の深さ 4 = 20 点

段階＝点。+α は自動では付けず、独自性が最上段のものを教員が見て決める。

**独自性の目盛りは「目的から設計が導かれているか」に置く。** 課題文は、
スライドの MEMO プロトコルを写したり手直ししたりしないこと、既存のプロトコル
（HTTP など）を実装しないことを求めている。目的が珍しいことよりも、目的に
合わせた設計上の判断（メッセージの区切り・状態・同時接続・エラーの決め方）が
自分のものかを見る。
"""

from __future__ import annotations

import rubric_2026_common as common

DATASET = "2026B"
SOURCE = str(common.HERE / f"data-{DATASET}" / "source")
HUMAN_CSV = str(common.HERE / f"data-{DATASET}" / "runs" / "opus.json")
SUBJECT = "ネットワーク及び演習 2026 年度・レポート課題テーマ B（新しいプロトコルの設計と実装）"
HUMAN_LABEL = common.HUMAN_LABEL
HUMAN_IS_INSTRUCTOR = common.HUMAN_IS_INSTRUCTOR
HUMAN_NOTE = common.HUMAN_NOTE
DESCRIPTOR_SOURCE = common.DESCRIPTOR_SOURCE
STUDENT_RE = common.STUDENT_RE

POINTS = {
    "format": 2,
    "spec": 3,
    "implementation": 3,
    "originality": 5,
    "discussion_validity": 3,
    "discussion_depth": 4,
}
TOTAL_POINTS = sum(POINTS.values())
MAX_LEVEL = dict(POINTS)
TOTAL_WEIGHT = {code: 1 for code in POINTS}
TOTAL_MAX = TOTAL_POINTS
HUMAN_COLUMN = {code: code for code in POINTS}

STATEMENT = common.statement(DATASET)


def _weight(code: str) -> float:
    return POINTS[code] / TOTAL_POINTS


CRITERIA = [
    {
        "code": "format",
        "title": "レポートとしての体裁（2 点）",
        "description": (
            "含むべき 6 項目（タイトル・目的・仕様・実装・結果・考察）と、口頭試問に対応できる"
            "曜日・講時の候補（3 つ以上）が書かれているか。項目ごとに有無を数える。"
            "内容の良し悪しは他の観点で見る。"
        ),
        "weight": _weight("format"),
        "evaluator": "checklist_ai_judge",
        "levels": common.FORMAT_LEVELS,
    },
    {
        "code": "spec",
        "title": "仕様の明確さ（3 点）",
        "description": (
            "メッセージの一覧（形式・区切り・文字コード）、やり取りの順序の図、エラーの決め方と"
            "そう決めた理由が書かれ、別の人がこの仕様だけでクライアントかサーバを実装できるか。"
        ),
        "weight": _weight("spec"),
        "evaluator": "rubric_ai_judge",
        "levels": common.levels(
            [
                (0, "無い", "仕様が書かれていない、またはコードの説明だけで仕様になっていない"),
                (
                    1,
                    "不足",
                    "メッセージは挙げているが、形式・区切り・順序・エラーのうち複数が欠けている",
                ),
                (
                    2,
                    "おおむね実装できる",
                    "メッセージの形式と順序は分かるが、エラーの扱いかその理由、区切りの決め方の"
                    "どれかが曖昧",
                ),
                (
                    3,
                    "実装できる",
                    "メッセージの形式・区切り・順序の図・エラーの扱いと理由がそろい、この仕様"
                    "だけで別の人が実装できる",
                ),
            ]
        ),
    },
    {
        "code": "implementation",
        "title": "実装と試験（3 点）",
        "description": (
            "クライアントとサーバが Python のソケットで仕様どおりに実装され、実行例が"
            "示されているか。正しくない使い方（誤ったコマンド・形式）や、途中で切れた接続"
            "なども試し、その結果を示しているか。"
        ),
        "weight": _weight("implementation"),
        "evaluator": "rubric_ai_judge",
        "levels": common.levels(
            [
                (0, "無い", "コードか実行例が無い"),
                (1, "正常系だけ", "コードと正しい使い方の実行例だけで、異常系を試していない"),
                (
                    2,
                    "異常系も一部",
                    "誤ったコマンドか切断のどちらかを試しているが、試した結果と仕様の対応が弱い",
                ),
                (
                    3,
                    "仕様どおりを確認",
                    "正常系に加え、誤った入力と途中の切断を試し、仕様で決めたとおりに振る舞うこと"
                    "（または違ったこと）を示している",
                ),
            ]
        ),
    },
    {
        "code": "originality",
        "title": "プロトコル設計の独自性（5 点）",
        "description": (
            "目的から自分で考えたプロトコルか。スライドの MEMO プロトコルや既存のプロトコル"
            "（HTTP・エコー・単純なチャットなど）の写しや手直しは低い。目的が珍しいことより、"
            "目的に合わせた設計上の判断（メッセージの区切り・状態の持ち方・同時接続・"
            "順序・エラーの決め方）が自分のもので、その理由が書かれているかで判断する。"
        ),
        "weight": _weight("originality"),
        "evaluator": "rubric_ai_judge",
        "levels": common.levels(
            [
                (0, "無い", "プロトコルを設計していない、または既存のプロトコルや MEMO の写し"),
                (
                    1,
                    "手直し",
                    "MEMO や講義の例・エコー・単純なチャットを少し変えた程度で、目的から"
                    "導いた設計が無い",
                ),
                (
                    2,
                    "目的はある",
                    "自分の目的はあるが、設計は 1 往復の要求・応答の並びで、目的に特有の判断"
                    "（状態・区切り・エラー）がほとんど無い",
                ),
                (
                    3,
                    "目的に合わせた",
                    "目的に合わせて、状態の遷移・複数の手順・独自のエラーなどを設計しており、"
                    "目的と設計がつながっている",
                ),
                (
                    4,
                    "判断に理由",
                    "目的から導いた設計上の判断（区切り方・状態の持ち方・同時接続・再送や順序など）"
                    "が複数あり、それぞれに理由と代わりの案との比較がある",
                ),
                (
                    5,
                    "独自の問題を解く",
                    "既存のプロトコルでは扱いにくい独自の問題を立て、それを解くための設計を"
                    "理由つきで組み立てており、他の受講者と明らかに違う",
                ),
            ]
        ),
    },
    {
        "code": "discussion_validity",
        "title": "考察の妥当性（3 点）",
        "description": (
            "考察の主張（仕様の限界・できないこと・直し方）が、自分の実装と試した結果に"
            "基づいているか。TCP・ソケットについての説明が技術的に正しいか（例: send と recv の"
            "区切りは保証されない）。試していないことを断定していないか。感想は考察に数えない。"
        ),
        "weight": _weight("discussion_validity"),
        "evaluator": "rubric_ai_judge",
        "levels": common.DISCUSSION_VALIDITY_LEVELS,
    },
    {
        "code": "discussion_depth",
        "title": "考察の深さ（4 点）",
        "description": (
            "仕様の限界（何ができないか）を、どこまで仕組みに踏み込んで説明しているか"
            "（例: メッセージの区切り、同時接続、途中の切断、不正な入力、文字コード、"
            "安全性）。どう直せるかを、直したときの代償も含めて理由つきで示しているか。"
            "限界を確かめる試験を行ったか、具体的に設計しているか。"
        ),
        "weight": _weight("discussion_depth"),
        "evaluator": "rubric_ai_judge",
        "levels": common.DISCUSSION_DEPTH_LEVELS,
    },
]

EVALUATOR_OPTIONS = {
    "checklist_ai_judge": {
        "items": {
            "タイトル": ["タイトル", "表題", "題目"],
            "目的": ["目的", "背景と目的", "はじめに"],
            "仕様": ["仕様", "プロトコル仕様", "設計"],
            "実装": ["実装", "プログラム", "ソースコード"],
            "結果": ["結果", "実行結果", "動作確認", "実行例"],
            "考察": ["考察", "まとめと考察", "議論"],
            common.ORAL[0]: common.ORAL[1],
        },
    },
}

load_human = common.load_human
