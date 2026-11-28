#!/usr/bin/env python3
"""Claude Code の UserPromptSubmit の hook（hooks/hooks.json）。入口 bb-writ を呼んだセッションで、この hook が発火するたびに
（利用者の入力のほか、指揮者の終わりの知らせ・子からの伝言でも発火する）、文脈に案内を足す（hookSpecificOutput.additionalContext）。
案内するのは、入口が立てた指揮者（背景の子）の質問・報告への返事と、その仕事の続きは、親が自分で進めず、SendMessage で
指揮者に渡すこと（動いている指揮者にも、終わった指揮者にも届く）。渡す文は、1 行目の印（MARK）・利用者の入力の原文・
指揮者の最後の報告の後に親が同じ対象にしたこと、の形にする（#80）。指揮者は、親が言い換えた返事を、本人の選択と確かめられずに
断ることがあった（2026-11-20、渡した 38 回のうち 11 回）。印の付いた原文を利用者の言葉として扱う規則は、入口と本体の文に置く。

案内だけで、入力は止めない（AGENTS.md: 必須の機能を hook に置かない。hook が動かないホストでも、入口の description が同じことを
求める）。指揮者がいるか、入力が指揮者への返事かは、ここでは決めない（会話記録から確かめられない。親のモデルが案内の条件で決める）。

数える印は、入口（Skill ツールの bb-writ:bb-writ と短い名前 bb-writ、利用者の行の先頭のスラッシュの記録の名前
/bb-writ:bb-writ、利用者の行・入力を受け付けた行の文が /bb-writ:bb-writ か短い名前 /bb-writ で始まるもの）。入口の印の読み方は push_guard.py の entry_in を、
入口だけの名前で使う（判定を写して 2 つ持たない）。本体 bb-writ:conduct だけを呼んだセッションは数えない（入口を通らず、
指揮者がいない）。探索の入口 unknowns の印は、別の読み手 used_unknowns で数え、入口と別の案内を足す（素の push の守りの印には数えない）。
入口の子（指揮者）が失敗して終わった知らせ（prompt の先頭の空白の後が <task-notification> で、先頭の知らせの見出しの status が failed、
見出しの task-id のどれかの子の会話記録が入口で始まる。子の見分けは push_guard.py の entry_child。failed_children）のターンには、
いつもの案内の代わりに FAILED を足す（#57。対話で、親が知らせの後に、関門を通さずに自分で依頼を進めた）。unknowns の案内は残す。
failed のほかの終わり方（killed など）は見分けない（実物の値を確かめていない）。探索の入口 unknowns の子の失敗は見分けない
（HINT_UNKNOWNS の括弧と unknowns の説明の文だけ）。
足さない場合: 入力が /bb-writ:unknowns・/unknowns・/bb-writ:explore・/bb-writ:conduct・/conduct で始まる（unknowns を呼ぶ入力と、失敗の後に本体を呼ぶ回避）、入力に agent_id がある（親でなく子への入力。指揮者の依頼文に混ざらないように）、入力が入口をスラッシュで呼ぶ形
（/bb-writ:bb-writ と短い名前 /bb-writ の 2 つで、名前そのものか、名前の直後が空白の類（空白・タブ・改行など）。比べ方は
push_guard.py の slash_line で、会話記録の印と同じ。これから指揮者を立てる入力。
入口を短い名前の /bb-writ で呼ぶと、会話記録の行は /bb-writ:bb-writ になるが、prompt は打ったままの /bb-writ で届く）、印が無い、
判定できない入力（JSON でない、transcript_path が無い・読めない、行の形が違う）。prompt が文字列でないときは、入口をスラッシュで
呼ぶ形ではないと見る。どれも何も出さずに 0 で終わる。python3 を動かせないとき・このスクリプトを読めないときは、hooks.json の
コマンドが何も出さずに 0 で終わる。標準ライブラリだけ。
"""
import json
import re
import sys
from pathlib import Path

MARK = "bb-writ: 利用者の入力（原文のまま）"


def relay(child: str, work: str) -> str:
    return (f"利用者の入力が、{child}の質問・報告への返事か、その{work}の続きの依頼のときは、自分では進めず（ファイルも読まず、書き換えず）、"
            f"SendMessage で{child}に渡す（動いている{child}にも、終わった{child}にも届く。{child}が複数なら、その{work}の{child}に）。"
            f"渡す文は、1 行目に「{MARK}」、続けて利用者の入力を一字も変えずに（要約・言い換え・自分の判断を足さない）、"
            f"最後に「このセッションがしたこと:」と、{child}の最後の報告の後にこのセッションが同じ対象（ファイル・ブランチ・PR・Issue など）にしたこと"
            f"（無ければ「なし」）。渡したら、渡したことを利用者に 1 行で伝えて止まる。SendMessage を使えない・{child}が見つからない・"
            f"{child}が受け取らずに返したときだけ、{child}を開いて直接打つしかた（動いている間は画面下の一覧で ↓ を 2 回押して Enter、"
            f"終わった後は /tasks から開いて入力欄に打つ）を利用者に伝える。")


HINT = ("bb-writ: このセッションでは入口 bb-writ を呼んでいる。入口が立てた指揮者（背景の子）がいるなら、次のとおりにする。"
        "(1) 指揮者の質問・報告は、そのまま利用者に伝える（返事はこの入力欄に打てばよい）。"
        "(2) " + relay("指揮者", "仕事") +
        "別の用件のときと、指揮者がいないときは、そのまま自分で進める。ただし、失敗して終わった指揮者の依頼は、利用者が本体を名前で呼ぶ"
        "（/bb-writ:conduct <依頼>）か入口を呼び直すまで、自分で進めない。")
ENTRY_SKILLS = {"bb-writ:bb-writ", "bb-writ"}
FAILED = ("bb-writ: 入口 bb-writ が立てた指揮者（背景の子）が、失敗して終わった（いま届いた知らせ）。指揮者に頼んであった依頼を、自分で引き継いで進めない"
          "（そのためにファイルを読まず、書き換えず、子も立てず、スキルも呼ばない）。利用者に、指揮者が失敗したことと理由（知らせの文）、"
          "依頼を自分では進めていないこと、次の手を伝えて止まる。次の手は 2 つ。(1) 本体を名前で呼ぶ（/bb-writ:conduct <依頼>）。"
          "呼んだセッションのモデルで、bb-writ の進め方（作業場所の確保・検証・関門）のまま進む。入口のモデルを使えない・利用枠が尽きたというエラーのときは、これ。"
          "(2) 入口を呼び直す（/bb-writ:bb-writ <依頼>）。混雑・通信など一時的なエラーのときと、利用枠が戻った後。"
          "どちらの依頼にも、前の指揮者が失敗で止まったことを書くよう伝える（続きのセッションが、止まった指揮者の担当を --holder-stopped で引き取る根拠になる）。")
# 知らせの見出し（入力の先頭の知らせだけ）。task-id が 1 つ以上・tool-use-id（任意）・output-file（任意）・status の順（2.1.330 の会話記録）
NOTICE_HEAD = re.compile(r"\A\s*<task-notification>\s*((?:<task-id>[A-Za-z0-9_-]{1,64}</task-id>\s*)+)"
                         r"(?:<tool-use-id>[^<]*</tool-use-id>\s*)?(?:<output-file>[^<]*</output-file>\s*)?<status>([^<]*)</status>")
TASK_ID = re.compile(r"<task-id>([A-Za-z0-9_-]{1,64})</task-id>")


def failed_children(prompt: str):
    """入力の先頭の知らせの見出しの status が failed なら、見出しの task-id を返す。本文（summary・result・note）と、2 つ目からの知らせは
    読まない（このリポジトリの会話記録で、受け付けた知らせ 3,303 件と、知らせで始まる user の行 1,015 件は、すべて知らせ 1 つだった。
    2026-11-23）。守らない範囲: 見出しの要素が NOTICE_HEAD の並びと違うバージョン（知らない要素が status の前に入る・順が変わる）では、
    失敗の案内が付かず、いつもの案内になる（テストが見るのは、2.1.330 の会話記録に出た要素と並びだけ）。status は failed と等しいときだけ数える。"""
    head = NOTICE_HEAD.match(prompt)
    return TASK_ID.findall(head.group(1)) if head and head.group(2) == "failed" else []


HINT_UNKNOWNS = ("bb-writ: このセッションでは探索の入口 unknowns を呼んでいる。unknowns が立てた子（背景の子）がいるなら、次のとおりにする。"
                 "(1) 子の質問・報告は、そのまま利用者に伝える（返事はこの入力欄に打てばよい）。"
                 "(2) " + relay("子", "探索") +
                 "別の用件のときと、子がいないとき（子がモデルのエラーで失敗し、本体 explore を"
                 "名前で呼んで、このセッションで探索を続けているときを含む）は、そのまま自分で進める。")
UNKNOWNS_NAMES = ("/bb-writ:unknowns", "/unknowns")
SKIP_NAMES = UNKNOWNS_NAMES + ("/bb-writ:explore", "/bb-writ:conduct", "/conduct")


def starts_with(text: str, names) -> bool:
    return isinstance(text, str) and any(text.startswith(n) and (len(text) == len(n) or text[len(n)].isspace()) for n in names)


def used_unknowns(path: str, push_guard) -> bool:
    """会話記録に、探索の入口 unknowns を呼んだ印があるか。数えるのは、Skill ツールの bb-writ:unknowns の呼び出し、利用者の行の
    スラッシュの記録、利用者の行と入力を受け付けた行のうち、名前で始まる素の文（fork するスキルをスラッシュで呼ぶと、この形で残る）。
    短い名前は、素の文と受け付けた行の /unknowns だけを数え、Skill ツールの短い名前 unknowns とスラッシュの記録の /unknowns は数えない
    （どれも、ほかのプラグインの unknowns とは見分けない）。テストは、名前の境目（/bb-writ:unknownsx）・文の途中の名前・先頭の空白・
    enqueue でない行・壊れた行・深い入れ子の行（json.loads が RecursionError を上げる）の扱いを見ない。"""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "unknowns" not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("type") == "queue-operation" and d.get("operation") == "enqueue" and starts_with(d.get("content"), UNKNOWNS_NAMES):
                return True
            m = d.get("message") if isinstance(d.get("message"), dict) else {}
            content = m.get("content")
            blocks = content if isinstance(content, list) else [content]
            for b in blocks:
                if d.get("type") == "assistant" and isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Skill" \
                        and isinstance(b.get("input"), dict) and b["input"].get("skill") == "bb-writ:unknowns":
                    return True
                text = b.get("text") if isinstance(b, dict) and b.get("type") == "text" else b
                if d.get("type") == "user" and isinstance(text, str) and (
                        starts_with(text, UNKNOWNS_NAMES) or push_guard.slash_name(text) == "/bb-writ:unknowns"):
                    return True
    return False


def main() -> int:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))  # 同じ置き場の push_guard（PYTHONSAFEPATH でも読む）
        import push_guard
        d = json.load(sys.stdin)
        prompt = d.get("prompt")
        calls_entry = isinstance(prompt, str) and (push_guard.slash_line(prompt) or starts_with(prompt, SKIP_NAMES))
        if d.get("agent_id") or calls_entry:
            return 0
        failed = isinstance(prompt, str) and any(push_guard.entry_child(d["transcript_path"], a) for a in failed_children(prompt))
        hints = ([FAILED] if failed else [HINT] if push_guard.used_entry(d["transcript_path"], ENTRY_SKILLS, {push_guard.ENTRY_NAME}) else []) + (
            [HINT_UNKNOWNS] if used_unknowns(d["transcript_path"], push_guard) else [])
        if not hints:
            return 0
    except Exception:
        return 0
    # ensure_ascii（既定）: 出力の符号化が日本語を扱えない環境でも、書き出しで落ちて案内が消えないように
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(hints)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
