"""本文の特徴量から観点ごとの段階を決める、決定的評価器の試作。**LLM は使わない。**

仮の正解（Opus）に合わせて閾値を当てはめると、同じ件数で測った一致度が
水増しになる（n が 14・7 しかない）。そこで**閾値は採点前に決めた固定値**とし、
測定ではあわせて「特徴量そのものと仮の正解の順位相関」も出す（閾値を較正したら
どこまで届くかの上限の目安）。

    AIJUDGE_EVAL_DATASET=2026A uv run python evals/report_ja/det_features.py

出力は runs/det.json（他の実行と同じ形）と runs/det_features.json（特徴量の生値）。
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import rubric

THEME = rubric.DATASET[-1]  # "A" か "B"

# ---- 共通の語彙 -------------------------------------------------------------
# 口頭試問の候補: 「月曜 3 講時」「水曜日2限」「木4」など。
# 曜日のあとに続く講時の番号を数える（「月曜 1、2 講時」は 2 つ、「木曜3.4限」も 2 つ）。
ORAL_SLOT = re.compile(r"[月火水木金土]曜日?([^月火水木金土日\n]{0,24})")
ORAL_NUMBER = re.compile(r"[1-7一二三四五六七](?![0-9])")
SECTION_ALIASES = {
    "A": {
        "タイトル": r"タイトル|表題|題目",
        "目的": r"目的|はじめに|背景",
        "条件": r"条件",
        "方法": r"方法|手順",
        "結果": r"結果",
        "考察": r"考察",
        "口頭試問": r"口頭試問",
    },
    "B": {
        "タイトル": r"タイトル|表題|題目",
        "目的": r"目的|はじめに|背景",
        "仕様": r"仕様|設計",
        "実装": r"実装|ソースコード|プログラム",
        "結果": r"結果|実行例|動作確認",
        "考察": r"考察",
        "口頭試問": r"口頭試問",
    },
}
DISCUSSION_HEAD = re.compile(r"^[\s　#\d.．、)）(（第章節]*考察", re.MULTILINE)
NEXT_HEAD = re.compile(
    r"^[\s　#\d.．、)）(（第章節]*(?:感想|口頭試問|参考|付録|生成\s*AI|まとめ|おわりに)",
    re.MULTILINE,
)
CAUSAL = re.compile(r"ため|から|原因|理由|考えられ|によって|起因|影響|のは")
LIMIT = re.compile(
    r"限界|できない|分からない|わからない|言えない|課題|改善|今後|追加|検証|確かめ|仮説"
)
NUMBER = re.compile(r"\d+(?:\.\d+)?")
FIG = re.compile(r"[図表]\s*[0-9０-９]+")

MECHANISM = {
    "A": re.compile(
        r"スレッド|キュー|backlog|listen|TCP|ハンドシェイク|帯域|遅延|レイテンシ|GIL|CPU|"
        r"コンテキスト|バッファ|keep-?alive|コネクション|接続の確立|スループット|待ち行列|RTT|"
        r"並列|並行|ブロック|accept|ソケット|OS",
        re.IGNORECASE,
    ),
    "B": re.compile(
        r"区切り|改行|長さ|フレーミング|状態|同時|スレッド|タイムアウト|切断|例外|文字コード|"
        r"UTF|エンコード|認証|再送|順序|TCP|ストリーム|バッファ|recv|sendall|整合|排他|ロック",
        re.IGNORECASE,
    ),
}
# A: 課題文が例示した条件と、例示の外の要因。
EXAMPLE_FACTORS = {
    "nc": r"-n\b|-c\b|同時接続|リクエスト数",
    "server": r"httpThreadServer|ThreadServer|スレッド版|httpServer\.py",
    "distance": r"whale2|LAN|127\.0\.0\.1|localhost|学内",
    "filesize": r"ファイルサイズ|KB|MB|バイトのファイル",
    "listen": r"listen\(|キューサイズ|backlog",
    "recv": r"recv\(|バッファサイズ",
}
NOVEL_FACTORS = (
    r"keep-?alive|disable-keepalive|-q\b|-z\b|-m\s*POST|time\.sleep|sleep|改造|書き換え|"
    r"プロセス|asyncio|multiprocessing|Wi-?Fi|有線|テザリング|VPN|nginx|apache|仮想|Docker|"
    r"CPU\s*使用率|コア数|ThreadPool|スレッド数|タイムアウト"
)
REPEAT = re.compile(
    r"[0-9０-９]+\s*回(?:ずつ)?(?:測定|計測|実行|繰り返)|平均|標準偏差|ばらつき|分散|中央値"
)
# B: 異常系の試験と、MEMO（スライドの例）・既存プロトコルの写しの手がかり。
ABNORMAL = re.compile(
    r"不正|誤った|間違った|存在しない|未定義|切断|Ctrl|KeyboardInterrupt|BrokenPipe|"
    r"ConnectionReset|タイムアウト|異常|エラー時|空の|長すぎ"
)
MEMO = re.compile(r"\bMEMO\b")
COMMAND_TOKEN = re.compile(r"\b[A-Z]{3,12}\b")
NOT_COMMAND = {
    "HTTP",
    "TCP",
    "UDP",
    "UTF",
    "JSON",
    "PDF",
    "API",
    "IP",
    "OK",
    "ERR",
    "ERROR",
    "GET",
    "POST",
    "LAN",
    "CPU",
    "OS",
    "AI",
    "MEMO",
    "ASCII",
    "EOF",
    "URL",
    "MAC",
    "AF_INET",
    "SOCK_STREAM",
    "INET",
    "STREAM",
    "NG",
    "LF",
    "CRLF",
    "PC",
    "ID",
}


def discussion_of(text: str) -> str:
    """考察の節を切り出す。見出しが無ければ後半 1/3 を考察とみなす。"""
    # 最後の「考察」見出しを使う（目次の言及を避ける）
    heads = list(DISCUSSION_HEAD.finditer(text))
    match = heads[-1] if heads else None
    if match is None:
        return text[len(text) * 2 // 3 :]
    rest = text[match.end() :]
    end = NEXT_HEAD.search(rest)
    return rest[: end.start()] if end else rest


def features(text: str) -> dict[str, float]:
    # **PDF の抽出は「木」「月」を康熙部首（U+2F4A など）で返すことがある。** 見た目は
    # 同じでも正規表現に当たらないので、NFKC で揃えてから数える。
    flat = re.sub(r"[ \t　]+", " ", unicodedata.normalize("NFKC", text))
    disc = discussion_of(flat)
    f: dict[str, float] = {}
    f["chars"] = len(re.sub(r"\s", "", flat))
    f["oral_slots"] = sum(
        max(1, len(ORAL_NUMBER.findall(tail))) for tail in ORAL_SLOT.findall(flat[-2000:])
    )
    f["sections"] = sum(1 for pat in SECTION_ALIASES[THEME].values() if re.search(pat, flat))
    f["body_sections"] = sum(
        1
        for name, pat in SECTION_ALIASES[THEME].items()
        if name not in ("タイトル", "口頭試問") and re.search(pat, flat)
    )
    f["figures"] = len(set(FIG.findall(flat)))
    f["disc_chars"] = len(re.sub(r"\s", "", disc))
    f["disc_numbers"] = len(set(NUMBER.findall(disc)))
    f["disc_causal"] = len(CAUSAL.findall(disc))
    f["disc_mechanism"] = len(set(m.lower() for m in MECHANISM[THEME].findall(disc)))
    f["disc_limit"] = len(LIMIT.findall(disc))
    if THEME == "A":
        f["hey_cmds"] = len(re.findall(r"\bhey\s+-", flat))
        f["c_values"] = len(set(re.findall(r"-c\s*(\d+)", flat)))
        f["n_values"] = len(set(re.findall(r"-n\s*(\d+)", flat)))
        f["example_factors"] = sum(1 for p in EXAMPLE_FACTORS.values() if re.search(p, flat))
        f["novel_factors"] = len(set(m.lower() for m in re.findall(NOVEL_FACTORS, flat, re.I)))
        f["repeat"] = len(REPEAT.findall(flat))
    else:
        f["code_lines"] = len(
            re.findall(r"^\s*(?:def |class |import |from |while |if |for |try:|except)", flat, re.M)
        )
        f["socket_calls"] = len(
            re.findall(r"\.(?:recv|sendall|send|accept|connect|bind|listen)\(", flat)
        )
        f["commands"] = len(set(COMMAND_TOKEN.findall(flat)) - NOT_COMMAND)
        f["error_codes"] = len(set(re.findall(r"\b(?:ERR\w*|E\d{2,3}|[2-5]\d\d)\b", flat)))
        f["abnormal"] = len(ABNORMAL.findall(flat))
        f["sequence"] = len(re.findall(r"→|->|<-|←|シーケンス|順序", flat))
        f["memo"] = len(MEMO.findall(flat))
    return f


def step(value: float, cuts: list[float]) -> int:
    """value が越えた閾値の数を段階にする。"""
    return sum(1 for cut in cuts if value >= cut)


def levels(f: dict[str, float]) -> dict[str, int]:
    """**採点前に決めた固定の閾値**で段階にする（仮の正解には合わせていない）。"""
    out: dict[str, int] = {}
    # 体裁の 7 項目は「本文の見出し 5 つ」＋「表題」＋「口頭試問の候補が 3 つ以上」で数える。
    # 表題は「タイトル」と書かずに 1 行目に置くのが普通なので、本文があれば有りとみなす。
    # 口頭試問は見出しの語ではなく、曜日と講時の候補の数で見る（画像だと数えられない）。
    present = f["body_sections"] + (1 if f["chars"] > 0 else 0) + (1 if f["oral_slots"] >= 3 else 0)
    out["format"] = 2 if present >= 7 else (1 if present >= 4 else 0)
    disc_valid = (f["disc_numbers"] >= 3) + (f["disc_causal"] >= 5) + (f["disc_limit"] >= 2)
    out["discussion_validity"] = min(3, disc_valid if f["disc_chars"] >= 100 else 0)
    depth = step(f["disc_chars"], [100, 400, 900]) + (f["disc_mechanism"] >= 4)
    out["discussion_depth"] = min(4, depth)
    if THEME == "A":
        out["setup"] = min(3, step(f["hey_cmds"], [1, 3]) + (f["c_values"] + f["n_values"] >= 4))
        out["results"] = min(3, step(f["figures"], [1, 3]) + (f["repeat"] >= 2))
        breadth = f["example_factors"] + 2 * f["novel_factors"]
        out["originality"] = min(5, step(breadth, [1, 2, 3, 5, 7]))
    else:
        out["spec"] = min(3, (f["commands"] >= 3) + (f["sequence"] >= 3) + (f["error_codes"] >= 2))
        out["implementation"] = min(3, (f["socket_calls"] >= 4) + step(f["abnormal"], [2, 6]))
        own = step(f["commands"], [2, 4, 7]) + (f["error_codes"] >= 3) + (f["chars"] >= 5000)
        out["originality"] = max(0, min(5, own - (1 if f["memo"] >= 3 else 0)))
    return out


def main() -> int:
    index = json.loads(rubric.INDEX.read_text(encoding="utf-8"))
    runs, raw = [], {}
    for row in sorted(index, key=lambda r: r["login"]):
        text = (rubric.BODIES / f"{row['login']}.txt").read_text(encoding="utf-8")
        f = features(text)
        raw[row["login"]] = f
        lv = levels(f)
        runs.append(
            {
                "login": row["login"],
                "score_ratio": rubric.total(lv) / rubric.TOTAL_MAX,
                "routing": "not_routed",
                "seconds": 0,
                "unscored": [],
                "scores": {
                    c: {
                        "level": v,
                        "confidence": 1.0,
                        "kind": "deterministic",
                        "conclusive": True,
                        "rationale": "",
                    }
                    for c, v in lv.items()
                },
                "evaluators": [],
            }
        )
    (rubric.RUNS / "det.json").write_text(json.dumps(runs, ensure_ascii=False, indent=1), "utf-8")
    (rubric.RUNS / "det_features.json").write_text(json.dumps(raw, indent=1), "utf-8")
    print(f"[{rubric.DATASET}] {len(runs)} 件 → runs/det.json, runs/det_features.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
