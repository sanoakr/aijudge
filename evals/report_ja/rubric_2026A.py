"""2026 年度 テーマ A（hey による HTTP サーバの測定実験）のルーブリック。

教員が重視するのは**実験内容の独自性**と**考察の妥当性・深さ**である。
基本 15 点のうち 12 点をこの 3 観点に置く（教員の指示・2026-12-05）。

    体裁 1 / 条件と方法 1 / 結果の提示 1 / 独自性 7 / 考察の妥当性 2 / 考察の深さ 3 = 15 点
    ＋α 5 点（教員が確認のときに付ける。AI は付けない）

段階は観点ごとの目盛りで、点は「段階の割合 × 配点」を 0.5 刻みで切り捨てる。

**独自性の目盛りは、スライドが示したものを基準に置く。** スライドの手順そのもの
（逐次サーバとスレッドサーバの比較、-n・-c の組み合わせ）は独自性に数えない。
アイデアとして挙げただけの要因（listen の引数、ファイルサイズ、ネットワークの
距離、recv のバッファ）を取り入れたものから認め、スライドの外へ踏み出すほど高い。
"""

from __future__ import annotations

import rubric_2026_common as common

DATASET = "2026A"
SOURCE = str(common.HERE / f"data-{DATASET}" / "source")
HUMAN_CSV = str(common.HERE / f"data-{DATASET}" / "runs" / "opus.json")
SUBJECT = "ネットワーク及び演習 2026 年度・レポート課題テーマ A（hey による HTTP サーバの測定）"
HUMAN_LABEL = common.HUMAN_LABEL
HUMAN_IS_INSTRUCTOR = common.HUMAN_IS_INSTRUCTOR
HUMAN_NOTE = common.HUMAN_NOTE
DESCRIPTOR_SOURCE = common.DESCRIPTOR_SOURCE
STUDENT_RE = common.STUDENT_RE

POINTS = {
    "format": 1,
    "setup": 1,
    "results": 1,
    "originality": 7,
    "discussion_validity": 2,
    "discussion_depth": 3,
}
TOTAL_POINTS = sum(POINTS.values())
assert TOTAL_POINTS == common.TOTAL_BASE
# 段階の上限（点ではない）。点は段階から `common.floor_points` で出す。
MAX_LEVEL = {
    "format": 2,
    "setup": 3,
    "results": 3,
    "originality": 5,
    "discussion_validity": 3,
    "discussion_depth": 4,
}
# rubric.total（段階×重み）用の近似で、切り捨ては入らない。
# 点の比較は common.points_of を使う。
TOTAL_WEIGHT = {code: POINTS[code] / MAX_LEVEL[code] for code in POINTS}
TOTAL_MAX = TOTAL_POINTS
HUMAN_COLUMN = {code: code for code in POINTS}

STATEMENT = common.statement(DATASET)


def _weight(code: str) -> float:
    return POINTS[code] / TOTAL_POINTS


CRITERIA = [
    {
        "code": "format",
        "title": "レポートとしての体裁（1 点）",
        "description": (
            "含むべき 6 項目（タイトル・目的・条件・方法・結果・考察）と、口頭試問に対応できる"
            "曜日・講時の候補（3 つ以上）が書かれているか。項目ごとに有無を数える。"
            "内容の良し悪しは他の観点で見る。"
        ),
        "weight": _weight("format"),
        "evaluator": "checklist_ai_judge",
        "levels": common.format_levels(POINTS["format"]),
    },
    {
        "code": "setup",
        "title": "目的に沿った条件と、再現できる方法（1 点）",
        "description": (
            "目的に沿って、変えるパラメータ（範囲）と固定するパラメータが決められているか。"
            "サーバプログラム・hey のコマンド・測定環境（宛先・PC・回数）が、読んだ人が"
            "再現できるように書かれているか。宛先は許可された相手（自分の PC・自分が管理する"
            "サーバ・whale2）か。"
        ),
        "weight": _weight("setup"),
        "evaluator": "rubric_ai_judge",
        "levels": common.levels(
            [
                (
                    0,
                    "無い",
                    "条件も方法も書かれていない、または許可されていない宛先に負荷をかけている",
                ),
                (1, "不足", "条件か方法の片方が欠けているか、何を変えて何を固定したかが分からない"),
                (
                    2,
                    "おおむね再現できる",
                    "変える・固定するパラメータとコマンドが書かれているが、環境・回数・範囲の"
                    "どれかが曖昧で、そのままでは再現しきれない",
                ),
                (
                    3,
                    "再現できる",
                    "目的と条件が対応し、コマンド・環境・回数・範囲がそろっていて、そのまま"
                    "再現できる",
                ),
            ],
            POINTS["setup"],
        ),
    },
    {
        "code": "results",
        "title": "結果の提示（1 点）",
        "description": (
            "測定結果がグラフ（または表）にまとめられ、本文でそのグラフが説明されているか。"
            "軸・単位・条件の対応が分かるか。複数回の測定やばらつきが扱われているか。"
            "グラフは画像なので本文から見えないことがある ── 図の番号・キャプション・本文の"
            "説明から判断する。"
        ),
        "weight": _weight("results"),
        "evaluator": "rubric_ai_judge",
        "levels": common.levels(
            [
                (0, "無い", "測定値が示されていない"),
                (1, "生の値だけ", "hey の出力や数値はあるが、まとめられておらず説明も無い"),
                (
                    2,
                    "まとめて説明",
                    "グラフか表にまとめ、本文で説明しているが、単位・条件との対応か、"
                    "ばらつき（複数回の測定）の扱いが欠ける",
                ),
                (
                    3,
                    "分かりやすい",
                    "グラフか表が条件と単位に対応し、本文で読み方を説明し、複数回の測定や"
                    "ばらつきも示している",
                ),
            ],
            POINTS["results"],
        ),
    },
    {
        "code": "originality",
        "title": "実験内容の独自性（7 点）",
        "description": (
            "実験の問いと条件を、どれだけ自分で考えて組み立てたか。"
            "**スライドの手順そのもの ── 逐次サーバとスレッドサーバの比較、-n（リクエスト数）と"
            "-c（同時接続数）の変更や組み合わせ ── は、いくら組み合わせても独自性に数えない。**"
            "スライドがアイデアとして挙げただけの要因（listen() の引数、送るファイルのサイズ、"
            "ネットワークの距離、recv() のバッファ）を取り入れて比べたものは独自性として認める。"
            "スライドに無い要因を自分で立てる、1 つだけを変える対照を置いて要因を切り分ける、"
            "など自分で踏み出した度合いで判断する。"
            "条件の数そのものではなく、問いと条件の組み立ての独自さを見る。"
            "測定を軽くするための下準備（print を消すなど、比べる両方に同じように加えた変更）は"
            "要因に数えない。"
        ),
        "weight": _weight("originality"),
        "evaluator": "rubric_ai_judge",
        "levels": common.levels(
            [
                (
                    0,
                    "スライドどおり",
                    "測定をしていない、またはスライドの手順そのもの（逐次サーバとスレッドサーバの"
                    "比較、-n・-c の変更や組み合わせ）だけで、ほかの要因を比べていない",
                ),
                (
                    1,
                    "アイデアを 1 つ",
                    "スライドがアイデアとして挙げた要因（listen() の引数、ファイルサイズ、"
                    "ネットワークの距離、recv() のバッファ）のうち 1 つを取り入れ、"
                    "少数の値で比べている",
                ),
                (
                    2,
                    "アイデアを広げた",
                    "アイデアの要因 1 つを範囲や刻みを広げて系統的に測るか、2 つ以上を自分の問いに"
                    "沿って組み合わせ、問いに答える条件を自分で組み立てている",
                ),
                (
                    3,
                    "自分の要因",
                    "スライドに無い要因（接続の再利用、サーバの処理内容、サーバの改造を比べる、"
                    "OS や機材・回線の違いなど）を自分で立て、目的と条件が一貫している",
                ),
                (
                    4,
                    "対照を置いた",
                    "自分で立てた要因（またはアイデアの要因）について、1 つだけを変える対照を置き、"
                    "要因を切り分けて確かめている",
                ),
                (
                    5,
                    "問いを切り分けた",
                    "独自の問いと仮説を立て、対照で要因を切り分けて検証しており、他の受講者と"
                    "明らかに違う実験になっている",
                ),
            ],
            POINTS["originality"],
        ),
    },
    {
        "code": "discussion_validity",
        "title": "考察の妥当性（2 点）",
        "description": (
            "考察の主張が、自分の測定値（グラフ・表の数値）に基づいているか。HTTP・TCP・"
            "スレッドについての説明が技術的に正しいか。結果から言えないことを断定していないか。"
            "感想は考察に数えない。"
        ),
        "weight": _weight("discussion_validity"),
        "evaluator": "rubric_ai_judge",
        "levels": common.discussion_validity_levels(POINTS["discussion_validity"]),
    },
    {
        "code": "discussion_depth",
        "title": "考察の深さ（3 点）",
        "description": (
            "測定結果が生じた理由を、どこまで仕組みに踏み込んで説明しているか（例: スレッドの"
            "有無、listen のキュー、接続の確立、通信路の遅延と帯域、ファイルサイズと送信回数）。"
            "複数の要因を比べ、説明を確かめる追加の測定や、実験の限界と改善を理由つきで"
            "示しているか。"
        ),
        "weight": _weight("discussion_depth"),
        "evaluator": "rubric_ai_judge",
        "levels": common.discussion_depth_levels(POINTS["discussion_depth"]),
    },
]

EVALUATOR_OPTIONS = {
    "checklist_ai_judge": {
        "items": {
            "タイトル": ["タイトル", "表題", "題目"],
            "目的": ["目的", "背景と目的", "はじめに"],
            "条件": ["条件", "実験条件", "測定条件"],
            "方法": ["方法", "実験方法", "測定方法", "手順"],
            "結果": ["結果", "測定結果", "実験結果"],
            "考察": ["考察", "まとめと考察", "議論"],
            common.ORAL[0]: common.ORAL[1],
        },
    },
}

load_human = common.load_human
