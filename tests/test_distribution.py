"""配布の形: マニフェストの名前とバージョンがそろう。スキルの名前は置き場と同じで、使う場面を description に書く。"""

import json
import re
import unittest
from collections import Counter
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent)); import process_limit  # noqa: E402,F401  テストに上限を掛ける（直に走らせても）

ROOT = Path(__file__).resolve().parents[1]


class TestManifests(unittest.TestCase):
    def test_names_and_versions_agree(self):
        claude = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        root = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))  # Codex と Grok Build が読む
        market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        [entry] = market["plugins"]
        self.assertEqual(entry["source"], ".")
        self.assertEqual({claude["name"], root["name"], entry["name"]}, {"bb-writ"})
        self.assertEqual({claude["version"], root["version"], entry["version"]}, {claude["version"]})  # 出すときは 3 か所を一緒に上げる

    def test_changelog_starts_with_the_current_version(self):
        """バージョンを上げた commit で CHANGELOG.md にも節を足す（Release の本文はその節から作る）。"""
        claude = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        newest = next(line for line in text.splitlines() if line.startswith("## "))
        self.assertRegex(newest, rf"^## {re.escape(claude['version'])} - \d{{4}}-\d{{2}}-\d{{2}}$")


def skill_body(case, text, name):
    """frontmatter（1 行目の --- から次の --- の行まで）を除いた本文。"""
    case.assertTrue(text.startswith("---\n"), f"{name}: frontmatter で始まらない")
    case.assertIn("\n---\n", text[3:], f"{name}: frontmatter の閉じが見つからない")
    return text[text.index("\n---\n", 3) + 5:]


def frontmatter(path):
    """frontmatter の `鍵: 値` の行を辞書にする。値の前後の空白と引用符は外す（YAML の同じ意味の書き方で落ちないため）。"""
    head = path.read_text(encoding="utf-8").split("---", 2)[1]
    pairs = (line.split(":", 1) for line in head.splitlines() if ":" in line and not line.startswith((" ", "\t")))
    return {k.strip(): v.strip().strip("\"'") for k, v in pairs}


class TestSkills(unittest.TestCase):
    """スキルは目的ごとに分ける（入口・手引き・原則・委任・審査・学び）。"""

    def test_each_skill_is_named_after_its_folder(self):
        dirs = sorted(p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md"))
        self.assertGreater(len(dirs), 1)
        for name in dirs:
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            head = text.split("---", 2)[1]
            self.assertIn(f"\nname: {name}\n", head)
            self.assertRegex(head, r"\ndescription: .*(使う|適用する)")  # 使う場面（原則は「〜に適用する」）
            self.assertNotIn("disable-model-invocation", head)  # Claude Code の Skill ツールから呼べなくなる（2026-10-17 の実測）

    def test_skills_do_not_point_at_other_plugin_files(self):
        """Claude Code はプラグイン内の別ファイルの Read に承認を求める。スキルは本文だけで届く（scripts の実行は除く）。"""
        for p in (ROOT / "skills").glob("*/SKILL.md"):
            if p.parent.name == "explore":
                continue  # 自分の置き場の references を読む既存のスキル（探索の本体。入口 unknowns から移した）
            text = p.read_text(encoding="utf-8")
            self.assertNotIn("references/", text, p)
            self.assertNotIn("playbooks/", text, p)

    def test_the_entry_forks_and_hands_over_to_the_body(self):
        """入口は、Claude Code では fork した子（指揮者）として、frontmatter の model と effort で動く（effort を書かないと、
        利用者の設定の effort で動いた。#96。利用者の環境変数 CLAUDE_CODE_EFFORT_LEVEL は frontmatter より強いと公式の文書にある）。frontmatter の model だけだと
        そのターンしか効かず、次の入力でセッションのモデルに戻った（2026-11-19 の実測）。進め方は本体 `conduct` にあり、入口はそれを呼ぶ。
        本体は fork しない（本体が fork すると、指揮者の中にもう 1 人の指揮者が立つ）。
        確かめるのは、入口の frontmatter の 3 行（effort は 1 回だけ）、入口の本文の最初の段落の「最初に、」で始まる文が本体の名前を挙げること、
        本体の frontmatter にその 3 つのキーが無いことだけ（fork した子が実際にそのモデルと effort で動くかは、実物の CLI で確かめる。
        本体の文が残っているかも見ない。指揮者が途中で読み込むほかのスキルに effort が入る形も見ない）。"""
        # 探索の入口 unknowns と本体 explore も同じ形（#58。frontmatter の model だけでは、2 ターン目からセッションのモデルで動いた）
        for entry, body in (("bb-writ", "conduct"), ("unknowns", "explore")):
            with self.subTest(entry=entry):
                text = (ROOT / "skills" / entry / "SKILL.md").read_text(encoding="utf-8")
                head = text.split("---", 2)[1]
                self.assertIn("\ncontext: fork\n", head)
                self.assertIn("\nmodel: opus\n", head)  # Fable の指揮者は呼び出しのたびに約 200k を読み直し、週の枠を 1 日で半分使った。Fable は審査役などの席で使う
                # effort を書かないと、指揮者は利用者の設定の effort で動いた（#96）。値は、Fable の指揮者で比べて決めた medium（Opus の指揮者では測っていない）。
                # 同じ鍵の 2 回書きは後ろが勝ちうるので、1 つだけであることも見る
                self.assertEqual(re.findall(r"^effort:\s*(\S+)\s*$", head, re.M), ["medium"])
                paragraphs = [p for p in skill_body(self, text, entry).split("\n\n") if p.strip() and not p.lstrip().startswith("#")]
                first = [s for s in paragraphs[0].split("。") if s.startswith("最初に、")]  # 最初に読む先を言う文（書き換えたら、ここの目印も直す）
                self.assertEqual(len(first), 1, paragraphs[0][:80])
                self.assertIn(f"`bb-writ:{body}`", first[0])
                body_head = (ROOT / "skills" / body / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
                self.assertNotIn("\ncontext:", body_head)
                self.assertNotIn("\nmodel:", body_head)
                self.assertNotIn("\neffort:", body_head)  # 指揮者が本体を読み込んだときに effort が置き換わりうる

    def test_the_entry_conductor_definition_resolves_and_bounds_the_context(self):
        """入口の指揮者は、入口の frontmatter の agent が指すエージェント定義で動き、その autoCompactWindow で要約される（#93）。
        Claude Code は、agent の名前に当たる定義が無いと、黙って組み込みの general-purpose で動き、要約の窓も効かない
        （接頭辞の無い名前で、文脈が要約されずに伸びた。2.1.332 の試作）。定義の frontmatter の鍵が増えると、指揮者の道具・
        モデルを定義が決めてしまう（tools: Read で conduct を呼べなくなる）。確かめるのは、名前が `bb-writ:<定義の name>` で、
        その name の定義が agents/ に 1 つ在り、鍵がちょうど name・description・autoCompactWindow で、窓が Claude Code の下限
        100000 以上、400000 以下（#86 の指揮者の文脈 543k より十分小さい）ことだけ（要約が実際に起きるかは、実物の CLI で確かめる）。"""
        plugin, _, name = frontmatter(ROOT / "skills" / "bb-writ" / "SKILL.md")["agent"].partition(":")
        self.assertEqual(plugin, "bb-writ")
        [definition] = [p for p in sorted((ROOT / "agents").glob("*.md")) if frontmatter(p).get("name") == name]
        keys = frontmatter(definition)
        self.assertEqual(set(keys), {"name", "description", "autoCompactWindow"})
        head = definition.read_text(encoding="utf-8").split("---", 2)[1]
        self.assertEqual(len([line for line in head.splitlines() if ":" in line and not line.startswith((" ", "\t"))]), 3, head)  # 同じ鍵を 2 回書かない
        # 200k のような書き方は 200 と読まれる（公式の文書）。300_000 や引用符で包んだ値を CLI が数として受けるかは確かめていないので、
        # 引用符を外す前の行で、数字だけを通す
        [raw] = re.findall(r"^autoCompactWindow:\s*(\S+)\s*$", head, re.M)
        self.assertRegex(raw, r"^\d+$")
        window = int(raw)
        self.assertGreaterEqual(window, 100000)
        self.assertLessEqual(window, 400000)

    def test_the_conductor_definition_repeats_the_entry_rules_that_must_survive_compaction(self):
        """要約の後、fork の最初のメッセージ（入口の本文）は戻らず、呼び直すのは本体の conduct だけ。定義の本文は指揮者の
        システムプロンプトで要約されないので、入口の「Claude Code では次のとおりにする」の決まりを、同じ文で持つ（#93 の審査）。
        確かめるのは、入口のその節の箇条が定義の本文にそのまま在ることと、定義の本文が conduct の呼び直し・直接立てられたときに止まる
        条件・要約に依頼と伝言の原文を残すことを言う文を持つことだけ（従うかは実物の CLI で確かめる）。"""
        entry = (ROOT / "skills" / "bb-writ" / "SKILL.md").read_text(encoding="utf-8")
        lead = "そのため、Claude Code では次のとおりにする。\n\n"
        self.assertEqual(entry.count(lead), 1)
        rules = entry[entry.index(lead) + len(lead):].strip()
        self.assertTrue(rules.startswith("- "), rules[:40])
        # 要約で依頼がまるごと落ちたときに頼る決まり（AGENTS.md の入口の項）。写しをそろえるだけだと、両方から消しても通る
        self.assertIn("依頼が届いていなければ（何を頼まれたかが分からなければ）、進めずに、依頼の全文を求めて止まる。", rules)
        name = frontmatter(ROOT / "skills" / "bb-writ" / "SKILL.md")["agent"].partition(":")[2]
        [definition] = [p for p in sorted((ROOT / "agents").glob("*.md")) if frontmatter(p).get("name") == name]
        body = skill_body(self, definition.read_text(encoding="utf-8"), definition.name)
        self.assertIn(rules, body)
        self.assertIn("`bb-writ:conduct` を Skill ツールで呼び直して", body)
        # 定義だけが持つ 2 つ: 直接立てられたら止まる。要約に依頼と伝言の原文を残す（要約役が従わず落とすこともあり、
        # 依頼がまるごと落ちたときは、写した決まりの「依頼が届いていなければ止まる」に頼る〔止まる場面は実物で確かめていない〕。一部だけの落ちは見分けない）
        self.assertIn("Agent ツールの依頼として始まったとき（会話のどこにも入口の本文が無く、会話の最初が要約でもない）は、何もせずに", body)
        self.assertIn("利用者の依頼の原文（入口に渡された引数と、伝言で届いた利用者の入力）と、作業の記録（note.md）の道筋を、要約に一字も変えずに残す", body)

    def test_entry_keeps_what_to_ask_and_review_rules_within_the_compaction_head(self):
        """Claude Code は要約の後、呼んだスキルを先頭 5,000 トークンまで戻す（合計の枠を超えた古いものは落ちる）。
        入口の本体（`conduct`。入口が呼び、進め方の全文を持つ）の聞く範囲・呼び直しの文・返答の形・検証の条件 (1)〜(6) の文が、それぞれ 1 つずつ戻る先頭にあることを確かめる。
        確かめるのは目印の語が 1 回だけあり、条件の段落の終わり（5,600 字以内）より前にあることだけで、
        目印同士の順と文の意味は確かめない（意味は新しい文脈の読者役で確かめる）。目印の文を書き換えたら、ここの目印も直す。"""
        text = (ROOT / "skills" / "conduct" / "SKILL.md").read_text(encoding="utf-8")
        body = skill_body(self, text, "conduct")
        self.assertEqual(body.count("信じてよい条件"), 1, "検証の条件の段落が 1 つでない")
        start = body.index("信じてよい条件")
        self.assertIn("\n\n", body[start:], "検証の条件の段落の終わりが見つからない")
        end = body.index("\n\n", start)  # 条件 (1)〜(6) は 1 つの段落（分けたら、ここも直す）
        # 境目の 5,589 字は、前置きの 1 行を含めて opus の input_tokens の差で 4,946 トークン（2026-10-20 の実測）。
        # 上限まで約 50 トークンしか余裕が無い。字あたりのトークン数は中身（英数字と日本語の割合）で変わり、
        # 前置きの長さは置き場で変わり、Claude Code の切り詰めの数え方も確かめていないので、字数は近似にとどまる。
        self.assertLessEqual(end, 5600, f"検証の条件の段落の終わりが {end} 字目")
        anchors = (
            "このスキル（`bb-writ:conduct`）を呼び直して全文を読み直す",
            "聞くのは製品上の選択",
            "自分で立てた審査の指摘をどこまで直すかも聞かない",
            "## 返答の形",
            "4. 残る範囲",
            "(1) 何が観測",
            "(2) 新しい自動検査は",
            "(3) 意味の判断",
            "(4) 未実行",
            "(5) 新しい自動検査",
            "(6) コード",
            "どこまで直すかを利用者に選ばせない",
        )
        for anchor in anchors:
            self.assertEqual(body.count(anchor), 1, anchor)
            self.assertLess(body.index(anchor), end, anchor)

    def test_skills_invoked_after_the_entry_say_to_reinvoke_it_after_compaction(self):
        """要約の後に入口の本体が合計の枠から落ちたときのため、手引き 8 本・delegate・interrogate の本文の先頭 4,000 字以内に
        呼び直しの文を置く。単独でも呼ばれる delegate・interrogate は、入口から始めた仕事に限る。
        playbook-pause-safely・playbook-eval・reflect・correct・unknowns・原則・検証スキルには置いていない。
        呼び直すのは本体 `bb-writ:conduct`。入口 `bb-writ:bb-writ` を呼び直させる前のバージョンの文と、「`bb-writ:bb-writ` を呼び直…」の
        言い回しは、どのスキルにも残さない（Claude Code では、入口を呼ぶたびに fork した指揮者がもう 1 人立つ）。見るのはこの 3 つの
        文字列だけで、別の言い回しで入口を呼び直させる文は見ない。目印の文を書き換えたら、ここの目印も直す。"""
        plain = "会話が要約された後は、入口の本体 `bb-writ:conduct` を呼び直して全文を読み直す"
        scoped = "入口 `bb-writ` から始めた仕事で会話が要約された後は、入口の本体 `bb-writ:conduct` を呼び直して全文を読み直す"
        names = {
            "playbook-feature": plain, "playbook-bug": plain, "playbook-docs-skill": plain,
            "playbook-investigation": plain, "playbook-parallel": plain, "playbook-session-pickup": plain,
            "playbook-verify": plain, "playbook-deliver": plain,
            "delegate": scoped, "interrogate": scoped,
        }
        for name, sentence in names.items():
            body = skill_body(self, (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8"), name)  # description は本文として戻らない
            at = body.find(sentence)
            self.assertNotEqual(at, -1, name)
            self.assertLess(at, 4000, name)  # 先頭 5,000 トークンの内側
        for p in sorted((ROOT / "skills").glob("*/SKILL.md")):  # 前のバージョンの文（入口そのものを呼び直させる）
            text = p.read_text(encoding="utf-8")
            for old in ("入口 `bb-writ` を呼び直して", "入口を呼び直して", "`bb-writ:bb-writ` を呼び直"):
                self.assertNotIn(old, text, p.parent.name)

    def test_the_boundary_of_the_request_is_defined_in_conduct_and_the_other_skills_point_to_it(self):
        """依頼の範囲の外で見つけたことを、同じ仕事で直すか Issue の候補にするかが、スキルの文によって割れていた。指揮者は毎回、
        起票するかを利用者に聞いて返した（#104）。範囲の中と外の境は `conduct` の「やらないこと」の 1 か所に置き、ほかの文はそこを指す。
        範囲の外の判定が「前から在る・そのファイルは触っていない」だけで決まり、同じ PR の前の往復で入ったものと、この変更で害が増えたものが
        候補に回った（#115）。比べる基準（届ける先との merge-base から HEAD まで）、範囲の中の (d)、候補の 2 つ、監査役の照合を足した。
        候補の 2 つが範囲の中の (d) しか照らさず、直した欠陥と同じ欠陥のほかの箇所が「触っていない」として候補に回り、既存の Issue と
        同じものも探さずに候補に出た（#123）。(2) を (b)〜(d) のそれぞれに広げ、出す前に開いている Issue を探させ、監査役も同じ形で照らす。
        見るのは次の目印の句だけ。「やらないこと」の節に、基準・範囲の中の 4 つ（前から在る欠陥を大きくした (d) を含む）・範囲の外・
        自分で足したものは外せば閉じること・候補の 2 つ（(2) の「(b)・(c)・(d) のそれぞれ」と、(b)・(c)・(d) の書き方、「触っていない」が
        根拠にならない句、1 つでも書けなければ範囲の中。(1) は (a) の 2 つを照らし、(b) は直した欠陥ごとに根の性質〔書き方は `principle-fix-root-causes`〕を書き、
        候補がその性質を持つなら道具や書き方が違っても範囲の中で、直した欠陥が無ければそう書く）とレビュアーの指摘の
        除外・範囲の外と決めた後に元の checkout で開いている Issue を探す・在れば何が起きるかと番号を書く・探せなければそう書く・探した語と
        結果を書く句・閉じ方の句（範囲の中のものは候補に回しても閉じない）が在ること。返答の形の 4 に候補と既存の Issue の番号と 2 つの根拠と探した結果の句、
        検証の条件 (5) の要約に絞った差分で範囲を決めない句が在ること。指す箇所ごとに指す句が在ること。判定する役への依頼文の雛形・手順
        （interrogate の 1 と 3、playbook-verify の条件 (5) の子とその直しの確かめ・成果物の検証役・確かめ役・監査役）に、目的・完了の条件と
        基準を渡す句が在ること。絞った差分を読ませる箇所（interrogate の次の周、監査の立て直し、PR の再レビュー）に、範囲は基準で決める句が
        在ること。playbook-verify の「確かめる」と危険度の宣言が基準の差分を見ること。interrogate の Pre-existing が基準と、範囲の中の
        (a)〜(d)・候補の 2 つを指すこと。playbook-verify の「範囲の外れ」と interrogate の Pre-existing の候補に書く文に、Issue を探すことも
        `conduct` の「やらないこと」に従う句が在ること。playbook-verify の返す前の判定に、閉じ方の句（Issue の候補は、既存の Issue の番号を書いた項目を
        含む）と、候補の照合（レビュアーの指摘の候補を除く。(a)〜(d) のそれぞれ、(b) は監査役が直した欠陥ごとに根の性質を 1 文に書き、
        候補がその性質を持つなら道具や書き方が違っても同じ欠陥とし、直していなければそう判定する）・「触っていない」だけの候補の
        差し戻し・2 つを照らす候補ごとに Issue を探した結果を見て整える点にする句（監査役は同じ Issue が在るかまでは確かめない）と、`no` の
        基準の段落にその扱いの句が在ること。AGENTS.md の表に #123 の行（監査役が同じ形で照らす句と 2 つのテストの名前）が在ること。退いた句
        （#104 の、同じ仕事で直させる句・起票を利用者に確認させる句。#115 の、照合なしで閉じる句・＜基点＞..HEAD の雛形・基点からの差分・
        範囲の外の箇条の (a)〜(c)・自分で足したものを候補に書かせる句。#123 の、(d) だけを照らす (2) と interrogate の Pre-existing の句）が
        無いこと。
        守らない範囲: 目印の句を残したまま意味を変える書き換え（「候補は毎回起票する」を足すなど）と、指す句の周りの文の意味は見ない。
        ほかのスキルに足した境の定義の写し、退いた句と違う言い回しで同じ仕事で直させる文、対象（skills/*/SKILL.md と AGENTS.md）の外の
        文書は見ない。`AUDIT_CONTRACT` と launcher の監査の立て直しの案内の句は `test_launch` の 2 つのテストが見る。読んだモデルが従うかも
        見ない。目印の文を書き換えたら、ここの目印も直す。"""
        conduct = (ROOT / "skills" / "conduct" / "SKILL.md").read_text(encoding="utf-8")

        def section(text, heading):
            self.assertEqual(text.count(f"\n{heading}\n"), 1, f"skills/conduct/SKILL.md に見出し「{heading}」が 1 回でない")
            start = text.index(f"\n{heading}\n") + 1
            stop = text.find("\n## ", start)
            return text[start:stop if stop >= 0 else len(text)]

        dont = section(conduct, "## やらないこと")
        for mark in ("  - 比べる基準の「この変更」は、届ける仕事の全体。",  # 基準（#115）
                     "届ける先（統合先のブランチ。PR なら base）との merge-base から HEAD までの差分（`git diff <届ける先>...HEAD`）",
                     "PR なら全部の往復の commit を含む。今回の往復・審査の周・1 つの commit を基準にしない",
                     "  - 範囲の中は次の 4 つで、差分の外に在っても範囲の中。同じ仕事で閉じる。",
                     "(a) 依頼の目的と完了の条件",
                     "(b) (a)・(c) のためにこの変更が足した・変えたものの誤り",
                     "直す欠陥と同じ欠陥を持つほかの箇所",
                     "(c) この変更が決めた規則を、差分の外の同じ種類の箇所・検査・設定に当てはめたもの（`interrogate` の 1 の (i)〜(iii)）",
                     "(d) この変更の前から在る欠陥のうち、この変更が起きやすさか害の大きさを大きくしたもの",  # 4 つめ（#115）
                     "表に出した〔普段の利用か、この仕事の検査が、この変更でその欠陥に当たるようになった。読んで気づいただけは入らない〕",
                     "前提を変えた〔その欠陥が頼っていた前提を変えて、起きやすさか害を大きくした〕",
                     "触ったファイルの外でも、範囲の中",
                     "  - 範囲の外は、それ以外で見つけたこと。(a)〜(d) に当たらず、",
                     "その部分を差分から外す（これも範囲の外。外せば閉じ、候補も下の 2 つも要らない）",
                     "  - 欠陥・食い違いを範囲の外の候補に出すときは、返答の 4 で、項目ごとに次の 2 つを書く。",  # 候補の 2 つ（#115）
                     "(1) 直さなくても、依頼の目的と完了の条件に届き（照らした目的・条件の文を示す）、リポジトリの取り決めとスキルの手順がこの変更に求めることでもないこと（これで範囲の中の (a) に当たらないことを示す）",
                     # (2) は範囲の中の (b)〜(d) を 1 つずつ照らす（#123）。「それぞれ」を「どれか」に緩めても落ちるよう、決め手の語ごと見る
                     "(2) この変更が無くても在り（基準の差分が持ち込んだものでない根拠）、範囲の中の (b)・(c)・(d) のそれぞれに当たらないこと（1 つずつ根拠を付ける）",
                     "(b) は、この変更が直した欠陥ごとに、根の性質を 1 文に書き（書き方は `principle-fix-root-causes`。直した欠陥が無ければ、そう書く）",
                     "候補の欠陥がその性質を持つかを書く",
                     "（持つなら、道具や書き方が違っても、同じ欠陥を持つほかの箇所で、範囲の中）",
                     "この変更が変えた事実を前提にする文でないことも書く",
                     "(c) は、この変更が決めた規則を挙げ（決めていなければ、そう書く）、候補がその当てはめ先でないことを書く",
                     "(d) は、この変更が起きやすさ・害の大きさを大きくしていない根拠を書く",
                     "「この変更は触っていない」「差分の外に在る」は、(b)〜(d) のどの根拠にもならない",
                     "どちらかを書けない候補（(2) は (b)〜(d) のどれか 1 つでも書けなければ書けない）は、範囲の中として扱う",
                     "PR のレビュアーが「この PR で直さなくてよい」と書いた指摘の候補は、2 つの対象の外",
                     "  - 上の 2 つを書く候補は、出す前に、開いている Issue を探す",  # 既存の Issue を探す（#123）
                     "範囲の外と決めた後に、元の checkout で `gh issue list --state open --search \"<候補の語>\"`",
                     "同じものが在れば、新しい候補にせず、返答の 4 に、何が起きるかと、その番号を書く（その項目にも 2 つは書く。範囲の中のものは、Issue が在っても同じ仕事で閉じる）",
                     "探せなかったら（`gh` が使えない・GitHub のリポジトリでない・権限が無いなど）、探せなかったことを返答の 4 に書いて、候補として出す",
                     "探した語と結果を、候補ごとに返答の 4 に書く",
                     "候補か既存の Issue の番号を返答の 4 に（上の 2 つと探した結果が要るものは、それらとともに）書けば、その項目は閉じたものに数える（範囲の中のものは、候補に回しても閉じない）",
                     "返答の 4 に Issue の候補",
                     "起票するか・してよいかを利用者に聞かない"):
            self.assertTrue(mark in dont, f"skills/conduct/SKILL.md の「やらないこと」に、境の定義の句「{mark}」が無い")
        out = [x for x in dont.splitlines() if x.startswith("  - 範囲の外は、")]
        self.assertEqual(len(out), 1, "skills/conduct/SKILL.md の「やらないこと」に「  - 範囲の外は、」の行が 1 つでない")
        self.assertNotIn("(a)〜(c)", out[0], "skills/conduct/SKILL.md の範囲の外の箇条に、#115 で退いた「(a)〜(c)」が残っている")
        summary = "直しの差分を `interrogate` の 3 の観点で読むことだけを頼む（範囲は絞った差分で決めない）"
        self.assertIn(summary, section(conduct, "## 検証"), f"skills/conduct/SKILL.md の検証の条件 (5) の要約に「{summary}」が無い")

        def line(path, head):
            lines = [x for x in (ROOT / path).read_text(encoding="utf-8").splitlines() if x.startswith(head)]
            self.assertEqual(len(lines), 1, f"{path} に「{head}」で始まる行が 1 つでない（{len(lines)} 行）")
            return lines[0]

        reply = [x for x in section(conduct, "## 返答の形").splitlines() if x.startswith("4. 残る範囲")]
        self.assertEqual(len(reply), 1, "skills/conduct/SKILL.md の返答の形に「4. 残る範囲」の行が 1 つでない")
        for mark in ("Issue の候補〔開いている Issue に同じものが在れば、その番号〕と、外に出した 2 つの根拠と、Issue を探した語と結果〔探せなければ、そのこと〕",
                     "テスト・文・2 には示さない", "起票するかは聞かない", "「やらないこと」"):
            self.assertTrue(mark in reply[0], f"skills/conduct/SKILL.md の返答の形の 4 に「{mark}」が無い")

        point = "`conduct` の「やらないこと」"
        basis = "範囲の中か外かを決める基準（`conduct` の「やらないこと」の基準。出し方は `git diff <届ける先>...HEAD`）"
        narrowed = "絞った差分でなく `conduct` の「やらないこと」の基準"
        handed = "依頼の目的・完了の条件と基準も依頼文で渡し、範囲の中か外かは、" + narrowed
        excluded = "（PR のレビュアーが「この PR で直さなくてよい」と書いた指摘の候補を除く）"
        verify, interrogate, deliver = (f"skills/{n}/SKILL.md" for n in ("playbook-verify", "interrogate", "playbook-deliver"))
        places = ((verify, "下の「検証」の、その対象の形で確かめる。", ("`git diff <届ける先>...HEAD` と PR の本文",), "playbook-verify の「確かめる」"),
                  (verify, "**前例を写す変更。**", (point,), "playbook-verify の前例を写す変更"),
                  (verify, "- **直す:**", (point,), "playbook-verify の成果物の検証の「直す」"),
                  (verify, "- **範囲の外れは、言い直さずに外す:**",
                   (point, "自分で足したものは差分から外して閉じ（候補も 2 つも要らない）",
                    "欠陥・食い違いは入口の返答の 4 に Issue の候補として、候補の 2 つとともに書く",
                    "2 つを書けない欠陥・食い違いは範囲の中として「直す」に入れる",
                    "（出す前に開いている Issue を探すことも、`conduct` の「やらないこと」に従う。"),
                   "playbook-verify の成果物の検証の「範囲の外れ」"),
                  (verify, "扱いはこの 3 つだけで", (point,), "playbook-verify の成果物の検証の「扱いはこの 3 つだけ」"),
                  (verify, "- 4 の各項目と、2 に書いた",
                   (point, "4 に Issue の候補（開いている Issue に同じものが在って、その番号を書いた項目を含む。以下同じ）として書かれ、次の照合を通れば閉じたものとし",
                    "範囲の外の欠陥・食い違いの候補ごとに" + excluded + "、`conduct` の「やらないこと」の候補の 2 つを、依頼の目的と、その基準（届ける先との merge-base から HEAD までの差分）に、範囲の中の (a)〜(d) のそれぞれについて照らす",
                    "(b) は、差分が直した欠陥ごとに、監査役が自分で根の性質を 1 文に書き（書き方は `principle-fix-root-causes`。差分が欠陥を直していなければ、そう判定する）",
                    "候補の欠陥がその性質を持つかを判定する",
                    "（持つなら、道具や書き方が違っても同じ欠陥）",
                    "2 つが書かれていない・照らせない・範囲の中と判定した候補があれば、閉じていない残りとして差し戻す（`deliver` は `no`）",
                    "根拠が「触っていない」「差分の外に在る」だけの候補は、照らせない候補として差し戻す",
                    "候補の 2 つを照らす候補ごとに、開いている Issue を探した結果（探した語と結果、または探せなかったこと）が書かれているかも見る",
                    "監査役は GitHub を読めないので、同じ Issue が在るかまでは確かめない",
                    "書かれていなければ、整える点として報告に並べる（`deliver` は変えない。探しても成果物は変わらないため）"),
                   "playbook-verify の返す前の判定の「4 の各項目と…」"),
                  (verify, "- 危険度の宣言:", ("届ける変更の全体（届ける先との merge-base から HEAD まで。",), "playbook-verify の返す前の判定の危険度の宣言"),
                  (verify, "審査の深さと周回は", ("範囲の外の候補の照合に通らない候補があるときも `no` にする",
                                               "候補の 2 つを照らす候補ごとの、開いている Issue を探した結果が書かれていない（探していないものを含む）だけなら、確かめの手順を行っていないことに数えず、返答の下書きの整えとして `yes` で並べる"), "playbook-verify の返す前の判定の `no` の基準"),
                  (verify, "監査役は、HEAD をもう動かさないと決めてから",
                   ("範囲の外の候補の照合も、毎回、候補の全部" + excluded + "を、前の監査の commit からの差分でなく `conduct` の「やらないこと」の基準で判定させる",),
                   "playbook-verify の監査の立て直し"),
                  (verify, "push・PR の前と返す前に、", ("依頼の目的と完了の条件と、" + basis,), "playbook-verify の監査役に渡すもの"),
                  (verify, "> 変更は `git diff ＜届ける先＞...HEAD`（届ける先との merge-base から HEAD まで。",
                   ("PR なら全部の往復の commit を含む", "指摘が範囲の中か外かは、この差分の全体と、資料の依頼の目的・完了の条件で決める",
                    "同じ仕事の前の往復で入ったものは、前から在るものではない"),
                   "playbook-verify の成果物の検証役の雛形の差分の行"),
                  (verify, "> 資料: ＜依頼の目的と完了の条件、", (), "playbook-verify の成果物の検証役の雛形の資料の行"),
                  (verify, "信じてよい条件: ", ("依頼の目的と完了の条件と、" + basis, "新しい後退は探させない。" + handed),
                   "playbook-verify の条件 (5) の子の依頼と直しの確かめ"),
                  (verify, "直しは 1 つにまとめる。", ("直しの差分だけを見させる（" + handed,), "playbook-verify の確かめ役"),
                  (deliver, "- **PR のレビューに応える",
                   (point, "`<前回のレビューの commit>..HEAD`）に絞るよう頼む（読む範囲を絞るだけで、指摘が範囲の中か外かは、" + narrowed,
                    "PR の base との merge-base から HEAD まで", "前の往復で入ったものは、前から在るものではない"),
                   "playbook-deliver の「PR のレビューに応える」"),
                  (interrogate, "- 利用者が指したファイルや差分があればそれ。",
                   ("届ける先との merge-base からの差分（`git diff <届ける先>...HEAD`。範囲の中か外かを決める基準で、" + point,),
                   "interrogate の 1 の範囲"),
                  (interrogate, "- 意図の段落と、見る範囲（コマンドとパス）。",
                   ("依頼の目的と完了の条件と、" + basis, "範囲の中か外かは、この基準で決めさせる"), "interrogate の 3 の依頼文に入れるもの"),
                  (interrogate, "- **指摘に重さと由来を付ける。**",
                   (point, "Pre-existing（変更より前からあったコードへの指摘。「変更」は `conduct` の「やらないこと」の基準の、届ける仕事の全体",
                    "同じ仕事の前の周・前の往復で入ったものは入らない", "範囲の中の (a)〜(d) のどれにも当たらず、候補の 2 つを書けるものだけ",
                    "入口の返答の 4 に Issue の候補として書く（出す前に開いている Issue を探すことも、`conduct` の「やらないこと」に従う）"),
                   "interrogate の 5 の「指摘に重さと由来を付ける」"),
                  (interrogate, "- **次の周を起こすのは", ("範囲の中か外かは、" + narrowed + "で決める",), "interrogate の 5 の次の周の範囲"),
                  ("skills/principle-never-block-on-the-human/SKILL.md", "- 依頼の範囲の問題はその場で直して報告する。", (point,),
                   "principle-never-block-on-the-human の範囲の外の問題の行"),
                  ("AGENTS.md", "| 依頼の範囲の外で見つけたことは、同じ仕事で直さず", (point,), "AGENTS.md の規則の表の #104 の行"),
                  ("AGENTS.md", "| 範囲の外の候補の根拠は、", ("範囲の中の (a)〜(d) のそれぞれに当たらないことを書かせ（(b) は直した欠陥と並べる）",
                                                         "候補に出す前に開いている Issue を探させ", "監査役が同じ形で照らす", "#123",
                                                         "`test_the_boundary_of_the_request_is_defined_in_conduct_and_the_other_skills_point_to_it`",
                                                         "`test_an_auditor_is_told_to_judge_every_item_of_the_skill_whatever_the_prompt`"),
                   "AGENTS.md の規則の表の #123 の行"))
        for path, head, marks, where in places:
            text = line(path, head)
            for mark in marks:
                self.assertTrue(mark in text, f"{where}（{path}）に、境の句「{mark}」が無い")

        texts = {p.parent.name: p.read_text(encoding="utf-8") for p in sorted((ROOT / "skills").glob("*/SKILL.md"))}
        texts["AGENTS.md"] = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        retired = {"#104": ("範囲の外で見つけた穴も", "範囲の外の穴を次の依頼に回さない", "起票は利用者に確認する", "起票の許可を返答の 4(b) で聞く"),
                   "#115": ("4 に Issue の候補として書かれていれば閉じたものとし", "`git diff ＜基点＞..HEAD`", "作業ブランチなら基点からの差分",
                            "足したものは外して Issue の候補に書く"),
                   "#123": ("(2) この変更が無くても在り（基準の差分が持ち込んだものでない根拠）、(d) に当たらないこと",
                            "範囲の中の (d) に当たらず、候補の 2 つを書けるものだけ")}
        for name, text in texts.items():  # 退いた文（#104: 範囲の外を同じ仕事で直させる・起票を利用者に確認させる。#115: 照合なしで閉じる・基点からの差分で範囲を見る。#123: (d) だけを照らす）
            for issue, olds in retired.items():
                for old in olds:
                    self.assertFalse(old in text, f"{name} に、{issue} で退いた句「{old}」が残っている")


    def test_delegate_says_a_refused_launch_leaves_a_rejected_record_to_wait_on(self):
        """起動を拒んだ launcher は --out に rejected の記録を書き、拒んだ記録だけの --out は次の起動が消してから進む（#112）。delegate の
        「待ち方と止め方」に、その文の目印の句が在り、退いた句（拒んだ launcher は --out を作らない・同じ --out は拒まれる）が無いことを見る。
        守らない範囲: 目印の句を残したまま意味を変える書き換えと、句の周りの文は見ない。ほかの節・スキルの文と、読んだモデルが従うかも見ない。"""
        text = (ROOT / "skills" / "delegate" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("\n### 待ち方と止め方\n"), 1, "skills/delegate/SKILL.md に見出し「### 待ち方と止め方」が 1 回でない")
        start = text.index("\n### 待ち方と止め方\n") + 1
        stop = text.find("\n### ", start)
        waiting = text[start:stop if stop >= 0 else len(text)]
        for mark in ("`--out` に `status` が `rejected` の記録", "が `ok` でなければ", "同じ `--out` で打ち直す",
                     "拒んだ記録だけの `--out` は、launcher が消してから進む", "`--out` を渡さなかったか"):
            self.assertIn(mark, waiting, f"delegate の「待ち方と止め方」に、拒んだ起動の句「{mark}」が無い")
        for old in ("`--out` を作らないか、在った `--out` に触れない", "同じ `--out` は、もう在るので拒まれる"):
            self.assertNotIn(old, text, f"delegate に、#112 で退いた句「{old}」が残っている")

    def test_the_waits_on_launchers_and_own_commands_pass_the_writers_pid(self):
        """背景の launcher と、指揮者が背景で流すコマンドを待つ --wait には、書き手の pid を --pid で渡す（渡さないと、記録を書かずに
        止まった launcher に、上限〔対話では 1800 秒〕まで気づかなかった。#120）。delegate の「待ち方と止め方」の 2 つの形の箇条
        （launcher を背景に回す形と、自分で流すコマンドの形）がそれぞれの --pid の句を持ち、conduct・explore の「launcher の子も同時に
        待つなら」の文が --pid を持つことを見る。
        守らない範囲: 句の周りの文の意味、ほかの箇所の --wait の書き方、読んだモデルが --pid を渡すかは見ない。"""
        delegate = (ROOT / "skills" / "delegate" / "SKILL.md").read_text(encoding="utf-8")
        forms = (("- launcher は子が終わるまで戻らない。", "--pid <out> <pid のファイル>"),
                 ("- Claude Code の指揮者が自分で流すコマンドのうち、", "`--pid <終了コードのファイル> <pid のファイル>`"))
        for start, phrase in forms:
            bullets = [line for line in delegate.splitlines() if line.startswith(start)]
            self.assertEqual(len(bullets), 1, f"skills/delegate/SKILL.md に「{start}」で始まる箇条が 1 つでない")
            self.assertIn(phrase, bullets[0], f"delegate の「{start}」の箇条が、--wait に書き手の pid を「{phrase}」の形で渡すと言わない")
        for name in ("conduct", "explore"):
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            start = "launcher の子も同時に待つなら、"
            self.assertEqual(text.count(start), 1, f"skills/{name}/SKILL.md に「{start}」が 1 回でない")
            at = text.index(start)
            sentence = text[at:text.index("。", at) + 1]
            self.assertIn("`--pid <out> <pid のファイル>`", sentence, f"skills/{name}/SKILL.md の「{start}」の文が、launcher の pid を渡すと言わない: {sentence}")


class TestWorkflows(unittest.TestCase):
    """CI の定義（.github/workflows）。"""

    def test_ci_jobs_have_room_for_the_slow_macos_runners(self):
        """macOS の job は、成功した実行で 8〜12.9 分かかり（2026-11。0.24.0 でテストが増えた後の最長が 12.9 分）、日によって 1〜2 割揺れる。
        下限は、その最長の 3 倍（38.7 分）を切り上げた 39 分。上限 10 分では全部通るテストが 3 回続けて打ち切られた（2026-11）。
        見るのは、ファイルの中の「timeout-minutes:」の後に、空白と、引用符 1 つまでを挟んで、数字が続く形だけ（数字は 10 進の数として読む）。
        守らない範囲: ほかの書き方の上限（式 ${{ }}、符号つき、引用符の中の空白、鍵を引用符で囲む、など）と、上限を書かない job
        （既定は 360 分）は見ない。ファイルの文字を見るだけなので、step ごとの上限や、コメントの中の timeout-minutes でも落ちる
        （job の上限でなくても）。"""
        files = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        self.assertTrue(files)
        for p in files:
            for m in re.finditer(r"timeout-minutes:\s*[\"']?(\d+)", p.read_text(encoding="utf-8")):  # 引用符で書いた数も見る
                self.assertGreaterEqual(int(m.group(1)), 39, f"{p.name} の timeout-minutes: {m.group(1)}。最も遅い OS（macOS）の成功した実行の最長を "
                                        "gh run list・gh run view で見て、その 3 倍以上にする。テストを削って合わせない")

    def test_ci_also_runs_the_tests_with_the_temporary_place_under_a_symlink(self):
        """macOS の一時ディレクトリは symlink の下にあり、解く前と解いた道筋を比べるテストの誤りが、macOS の CI で何度か落ち（0.24.0 など）、
        0.28.0 の前にも手元で同じ形を作って見つかった。Linux の job でも、TMPDIR を symlink にした道筋で全テストを回す。見るのは、workflow に ln -s と、
        その道筋を TMPDIR にして、テストの名前で絞らずに tests/run.py を回す行があることだけ（その step が実際に動くか、どの job で動くかは見ない。
        コメントにした行、if: false の step、ln -s の行き先が違う形でも通る）。"""
        text = "\n".join(p.read_text(encoding="utf-8") for p in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")))
        link = re.search(r"ln -s \S+ (\S+)", text)
        self.assertTrue(link, "workflow に、一時の置き場の symlink を作る ln -s が無い")
        self.assertRegex(text, r"(?m)TMPDIR=" + re.escape(link.group(1)) + r" python3 -B tests/run\.py(?: -j \d+)?$")


def script_literals(src, docstrings=True):
    """ソースの文字列のリテラルを、1 つずつ (囲む関数の名前, 文字列) で並べる。隣り合う文字列の継ぎは 1 つ、f 文字列は全体で 1 つ
    （値の所は \0。f 文字列の直下の定数の切れ端は別に数えない）。f 文字列の {…} の式の中と書式の指定（format_spec。それ自身も
    f 文字列）は普段どおりたどり、その中の文字列は別のリテラルとして数える。囲む関数は最も内側の def の名前で、関数の外は None。
    docstrings が偽なら、モジュール・クラス・関数の docstring を除く。"""
    import ast
    tree = ast.parse(src)
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    docs = set() if docstrings else {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, owners) and ast.get_docstring(n, clean=False) is not None}
    out = []

    def visit(node, scope):
        if isinstance(node, ast.JoinedStr):
            out.append((scope, "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "\0" for v in node.values)))
            for v in node.values:
                if isinstance(v, ast.FormattedValue):
                    visit(v.value, scope)
                    if v.format_spec is not None:
                        visit(v.format_spec, scope)
            return
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docs:
                out.append((scope, node.value))
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node.name
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
    visit(tree, None)
    return out


def script_strings(src, docstrings=True):
    """script_literals の文字列だけ。"""
    return [s for _, s in script_literals(src, docstrings)]


def readme_headings(text):
    """README の見出しを (段, 名前) で並べる。コードブロックの中の行は見出しにしない。"""
    found, fence = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        elif not fence and (m := re.match(r"(#{1,6})\s+(.*?)\s*#*\s*$", line)):
            found.append((len(m.group(1)), m.group(2)))
    return found


def defined_tests():
    """tests/*.py が定義するテストの名前（def test_…・class Test…）。"""
    defined = set()
    for path in (ROOT / "tests").glob("*.py"):
        defined |= set(re.findall(r"(?:def|class)\s+((?:test_|Test)\w+)", path.read_text(encoding="utf-8")))
    return defined


class TestRulesTable(unittest.TestCase):
    """AGENTS.md の「規則と強制するもの」の行は、短い規則（経緯は括弧で短く）と強制するものの名前だけにする。見るのは行の長さと、名指ししたテストの名前の実在だけ。
    行として数えるのは「| 」で始まる行だけで、先頭の「| 」を落とした行は数えない。欄は最初の「 | 」で分けるので、
    コードの中の「 | 」で欄の長さを取り違えることがある（守らない）。"""

    def rows(self):
        text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        section = text[text.index("## 規則と強制するもの"):text.index("## commit")]
        rows = [line for line in section.splitlines() if line.startswith("| ") and not line.startswith("| 規則 |")]
        self.assertTrue(rows, "規則の表が見つからない")
        return rows

    def test_rules_table_rows_stay_short(self):
        for row in self.rows():
            rule, enforce = (cell.strip() for cell in row.split(" | ", 1))
            self.assertLessEqual(len(rule), 260, f"規則の文が長い: {rule[:40]}")
            self.assertLessEqual(len(enforce), 360, f"強制するものの文が長い: {rule[:40]}")

    def test_tests_named_in_the_rules_table_exist(self):
        """表が名指しするテストの名前（test_…・Test…）は、tests/ に在る（名前を変えたら表も直す）。"""
        named = set(re.findall(r"`((?:test_|Test)\w+)`", "\n".join(self.rows())))
        self.assertTrue(named)
        self.assertEqual(named - defined_tests(), set())


class TestReadmeSections(unittest.TestCase):
    def test_sections_the_scripts_point_users_to_exist_in_the_readme(self):
        # launcher と work.py は、専用ログインが無いときに README の節の名前を示す。見出しを変えて文だけが古くならないように。
        # 守らない範囲: 「README の「X」の「Y」」の形でない書き方（「README の X 節」など）、+ でつないだ文字列、f 文字列の値で入れた名前は拾わない
        headings = readme_headings((ROOT / "README.md").read_text(encoding="utf-8"))
        named = []
        for script in ("launch.py", "work.py"):
            for s in script_strings((ROOT / "scripts" / script).read_text(encoding="utf-8")):
                named += [(script, top, sub) for top, sub in re.findall(r"README の「([^」\0]+)」(?:の「([^」\0]+)」)?", s)]
        self.assertTrue(named, "scripts が README の節を指す文が見つからない（文の形が変わった）")
        for script, top, sub in named:
            self.assertIn((2, top), headings, f"{script} が指す README の節「{top}」が無い")
            if sub:
                at = headings.index((2, top))
                body = []
                for level, name in headings[at + 1:]:
                    if level <= 2:
                        break
                    body.append((level, name))
                self.assertIn((3, sub), body, f"{script} が指す README の「{top}」の「{sub}」が無い")


def quoted_keys():
    """スキル（skills/*/SKILL.md）と README.md が「…」で引く句を、(文書の道筋, 行番号, 引いた句, key) で並べる。key は、引いた句を
    置き換えの印（<…>・…・（…））で切った、いちばん長い切れ端。8 字に満たない key は除く。"""
    for doc in [*sorted((ROOT / "skills").glob("*/SKILL.md")), ROOT / "README.md"]:
        for n, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for q in re.findall(r"「([^」]+)」", line):
                key = max((part.strip() for part in re.split(r"<[^>]*>|…|（[^）]*）?", q)), key=len)
                if len(key) >= 8:
                    yield doc.relative_to(ROOT), n, q, key


def folder_literals(folder):
    """folder/*.py の、docstring を除く文字列のリテラルを、(箇所の名前, 文字列) で並べる。箇所の名前は「ファイル名 の 囲む関数」で、
    関数の外は「ファイル名 の関数の外」。"""
    return [(f"{f.name} の {scope}" if scope else f"{f.name} の関数の外", s)
            for f in sorted((ROOT / folder).glob("*.py")) for scope, s in script_literals(f.read_text(encoding="utf-8"), docstrings=False)]


# 「…」で引かれるが補助コードの出す文でない語。箇所の表に載せない（下の test_each_place_that_prints_a_quoted_phrase_has_a_test_or_a_reason）
NOT_PRINTED = {
    "interrogate": "interrogate の description の「「interrogate」と頼まれたとき」は、利用者がスキルを起動する語で、補助コードの文を引いて"
                   "いない。scripts でこの語を含むのは、素の \"interrogate\"（launch.py の役割の鍵と役割の名前、launch.py・work.py の記録の"
                   "欄の名前）、引数の名前 --interrogate とそれを言う使い方・拒否の文、記録の欄を並べる文（host・cwd・…・interrogate・audit）、"
                   "スキルの名前として言う案内・拒否の理由・監査役の約束の文（「interrogate の 5」「interrogate を通す」など）で、どれもこの引き方が"
                   "指す文ではない",
}

# 「…」で引かれる句（key）を出す箇所が scripts に 2 つ以上在る key の、箇所ごとの表。箇所は「ファイル名 の 囲む関数」で、値は、その箇所の
# リテラル 1 つにつき 1 項目（項目の数が、その箇所のリテラルの数）。項目は、その箇所の文を見ているテストの名前（test_…）か、見るテストが
# 無い理由。同じ箇所の項目の順は、リテラルの順と対応させない（行番号を持たないため）。テストの名前は、その箇所の句だけを変えると落ちること
# を、表を書くときに手で確かめる（この検査は確かめない）。
QUOTED_PLACES = {
    "専用ログインが無い": {  # delegate の「理由が専用ログインの不足（「専用ログインが無い」…）なら」（launcher の problems の理由）
        "launch.py の missing_login": ("test_a_missing_claude_login_says_how_to_set_it_up",
                                       "test_only_a_missing_login_marks_the_record_even_when_the_cli_is_not_on_the_path",
                                       "test_only_a_missing_login_marks_the_record_even_when_the_cli_is_not_on_the_path"),
        "work.py の integrate": ("関門の理由の中の例示「（専用ログインが無いなど）」。delegate が名指しするのは launcher の problems の理由",),
        "work.py の op_step": ("関門の理由の中の例示「（専用ログインが無いなど）」。delegate が名指しするのは launcher の problems の理由",),
    },
    "コマンドは走っていない": {  # playbook-deliver の「出力に「コマンドは走っていない」があれば、走っていない（起動できなかった、起こす前に止められた）」
        "work.py の op_run": ("test_a_supervisor_that_cannot_start_closes_the_op",),
        "work.py の supervise": ("test_a_stop_before_the_command_starts_does_not_start_it", "test_a_command_that_cannot_start_is_recorded_as_failed"),
    },
    "done を書けない": {  # playbook-deliver の「出力の JSON に `op` が無く、`reason` が「done を書けない」なら」
        "work.py の supervise": ("test_an_unreadable_record_still_returns_the_result",
                                 "標準エラーへの警告。playbook-deliver が名指しするのは出力の JSON の reason"),
    },
    "op run の外部操作がまだ動いている": {  # playbook-session-pickup の claim の「拒否（終了コード 3）」の「理由が「op run の外部操作がまだ動いている」なら」
        "work.py の claim_at": ("test_killing_the_supervisor_with_sigkill_does_not_let_the_op_run_twice",),
        "work.py の pending_while": ("claim の中で記録が壊れていたときの理由（終了コード 1）。playbook-session-pickup が名指しするのは claim の終了コード 3 の拒否",),
        "work.py の integrate": ("test_integrate_waits_for_an_op_run_in_the_checkout_without_offering_to_take_its_lease",),
        "work.py の op_run": ("同じ作業場所の op run の拒否（終了コード 4）。playbook-session-pickup が名指しするのは claim の終了コード 3 の拒否",),
        "work.py の dispatch": ("release の拒否（終了コード 4）。playbook-session-pickup が名指しするのは claim の終了コード 3 の拒否",
                                "op begin・op done の拒否（終了コード 4）。playbook-session-pickup が名指しするのは claim の終了コード 3 の拒否"),
    },
    "生きた担当がいる": {  # playbook-session-pickup の claim の拒否の「「生きた担当がいる」は」
        "work.py の claim_at": ("test_a_live_lease_is_refused_without_the_declaration_and_names_the_way_to_take_it",),
        "work.py の integrate": ("test_integrate_refuses_a_held_target_with_its_holder_expiry_and_a_way_on_that_works",),
    },
    "対応する・記録のみ・退ける": {  # playbook-verify の「記録の雛形の欄と launcher の案内は「対応する・記録のみ・退ける」の語を並べる」
        "launch.py の launch_main": ("test_the_record_names_the_commit_the_child_saw_only_when_the_tree_matches_it",),
        "work.py の関数の外": ("test_the_triage_is_needed_even_when_no_review_is_declared",),
    },
}


class TestQuotedOutputs(unittest.TestCase):
    def test_what_the_scripts_print_and_the_skills_quote_is_looked_at_by_a_test(self):
        """スキル（skills/*/SKILL.md）と README.md が「…」で引く句のうち、scripts/*.py の文字列の定数に在る 8 字以上のものは、
        tests/*.py の文字列の定数にも在る。手引きは、補助コードの出す文を引いて、読者に次の手を決めさせる（「理由が『…』なら」
        「『…』（終了コード 2）で拒まれる」）。その文が変わると案内が黙って切れるので、文を見るテストを置かせる（引いた文を見るテストが
        無いまま、手引きに入った）。引いた句は、置き換えの印（<…>・…・（…））で切り、いちばん長い切れ端で照らす。docstring は、
        scripts の側では出す文でなく、tests の側では照合でないので、どちらも数えない。
        守らない範囲: 文字列が tests に在ることだけを見る（assert しているかは見ない）。同じ句を出す箇所が scripts に複数あるときに、
        箇所ごとに見るテストか理由があるかは、この検査でなく test_each_place_that_prints_a_quoted_phrase_has_a_test_or_a_reason が見る。
        scripts の文字列の定数が補助コードの出す文かどうかは見分けない（記録の欄の名前やただの語も、
        補助コードの文を引いたのでない「…」も、scripts の文字列に在れば数える）。tests の側は、1 つの文字列の定数に続けて在る句だけを
        数える（f 文字列の値や + で継いで作る句は、在ると数えない）。「」でない引き方（バッククォート・言い換え）、終了コード、8 字に
        満たない句（置き換えの印で切れて 8 字に満たなくなる句を含む）は見ない。"""
        scripts, tests = [s for _, s in folder_literals("scripts")], [s for _, s in folder_literals("tests")]
        quoted, missing = 0, []
        for doc, n, q, key in quoted_keys():
            if not any(key in s for s in scripts):
                continue
            quoted += 1
            if not any(key in s for s in tests):
                missing.append(f"{doc}:{n}: 「{q}」")
        # 下限は、引き方か拾い方が変わって大きく減れば落ち、手引きの句をいくつか言い換えただけでは落ちない値
        self.assertGreaterEqual(quoted, 12, "スキルと README が「」で引く補助コードの文が、ほとんど見つからない。引き方か拾い方が変わったので、この検査の拾い方を直す")
        if missing:
            self.fail("スキルか README が「」で引く補助コードの文を、どのテストも見ていない。それぞれの文を assert するテストを tests に足す:\n"
                      + "\n".join(missing))

    def test_each_place_that_prints_a_quoted_phrase_has_a_test_or_a_reason(self):
        """スキルと README が「…」で引く句（key。拾い方は上の検査と同じ quoted_keys）を出す箇所が scripts に 2 つ以上在れば、その箇所の
        集まりと数が、表 QUOTED_PLACES と同じ。1 か所をテストが見ていれば上の検査は通るので、引かれた句を出す箇所を scripts に足したとき、
        複数の箇所が出す句を手引きが新しく引いたときに、その箇所を見るテストが無いまま通っていた（#82）。表は、箇所ごとに、その箇所の文を
        見るテストの名前か、見るテストが無い理由（手引きがその箇所の文を名指ししない、など）を持つ。テストを足すのは手引きが名指しする箇所
        だけ（名指ししない文まで縛ると、文を直すたびにテストの直しが続く）。名指ししない箇所は、既に見ているテストがあればその名前を、
        無ければ理由を書く。
        箇所は、key を含む scripts/*.py の文字列のリテラル 1 つ（docstring を除く。f 文字列は全体で 1 つで、{…} の式の中の文字列は別の 1 つ。隣り合う文字列の継ぎも 1 つ）で、
        名前は「ファイル名 の 囲む関数」（関数の外は「の関数の外」）。行番号は使わない（行が動くたびに表が落ちないように）。表に在って
        実物に無い key・箇所（箇所が消えた、1 つに減った）も落とす。表のテストの名前が tests に無ければ落ちる。箇所の値が tuple でない（項目が 1 つの括弧のカンマを忘れた）とき、空・空白だけの
        項目と、識別子の形（前後の空白を除いて ASCII の英数字と _ だけ）なのに tests に定義されたテスト（def test_…）の名前と前後の
        空白まで含めて一致しない項目も落とす（理由は日本語の文なので、識別子の形にならない）。理由の文の中の test_ で始まる語
        （前が ASCII の英数字・_ でない位置からの test_[A-Za-z0-9_]+）も、どれも定義されたテストの名前でなければ落とす（理由の中で実在する
        テストに触れるのは通る）。テストの名前だけを・などで 2 つ以上並べた項目も落とす（項目は、リテラル 1 つにテストの名前 1 つか理由 1 つ）。関数の名前を変えた・リテラルを別の関数へ
        移しただけ（文を変えていない）でも、元の箇所の「無くなり」と新しい箇所の「表にこの箇所が無い」の組で落ちる。補助コードの出す文でない語は、
        表でなく NOT_PRINTED に理由とともに置く（その語が引かれなくなるか、箇所が 1 つ以下になれば落とす）。
        守らない範囲: 表のテストが、その箇所の文を本当に見ているかは確かめない（表を書くときに、その箇所の句だけを変えて落ちることを
        手で確かめる）。手引きがその箇所の文を名指しするかは、人が手引きの文を読んで決める（機械では決めない）。同じ関数の中で
        リテラルが入れ替わっても（数が同じなら）落ちない。句を + で継いで作る箇所は、key が 1 つのリテラルに入らないので箇所に数えない。箇所が 1 つだけの key は、上の検査だけが見る。"""
        literals = folder_literals("scripts")
        places, quoted_at = {}, {}
        for doc, n, q, key in quoted_keys():
            found = Counter(place for place, s in literals if key in s)
            if sum(found.values()) >= 2:
                places[key] = found
                quoted_at.setdefault(key, {})[f"{doc}:{n}"] = None  # 同じ行が 2 回引いても 1 つ

        def listing(found):
            return "、".join(f"{place} に {count} つ" for place, count in sorted(found.items()))

        problems, grown = [], False
        for word in NOT_PRINTED:
            if word not in places:
                problems.append(f"除く語「{word}」は、もう「…」で引かれていないか、scripts でそれを出す箇所が 1 つ以下になった。"
                                "NOT_PRINTED からこの語を消す")
        for key in sorted((places.keys() - NOT_PRINTED.keys()) | QUOTED_PLACES.keys()):
            # tuple でない値（カンマを忘れた ("理由")）は、字数を項目の数にしないよう 1 つと数え、下で形の誤りとして挙げる
            table = Counter({place: len(items) if isinstance(items, tuple) else 1 for place, items in QUOTED_PLACES.get(key, {}).items()})
            if key not in places:
                problems.append(f"表の「{key}」は、もう「…」で引かれていないか、scripts でそれを出す箇所が 1 つ以下になった。"
                                "QUOTED_PLACES からこの key の行を消す")
            elif key not in QUOTED_PLACES:
                grown = True
                problems.append(f"「{key}」（{'、'.join(quoted_at[key])} が引く）を出す箇所が scripts に {sum(places[key].values())} か所"
                                f"（{listing(places[key])}）在るのに、QUOTED_PLACES にこの key が無い。箇所ごとに、テストの名前か理由を表に書く")
            elif places[key] != table:
                for place in sorted(places[key].keys() | table.keys()):
                    got, want = places[key][place], table[place]
                    if got > want:
                        grown = True
                        problems.append(f"「{key}」（{'、'.join(quoted_at[key])} が引く）を出す箇所が、{place} に {got} つ在るのに、"
                                        + (f"表は {want} つ。" if want else "表にこの箇所が無い。") + "増えた箇所の、テストの名前か理由を表に足す")
                    elif got < want:
                        problems.append(f"「{key}」を出す箇所が、{place} " + (f"に {got} つになり" if got else "から無くなり") + f"、表は {want} つ。"
                                        "消えた箇所の項目を表から消す（その箇所を見ていたテストの名前も外す）")
        tests_defined = {name for name in defined_tests() if name.startswith("test_")}
        for key, table in QUOTED_PLACES.items():
            for place, items in table.items():
                if not isinstance(items, tuple):
                    problems.append(f"表の「{key}」の {place} の値が tuple でない（{type(items).__name__}）。項目が 1 つなら、"
                                    "括弧の閉じの前のカンマ（(\"…\",)）を確かめる")
                    items = (items,) if isinstance(items, str) else ()
                for item in items:
                    if not item.strip():
                        problems.append(f"表の「{key}」の {place} に、空か空白だけの項目がある。その箇所の文を見るテストの名前か、"
                                        "見るテストが無い理由を書く")
                    elif re.fullmatch(r"[A-Za-z0-9_]+", item.strip()) and item not in tests_defined:
                        problems.append(f"表の「{key}」の {place} が挙げるテスト「{item}」が、tests に定義されたテスト（def test_…）の"
                                        "名前のどれとも、前後の空白まで含めて一致しない。名前を変えたなら表を直し、消したなら、その箇所の文を"
                                        "見るテストを足すか、見るテストが無い理由を書く")
                    else:
                        names = re.findall(r"(?<![A-Za-z0-9_])test_[A-Za-z0-9_]+", item)
                        for name in names:
                            if name not in tests_defined:
                                problems.append(f"表の「{key}」の {place} の項目「{item}」の中の {name} が、tests に定義されたテスト"
                                                "（def test_…）の名前でない。名前を変えたなら表を直し、消したなら、その箇所の文を見るテストを"
                                                "足すか、見るテストが無い理由を書く")
                        if len(names) >= 2 and not re.search(r"\w", re.sub(r"(?<![A-Za-z0-9_])test_[A-Za-z0-9_]+", "", item)):
                            problems.append(f"表の「{key}」の {place} の項目「{item}」は、テストの名前だけを並べている。項目は、リテラル 1 つに"
                                            "テストの名前 1 つか理由 1 つ（名前を・などで並べず、見るテストが 2 つなら、どちらか 1 つを書く）")
        if problems:
            self.fail("scripts で「…」の句を出す箇所と、tests/test_distribution.py の表 QUOTED_PLACES が合わない:\n"
                      + "\n".join(f"- {p}" for p in problems)
                      + ("" if not grown else "\n文を移した・関数の名前を変えただけなら、表の箇所の名前を直す。"
                      "増えた箇所は、その句を引く手引きの文が、どのコマンドのどの拒否・出力を指すかを読み、その箇所の文を名指しするかを決める。"
                      "名指しするなら、既にその箇所の文を見ているテストがあればその名前を、無ければ、その箇所の句だけを変えると落ちるテストを"
                      "足して（変えて落ちることを確かめる）その名前を、表に書く。"
                      "名指ししないなら、テストは足さずに、既に見ているテストがあればその名前を、無ければ見るテストが無い理由を表に書く。"))


if __name__ == "__main__":
    unittest.main()
