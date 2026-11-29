"""担当の貸し出しと外部操作の記録（scripts/work.py）: 二重書き込みの拒否、旧担当の停止、結果が分からない操作の照合。"""

import errno
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); import process_limit  # noqa: E402,F401  テストに上限を掛ける（直に走らせても）

WORK = Path(__file__).resolve().parents[1] / "scripts" / "work.py"

# 来るはずのものを待つ上限（秒。#102）。wait_done は約 10 秒の上限で、macOS の CI で切れた。macOS で間に合った回の所要は測れていないので、
# 3 倍の基にする実測が無く、切れた上限の 6 倍に置いた。手元で 30 倍ほど遅くした機械でも、待ちの最大は 10 秒未満だった。
WAIT = 60


def until(cond):
    """cond() が真を返すまで、見るたびに 0.05 秒置いて見直し、その値を返す。WAIT 秒を過ぎたら None（落とすのは呼ぶ側）。来ればすぐ返るので、上限は通るテストの時間を延ばさない。"""
    end = time.monotonic() + WAIT
    while True:
        got = cond()
        if got:
            return got
        if time.monotonic() > end:
            return None
        time.sleep(0.05)


def with_risk(t, args):
    """--reviewed を渡す呼び出しに、push・pr に要る危険度の宣言（このテストの外の約束）を足す。宣言そのものを試すテストは auto_risk を偽にする。"""
    if "--reviewed" not in args or "--risk" in args or not getattr(t, "auto_risk", True):
        return args
    i = args.index("--") if "--" in args else len(args)
    return (*args[:i], "--risk", "低:テストの外", *args[i:])


FILLED_NOTE = ("# 作業の記録\n\n- 目的: テストの外\n- 制約: テストの外\n- できたと分かる確かめ方（述語）: テストの外\n"
               "- 指摘の扱い（審査の指摘ごとに、対応する・記録のみ・退ける と理由を、直す前に）: テストの外\n")


def decl(key):
    """push・pr に要る、届ける前の審査の宣言（このテストの外の約束）。"""
    return ("--reviewed", "none:テストの外", "--risk", "低:テストの外") if key.split(":")[0] in ("push", "pr") else ()


class TestWork(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "wt"
        self.dir.mkdir()
        # 利用者の全体の Git 設定（core.hooksPath・commit.gpgsign など）を読まない。
        # 切り離しそのものを確かめるテストは無い（外しても、全体の設定がテストの git の動きを変えない環境では落ちない）
        self.env = {**os.environ, "BB_WRIT_STATE_DIR": str(Path(self.tmp.name) / "state"), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def tearDown(self):
        self.tmp.cleanup()

    def w(self, *args):
        args = with_risk(self, args)
        p = subprocess.run([sys.executable, str(WORK), *args[:1], *args[1:], "--dir", str(self.dir)] if args[0] != "op" else
                           [sys.executable, str(WORK), "op", args[1], "--dir", str(self.dir), *args[2:]], env=self.env, capture_output=True, text=True)
        return p.returncode, json.loads(p.stdout)

    def expire(self, ago=1):
        record = next((Path(self.tmp.name) / "state" / "work").glob("wt-*")) / "lease.json"
        record.write_text(json.dumps({**json.loads(record.read_text()), "expires_at": time.time() - ago}))

    def test_second_claim_is_refused_while_first_is_live(self):
        rc, a = self.w("claim", "--holder", "A")
        self.assertEqual(rc, 0)
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual((rc, b["holder"]), (3, "A"))

    def test_a_live_lease_is_refused_without_the_declaration_and_names_the_way_to_take_it(self):
        """宣言の無い claim は、期限内の担当を今までどおり拒み（3）、残りの秒数と今の担当の previous を出す。利用者が持ち主は止まったと
        言ったときだけ取る手段は、reason でなく how に出す（launcher は reason を自分の拒否の文に載せ、「release してから立てる」と並ぶので。#95）。"""
        self.w("claim", "--holder", "A")
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual(rc, 3, b)
        self.assertEqual((b["ok"], b["holder"], b["previous"]), (False, "A", None), b)
        self.assertGreater(b["expires_in_s"], 19 * 60)
        self.assertIn("生きた担当がいる", b["reason"])  # playbook-session-pickup が引く
        self.assertNotIn("--holder-stopped", b["reason"])
        self.assertIn("--holder-stopped", b["how"])

    def test_a_declared_stopped_holder_gives_up_a_live_lease(self):
        """利用者が持ち主は止まったと言ったときの claim --holder-stopped は、期限内の担当を取り、理由を previous に残す。元の持ち主の
        次の renew・release・op は token の照合で拒まれる（読み取り専用の子を待っていただけの持ち主を誤って取ったときに、その持ち主が
        次に token を照らす操作で止まる。#95）。"""
        rc, a = self.w("claim", "--holder", "A")
        why = "利用者が、前の指揮者は利用枠の不足で止まったと言った"
        rc, b = self.w("claim", "--holder", "B", "--holder-stopped", f"  {why} ")
        self.assertEqual(rc, 0, b)
        self.assertEqual((b["previous"]["holder"], b["previous"]["stopped"]), ("A", why), b)
        self.assertGreater(b["previous"]["expired_at"], time.time())  # 期限内の担当だった
        for args in (("renew", "--token", a["token"]), ("op", "begin", "--token", a["token"], "--key", "local:x", "--what", "x"),
                     ("op", "run", "--token", a["token"], "--key", "local:y", "--what", "y", "--", sys.executable, "-c", "pass"),
                     ("release", "--token", a["token"])):
            self.assertEqual(self.w(*args)[0], 3, args[:2])
        self.assertEqual(self.w("status")[1]["holder"], "B")
        self.assertEqual(self.w("renew", "--token", b["token"])[0], 0)
        self.assertEqual(self.w("release", "--token", b["token"])[0], 0)

    def test_a_second_declaration_takes_the_lease_the_first_declaration_just_took(self):
        """守らない範囲を、意図した振る舞いとして示す: 宣言は、どの持ち主についての言葉かを照らさないので、同じ言葉を受けた 2 つ目の
        セッション（C）は、1 つ目（B）が宣言で取りたての担当も取る。取る前の宣言なしの拒否の previous には B の宣言が出る
        （#95）。取られた B の token の renew は拒まれる。"""
        self.w("claim", "--holder", "A")
        why = "利用者が、A は止まったと言った"
        rc, b = self.w("claim", "--holder", "B", "--holder-stopped", why)
        self.assertEqual(rc, 0, b)
        rc, seen = self.w("claim", "--holder", "C")
        self.assertEqual(rc, 3, seen)
        self.assertEqual((seen["holder"], seen["previous"]["holder"], seen["previous"]["stopped"]), ("B", "A", why), seen)
        rc, c = self.w("claim", "--holder", "C", "--holder-stopped", why)
        self.assertEqual(rc, 0, c)
        self.assertEqual(c["previous"]["holder"], "B")
        self.assertEqual(self.w("renew", "--token", b["token"])[0], 3)

    def test_the_lease_the_launcher_holds_for_a_writer_is_not_taken_even_when_declared(self):
        """launcher が書く子のために取った担当（--writer の印）は、期限内なら --holder-stopped でも取らない（書く子は token を照らさずに
        書き続ける。#95）。延ばしても同じ。期限が切れた後は、印を見ずに今までどおり取れ、宣言なしで取った担当は印も宣言も持たない。"""
        rc, a = self.w("claim", "--holder", "launcher x", "--writer")
        self.assertEqual(rc, 0, a)
        declared = ("--holder-stopped", "利用者が、持ち主は止まったと言った")
        for when, args in (("取った後", ()), ("取った後", declared), ("延ばした後", declared)):
            if when == "延ばした後":
                self.assertEqual(self.w("renew", "--token", a["token"])[0], 0)
            with self.subTest(when=when, declared=bool(args)):
                rc, b = self.w("claim", "--holder", "B", *args)
                self.assertEqual(rc, 3, f"{when}、印の担当を{'宣言つき' if args else '宣言なし'}の claim が取った: {b}")
                self.assertEqual((b["ok"], b["holder"]), (False, "launcher x"), b)
                self.assertIn("launcher が書く子のために持つ担当", b["reason"])  # playbook-session-pickup が引く
                self.assertGreater(b["expires_in_s"], 19 * 60)
        self.expire()
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual(rc, 0, b)
        self.assertNotIn("stopped", b["previous"], "宣言なしで取ったのに、previous に宣言の理由がある")
        rc, c = self.w("claim", "--holder", "C", "--holder-stopped", "利用者が、B は止まったと言った")
        self.assertEqual(rc, 0, f"宣言なしで取り直した担当に、印が残った: {c}")

    def test_an_empty_reason_for_the_declaration_is_refused(self):
        """--holder-stopped の理由が空（空白だけ）なら、取らずに 2 で返す。"""
        rc, a = self.w("claim", "--holder", "A")
        for why in ("", "   "):
            with self.subTest(why=why):
                rc, b = self.w("claim", "--holder", "B", "--holder-stopped", why)
                self.assertEqual((rc, b["ok"]), (2, False), b)
        self.assertEqual(self.w("status")[1]["holder"], "A")
        self.assertEqual(self.w("renew", "--token", a["token"])[0], 0)

    def test_rewritten_lease_does_not_lock_out_the_next_holder(self):
        # 書く子は作業場所の記録に書けるので、期限を遠い将来にした担当や壊れた担当で、親の取り直しを止められない
        rc, a = self.w("claim", "--holder", "child")
        record = next((Path(self.tmp.name) / "state" / "work").glob("wt-*")) / "lease.json"
        for forged in ({**json.loads(record.read_text()), "expires_at": time.time() + 10 * 365 * 86400}, {"holder": "child", "expires_at": "x"}):
            record.write_text(json.dumps(forged))
            rc, b = self.w("claim", "--holder", "parent")
            self.assertEqual(rc, 0, b)
        p = subprocess.run([sys.executable, str(WORK), "claim", "--dir", str(self.dir), "--holder", "x", "--lease", "100000"],
                           env=self.env, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)  # 上限を超える期限は受け付けない

    def test_expired_lease_can_be_taken_over_and_old_holder_is_stopped(self):
        rc, a = self.w("claim", "--holder", "A", "--lease", "0")  # すぐに期限切れ
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual((rc, b["previous"]["holder"]), (0, "A"))
        rc, r = self.w("renew", "--token", a["token"])  # 旧担当は止まる
        self.assertEqual(rc, 3)
        rc, r = self.w("op", "begin", "--token", a["token"], "--key", "push", "--what", "git push")
        self.assertEqual(rc, 3)
        self.assertEqual(self.w("release", "--token", a["token"])[0], 3)
        self.assertEqual(self.w("renew", "--token", b["token"])[0], 0)
        self.expire()  # 取った者の期限が切れても、元の token には戻らない（記録の token は取った者のもの）
        self.assertEqual(self.w("renew", "--token", a["token"])[0], 3)
        self.assertEqual(self.w("release", "--token", b["token"])[0], 0)
        self.assertEqual(self.w("renew", "--token", a["token"])[0], 3)  # 解放の後も

    def test_an_expired_lease_nobody_took_stays_with_its_holder(self):
        """期限は、止まった持ち主の担当をほかの者が取り直せるようにするためのもの。誰も取っていなければ、子を待っていただけの
        持ち主は、同じ token で続けられる（監査役を 22 分待った持ち主が、push の直前に締め出された。Issue #31）。"""
        rc, a = self.w("claim", "--holder", "A")
        record = next((Path(self.tmp.name) / "state" / "work").glob("wt-*")) / "lease.json"
        left = lambda: json.loads(record.read_text())["expires_at"] - time.time()  # noqa: E731
        self.expire()
        rc, r = self.w("renew", "--token", a["token"])
        self.assertEqual(rc, 0, r)
        self.assertGreater(left(), 19 * 60)  # 切れた担当を延ばす
        self.assertEqual(self.w("claim", "--holder", "B")[0], 3)  # 延ばした後は、ほかの者は取れない
        self.expire()
        rc, r = self.w("op", "begin", "--token", a["token"], "--key", "local:x", "--what", "x")
        self.assertEqual(rc, 0, r)
        self.assertLess(left(), 0)  # op begin は延ばさない（延ばすのは renew と op run）
        rc, r = self.w("op", "done", "--token", a["token"], "--key", "local:x", "--result", "ok")
        self.assertEqual(rc, 0, r)
        self.expire(24 * 3600 - 120)  # 24 時間（担当の期限の上限）近く経っても、誰も取っていなければ同じ
        for args in (("op", "begin", "--token", a["token"], "--key", "local:z", "--what", "z"),
                     ("op", "done", "--token", a["token"], "--key", "local:z", "--result", "ok"), ("renew", "--token", a["token"])):
            rc, r = self.w(*args)
            self.assertEqual(rc, 0, (args[:2], r))
        self.assertGreater(left(), 19 * 60)
        rc, r = self.w("release", "--token", a["token"])
        self.assertEqual(rc, 0, r)
        for args in (("renew", "--token", a["token"]), ("op", "begin", "--token", a["token"], "--key", "local:y", "--what", "y"),
                     ("release", "--token", a["token"])):  # 手放した本人の token も、手放した後は通らない
            self.assertEqual(self.w(*args)[0], 3, args[:2])
        self.assertEqual(self.w("claim", "--holder", "B")[0], 0)  # 手放した後は空いている

    def test_an_op_without_a_token_is_refused_even_when_the_lease_has_none(self):
        """持ち主の照合は、空の token を担当なしとして拒否する（op の --token は省ける。token の無い担当の記録と、省いた token が
        どちらも空で一致して通らないように。期限の切れた記録でも同じ）。"""
        rc, a = self.w("claim", "--holder", "A")
        record = next((Path(self.tmp.name) / "state" / "work").glob("wt-*")) / "lease.json"
        marker = Path(self.tmp.name) / "ran"
        for left in (600, -600):
            for stored, given in ((None, ()), ("", ("--token", ""))):  # token の欄が無い記録と省いた --token、空の token どうし
                with self.subTest(expires_in=left, stored=stored, given=given):
                    marker.unlink(missing_ok=True)  # 前の段で走った印で、この段を落とさない
                    record.write_text(json.dumps({"holder": "child", "expires_at": time.time() + left,
                                                  **({} if stored is None else {"token": stored})}))
                    rc, r = self.w("op", "begin", *given, "--key", f"local:x{left}{len(given)}", "--what", "x")
                    self.assertEqual(rc, 3, r)
                    rc, r = self.w("op", "run", *given, "--key", f"local:r{left}{len(given)}", "--what", "x",
                                   "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')")
                    self.assertEqual(rc, 3, r)
                    self.assertFalse(marker.exists())  # コマンドは走らない
                    if given:
                        self.assertEqual(self.w("renew", *given)[0], 3)

    def test_a_broken_lease_record_of_the_holder_is_answered_without_a_crash(self):
        """書く子は担当の記録を書き換えうる。期限の値が壊れていても（文字列・欠け）、記録の形が違っても（配列・token の欠け）、
        持ち主の照合は落ちずに答える（期限は読まず、記録の形と token を見る）。holder の欠けた記録は前からのとおり守らない。"""
        record = lambda: next((Path(self.tmp.name) / "state" / "work").glob("wt-*")) / "lease.json"
        for name, broken, code in (("期限が文字列", lambda d: {**d, "expires_at": "あした"}, 0),
                                   ("期限が無い", lambda d: {k: v for k, v in d.items() if k != "expires_at"}, 0),
                                   ("記録が配列", lambda d: [1], 3), ("token が無い", lambda d: {k: v for k, v in d.items() if k != "token"}, 3)):
            with self.subTest(name):
                rc, a = self.w("claim", "--holder", "A")
                self.assertEqual(rc, 0, a)
                f = record()
                try:
                    f.write_text(json.dumps(broken(json.loads(f.read_text()))))
                    rc, r = self.w("renew", "--token", a["token"])
                    self.assertEqual(rc, code, r)
                finally:
                    f.unlink(missing_ok=True)  # 落ちても、次の段の claim を巻き込まない

    def test_unknown_result_op_is_pending_and_not_restarted(self):
        rc, a = self.w("claim", "--holder", "A")
        self.assertEqual(self.w("op", "begin", "--token", a["token"], "--key", "local-deploy:staging", "--what", "deploy staging")[0], 0)
        self.expire()  # A は結果を記録せずに止まり、期限が切れた（sleep で待つと、遅い機械で揺れた）
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual([o["key"] for o in b["pending_ops"]], ["local-deploy:staging"])
        rc, again = self.w("op", "begin", "--token", b["token"], "--key", "local-deploy:staging", "--what", "deploy staging")
        self.assertEqual(rc, 4)  # やり直さず、照合を求める
        rc, done = self.w("op", "done", "--token", b["token"], "--key", "local-deploy:staging", "--result", "既存の PR #3 を確認")
        self.assertEqual((rc, done["op"]["state"]), (0, "done"))
        self.assertEqual(self.w("op", "pending")[1]["pending_ops"], [])

    def test_op_begun_by_an_earlier_version_can_still_be_closed(self):
        """前のバージョンは種類を問わず記録した。バージョンを上げた後も、残った操作を op done で閉じられる。"""
        rc, a = self.w("claim", "--holder", "A")
        with open(Path(a["note"]["path"]).parent / "ops.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"key": "pr-create:feat/x", "state": "begun", "at": time.time(), "holder": "A", "what": "gh pr create"}) + "\n")
        self.assertEqual([o["key"] for o in self.w("op", "pending")[1]["pending_ops"]], ["pr-create:feat/x"])
        self.assertEqual(self.w("op", "done", "--token", a["token"], "--key", "pr-create:feat/x", "--result", "PR #3 を確認")[0], 0)
        self.assertEqual(self.w("op", "pending")[1]["pending_ops"], [])

    def test_claim_hands_the_note_to_the_next_holder(self):
        rc, a = self.w("claim", "--holder", "A")
        self.assertFalse(a["note"]["filled"])
        self.assertIsNone(a["note"]["body"])  # 雛形のままの本文は返さない
        self.assertTrue(Path(a["note"]["evidence_dir"]).is_dir())  # 証拠の置き場（/tmp に置かせない）
        self.assertIn("\n- 済んだことと証拠:\n", Path(a["note"]["path"]).read_text(encoding="utf-8"))  # playbook-docs-skill が、この欄の名前で書く先を指す
        Path(a["note"]["path"]).write_text("# 作業の記録\n\n- 目的: digits を足す\n", encoding="utf-8")
        self.expire()
        rc, b = self.w("claim", "--holder", "B")
        self.assertIn("digits を足す", b["note"]["body"])

    def written_before_ops(self, a, body="# 作業の記録\n\n- 今の状態（ブランチ・commit・PR）: PR はドラフト\n"):
        """記録の本文を書き、最終更新を、これから終える操作より前（今の 1,000 秒前）に置く（実行の速さで結果を変えない）。"""
        f = Path(a["note"]["path"])
        f.write_text(body, encoding="utf-8")
        os.utime(f, (time.time() - 1000, time.time() - 1000))
        return f

    def done_at(self, a, key):
        """ops.jsonl に書かれた、その鍵の done の行の at。"""
        rows = [json.loads(l) for l in (Path(a["note"]["path"]).parent / "ops.jsonl").read_text(encoding="utf-8").splitlines()]
        return [e for e in rows if e["key"] == key and e["state"] == "done"][-1]["at"]

    def test_an_op_done_after_the_note_was_written_is_shown_by_status_and_claim(self):
        """記録の本文を書いた後に op run で終えた操作は、status と、担当を取り直した claim の note.ops_after_note に 1 行で出る
        （Issue #49。本文だけが返り、後任が済んだ操作を残件として報告した）。"""
        rc, a = self.w("claim", "--holder", "A")
        self.written_before_ops(a)
        rc, r = self.w("op", "run", "--token", a["token"], "--key", "local:demo", "--what", "demo", "--", "true")
        self.assertEqual(rc, 0, r)
        want = [{"key": "local:demo", "what": "demo", "exit": 0, "at": self.done_at(a, "local:demo")}]
        rc, s = self.w("status")
        self.assertEqual(s["note"].get("ops_after_note"), want)
        rc, n = self.w("renew", "--token", a["token"])  # renew の出力には足さない（欄が並ぶ状態でも）
        self.assertEqual(rc, 0, n)
        self.assertNotIn("ops_after_note", n)
        self.assertNotIn("ops_after_note", n.get("note", {}))
        self.assertEqual(self.w("release", "--token", a["token"])[0], 0)
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual(rc, 0, b)
        self.assertEqual(b["note"].get("ops_after_note"), want)

    def test_writing_the_note_after_the_op_removes_it_from_the_list(self):
        """操作の後に次の一手の欄を書き足すと、status と claim の note に ops_after_note の欄が無い（比べるのは今の状態・次の一手の欄の中身）。"""
        rc, a = self.w("claim", "--holder", "A")
        f = self.written_before_ops(a)
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:demo", "--what", "demo", "--", "true")[0], 0)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write("- 次の一手: マージを待つ\n")
        later = self.done_at(a, "local:demo") + 10
        os.utime(f, (later, later))
        rc, s = self.w("status")
        self.assertNotIn("ops_after_note", s["note"])
        self.assertEqual(self.w("release", "--token", a["token"])[0], 0)
        rc, b = self.w("claim", "--holder", "B")
        self.assertNotIn("ops_after_note", b["note"])

    def test_adding_another_field_after_the_op_keeps_it_listed_until_the_state_is_rewritten(self):
        """操作の後に今の状態・次の一手でない欄（token の行）を書き足して最終更新が done より後になっても、欄は消えない。
        今の状態を書き直すと消える（#59。引き受けた直後に token を書き足すと、最初の出力の後で欄が消えた）。"""
        rc, a = self.w("claim", "--holder", "A")
        f = self.written_before_ops(a, "# 作業の記録\n\n- 今の状態（ブランチ・commit・PR）: 返信は未投稿\n- 次の一手: 返信する\n- ホストと session ID:\n")
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:demo", "--what", "demo", "--", "true")[0], 0)
        later = self.done_at(a, "local:demo") + 10
        f.write_text(f.read_text(encoding="utf-8").replace("- ホストと session ID:", "- ホストと session ID: token の行"), encoding="utf-8")
        os.utime(f, (later, later))
        rc, s = self.w("status")
        self.assertEqual([o["key"] for o in s["note"].get("ops_after_note", [])], ["local:demo"])
        f.write_text(f.read_text(encoding="utf-8").replace("返信は未投稿", "返信した"), encoding="utf-8")
        rc, s = self.w("status")
        self.assertNotIn("ops_after_note", s["note"])

    def test_a_state_written_back_to_an_earlier_text_does_not_list_ops_done_before_a_later_one(self):
        """今の状態を X で操作 1、Y で操作 2 を終えて X に戻しても、操作 1 は並ばない（その後に欄を書き直した。#59 の審査）。"""
        rc, a = self.w("claim", "--holder", "A")
        f = self.written_before_ops(a, "# 作業の記録\n\n- 今の状態（ブランチ・commit・PR）: CI 待ち\n- 次の一手: CI を見る\n")
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:one", "--what", "one", "--", "true")[0], 0)
        f.write_text(f.read_text(encoding="utf-8").replace("CI 待ち", "直した"), encoding="utf-8")
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:two", "--what", "two", "--", "true")[0], 0)
        f.write_text(f.read_text(encoding="utf-8").replace("直した", "CI 待ち"), encoding="utf-8")
        rc, s = self.w("status")
        self.assertNotIn("ops_after_note", s["note"])

    def test_the_state_compares_every_section_and_ignores_trailing_blanks(self):
        """今の状態の欄は、前の仕事の節のものも含めて比べる（2 つ目の節を書き直すと消える）。行末の空白と空行だけの違いでは消えない。"""
        rc, a = self.w("claim", "--holder", "A")
        f = self.written_before_ops(a, "# 作業の記録\n\n- 今の状態（ブランチ・commit・PR）: 今の仕事\n\n## 前の仕事\n\n- 今の状態（ブランチ・commit・PR）: 前の仕事\n")
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:demo", "--what", "demo", "--", "true")[0], 0)
        f.write_text(f.read_text(encoding="utf-8").replace("今の仕事\n", "今の仕事   \n\n"), encoding="utf-8")
        self.assertEqual([o["key"] for o in self.w("status")[1]["note"].get("ops_after_note", [])], ["local:demo"])
        f.write_text(f.read_text(encoding="utf-8").replace(": 前の仕事", ": 前の仕事（済み）"), encoding="utf-8")
        self.assertNotIn("ops_after_note", self.w("status")[1]["note"])

    def test_an_op_ends_even_when_the_note_cannot_be_read(self):
        """操作を終えた時点で記録を読めなくても、done は書く（note_state だけが無い。#59 の審査）。"""
        if not PERMISSIONS_BIND:
            self.skipTest("この環境では権限が効かない")
        rc, a = self.w("claim", "--holder", "A")
        f = self.written_before_ops(a)
        f.chmod(0)
        try:
            rc, r = self.w("op", "run", "--token", a["token"], "--key", "local:demo", "--what", "demo", "--", "true")
        finally:
            f.chmod(0o600)
        self.assertEqual(rc, 0, r)
        rows = [json.loads(l) for l in (f.parent / "ops.jsonl").read_text(encoding="utf-8").splitlines()]
        done = [e for e in rows if e["key"] == "local:demo" and e["state"] == "done"]
        self.assertEqual(len(done), 1, rows)
        self.assertNotIn("note_state", done[0])

    def test_an_op_still_begun_is_not_listed_after_the_note(self):
        """op begin だけで終わりの記録が無い操作は、ops_after_note に並ばない（pending_ops に出る）。"""
        rc, a = self.w("claim", "--holder", "A")
        self.written_before_ops(a)
        self.assertEqual(self.w("op", "begin", "--token", a["token"], "--key", "local:open", "--what", "open")[0], 0)
        rc, s = self.w("status")
        self.assertEqual([o["key"] for o in s["pending_ops"]], ["local:open"])
        self.assertNotIn("ops_after_note", s["note"])

    def test_the_exit_of_a_listed_op_comes_from_its_recorded_result(self):
        """exit は、op run が記録した終了コード（0 でなければその数）。op done で手で閉じた操作は、結果の文が「exit 0:」で
        始まっても null（終了コードを読むのは監督役が書いた記録だけ）。"""
        rc, a = self.w("claim", "--holder", "A")
        self.written_before_ops(a)
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:fail", "--what", "fail", "--", "false")[0], 1)
        self.assertEqual(self.w("op", "begin", "--token", a["token"], "--key", "local:hand", "--what", "hand")[0], 0)
        self.assertEqual(self.w("op", "done", "--token", a["token"], "--key", "local:hand", "--result", "既存の PR #3 を確認")[0], 0)
        self.assertEqual(self.w("op", "begin", "--token", a["token"], "--key", "local:seen", "--what", "seen")[0], 0)
        self.assertEqual(self.w("op", "done", "--token", a["token"], "--key", "local:seen", "--result", "exit 0: 既に在るのを見た")[0], 0)
        rc, s = self.w("status")
        self.assertEqual(sorted(s["note"].get("ops_after_note", []), key=lambda e: e["key"]),
                         [{"key": "local:fail", "what": "fail", "exit": 1, "at": self.done_at(a, "local:fail")},
                          {"key": "local:hand", "what": "hand", "exit": None, "at": self.done_at(a, "local:hand")},
                          {"key": "local:seen", "what": "seen", "exit": None, "at": self.done_at(a, "local:seen")}])

    def test_ops_of_every_kind_are_listed_after_the_note(self):
        """種類で絞らない。local の操作も、外に出る種類（ここでは手で足した comment の記録）の操作も並ぶ。"""
        rc, a = self.w("claim", "--holder", "A")
        self.written_before_ops(a)
        self.assertEqual(self.w("op", "run", "--token", a["token"], "--key", "local:demo", "--what", "demo", "--", "true")[0], 0)
        now = time.time()
        with open(Path(a["note"]["path"]).parent / "ops.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": "comment:pr-1", "state": "begun", "at": now, "holder": "A", "what": "返信"}) + "\n")
            fh.write(json.dumps({"key": "comment:pr-1", "state": "done", "at": now, "holder": "A", "result": "exit 0: 投稿した",
                                 "by": "supervise"}) + "\n")
        rc, s = self.w("status")
        self.assertEqual(sorted(s["note"].get("ops_after_note", []), key=lambda e: e["key"]),
                         [{"key": "comment:pr-1", "what": "返信", "exit": 0, "at": now},
                          {"key": "local:demo", "what": "demo", "exit": 0, "at": self.done_at(a, "local:demo")}])

    def test_a_done_record_whose_time_cannot_be_read_is_listed(self):
        """at を数として読めない done の記録（手で足した。文字列・null・真偽値）は、比べられないので並べる。
        claim・status は止まらずに JSON を返す。at を読める記録のうち、本文より前に終わったものは並ばない。"""
        rc, a = self.w("claim", "--holder", "A")
        f = self.written_before_ops(a)
        later = time.time() + 1000  # 本文の最終更新を先に置き、読めない at が数として比べられたら並ばないようにする
        with open(f.parent / "ops.jsonl", "a", encoding="utf-8") as fh:
            for key, at in (("local:text", "あした"), ("local:null", None), ("local:bool", True), ("local:before", later - 1)):
                fh.write(json.dumps({"key": key, "state": "done", "at": at, "holder": "A", "result": "確認した"}) + "\n")
        os.utime(f, (later, later))
        rc, s = self.w("status")
        self.assertEqual(rc, 0, s)
        self.assertEqual(self.w("release", "--token", a["token"])[0], 0)
        rc, b = self.w("claim", "--holder", "B")
        self.assertEqual(rc, 0, b)
        for got in (s["note"].get("ops_after_note", []), b["note"].get("ops_after_note", [])):
            self.assertEqual({e["key"] for e in got}, {"local:text", "local:null", "local:bool"})

    def test_renew_extends_the_lease_even_when_the_op_record_is_broken(self):
        """ops_after_note は知らせで、関門でない。行の読めない ops.jsonl でも、権限で読めない ops.jsonl でも、renew は 0 で返り、
        担当の期限を延ばす（renew は欄を出力に使わない。欄のために記録を読んで止めない）。"""
        rc, a = self.w("claim", "--holder", "A")
        ops_file = Path(a["note"]["path"]).parent / "ops.jsonl"
        record = next((Path(self.tmp.name) / "state" / "work").glob("wt-*")) / "lease.json"
        for name, lease in (("行が読めない", "30"), ("権限で読めない", "40")):  # 前の段より長く延ばす（claim は 20 分）
            with self.subTest(name):
                if name == "権限で読めない" and os.geteuid() == 0:
                    continue  # root は権限で読めなくならない
                if name == "行が読めない":
                    ops_file.write_text("{broken\n", encoding="utf-8")
                else:
                    ops_file.write_text(json.dumps({"key": "local:x", "state": "done", "at": time.time(), "result": "x"}) + "\n",
                                        encoding="utf-8")
                    ops_file.chmod(0)
                try:
                    before = json.loads(record.read_text())["expires_at"]
                    rc, r = self.w("renew", "--token", a["token"], "--lease", lease)
                    self.assertEqual(rc, 0, r)
                    self.assertGreater(json.loads(record.read_text())["expires_at"], before)
                finally:
                    ops_file.chmod(0o644)  # 一時の置き場を消せるように戻す

    def test_release_frees_the_place(self):
        rc, a = self.w("claim", "--holder", "A")
        self.assertEqual(self.w("release", "--token", a["token"])[0], 0)
        self.assertEqual(self.w("claim", "--holder", "B")[0], 0)


FAKE_GH = """#!/usr/bin/env python3
# 置き場所でアカウントを切り替える gh のラッパーと同じく、カレントディレクトリでアカウントを選ぶ偽物。FAKE_GH_MAP は「接頭辞=login:権限」を ; で並べ、当たった項目のうち最後のものを使う。どれにも当たらなければ FAKE_GH_DEFAULT。
import os, re, subprocess, sys
cwd = os.getcwd()
login, perm = os.environ["FAKE_GH_DEFAULT"].split(":")
for item in os.environ.get("FAKE_GH_MAP", "").split(";"):
    if item and cwd.startswith(item.split("=")[0]):
        login, perm = item.split("=")[1].split(":")
if sys.argv[1:3] == ["api", "user"]:
    if login == "-":  # gh にログインしていない
        print("To get started with GitHub CLI, please run:  gh auth login", file=sys.stderr); sys.exit(4)
    if login == "403":  # GitHub App・Actions の token。gh は 4xx の本文を --jq に通さず stdout に出す（gh 2.102.0）
        print('{"message": "Resource not accessible by integration", "status": "403"}')
        print("gh: Resource not accessible by integration (HTTP 403)", file=sys.stderr); sys.exit(1)
    print(login)
elif sys.argv[1:3] == ["repo", "view"]:
    # 引数のリポジトリは、実物と同じく SSH の別名を解決せず、そのホストへ接続しに行く。名前は .git の有無まで照合する
    rest = sys.argv[3:]
    arg = next((a for i, a in enumerate(rest) if not a.startswith("-") and not (i and rest[i - 1] in ("--json", "--jq", "-q", "--template", "-t"))), None)
    m = arg and re.match(r"(?:[a-z]+://)?(?:[^@/]+@)?([^/:]+)[:/][^/]+/[^/]+$|[^/]+/[^/]+$", arg)
    host = m and m.group(1)
    if host and host != "github.com":
        print("error connecting to " + host, file=sys.stderr); sys.exit(1)
    if arg and arg not in ("github.com/B16B1RD/demo", os.environ.get("GH_REPO")):  # work.py が渡すのはこの形と GH_REPO だけ
        print("GraphQL: Could not resolve to a Repository", file=sys.stderr); sys.exit(1)
    # 引数なしは gh の既定のリポジトリ。実物と同じく remote の別名を PATH の ssh -G <host> で直し（失敗すれば名前のまま）、GitHub の remote を探す
    if not arg:
        urls = subprocess.run(["git", "remote", "-v"], capture_output=True, text=True).stdout.split()[1::3]
        def gh_host(u):
            m = re.match(r"(?:([a-z+]+)://)?(?:[^@/]+@)?([^/:]+)", u)
            if m.group(1) in (None, "ssh", "git+ssh", "ssh+git"):
                p = subprocess.run(["ssh", "-G", m.group(2)], capture_output=True, text=True)
                return next((l.split()[1] for l in p.stdout.splitlines() if l.startswith("hostname ")), m.group(2)) if p.returncode == 0 else m.group(2)
            return m.group(2)
        if not urls:
            print("no git remotes found", file=sys.stderr); sys.exit(1)
        if not any(gh_host(u).lower() == "github.com" for u in urls):
            print("none of the git remotes configured for this repository point to a known GitHub host.", file=sys.stderr); sys.exit(1)
    # gh repo fork の後は upstream（FAKE_GH_UPSTREAM はそこでの権限）
    if not arg and os.environ.get("FAKE_GH_UPSTREAM") == "NONE":
        print("GraphQL: Could not resolve to a Repository", file=sys.stderr); sys.exit(1)
    if not arg and os.environ.get("FAKE_GH_UPSTREAM"):
        print("parent/demo " + os.environ["FAKE_GH_UPSTREAM"]); sys.exit(0)
    if perm == "NONE":
        print("GraphQL: Could not resolve to a Repository", file=sys.stderr); sys.exit(1)
    print("B16B1RD/demo " + perm)
elif sys.argv[1:3] == ["run", "list"]:  # Actions の実行。FAKE_GH_RUNS は FAKE_GH_RUNS_COMMIT の commit の実行（JSON の配列）、FAIL なら gh が失敗する
    if os.environ.get("FAKE_GH_RUNS") == "FAIL":
        print("HTTP 502: Bad Gateway", file=sys.stderr); sys.exit(1)
    a = sys.argv[3:]
    mine = "--commit" in a and a[a.index("--commit") + 1] == os.environ.get("FAKE_GH_RUNS_COMMIT") and "-R" in a and a[a.index("-R") + 1] == "B16B1RD/demo"
    other = '[{"name": "old", "status": "completed", "conclusion": "failure", "url": "u"}]'  # 別の commit の失敗した実行
    print(os.environ.get("FAKE_GH_RUNS", "[]") if mine else other if os.environ.get("FAKE_GH_RUNS_COMMIT") else "[]")  # 指定の無いテストは実行なし
"""

FAKE_SSH = """#!/usr/bin/env python3
# ssh -G だけを真似る偽物。FAKE_SSH_ALIASES は「別名=HostName」を , で並べる。ほかは名前のまま。出力は本物と同じく複数行
import os, sys
arg = sys.argv[-1]; host = arg.split("@")[-1]  # git と同じく user@host で渡されれば、Match user も効く
aliases = dict(a.split("=") for a in os.environ.get("FAKE_SSH_ALIASES", "").split(",") if a)
print(f"host {host}\\nuser git\\nhostname {aliases.get(arg, aliases.get(host, host)).lower()}\\nport 22")
if "-T" in sys.argv:  # GitHub は鍵のアカウントを stderr に返し、終了コードは 1。FAKE_SSH_KEY が空なら鍵が無い
    keys = dict(a.split("=") for a in os.environ.get("FAKE_SSH_KEYS", "").split(",") if a)  # 別名ごとの鍵（Host ブロックの IdentityFile）
    key = keys.get(host, os.environ.get("FAKE_SSH_KEY", "B16B1RD"))
    print(f"Hi {key}! You've successfully authenticated, but GitHub does not provide shell access." if key
          else "git@github.com: Permission denied (publickey).", file=sys.stderr)
    sys.exit(1 if key else 255)
proxies = dict(a.split("=") for a in os.environ.get("FAKE_SSH_PROXIES", "").split(",") if a)  # 別名=ProxyCommand。無ければ本物と同じく行を出さない
if host in proxies:
    print("proxycommand " + proxies[host])
"""


class TestAccountCheck(unittest.TestCase):
    """外部操作は元の checkout から。食い違い・権限不足は op begin が拒否する（置き場所でアカウントが変わる環境の実測、2026-10-17）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()  # macOS の /var は /private/var への symlink。gh が見るカレントディレクトリは実体のパス
        self.repo, self.wt, self.bin = t / "personal" / "demo", t / "elsewhere" / "wt", t / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(FAKE_GH.replace("/usr/bin/env python3", sys.executable))
        (self.bin / "gh").chmod(0o755)
        (self.bin / "ssh").write_text(FAKE_SSH.replace("/usr/bin/env python3", sys.executable))
        (self.bin / "ssh").chmod(0o755)
        # 利用者の git の設定（全体・system・環境変数。insteadOf で git@github.com: が https になる）が origin の形を変えないように
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # git の hook の中で回すときの GIT_DIR なども
        self.env = {**env, "BB_WRIT_STATE_DIR": str(t / "state"), "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "FAKE_GH_MAP": f"{t / 'personal'}=B16B1RD:ADMIN", "FAKE_GH_DEFAULT": "work-account:NONE",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        g = lambda *a, cwd=None: subprocess.run(["git", *a], env=self.env, cwd=cwd, check=True, capture_output=True)
        self.repo.mkdir(parents=True)
        g("init", "-q", "-b", "main", cwd=self.repo)
        g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init", cwd=self.repo)
        g("remote", "add", "origin", "https://github.com/B16B1RD/demo.git", cwd=self.repo)
        g("worktree", "add", "-q", "-b", "feat", str(self.wt), cwd=self.repo)
        # op run を w() を通さずに起こすテストのため、最初の HEAD を対象にした審査役の記録を置く（w() は渡した commit の分を置く）
        TestAccountCheck.review_record(self, g("rev-parse", "HEAD", cwd=self.wt).stdout.decode().strip())
        TestAccountCheck.review_record(self, g("rev-parse", "HEAD", cwd=self.wt).stdout.decode().strip(), audit=True)  # 監査役も

    def tearDown(self):
        self.tmp.cleanup()

    def w(self, *args):
        args = with_risk(self, args)
        if "--reviewed" in args and getattr(self, "launcher_reviews", True):  # 審査役の記録との照合をテストしないテストでは、記録を先に置く
            TestAccountCheck.review_record(self, args[args.index("--reviewed") + 1])
        if "--reviewed" in args and getattr(self, "launcher_audits", True):  # 監査役の記録との照合をテストしないテストでは、HEAD の監査役の記録を先に置く
            TestAccountCheck.review_record(self, "HEAD", audit=True)
        p = subprocess.run([sys.executable, str(WORK), *args], env=self.env, capture_output=True, text=True, errors="replace",
                           cwd=self.tmp.name, timeout=300)  # 相対の out を解く場所を決める。止まる退行は止まらずに落とす
        return p.returncode, json.loads(p.stdout)

    def review_record(self, commit, record=None, **over):
        """launcher が読み取り専用の審査役を ok で返したときの、委任の記録の 1 行（launch.py の delegations.jsonl）と out の record.json。
        record を渡すと、record.json だけをその上書きで書く。"""
        p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", commit + "^{commit}"], env=self.env, cwd=self.wt,
                           capture_output=True, text=True)
        if p.returncode or not re.fullmatch(r"[0-9a-f]{7,64}|HEAD", commit):
            return
        state = Path(self.env["BB_WRIT_STATE_DIR"])
        out = state / "delegations" / f"r{len(list((state / 'delegations').glob('*'))) if (state / 'delegations').is_dir() else 0}"
        rec = {"host": "claude", "cwd": str(self.wt), "write": False, "out": str(out), "head": p.stdout.strip(), "status": "ok",
               **({"deliver": "yes", "risk": "低"} if over.get("audit") is True else {}), **over}
        rec = {k: v for k, v in rec.items() if v is not ...}  # ... はその欄を書かない
        out.mkdir(parents=True)
        (out / "record.json").write_text(json.dumps({**rec, **(record or {})}, indent=1), encoding="utf-8")
        with open(state / "delegations.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        return str(out)

    def claim(self):
        r = self.w("claim", "--dir", str(self.wt), "--holder", "A")[1]
        if getattr(self, "fill_note", True):  # push・pr に要る記録の必須の欄（このテストの外の約束）。記録そのものを試すテストは偽にする
            Path(r["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        return r["token"]

    def begin(self, tok, key, *frm):
        return self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x", *frm)

    def test_push_from_worktree_with_another_account_is_refused(self):
        tok = self.claim()
        rc, r = self.begin(tok, "push:feat", "--from", str(self.wt))
        self.assertEqual(rc, 5)
        self.assertIn(str(self.repo), r["reason"])  # 元の checkout から実行するよう示す
        self.assertEqual(self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"], [])  # 記録されない

    def test_another_account_that_can_also_write_is_refused(self):
        """両方のアカウントが書けるリポジトリでは、黙って別の名前で push・PR が出る。食い違いだけで止める。"""
        self.env["FAKE_GH_DEFAULT"] = "work-account:WRITE"
        tok = self.claim()
        rc, r = self.begin(tok, "pr:feat", "--from", str(self.wt))
        self.assertEqual(rc, 5)
        self.assertIn("食い違う", r["reason"])

    def test_push_from_the_checkout_is_allowed_and_records_the_account(self):
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        rc, r = self.begin(tok, "push:feat", "--from", str(self.repo), "--verified", head, "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))

    def test_checkout_account_without_write_is_refused_for_push_merge_release(self):
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:READ"
        tok = self.claim()
        for key in ("push:feat", "merge:pr-1", "release:v1"):
            rc, r = self.begin(tok, key, "--from", str(self.repo))
            self.assertEqual(rc, 5, key)
            self.assertIn("READ", r["reason"])

    def test_comment_issue_pr_need_no_write(self):
        """GitHub では書き込み権限が無くてもコメント・Issue・fork からの PR ができる（公開リポジトリへの寄与）。"""
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:READ"
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        for key in ("comment:issue-1", "issue:new", "pr:feat"):
            rc, r = self.begin(tok, key, "--from", str(self.repo), "--verified", head, *decl(key))
            self.assertEqual((rc, r["op"]["account"]), (0, "work-account"), key)

    def test_comment_where_the_repository_is_not_visible_is_refused(self):
        tok = self.claim()
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:NONE"
        rc, r = self.begin(tok, "comment:issue-1", "--from", str(self.repo))
        self.assertEqual(rc, 5)

    def test_same_account_with_write_is_allowed_from_the_worktree(self):
        self.env["FAKE_GH_DEFAULT"] = "B16B1RD:WRITE"
        tok = self.claim()
        self.assertEqual(self.begin(tok, "comment:pr-1", "--from", str(self.wt))[0], 0)

    def test_push_to_own_fork_is_allowed_when_upstream_is_the_default(self):
        """gh repo fork の構成（origin が自分の fork、upstream が既定で読むだけ）。push は origin の権限で見る。"""
        self.env["FAKE_GH_UPSTREAM"] = "READ"
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        rc, r = self.begin(tok, "push:feat", "--from", str(self.repo), "--verified", head, "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))
        self.assertEqual(self.begin(tok, "comment:issue-1", "--from", str(self.repo))[0], 0)
        for key in ("merge:pr-1", "release:v1"):
            rc, r = self.begin(tok, key, "--from", str(self.repo), "--verified", head, *decl(key))
            self.assertEqual(rc, 5, key)  # マージ・リリースは upstream に書けない
            self.assertIn("parent/demo", json.dumps(r, ensure_ascii=False), key)

    def test_pr_checks_the_upstream_not_the_fork(self):
        """PR は gh の既定のリポジトリ（upstream）に出る。見えなければ、自分の fork に書けても止める。"""
        self.env["FAKE_GH_UPSTREAM"] = "NONE"
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(self.begin(tok, "pr:feat", "--from", str(self.repo), "--verified", head, "--reviewed", "none:テストの外")[0], 5)

    def test_a_release_waits_for_the_ci_of_the_commit_to_pass(self):
        """push の直後に Release を出し、macOS の job が時間切れで打ち切られた（cancelled）のを 3 回見なかった。"""
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        self.env["FAKE_GH_RUNS_COMMIT"] = head
        run = lambda name, status, conclusion: {"name": name, "status": status, "conclusion": conclusion, "url": f"https://github.com/B16B1RD/demo/actions/runs/{name}"}
        cases = [  # (実行の一覧, 終了コード, 理由に含む語)
            ([], 0, None),  # CI の無いリポジトリ
            ([run("test", "completed", "success"), run("lint", "completed", "skipped")], 0, None),
            ([run("test", "in_progress", "")], 6, "終わっていない"),
            ([run("test", "queued", ""), run("lint", "completed", "success")], 6, "test: queued"),
            ([run("test", "completed", "cancelled")], 6, "cancelled"),
            ([run("test", "completed", "success"), run("test", "completed", "failure")], 6, "failure"),
            ([run("test", "completed", "timed_out")], 6, "timed_out"),
            ("FAIL", 6, "読めない"),
            ("not json", 6, "読めない"),
        ]
        for i, (runs, code, word) in enumerate(cases):
            with self.subTest(runs=runs):
                self.env["FAKE_GH_RUNS"] = runs if isinstance(runs, str) else json.dumps(runs)
                rc, r = self.begin(tok, f"release:v{i}", "--from", str(self.repo), "--verified", head)
                self.assertEqual(rc, code, r)
                if word:
                    self.assertIn(word, r["reason"])
                    self.assertNotIn("op", r)  # 記録を残さない（通ったら同じ鍵で出し直せる）
        self.env["FAKE_GH_RUNS"] = json.dumps([run("test", "completed", "failure")])
        rc, r = self.begin(tok, "push:feat", "--from", str(self.repo), "--verified", head, "--reviewed", "none:テストの外")
        self.assertEqual(rc, 0, r)  # push は CI を起こす側なので止めない

    def test_push_checks_the_push_url_not_the_fetch_url(self):
        """fetch は upstream、push は自分の fork（pushurl）という構成。push の権限は pushurl で見る。"""
        subprocess.run(["git", "remote", "set-url", "origin", "https://github.com/parent/demo.git"], env=self.env, cwd=self.repo, check=True)
        subprocess.run(["git", "remote", "set-url", "--push", "origin", "https://github.com/B16B1RD/demo.git"], env=self.env, cwd=self.repo, check=True)
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        rc, r = self.begin(tok, "push:feat", "--from", str(self.repo), "--verified", head, "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))

    def test_external_op_needs_from(self):
        tok = self.claim()
        rc, r = self.begin(tok, "push:feat")
        self.assertEqual(rc, 2)
        self.assertIn(str(self.repo), r["reason"])

    def test_non_github_origin_skips_the_check_and_says_so(self):
        subprocess.run(["git", "remote", "set-url", "origin", "https://gitlab.example/x/y.git"], env=self.env, cwd=self.repo, check=True)
        rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.wt))
        self.assertEqual(rc, 0)
        self.assertIn("飛ばした", r["skipped"])

    def test_push_through_an_ssh_alias_checks_the_real_host(self):
        """~/.ssh/config の別名（git@github.com-work:…）は gh repo view <url> が解決しない。ssh -G で github.com に直して見る。"""
        self.env["FAKE_SSH_ALIASES"] = "github.com-work=github.com,gh443=ssh.github.com"
        tok = self.claim()
        head = subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()
        for i, url in enumerate(("git@github.com-work:B16B1RD/demo.git", "ssh://git@gh443/B16B1RD/demo.git")):  # 443 番の ssh.github.com を指す別名も
            subprocess.run(["git", "remote", "set-url", "origin", url], env=self.env, cwd=self.repo, check=True)
            rc, r = self.begin(tok, f"push:feat@{i}", "--from", str(self.repo), "--verified", head, "--reviewed", "none:テストの外")
            self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"), url)

    def test_every_github_url_form_is_checked_against_the_repository(self):
        """git が github.com へ push する URL の形はどれも確かめる。飛ばすと、権限の無いアカウントでも通る。
        READ で拒否されれば、gh に正しい名前（github.com/B16B1RD/demo）が届いている。偽の gh は .git 付きなど別の名前を拒否する。"""
        self.env["FAKE_SSH_ALIASES"] = "work=github.com,gh443=ssh.github.com,git@mu=github.com"  # mu は ssh の設定の Match user git だけで github.com
        subprocess.run(["git", "config", "url.git@github.com:.insteadOf", "gh:"], env=self.env, cwd=self.repo, check=True)  # git が展開する短縮
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:READ"
        for url in ("https://github.com/B16B1RD/demo", "https://GitHub.com/B16B1RD/demo.git", "HTTPS://github.com/B16B1RD/demo/",
                    "git@github.com:B16B1RD/demo.git", "git@github.com:/B16B1RD/demo.git", "git@github.com:B16B1RD/demo.GIT",
                    "git@work:B16B1RD/demo.git", "work:B16B1RD/demo.git", "ssh://git@gh443:443/B16B1RD/demo.git",
                    "SSH://git@work/B16B1RD/demo.git", "git+ssh://git@work/B16B1RD/demo", "ssh+git://git@work/B16B1RD/demo", "https://www.github.com/B16B1RD/demo.git",
                    "https://x:token@github.com/B16B1RD/demo.git", "git@mu:B16B1RD/demo.git", "ssh://git@mu/B16B1RD/demo.git", "gh:B16B1RD/demo.git",
                    "https://github.com./B16B1RD/demo.git"):
            subprocess.run(["git", "remote", "set-url", "origin", url], env=self.env, cwd=self.repo, check=True)
            rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.repo))
            self.assertEqual(rc, 5, url)
            self.assertIn("READ", r["reason"], url)

    def test_origin_on_another_host_skips_the_check(self):
        self.env["FAKE_SSH_ALIASES"] = "lab=gitlab.com,github.com=ghe.example,git@nu=github.com"  # 名前が github.com でも、ssh の設定で別のホストへ行く
        for url in ("git@gitlab.com:x/y.git", "git@lab:x/y.git", "https://github.com.evil.example/x/y.git",
                    "https://evilgithub.com/x/y.git", "https://ghe.example/x/y.git", str(Path(self.tmp.name) / "bare.git"), "git@github.com:x/y.git", "nu:x/y.git"):  # nu は Match user git でだけ github.com。user を書かない origin には当たらず、名前のまま
            subprocess.run(["git", "remote", "set-url", "origin", url], env=self.env, cwd=self.repo, check=True)
            rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.repo))
            self.assertEqual(rc, 0, url)
            self.assertIn("飛ばした", r["skipped"], url)

    def test_https_origin_does_not_depend_on_the_ssh_config(self):
        """https の push は ssh を使わない。ssh の設定（github.com を別のホストへ向ける）にも、ssh の故障にも左右されない。"""
        self.env["FAKE_SSH_ALIASES"] = "github.com=ghe.example"
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:READ"
        rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.repo))
        self.assertEqual(rc, 5)
        self.assertIn("READ", r["reason"])
        (self.bin / "ssh").write_text("#!/bin/sh\necho 'ssh: bad configuration' >&2\nexit 255\n")
        rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.repo))
        self.assertIn("READ", r["reason"])

    def test_proxy_command_alias_is_refused_unless_it_names_github(self):
        """HostName を書かず ProxyCommand で github.com へ繋ぐ別名は、ssh -G が別名のまま返す。接続先が分からないので止める。"""
        self.env["FAKE_SSH_ALIASES"] = "corp=github.com"
        self.env["FAKE_SSH_PROXIES"] = "pc=ssh -W github.com:22 bastion,corp=connect -H proxy %h %p"
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:READ"
        for url, words in (("pc:B16B1RD/demo.git", "ProxyCommand"), ("git@corp:B16B1RD/demo.git", "READ")):  # HostName が github.com なら普通に確かめる
            subprocess.run(["git", "remote", "set-url", "origin", url], env=self.env, cwd=self.repo, check=True)
            rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.repo))
            self.assertEqual(rc, 5, url)
            self.assertIn(words, r["reason"], url)

    def test_unresolvable_ssh_host_is_refused_not_skipped(self):
        """ssh -G が失敗すると GitHub かどうか分からない。確かめを飛ばさずに止める。"""
        (self.bin / "ssh").write_text("#!/bin/sh\necho 'ssh: bad configuration' >&2\nexit 255\n")
        subprocess.run(["git", "remote", "set-url", "origin", "git@work:B16B1RD/demo.git"], env=self.env, cwd=self.repo, check=True)
        for url in ("git@work:B16B1RD/demo.git", "git@github.com:B16B1RD/demo.git", "ssh://git@work/B16B1RD/demo.git"):  # 名前が github.com でも、ssh の設定で別のホストになりうる
            subprocess.run(["git", "remote", "set-url", "origin", url], env=self.env, cwd=self.repo, check=True)
            rc, r = self.w("check", "--dir", str(self.wt), "--from", str(self.repo))
            self.assertEqual(rc, 5, url)
            self.assertIn("bad configuration", r["reason"], url)
        # push 以外は gh が操作する。gh は ssh -G に失敗すると名前のまま判定するので、名前が github.com なら gh も GitHub に出る
        tok = self.claim()
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:NONE"
        subprocess.run(["git", "remote", "set-url", "origin", "git@github.com:B16B1RD/demo.git"], env=self.env, cwd=self.repo, check=True)
        for key in ("comment:issue-1", "pr:feat", "merge:pr-1"):
            self.assertEqual(self.begin(tok, key, "--from", str(self.repo))[0], 5, key)

    def test_alias_origin_is_checked_for_other_operations_too(self):
        """push 以外も、確かめるかどうかは origin で決める。別名の origin で飛ばすと、見えないリポジトリへのコメントも通る。"""
        self.env["FAKE_SSH_ALIASES"] = "work=github.com"
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:NONE"
        subprocess.run(["git", "remote", "set-url", "origin", "git@work:B16B1RD/demo.git"], env=self.env, cwd=self.repo, check=True)
        tok = self.claim()
        self.assertEqual(self.begin(tok, "comment:issue-1", "--from", str(self.repo))[0], 5)

    def head_of_wt(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()

    def set_origin(self, *args):
        subprocess.run(["git", "remote", "set-url", *args], env=self.env, cwd=self.repo, check=True)

    def test_from_must_be_the_same_repository(self):
        """--from に git でない場所や別のリポジトリを渡すと、そこのアカウントで確かめて通ってしまう。元の checkout と同じリポジトリに限る。"""
        other = Path(self.tmp.name).resolve() / "personal" / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], env=self.env, cwd=other, check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/B16B1RD/demo.git"], env=self.env, cwd=other, check=True)
        plain = Path(self.tmp.name).resolve() / "personal" / "plain"
        plain.mkdir()
        tok = self.claim()
        for frm in (other, plain, Path(self.tmp.name) / "missing"):
            rc, r = self.begin(tok, f"comment:issue-{frm.name}", "--from", str(frm))
            self.assertEqual(rc, 2, frm)
            self.assertIn(str(self.repo), r["reason"], frm)
        self.assertEqual(self.begin(tok, "comment:issue-wt", "--from", str(self.repo))[0], 0)

    def test_mismatched_account_is_refused_for_every_external_operation(self):
        self.env["FAKE_GH_DEFAULT"] = "work-account:WRITE"
        tok = self.claim()
        for kind in ("push", "pr", "comment", "merge", "release", "issue"):
            rc, r = self.begin(tok, f"{kind}:x", "--from", str(self.wt), "--verified", self.head_of_wt(), *decl(kind))
            self.assertEqual(rc, 5, kind)
            self.assertIn("食い違う", r["reason"], kind)

    def test_checkout_account_unknown_or_blind_is_a_mismatch(self):
        """元の checkout で gh にログインしていない・対象が見えない場合も、比べずに通さない。"""
        self.env["FAKE_GH_DEFAULT"] = "B16B1RD:WRITE"
        tok = self.claim()
        for i, base in enumerate(("-:ADMIN", "work-account:NONE")):
            self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}={base}"
            rc, r = self.begin(tok, f"comment:issue-{i}", "--from", str(self.wt))
            self.assertEqual(rc, 5, base)
            self.assertIn("食い違う", r["reason"], base)

    def test_maintain_can_publish_and_triage_cannot(self):
        tok = self.claim()
        for i, (perm, code) in enumerate((("MAINTAIN", 0), ("TRIAGE", 5))):
            self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=B16B1RD:{perm}"
            self.assertEqual(self.begin(tok, f"push:feat@{i}", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")[0], code, perm)

    def test_other_operations_follow_the_remotes_gh_can_choose(self):
        """push 以外は gh の既定のリポジトリに出る。origin が GitHub でなくても、GitHub の remote があれば確かめる。"""
        self.env["FAKE_GH_UPSTREAM"] = "NONE"  # gh の既定（upstream）が見えない
        add = lambda *a: subprocess.run(["git", "remote", *a], env=self.env, cwd=self.repo, check=True)
        add("add", "upstream", "https://github.com/parent/demo.git")
        tok = self.claim()
        self.set_origin("origin", "https://gitlab.com/x/y.git")
        self.assertEqual(self.begin(tok, "comment:a", "--from", str(self.repo))[0], 5)  # GitLab の origin と GitHub の upstream
        add("remove", "origin")
        self.assertEqual(self.begin(tok, "comment:b", "--from", str(self.repo))[0], 5)  # origin が無い
        add("rename", "upstream", "origin")
        self.set_origin("--push", "origin", "https://gitlab.com/x/y.git")  # pushurl だけが GitHub でないミラー
        self.assertEqual(self.begin(tok, "comment:c", "--from", str(self.repo))[0], 5)
        self.set_origin("origin", "https://gitlab.com/x/y.git")
        rc, r = self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "comment:d", "--what", "x", "--from", str(self.repo))
        self.assertEqual(rc, 0)  # GitHub の remote が 1 つも無ければ飛ばす
        self.assertTrue(self.w("check", "--dir", str(self.wt), "--from", str(self.repo))[1]["skipped"])

    def test_other_operations_follow_gh_not_the_git_ssh(self):
        """push 以外は gh が既定のリポジトリを決める。gh は git の ssh（core.sshCommand）ではなく PATH の ssh で別名を直す。"""
        wrap = self.bin / "ssh-plain"
        wrap.write_text(f"#!/bin/sh\nFAKE_SSH_ALIASES= exec {self.bin / 'ssh'} \"$@\"\n")
        wrap.chmod(0o755)
        self.env["FAKE_SSH_ALIASES"] = "ghalias=github.com"
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:NONE"
        self.set_origin("origin", "git@ghalias:B16B1RD/demo.git")
        subprocess.run(["git", "config", "core.sshCommand", str(wrap)], env=self.env, cwd=self.repo, check=True)
        tok = self.claim()
        for key in ("comment:a", "pr:a", "issue:a"):
            self.assertEqual(self.begin(tok, key, "--from", str(self.repo))[0], 5, key)

    def test_gh_repo_is_the_target_of_other_operations(self):
        """GH_REPO があると gh の issue・pr はそこに出る。remote が GitHub でなくても、そのリポジトリを確かめる。"""
        self.set_origin("origin", "https://gitlab.com/x/y.git")
        self.env["GH_REPO"] = "B16B1RD/demo"
        tok = self.claim()
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=work-account:NONE"
        rc, r = self.begin(tok, "comment:a", "--from", str(self.repo))
        self.assertEqual(rc, 5)
        self.assertIn("Could not resolve", r["reason"])  # gh のエラーを理由に書く
        self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}=B16B1RD:READ"
        rc, r = self.begin(tok, "comment:b", "--from", str(self.repo))
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))

    def test_ssh_push_checks_the_key_account(self):
        """SSH の push は鍵のアカウントで行われる。gh のアカウントと違えば止める（別名で鍵を切り替える構成）。"""
        self.env["FAKE_SSH_ALIASES"] = "work=github.com"
        self.set_origin("origin", "git@work:B16B1RD/demo.git")
        tok = self.claim()
        for i, (key, code) in enumerate((("B16B1RD", 0), ("b16b1rd", 0), ("work-account", 5), ("B16B1RD/demo", 5), ("", 5))):  # deploy key・鍵なし
            self.env["FAKE_SSH_KEY"] = key
            rc, r = self.begin(tok, f"push:feat@{i}", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")
            self.assertEqual(rc, code, key)
            if code:
                self.assertIn("鍵のアカウント" + (" " + key if key else "が分からない"), r["reason"], key)
                self.assertIn("Permission denied" if not key else "違う", r["reason"], key)
        self.env["FAKE_SSH_KEY"], self.env["FAKE_SSH_KEYS"] = "work-account", "work=B16B1RD"  # 鍵は別名の Host ブロックで決まる
        self.assertEqual(self.begin(tok, "push:feat@alias-key", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")[0], 0)
        self.set_origin("origin", "https://github.com/B16B1RD/demo.git")  # https の push は鍵を使わない
        self.assertEqual(self.begin(tok, "push:feat@https", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")[0], 0)

    def test_git_ssh_command_and_core_ssh_command_are_used(self):
        """git が push に使う ssh（GIT_SSH_COMMAND > core.sshCommand > GIT_SSH）で解決する。既定の ssh では別名が分からない。"""
        wrap = self.bin / "ssh-work"
        wrap.write_text(f"#!/bin/sh\nFAKE_SSH_ALIASES=only=github.com FAKE_SSH_KEY=B16B1RD exec {self.bin / 'ssh'} \"$@\"\n")
        self.env["FAKE_SSH_KEY"] = ""  # 既定の ssh には鍵が無い。-T も git の ssh で繋ぐ
        wrap.chmod(0o755)
        self.set_origin("origin", "git@only:B16B1RD/demo.git")
        tok = self.claim()
        self.assertIn("skipped", self.w("check", "--dir", str(self.wt), "--from", str(self.repo))[1])
        subprocess.run(["git", "config", "core.sshCommand", f"{wrap} -o X=y"], env=self.env, cwd=self.repo, check=True)
        rc, r = self.begin(tok, "push:feat@core", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))  # 飛ばした場合は account が無い
        subprocess.run(["git", "config", "core.sshCommand", str(self.bin / "ssh")], env=self.env, cwd=self.repo, check=True)
        self.env["GIT_SSH_COMMAND"] = str(wrap)  # 環境変数が設定より優先
        rc, r = self.begin(tok, "push:feat@env", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))  # 飛ばした場合は account が無い
        del self.env["GIT_SSH_COMMAND"]
        subprocess.run(["git", "config", "core.sshCommand", str(wrap)], env=self.env, cwd=self.repo, check=True)
        self.env["GIT_SSH"] = str(self.bin / "ssh")  # 設定が GIT_SSH より優先
        rc, r = self.begin(tok, "push:feat@core-over-git-ssh", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))
        subprocess.run(["git", "config", "--unset", "core.sshCommand"], env=self.env, cwd=self.repo, check=True)
        self.env["GIT_SSH"] = str(wrap)
        rc, r = self.begin(tok, "push:feat@git-ssh", "--from", str(self.repo), "--verified", self.head_of_wt(), "--reviewed", "none:テストの外")
        self.assertEqual((rc, r["op"]["account"]), (0, "B16B1RD"))  # 飛ばした場合は account が無い

    def test_internal_ops_need_no_account(self):
        tok = self.claim()
        self.assertEqual(self.begin(tok, "local-note:x")[0], 0)
        self.assertEqual(self.begin(tok, "local-merge-base:x")[0], 0)  # 外部に出ない操作は local- で始める
        self.assertEqual(self.begin(tok, "local:pending")[0], 0)

    def test_external_looking_kinds_must_use_the_listed_names(self):
        """一覧に無い種類の鍵は、--from も権限も確かめずに記録されていた。書き間違い・言い換えを列挙しても漏れるので、
        外部操作の 6 つと local- で始まる種類のほかは止める。"""
        tok = self.claim()
        for key in ("Push:origin/main", "gh-pr:feat", "pr-create:feat", "issue_comment:1", "MERGE:pr-1", "push/origin/main@abc",
                    "pr#12", "gh pr:feat", "pull-request:x", "tag:v1", " push:x", "ｐｕｓｈ:x", "note:x", "localpush:x"):
            rc, r = self.begin(tok, key, "--from", str(self.repo))
            self.assertEqual(rc, 2, key)
            self.assertIn("push・pr・comment・merge・release・issue", r["reason"], key)
            self.assertIn("local-", r["reason"], key)
        self.assertEqual(self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"], [])  # 記録されない

    def test_unknown_gh_account_is_refused(self):
        """gh api user だけが失敗する token では、アカウントが空のまま比べて通っていた。アカウントが分からなければ止める。"""
        tok = self.claim()
        for key in ("push:feat-a", "comment:issue-a", "push:feat-b", "comment:issue-b"):
            self.env["FAKE_GH_MAP"] = f"{Path(self.tmp.name).resolve() / 'personal'}={'-' if key.endswith('a') else '403'}:ADMIN"
            rc, r = self.begin(tok, key, "--from", str(self.repo), "--verified", self.head_of_wt(), *decl(key))
            self.assertEqual(rc, 5, key)
            self.assertIn("gh のアカウントが分からない", r["reason"], key)


class TestVerifiedCommit(unittest.TestCase):
    """公開する操作は、検証した commit が作業場所の HEAD と同じときだけ通す（検証の後に変わった成果物を出さない）。"""

    setUp, tearDown, w, claim, begin = (TestAccountCheck.setUp, TestAccountCheck.tearDown, TestAccountCheck.w,
                                        TestAccountCheck.claim, TestAccountCheck.begin)

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt, check=True, capture_output=True, text=True).stdout.strip()

    def test_publish_needs_the_verified_commit(self):
        tok = self.claim()
        rc, r = self.begin(tok, "push:feat", "--from", str(self.repo))
        self.assertEqual(rc, 2)
        self.assertIn(self.head(), r["reason"])  # 今の HEAD を示す

    def test_publish_after_the_tree_changed_is_refused(self):
        verified = self.head()
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "after"], env=self.env, cwd=self.wt, check=True)
        tok = self.claim()
        rc, r = self.begin(tok, "pr:feat", "--from", str(self.repo), "--verified", verified, "--reviewed", "none:テストの外")
        self.assertEqual(rc, 6)
        self.assertIn(self.head(), r["reason"])
        self.assertEqual(self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"], [])  # 記録されない

    def test_publish_of_the_verified_commit_is_allowed_and_recorded(self):
        tok = self.claim()
        rc, r = self.begin(tok, "push:feat", "--from", str(self.repo), "--verified", self.head()[:10], "--reviewed", self.head()[:10])  # 短い SHA も受ける
        self.assertEqual((rc, r["op"]["verified"], r["op"]["reviewed"]), (0, self.head(), self.head()))

    def test_comment_needs_no_verified_commit(self):
        tok = self.claim()
        self.assertEqual(self.begin(tok, "comment:pr-1", "--from", str(self.repo))[0], 0)



class TestReviewedCommit(unittest.TestCase):
    """push・pr は、届ける前の審査を通した commit（か、要らない理由）を宣言しないと出せない。"""
    setUp, tearDown, w, claim, begin, head = (TestAccountCheck.setUp, TestAccountCheck.tearDown, TestAccountCheck.w,
                                              TestAccountCheck.claim, TestAccountCheck.begin, TestVerifiedCommit.head)
    review_record = TestAccountCheck.review_record

    def commit(self, name):
        (self.wt / name).parent.mkdir(parents=True, exist_ok=True)
        (self.wt / name).write_text(name, encoding="utf-8")
        for cmd in (["git", "add", name], ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name]):
            subprocess.run(cmd, env=self.env, cwd=self.wt, check=True)

    def publish(self, tok, key, *reviewed):
        return self.begin(tok, key, "--from", str(self.repo), "--verified", self.head(), *reviewed)

    def pending(self):
        return [e["key"] for e in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]]

    def ops_file(self):
        return b"".join(p.read_bytes() for p in sorted((Path(self.tmp.name).resolve() / "state" / "work").glob("*/ops.jsonl")))

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], env=self.env, cwd=self.wt, check=True, capture_output=True)

    def pushed(self, tok, key):
        self.assertEqual(self.publish(tok, key, "--reviewed", self.head())[0], 0)
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", key, "--result", "ok")[0], 0)

    def test_push_and_pr_need_the_risk_and_a_medium_or_high_risk_needs_a_review(self):
        # 危険度も理由も書かずに interrogate を省いて push できた（#17）
        self.auto_risk = False
        tok = self.claim()
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            for risk in ((), ("--risk", "中"), ("--risk", "中: "), ("--risk", "medium:普通のコード"), ("--risk", "低 理由")):
                rc, r = self.publish(tok, key, "--reviewed", self.head(), *risk)
                self.assertEqual(rc, 2, (key, risk))
                self.assertIn("--risk", r["reason"], (key, risk))
            for level in ("中", "高"):  # 中・高は interrogate を通すので、審査が要らない宣言とは並ばない
                rc, r = self.publish(tok, key, "--reviewed", "none:文書だけ", "--risk", f"{level}:普通のコード")
                self.assertEqual(rc, 2, (key, level))
                self.assertIn(f"危険度が{level}の変更は interrogate を通す", r["reason"], (key, level))
        self.assertEqual(self.ops_file(), before)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ", "--risk", "低:文書だけ")[0], 0)
        self.review_record(self.head(), interrogate=True)
        self.assertEqual(self.publish(tok, "pr:feat", "--reviewed", self.head(), "--risk", "中: 普通のコード")[0], 0)
        self.assertEqual(self.publish(tok, "push:feat@2", "--reviewed", self.head(), "--risk", "高:外部操作")[0], 0)
        recs = {json.loads(x)["key"]: json.loads(x) for x in self.ops_file().decode().splitlines()}
        self.assertEqual((recs["push:feat@1"]["risk"], recs["pr:feat"]["risk"]), ("低: 文書だけ", "中: 普通のコード"))

    def test_a_medium_or_high_risk_needs_an_interrogate_reviewer_not_only_the_regression_check(self):
        # 危険度を中と書いても、後退の一覧を攻める子（入口の条件 (5)）の記録だけで push でき、interrogate の観点の審査が一度も無かった（#25）
        # 照らすのは関門だけで、スキルの文（playbook-deliver・interrogate の 3）が関門と食い違わないかは見ない（文は読者役で確かめる）
        self.auto_risk = False
        tok = self.claim()  # setUp が置いた記録は --interrogate の無い子（条件 (5) の子と同じ形）
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            for level in ("中", "高"):
                rc, r = self.publish(tok, key, "--reviewed", self.head(), "--risk", f"{level}:普通のコード")
                self.assertEqual(rc, 6, (key, level))
                self.assertIn("--interrogate", r["reason"], (key, level))
        self.review_record(self.head(), record={"interrogate": False}, interrogate=True)  # 行だけが審査役だと言う
        self.review_record(self.head(), record={"interrogate": True}, interrogate=False)  # record.json だけが言う
        self.review_record(self.head(), record={"interrogate": True}, interrogate="true")  # 片側が真偽値でない
        self.review_record(self.head(), record={"interrogate": "true"}, interrogate=True)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "中:普通のコード")[0], 6)
        self.assertEqual(self.ops_file(), before)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "低:テストだけ")[0], 0)  # 低は (5) の子で足りる
        self.review_record(self.head(), interrogate=True)
        self.assertEqual(self.publish(tok, "pr:feat", "--reviewed", self.head(), "--risk", "中:普通のコード")[0], 0)
        self.commit("src/fix.py")  # 前の commit の審査役は、新しい commit の審査に数えない
        self.review_record(self.head())
        rc, r = self.publish(tok, "push:feat@2", "--reviewed", self.head(), "--risk", "高:外部操作")
        self.assertEqual(rc, 6)
        self.assertIn("--interrogate", r["reason"])

    def test_every_push_and_pr_needs_an_audit_of_the_head_even_when_no_review_is_declared(self):
        # 規則の文書の変更を、読者役を別の目的の読み手で、意味の判断を役割の違う agent で代えたまま --reviewed none: で出した。
        # none: は interrogate を省く宣言で、子を省く宣言でない。監査の中身（何を挙げたか）は見ない
        self.launcher_audits = False
        tok = self.claim()
        self.commit("docs/policy.md")  # setUp が置いた監査役の記録は前の commit のもの
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            for reviewed in ("none:文書だけ", self.head()):
                rc, r = self.publish(tok, key, "--reviewed", reviewed)
                self.assertEqual(rc, 6, (key, reviewed, r))
                self.assertIn("監査役", r["reason"], (key, reviewed))
                self.assertIn("--audit", r["reason"], (key, reviewed))
                # 監査役を起動できない（専用ログインが無い）利用者に、用意の仕方の置き場を示す
                self.assertIn("README の「任意機能の準備」", r["reason"], (key, reviewed))
        # 読み取り専用で ok の、片側だけが監査役と言う・書く子・ok でない記録は数えない
        self.review_record(self.head(), record={"audit": False}, audit=True)
        self.review_record(self.head(), record={"audit": True}, audit=False)
        self.review_record(self.head(), audit="true", record={"audit": "true"})
        self.review_record(self.head(), audit=True, write=True)
        self.review_record(self.head(), audit=True, status="not-run")
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")[0], 6)
        self.assertEqual(self.ops_file(), before)
        self.review_record(self.head(), audit=True)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")[0], 0)
        self.assertEqual(self.publish(tok, "pr:feat", "--reviewed", self.head())[0], 0)
        recs = {json.loads(x)["key"]: json.loads(x) for x in self.ops_file().decode().splitlines()}
        self.assertEqual(len(recs["push:feat@1"]["audits"]), 1)  # どの監査役の記録で通したかを残す

    def test_an_audit_that_sent_the_work_back_does_not_open_the_gate(self):
        # 監査役が本文で差し戻した（deliver: no）記録を、status の ok だけで関門に数えない。判定の欠けた記録と、行と record.json で
        # 判定が食い違う記録も数えない
        self.launcher_audits = False
        tok = self.claim()
        self.commit("src/fix.py")
        self.review_record(self.head(), audit=True, deliver="no")
        self.review_record(self.head(), audit=True, deliver=...)
        self.review_record(self.head(), audit=True, record={"deliver": "no"})
        self.review_record(self.head(), audit=True, deliver="no", record={"deliver": "yes"})
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")
        self.assertEqual(rc, 6, r)
        self.assertIn("監査役", r["reason"])
        self.assertIn("deliver: yes", r["reason"])  # 断る理由に、deliver: yes の記録が要ることを書く
        self.review_record(self.head(), audit=True)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")[0], 0)

    def test_push_and_pr_are_refused_when_the_risk_is_below_what_the_auditor_judged(self):
        # 指揮者が書く --risk を、HEAD の監査役が変更の全体で判定した段（記録の risk）より低くさせない（指示ファイルの追加と lint の除外の
        # 追加を、コードの変更が無いとして低で届けた。#90）。段の順は 低 < 中 < 高。push と pr の両方で、宣言と判定の 9 つの組を見る
        self.launcher_audits = self.auto_risk = False
        tok = self.claim()
        order, n = ("低", "中", "高"), 0
        for judged in order:
            self.commit(f"src/{judged}.py")
            self.review_record(self.head(), interrogate=True)  # 中・高の宣言に要る審査役（このテストの外の約束）
            self.review_record(self.head(), audit=True, risk=judged)
            for declared in order:
                for kind in ("push", "pr"):
                    n += 1
                    rc, r = self.publish(tok, f"{kind}:feat{n}", "--reviewed", self.head(), "--risk", f"{declared}:x")
                    if order.index(declared) >= order.index(judged):
                        self.assertEqual(rc, 0, (kind, declared, judged, r))
                    else:
                        self.assertEqual(rc, 6, (kind, declared, judged, r))
                        self.assertIn(f"--risk の危険度（{declared}）が、HEAD の監査役が判定した危険度（{judged}）より低い", r["reason"])

    def test_an_audit_without_a_matching_risk_judgement_does_not_open_the_push(self):
        # 監査役の記録の risk は、行と record.json の両方で同じ 低・中・高 のときだけ数える。risk の無い記録（更新前の launcher）・値の違う記録・
        # 行と record.json で食い違う記録・差し戻し（deliver: no）の記録の risk では通さない。yes の監査の段が割れたら、最も高い段と比べる
        self.launcher_audits = False
        tok = self.claim()
        self.commit("src/fix.py")
        self.review_record(self.head(), audit=True, risk=...)
        self.review_record(self.head(), audit=True, risk="low")
        self.review_record(self.head(), audit=True, risk="低", record={"risk": "中"})
        self.review_record(self.head(), audit=True, risk="中", record={"risk": "低"})
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", "none:文書だけ")
            self.assertEqual(rc, 6, (key, r))
            self.assertIn("監査役の記録に危険度の判定（risk）が無い。この版の launcher で監査役を立て直す", r["reason"])
        self.review_record(self.head(), audit=True, deliver="no", risk="低")  # 差し戻しの記録の risk は数えない
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")
        self.assertEqual(rc, 6, r)
        self.assertIn("監査役の記録に危険度の判定（risk）が無い", r["reason"])
        self.review_record(self.head(), audit=True, risk="高")
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")
        self.assertEqual(rc, 6, r)
        self.assertIn("HEAD の監査役が判定した危険度（高）より低い", r["reason"])
        self.review_record(self.head(), audit=True, risk="低")  # 段の判定が割れたら上の段（宣言以下の yes が在っても通さない）
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ")
        self.assertEqual(rc, 6, r)
        self.assertIn("HEAD の監査役が判定した危険度（高）より低い", r["reason"])
        self.review_record(self.head(), interrogate=True)  # 高の宣言に要る審査役（このテストの外の約束）
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "高:外部操作")
        self.assertEqual(rc, 0, r)
        self.commit("src/next.py")  # 低 → 中 の順に置いても、最も高い中と比べる（記録の順・文字の順で選ばない）
        self.review_record(self.head(), audit=True, risk="低")
        self.review_record(self.head(), audit=True, risk="中")
        rc, r = self.publish(tok, "push:feat@2", "--reviewed", "none:文書だけ")
        self.assertEqual(rc, 6, r)
        self.assertIn("HEAD の監査役が判定した危険度（中）より低い", r["reason"])

    def test_the_audit_that_opened_an_integration_also_opens_the_push_of_the_same_commit(self):
        # integrate の前に立てた監査役の記録は、統合した commit を後で push するときも、そのまま数える（関門は commit だけで探す。#97）
        self.launcher_audits = False
        rc, task = self.w("task", "start", "--dir", str(self.repo), "--holder", "A")
        self.assertEqual(rc, 0, task)
        at = Path(task["dir"])
        (at / "src.py").write_text("x\n", encoding="utf-8")
        for cmd in (["git", "add", "src.py"], ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "src"]):
            subprocess.run(cmd, env=self.env, cwd=at, check=True)
        rev = lambda ref, cwd: subprocess.run(["git", "rev-parse", ref], env=self.env, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
        head, main = rev("HEAD", at), rev("main", self.repo)
        audit = self.review_record(head, audit=True)
        rc, r = self.w("integrate", "--dir", str(at), "--token", task["token"], "--expected", main, "--verified", head)
        self.assertEqual((rc, r.get("commit")), (0, head), r)
        rc, c = self.w("claim", "--dir", str(self.repo), "--holder", "A")
        Path(c["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        rc, r = self.w("op", "begin", "--dir", str(self.repo), "--token", c["token"], "--key", "push:main", "--what", "x",
                       "--from", str(self.repo), "--verified", head, "--reviewed", head)
        self.assertEqual(rc, 0, r)
        recs = {json.loads(x)["key"]: json.loads(x) for x in self.ops_file().decode().splitlines()}
        self.assertEqual(recs["push:main"]["audits"], [audit])  # 統合の前の監査役の記録で通った

    def test_an_auditor_that_could_not_start_without_a_dedicated_login_opens_the_integration_but_not_the_push(self):
        # 専用ログインが無いせいで起動できなかった監査役の記録（launcher の no_login）は、integrate だけが数える。同じ commit の push は、
        # --reviewed none: でも審査を通した commit の宣言でも拒む（#97。push・PR は、専用ログインを用意してから使う任意機能）
        self.launcher_audits = False
        rc, task = self.w("task", "start", "--dir", str(self.repo), "--holder", "A")
        self.assertEqual(rc, 0, task)
        at = Path(task["dir"])
        (at / "src.py").write_text("x\n", encoding="utf-8")
        for cmd in (["git", "add", "src.py"], ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "src"]):
            subprocess.run(cmd, env=self.env, cwd=at, check=True)
        rev = lambda ref, cwd: subprocess.run(["git", "rev-parse", ref], env=self.env, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
        head, main = rev("HEAD", at), rev("main", self.repo)
        only_git, empty = Path(self.tmp.name) / "only-git", Path(self.tmp.name) / "empty-cfg"
        only_git.mkdir()
        empty.mkdir()
        (only_git / "git").symlink_to(shutil.which("git", path=self.env["PATH"]))
        prompt = Path(self.tmp.name) / "audit.md"
        prompt.write_text("返す前の判定をする\n", encoding="utf-8")
        p = subprocess.run([sys.executable, "-B", str(WORK.parent / "launch.py"), "--host", "claude", "--cwd", str(at), "--prompt-file", str(prompt), "--audit"],
                           env={**self.env, "PATH": str(only_git), "BB_WRIT_CONFIG_DIR": str(empty)}, capture_output=True, text=True, timeout=120)
        rec = json.loads(p.stdout)
        self.assertEqual((rec["status"], rec.get("no_login"), rec["head"]), ("unavailable", True, head), rec)
        rc, r = self.w("integrate", "--dir", str(at), "--token", task["token"], "--expected", main, "--verified", head)
        self.assertEqual((rc, r.get("audit_unavailable")), (0, rec["out"]), r)
        rc, c = self.w("claim", "--dir", str(self.repo), "--holder", "A")
        Path(c["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        before = self.ops_file()
        for reviewed in ("none:文書だけ", head):
            rc, r = self.w("op", "begin", "--dir", str(self.repo), "--token", c["token"], "--key", "push:main", "--what", "x",
                           "--from", str(self.repo), "--verified", head, "--reviewed", reviewed)
            self.assertEqual(rc, 6, (reviewed, r))
            self.assertIn(f"作業場所の HEAD {head} を対象にした監査役", r["reason"], reviewed)
        self.assertEqual(self.ops_file(), before)

    def test_an_audit_does_not_count_as_a_review(self):
        # 監査役は push ごとに立てる。審査役の代わりにすると、審査を通した commit の宣言が監査だけで通る
        self.launcher_reviews = self.launcher_audits = False
        tok = self.claim()
        self.commit("src/fix.py")
        self.review_record(self.head(), audit=True)
        self.review_record(self.head(), record={"audit": False}, audit=True)  # 片側だけが監査役と言う記録も、審査役に数えない
        self.review_record(self.head(), record={"audit": True}, audit=False)
        self.review_record(self.head(), audit=True, deliver="no")
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head())
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])
        # 審査役の関門の理由に、監査役の判定の案内を混ぜない（混ぜると、審査を通した祖先で監査を立て直せと誤って導く）
        self.assertNotIn("deliver", r["reason"])
        self.review_record(self.head())
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head())[0], 0)

    def test_first_push_and_pr_without_a_declaration_are_refused_and_not_recorded(self):
        tok = self.claim()
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key)
            self.assertEqual(rc, 2, key)
            self.assertIn("--reviewed", r["reason"], key)
            self.assertIn("終えた push・pr の記録が無い", r["reason"], key)
        self.assertEqual(self.ops_file(), before)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head())[0], 0)  # 言い直せば同じ鍵で通る

    def test_refusal_lists_the_files_changed_since_the_last_finished_push(self):
        tok = self.claim()
        self.commit("before.txt")
        self.pushed(tok, "push:feat@1")
        self.commit("between.txt")
        self.pushed(tok, "push:feat@2")
        self.commit("mid.txt")
        self.assertEqual(self.publish(tok, "push:feat@begun", "--reviewed", self.head())[0], 0)  # 終えていない push は前回に数えない
        self.commit("tests/test_new.py")
        self.commit("src/fix.py")
        rc, r = self.publish(tok, "push:feat@3")
        self.assertEqual(rc, 2)
        for name in ("mid.txt", "tests/test_new.py", "src/fix.py"):
            self.assertIn(name, r["reason"])
        for name in ("before.txt", "between.txt"):
            self.assertNotIn(name, r["reason"])

    def test_the_files_changed_are_shown_when_the_push_is_allowed(self):
        tok = self.claim()
        self.pushed(tok, "push:feat@1")
        self.commit("tests/test_new.py")
        rc, r = self.publish(tok, "push:feat@2", "--reviewed", self.head())
        self.assertEqual(rc, 0)
        self.assertIn("tests/test_new.py", r["changed"])

    def test_push_and_pr_of_a_commit_after_the_review_are_refused(self):
        reviewed = self.head()
        self.commit("docs.md")  # テストに触れない変更でも、審査の後に変えたら出せない
        tok = self.claim()
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", reviewed)
            self.assertEqual(rc, 6, key)
            self.assertIn(self.head(), r["reason"], key)
            self.assertIn("docs.md", r["reason"], key)
        self.assertEqual(self.ops_file(), before)  # 拒否は何も記録しない

    def test_a_commit_after_the_review_goes_out_when_the_change_since_is_declared_low(self):
        # 中の変更で、審査を通した後の文とテストだけの直しのたびに --interrogate の審査役を HEAD で立て直し、14 回続いた（#34）。
        # 審査を通した祖先と、そこから HEAD までの差分の危険度の宣言で出す。差分の中身（文だけか）は見ない（宣言は監査役が確かめる）
        self.auto_risk = self.launcher_reviews = self.launcher_audits = False
        tok = self.claim()
        reviewed = self.head()
        self.review_record(reviewed, interrogate=True)
        self.commit("docs.md")
        self.commit("tests/test_x.py")
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", reviewed, "--risk", "中:普通のコード")  # 宣言が無ければ、今までどおり
            self.assertEqual((rc, "--delta" in r["reason"], "docs.md" in r["reason"]), (6, True, True), key)
            for delta in ("中:普通のコード", "高:外部操作"):  # 差分が中・高なら、HEAD で審査を通す（低の形を書けとは返さない）
                rc, r = self.publish(tok, key, "--reviewed", reviewed, "--delta", delta, "--risk", "中:普通のコード")
                self.assertEqual((rc, "審査を通してから出す" in r["reason"], "の形で" in r["reason"]), (2, True, False), (key, delta))
            for delta in ("低", "低: ", "low:文だけ", "低 文だけ"):
                rc, r = self.publish(tok, key, "--reviewed", reviewed, "--delta", delta, "--risk", "中:普通のコード")
                self.assertEqual((rc, "--delta" in r["reason"]), (2, True), (key, delta))
            rc, r = self.publish(tok, key, "--reviewed", reviewed, "--delta", "低:文とテストだけ", "--risk", "中:普通のコード")
            self.assertEqual((rc, "監査役" in r["reason"]), (6, True), key)  # HEAD の監査役は、宣言があっても要る
        self.review_record(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", "none:文書だけ", "--delta", "低:文だけ", "--risk", "低:文書だけ")
        self.assertEqual((rc, "--delta" in r["reason"]), (2, True))  # 審査を通した commit が無い宣言とは並ばない
        self.review_record(self.head(), interrogate=True)
        rc, r = self.publish(tok, "pr:feat", "--reviewed", self.head(), "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual((rc, "--delta" in r["reason"]), (2, True))  # HEAD そのものの審査に、差分の宣言は要らない
        self.assertEqual(self.ops_file(), before)  # どの拒否も何も記録しない
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", reviewed, "--delta", "低:文とテストだけ", "--risk", "中:普通のコード")[0], 0)
        rec = json.loads(self.ops_file().decode().splitlines()[-1])
        self.assertEqual((rec["reviewed"], rec["delta"], rec["risk"]), (reviewed, "低: 文とテストだけ", "中: 普通のコード"))
        marker = Path(self.tmp.name) / "pushed"  # op run も同じ宣言で通り、中なら走らない
        run = lambda key, delta: self.w("op", "run", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x", "--from", str(self.repo),
                                        "--verified", self.head(), "--reviewed", reviewed, "--delta", delta, "--risk", "中:普通のコード",
                                        "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')")
        self.assertEqual((run("push:feat@2", "中:普通のコード")[0], marker.exists()), (2, False))
        self.assertEqual((run("push:feat@2", "低:文だけ")[0], marker.exists()), (0, True))

    def test_the_change_since_a_review_counts_only_from_an_ancestor_reviewed_here_as_the_risk_needs(self):
        # 祖先の審査は、この作業場所で立てた記録だけを数える（前のタスクで審査した main の履歴の commit を宣言すると、
        # このタスクで審査していない変更が通った。タスクの基点の審査は TestPremiseAfterRounds が見る）。
        # 祖先かは、置き換え（git replace）・grafts・commit-graph を外した、object の本当の親で見る。
        # merge-base が 0・1 の外で失敗する場面（壊れたリポジトリ）は作らない（0 でなければ拒否する）
        self.auto_risk = self.launcher_reviews = self.launcher_audits = False
        tok = self.claim()
        self.commit("src/base.py")  # setUp が審査役の記録を置いた最初の commit の後
        self.commit("src/a.py")
        gone = self.head()
        self.review_record(gone, interrogate=True)
        self.git("reset", "-q", "--hard", "HEAD~1")  # 審査した commit を履歴から外した（rebase・amend の後）
        reviewed = self.head()
        self.commit("src/b.py")
        elsewhere = self.head()
        self.review_record(elsewhere, interrogate=True, cwd=str(self.repo))  # 別の作業場所で審査した
        self.commit("docs.md")
        self.commit("docs2.md")
        self.review_record(self.head(), audit=True)
        before = self.ops_file()
        publish = lambda c, risk="中:普通のコード": self.publish(tok, "push:feat@1", "--reviewed", c, "--delta", "低:文だけ", "--risk", risk)
        rc, r = publish(reviewed, "低:文書だけ")
        self.assertEqual((rc, "審査役の記録が無い" in r.get("reason", "")), (6, True))  # 祖先の審査の記録そのものも要る
        rc, r = publish(elsewhere)
        self.assertEqual((rc, "この作業場所" in r.get("reason", "")), (6, True))
        rc, r = publish(gone)
        self.assertEqual((rc, "祖先" in r.get("reason", ""), "hint" in r.get("reason", "")), (6, True, False), r)
        self.git("replace", "--graft", "HEAD", gone)  # 置き換えで、外れた commit を親に見せる
        rc, r = publish(gone)
        self.assertEqual((rc, "祖先" in r.get("reason", "")), (6, True))
        self.git("replace", "-d", self.head())
        grafts = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "info/grafts"], env=self.env, cwd=self.wt,
                                     capture_output=True, text=True, check=True).stdout.strip())
        grafts.parent.mkdir(parents=True, exist_ok=True)
        grafts.write_text(f"{self.head()} {gone}\n")
        rc, r = publish(gone)
        self.assertEqual((rc, "祖先" in r.get("reason", "")), (6, True))
        grafts.unlink()
        self.env["GIT_GRAFT_FILE"] = str(Path(self.tmp.name) / "grafts")
        Path(self.env["GIT_GRAFT_FILE"]).write_text(f"{self.head()} {gone}\n")
        rc, r = publish(gone)
        self.assertEqual((rc, "祖先" in r.get("reason", "")), (6, True))
        del self.env["GIT_GRAFT_FILE"]
        self.git("tag", "keep-gone", gone)  # commit-graph に、外れた commit を親として書き込む
        self.git("commit-graph", "write", "--reachable")
        graph = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "objects/info/commit-graph"], env=self.env,
                                    cwd=self.wt, capture_output=True, text=True, check=True).stdout.strip())
        data = bytearray(graph.read_bytes())
        chunks = {bytes(data[8 + 12 * i:12 + 12 * i]): int.from_bytes(data[12 + 12 * i:20 + 12 * i], "big") for i in range(data[6])}
        count = int.from_bytes(data[chunks[b"OIDF"] + 255 * 4:chunks[b"OIDF"] + 256 * 4], "big")
        index = {bytes(data[chunks[b"OIDL"] + 20 * i:chunks[b"OIDL"] + 20 * (i + 1)]).hex(): i for i in range(count)}
        parent = subprocess.run(["git", "rev-parse", "HEAD~1"], env=self.env, cwd=self.wt, capture_output=True, text=True, check=True).stdout.strip()
        at = chunks[b"CDAT"] + 36 * index[parent] + 20  # HEAD の親の、1 つ目の親の番号
        data[at:at + 4] = index[gone].to_bytes(4, "big")
        data[-20:] = hashlib.sha1(bytes(data[:-20])).digest()
        graph.chmod(0o644)  # git は読み取り専用で書く
        graph.write_bytes(bytes(data))
        self.assertEqual(subprocess.run(["git", "merge-base", "--is-ancestor", gone, "HEAD"], env=self.env, cwd=self.wt).returncode, 0)
        rc, r = publish(gone)
        self.assertEqual((rc, "祖先" in r.get("reason", "")), (6, True), r)
        graph.unlink()
        mixed = parent  # HEAD の 1 つ前（docs.md）
        self.review_record(reviewed)  # --interrogate の無い子（入口の条件 (5) の子と同じ形）だけ
        rc, r = publish(reviewed)
        self.assertEqual((rc, "--interrogate" in r.get("reason", "")), (6, True), r)  # 祖先の審査も、危険度の求める形で照らす
        self.review_record(mixed)  # ここでは条件 (5) の子、--interrogate の審査役はほかの場所で
        self.review_record(mixed, interrogate=True, cwd=str(self.repo))
        rc, r = publish(mixed)
        self.assertEqual((rc, "--interrogate" in r.get("reason", "")), (6, True), r)
        self.assertEqual(self.ops_file(), before)  # どの拒否も何も記録しない
        self.assertEqual(publish(reviewed, "低:文書だけ")[0], 0)

    def test_a_moving_ref_an_unknown_commit_or_a_misspelled_none_is_refused(self):
        tok = self.claim()
        self.git("branch", "cafe1234", "HEAD")  # 16 進だけの名前のブランチ
        before = self.ops_file()
        for value in ("HEAD", "@", "main", "deadbeef", "cafe1234", "None: 文書だけ", " none: 文書だけ", "none 文書だけ"):
            rc, r = self.publish(tok, "push:feat@1", "--reviewed", value)
            self.assertEqual(rc, 2, value)
        self.assertEqual(self.ops_file(), before)

    def test_a_later_push_without_a_declaration_is_refused_even_if_no_test_changed(self):
        tok = self.claim()
        self.pushed(tok, "pr:feat")  # pr を終えた記録も前回に数える
        self.commit("docs.md")
        rc, r = self.publish(tok, "push:feat@2")
        self.assertEqual(rc, 2)
        self.assertIn("docs.md", r["reason"])

    def test_a_merge_is_not_counted_as_the_last_push(self):
        tok = self.claim()
        self.pushed(tok, "push:feat@1")
        self.commit("before_merge.txt")
        self.assertEqual(self.begin(tok, "merge:pr-1", "--from", str(self.repo), "--verified", self.head())[0], 0)
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "merge:pr-1", "--result", "ok")[0], 0)
        rc, r = self.publish(tok, "push:feat@2")
        self.assertIn("before_merge.txt", r["reason"])

    def test_the_last_push_is_chosen_by_when_it_finished(self):
        tok = self.claim()
        self.assertEqual(self.publish(tok, "push:feat@a", "--reviewed", self.head())[0], 0)
        self.commit("after_a.txt")
        self.pushed(tok, "push:feat@b")
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@a", "--result", "ok")[0], 0)
        rc, r = self.publish(tok, "push:feat@c")
        self.assertIn("after_a.txt", r["reason"])  # 最後に終えたのは a

    def test_a_rewritten_history_is_noted(self):
        tok = self.claim()
        self.commit("old.txt")
        self.pushed(tok, "push:feat@1")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.commit("new.txt")
        rc, r = self.publish(tok, "push:feat@2")
        self.assertEqual(rc, 2)
        self.assertIn("祖先でない", r["reason"])

    def test_a_review_carries_over_when_only_the_commits_are_rebuilt(self):
        # 審査の後に bot が PR のブランチを作り直し（ツリーは同じ）、祖先の照合が切れて、同じ中身の審査をやり直した
        tok = self.claim()
        self.commit("docs.md")
        old = self.head()
        self.git("commit", "-q", "--amend", "-m", "rebuilt")  # 中身は同じで、commit だけが変わる
        self.assertNotEqual(self.head(), old)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", old)[0], 0)
        self.assertEqual(self.publish(tok, "push:feat@2", "--reviewed", old, "--delta", "低:文だけ")[0], 0)  # 差分の無い --delta も通る
        self.commit("after.md")  # 作り直した commit の上の、文だけの直し
        self.assertEqual(self.publish(tok, "push:feat@3", "--reviewed", old, "--delta", "低:文だけ")[0], 0)
        self.git("reset", "-q", "--hard", "HEAD~2")
        (self.wt / "docs.md").write_text("other", encoding="utf-8")  # 中身の違う作り直しは引き継がない
        self.git("add", "docs.md")
        self.git("commit", "-q", "-m", "docs")
        rc, r = self.publish(tok, "push:feat@4", "--reviewed", old, "--delta", "低:文だけ")
        self.assertEqual(rc, 6)
        self.assertIn("祖先でない", r["reason"])
        rc, r = self.publish(tok, "push:feat@5", "--reviewed", old)
        self.assertEqual(rc, 6)
        self.assertIn("審査の後に変えた", r["reason"])

    def test_no_review_needs_a_reason_and_is_recorded(self):
        tok = self.claim()
        for key in ("push:feat@empty", "pr:feat-empty"):
            self.assertEqual(self.publish(tok, key, "--reviewed", "none:  ")[0], 2, key)
        self.assertEqual(self.pending(), [])
        for key in ("push:feat@docs", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", "none: 文書だけ")
            self.assertEqual((rc, r["op"]["reviewed"]), (0, "none: 文書だけ"), key)

    def test_the_reviewed_commit_is_recorded_in_full_for_push_and_pr(self):
        tok = self.claim()
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", self.head()[:10])
            self.assertEqual((rc, r["op"]["reviewed"]), (0, self.head()), key)

    def test_a_commit_no_reviewer_was_launched_on_is_refused(self):
        """Issue #14: 子を立てずに、書き手が HEAD を --reviewed に書いても通さない。"""
        self.launcher_reviews = False
        tok = self.claim()
        self.commit("tests/test_new.py")
        before = self.ops_file()
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", self.head())
            self.assertEqual(rc, 6, key)
            self.assertIn("審査役の記録が無い", r["reason"], key)
        self.assertEqual(self.ops_file(), before)  # 拒否は何も記録しない

    def test_a_commit_a_read_only_reviewer_returned_ok_on_is_allowed_and_the_record_is_kept(self):
        self.launcher_reviews = False
        tok = self.claim()
        self.commit("tests/test_new.py")
        outs = [self.review_record(self.head()), self.review_record(self.head())]  # A と B
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head()[:10])
        self.assertEqual((rc, r["op"]["reviews"]), (0, outs), r)

    def test_records_of_another_commit_a_failed_or_unrun_review_or_a_writing_child_do_not_count(self):
        self.launcher_reviews = self.launcher_audits = False
        tok = self.claim()
        before_fix = self.head()
        self.commit("tests/test_new.py")
        self.review_record(before_fix)  # 直す前の commit の審査
        h = self.head()
        for over in ({"status": "not-run"}, {"status": "failed"}, {"status": "invalid-report"}, {"status": "quota"}, {"status": "unavailable"},
                     {"status": ...},
                     {"write": True}, {"write": ...}, {"write": 0}, {"head": None}, {"head": h[:12]}, {"head": h.upper()}, {"out": ...}):
            self.review_record(h, **over)
        for record in ({"head": None}, {"status": "failed"}, {"write": True}, {"out": "/elsewhere"}):  # 行だけ書き換えた記録
            self.review_record(h, record=record)
        self.review_record(h, out="/a\x00b")  # 開けない名前の out（os.open が ValueError）
        gone = self.review_record(h)  # out の record.json が無い
        (Path(gone) / "record.json").unlink()
        fifo = self.review_record(h)  # out の record.json が FIFO（開くと止まる）
        (Path(fifo) / "record.json").unlink()
        os.mkfifo(Path(fifo) / "record.json")
        delegations = Path(self.env["BB_WRIT_STATE_DIR"]) / "delegations.jsonl"
        with open(delegations, "ab") as f:
            f.write(b'[1]\nnull\n"x"\n' + b'{"head": "' + h.encode() + b'", "status": "o\n' + b'{"x": "\xff"}\n' + b"[" * 100000 + b"\n")
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", h)
        self.assertEqual(rc, 6, r)
        self.assertIn("record.json を読めない行が 6 行", r["reason"])  # 書きかけ・UTF-8 でない・深すぎる行と、record.json の無い・FIFO・開けない名前の行
        self.review_record(h, audit=True)  # 監査役の記録は置く（無いと、相対の out を受けても監査役の関門で同じ 6 になり、区別できない）
        rel = Path(self.tmp.name) / "rel"  # 相対の out（work.py の場所で解かれる。launcher は絶対パスを書く）
        rel.mkdir()
        rel_out = "rel"  # w() の work.py は self.tmp.name で動く
        (rel / "record.json").write_text(json.dumps({"head": h, "status": "ok", "write": False, "out": rel_out}))
        with open(delegations, "a", encoding="utf-8") as f:
            f.write(json.dumps({"head": h, "status": "ok", "write": False, "out": rel_out}) + "\n")
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", h)
        self.assertEqual(rc, 6, r)  # 相対の out は数えない（監査役の記録はあるので、数えると通ってしまう）
        delegations.chmod(0)  # 委任の記録そのものを読めない
        try:
            if not os.access(delegations, os.R_OK):  # root では権限で止められない
                rc, r = self.publish(tok, "push:feat@1", "--reviewed", h)
                self.assertEqual(rc, 6, r)
                self.assertIn("を読めない", r["reason"])
        finally:
            delegations.chmod(0o644)
        self.review_record(h)
        self.review_record(h, audit=True)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", h)[0], 0)

    def test_no_delegation_record_at_all_is_a_refusal_not_a_crash(self):
        self.launcher_reviews = self.launcher_audits = False
        tok = self.claim()
        (Path(self.env["BB_WRIT_STATE_DIR"]) / "delegations.jsonl").unlink()  # setUp が置いた記録も無い（初めての利用）
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head())
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])
        self.assertNotIn("読めない", r["reason"])  # 無いのは壊れた印でない
        delegations = Path(self.env["BB_WRIT_STATE_DIR"]) / "delegations.jsonl"
        broken_link = lambda p: os.symlink(Path(self.tmp.name) / "no-such-file", p)
        for make in (os.mkfifo, Path.mkdir, broken_link):  # 読めない形。FIFO は開くと止まる
            with self.subTest(make=getattr(make, "__name__", "")):
                make(delegations)
                rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head())
                self.assertEqual(rc, 6, r)
                self.assertIn("を読めない", r["reason"])
                (delegations.rmdir if delegations.is_dir() else delegations.unlink)()

    def test_op_run_refuses_a_commit_no_reviewer_was_launched_on_and_does_not_run_the_command(self):
        self.launcher_reviews = False
        tok = self.claim()
        self.commit("tests/test_new.py")
        marker = Path(self.tmp.name) / "pushed"
        rc, r = self.w("op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--what", "x", "--from", str(self.repo),
                       "--verified", self.head(), "--reviewed", self.head(), "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')")
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])
        self.assertFalse(marker.exists())
        self.review_record(self.head())
        rc, r = self.w("op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--what", "x", "--from", str(self.repo),
                       "--verified", self.head(), "--reviewed", self.head(), "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')")
        self.assertEqual(rc, 0, r)
        self.assertTrue(marker.exists())

    def test_no_review_needs_no_reviewer_record(self):
        self.launcher_reviews = False
        tok = self.claim()
        self.commit("docs.md")  # setUp が最初の commit に置いた審査役の記録の無い HEAD で試す
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", "none: 文書だけ")[0], 0)

    def test_merge_release_comment_and_issue_need_no_declaration(self):
        tok = self.claim()
        for key in ("merge:pr-1", "release:v1"):
            self.assertEqual(self.begin(tok, key, "--from", str(self.repo), "--verified", self.head())[0], 0, key)
        for key in ("comment:pr-1", "issue:new"):
            self.assertEqual(self.begin(tok, key, "--from", str(self.repo))[0], 0, key)

def permissions_bind():
    """chmod 0 のファイルを開けない（権限の制限が効く）か。root や CAP_DAC_OVERRIDE では効かない。"""
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "p"
        f.write_text("x")
        f.chmod(0)
        try:
            open(f).close()
            return False
        except PermissionError:
            return True
        finally:
            f.chmod(0o644)


PERMISSIONS_BIND = permissions_bind()


TRIAGE_LINE = "- 指摘の扱い（審査の指摘ごとに、対応する・記録のみ・退ける と理由を、直す前に）:"


class TestNotRunDeclaration(unittest.TestCase):
    """子が sandbox のせいで対象のテスト・検査を実行できずに not-run で返ったとき、作業者が --not-run <理由> で宣言すれば、
    その記録（not-run で、実行の欄に no と書いたもの）を push・pr の審査役・監査役に数える（#39。headless Chrome のテストでは、
    子を何回立てても ok の記録ができず、作業者が関門の外で出した）。宣言の真偽と、親がテストを実行したかは見ない（監査役が判定する）。"""
    setUp, tearDown, w, claim, head = TestAccountCheck.setUp, TestAccountCheck.tearDown, TestAccountCheck.w, TestAccountCheck.claim, TestVerifiedCommit.head
    review_record, commit, publish, ops_file = TestAccountCheck.review_record, TestReviewedCommit.commit, TestReviewedCommit.publish, TestReviewedCommit.ops_file
    begin = TestAccountCheck.begin
    launcher_reviews = launcher_audits = False  # 記録はこのテストが置く
    WHY = "headless Chrome が子の sandbox で起動しない（終了コード 134）"

    def could_not_run(self, commit, **over):
        return self.review_record(commit, status="not-run", execution="no", **over)

    def test_children_that_could_not_run_are_refused_without_the_declaration(self):
        tok = self.claim()
        self.commit("src/page.js")
        self.could_not_run(self.head())
        self.review_record(self.head(), audit=True)
        for key in ("push:feat@1", "pr:feat"):
            rc, r = self.publish(tok, key, "--reviewed", self.head())
            self.assertEqual(rc, 6, (key, r))
            self.assertIn("審査役の記録が無い", r["reason"])
            self.assertIn("--not-run", r["reason"])  # 止まったその場で出口を示す（関門の外で出させない）
        self.commit("src/other.js")  # 審査役は ok、監査役だけが実行できなかった commit
        self.review_record(self.head())
        self.could_not_run(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head())
        self.assertEqual(rc, 6, r)
        self.assertIn("監査役", r["reason"])
        self.assertIn("--not-run", r["reason"])
        self.assertEqual(self.ops_file(), b"")

    def test_the_declaration_counts_children_that_wrote_they_could_not_run(self):
        tok = self.claim()
        self.commit("src/page.js")
        self.could_not_run(self.head())
        self.could_not_run(self.head(), audit=True)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--not-run", self.WHY)[0], 0)
        self.assertEqual(self.publish(tok, "pr:feat", "--reviewed", self.head(), "--not-run", "  " + self.WHY + "\n")[0], 0)
        recs = {json.loads(x)["key"]: json.loads(x) for x in self.ops_file().decode().splitlines()}
        self.assertEqual((recs["push:feat@1"]["not_run"], recs["pr:feat"]["not_run"]), (self.WHY, self.WHY))  # 宣言は記録に残る
        self.assertEqual(len(recs["push:feat@1"]["reviews"]), 1)
        self.assertEqual(len(recs["push:feat@1"]["audits"]), 1)

    def test_the_risk_an_auditor_that_could_not_run_judged_is_compared_with_the_declared_risk(self):
        # --not-run の宣言で数える not-run の監査役の記録も、判定した危険度の段を --risk と比べる
        tok = self.claim()
        self.commit("src/page.js")
        self.could_not_run(self.head(), interrogate=True)
        self.could_not_run(self.head(), audit=True, risk="中")
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "低:文だけ", "--not-run", self.WHY)
        self.assertEqual(rc, 6, r)
        self.assertIn("--risk の危険度（低）が、HEAD の監査役が判定した危険度（中）より低い", r["reason"])
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "中:普通のコード", "--not-run", self.WHY)
        self.assertEqual(rc, 0, r)

    def test_a_report_without_the_execution_field_is_not_counted_even_with_the_declaration(self):
        # 実行の欄の無い報告は、launcher が読んだだけとして not-run にしたもの。実行を試みたかが分からない
        tok = self.claim()
        self.commit("src/page.js")
        self.review_record(self.head(), status="not-run", execution=...)  # 欄が無い
        self.review_record(self.head(), status="not-run", execution=None)
        self.review_record(self.head(), status="not-run", execution="no", record={"execution": None})  # record.json だけが欄を欠く
        self.review_record(self.head(), status="not-run", execution=None, record={"execution": "no"})  # 行だけが欄を欠く
        self.review_record(self.head(), status="not-run", execution="not-needed")
        self.review_record(self.head(), status="failed", execution="no")  # not-run でない失敗は数えない
        self.review_record(self.head(), status="ok", execution="no", record={"status": "failed"})  # 片側が失敗
        self.could_not_run(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--not-run", self.WHY)
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])
        self.review_record(self.head())  # ok の審査役は、宣言があっても今のとおり数える
        self.review_record(self.head(), audit=True, status="not-run", execution=...)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--not-run", self.WHY)[0], 0)

    def test_records_whose_row_and_record_json_disagree_are_not_counted_with_the_declaration(self):
        # 委任の記録の行と out の record.json で status・execution が食い違う記録は数えない（launcher は同じ rec から両方を書く。
        # 行を not-run/no、record.json を ok/yes にすると、宣言で関門を通った。最後の周の審査）
        tok = self.claim()
        self.commit("src/page.js")
        self.review_record(self.head(), status="not-run", execution="no", record={"status": "ok", "execution": "yes"})  # 両方が食い違う
        self.review_record(self.head(), status="not-run", execution="no", record={"status": "ok"})  # status だけが食い違う
        self.review_record(self.head(), status="ok", execution="no", record={"execution": "yes"})  # execution だけが食い違う（行は ok でも数えない）
        self.could_not_run(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--not-run", self.WHY)
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])

    def test_an_empty_reason_or_a_declaration_outside_push_and_pr_is_refused(self):
        tok = self.claim()
        self.commit("src/page.js")
        self.could_not_run(self.head())
        self.could_not_run(self.head(), audit=True)
        for why in ("", "  ", "\n"):
            rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--not-run", why)
            self.assertEqual(rc, 2, (why, r))
            self.assertIn("--not-run の後に", r["reason"])
        for key in ("merge:feat", "comment:feat", "local:x"):
            rc, r = self.begin(tok, key, "--from", str(self.repo), "--verified", self.head(), "--not-run", self.WHY)
            self.assertEqual(rc, 2, (key, r))
            self.assertIn("push・pr", r["reason"])
        self.assertEqual(self.ops_file(), b"")

    def test_the_hint_shows_only_where_the_declaration_would_count(self):
        # 案内は、その役の not-run の記録があるときだけ出す（監査役だけが not-run で審査役の記録が無いと、宣言しても通らない）。
        # 危険度が中・高で、ok の子と not-run の --interrogate の子が混ざったときは、--interrogate の拒否でも出す（#39 の 1 周目の審査）
        tok = self.claim()
        self.commit("src/page.js")
        self.could_not_run(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head())
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])
        self.assertNotIn("--not-run", r["reason"])
        self.review_record(self.head())  # ok の審査役（--interrogate なし）
        self.could_not_run(self.head(), interrogate=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "中:普通のコード")
        self.assertEqual(rc, 6, r)
        self.assertIn("--interrogate", r["reason"])
        self.assertIn("--not-run <子が実行できなかった理由>", r["reason"])
        self.commit("src/other.js")  # 審査役は ok と not-run、監査役の記録は無い（監査役の拒否では、審査役の not-run を案内しない）
        self.review_record(self.head())
        self.could_not_run(self.head())
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head())
        self.assertEqual(rc, 6, r)
        self.assertIn("監査役", r["reason"])
        self.assertNotIn("--not-run <子が", r["reason"])

    def test_the_hint_is_not_shown_for_ok_records_or_other_places(self):
        # ok の審査役だけで --interrogate の記録が無い場面と、--delta で別の場所の not-run だけがある場面では、宣言しても通らないので案内しない
        tok = self.claim()
        self.commit("src/page.js")
        self.review_record(self.head())
        self.review_record(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "中:普通のコード")
        self.assertEqual(rc, 6, r)
        self.assertIn("--interrogate", r["reason"])
        self.assertNotIn("--not-run <子が", r["reason"])
        reviewed = self.head()
        self.commit("docs/page.md")
        self.review_record(self.head(), audit=True)
        self.could_not_run(reviewed, cwd=str(self.repo), interrogate=True)  # 別の場所（元の checkout）を --cwd にした not-run の --interrogate の子
        rc, r = self.publish(tok, "push:feat@2", "--reviewed", reviewed, "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual(rc, 6, r)
        self.assertNotIn("--not-run <子が", r["reason"])
        self.commit("src/three.js")  # ok の審査役と not-run の審査役（どちらも --interrogate なし）。中の拒否は --interrogate の記録の無さ
        self.review_record(self.head())
        self.could_not_run(self.head())
        self.review_record(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@3", "--reviewed", self.head(), "--risk", "中:普通のコード")
        self.assertEqual(rc, 6, r)
        self.assertNotIn("--not-run <子が", r["reason"])
        self.commit("src/four.js")  # --delta で、この場所の審査が無く、別の場所の not-run の審査役だけがある
        reviewed = self.head()
        self.could_not_run(reviewed, cwd=str(self.repo))
        self.commit("docs/four.md")
        self.review_record(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@4", "--reviewed", reviewed, "--delta", "低:文だけ")
        self.assertEqual(rc, 6, r)
        self.assertIn("審査役の記録が無い", r["reason"])
        self.assertNotIn("--not-run <子が", r["reason"])

    def test_the_declaration_also_counts_an_interrogate_reviewer_that_could_not_run(self):
        # 監査役だけ通しても、危険度が中・高の変更は --interrogate の審査役の記録が無いと止まる
        tok = self.claim()
        self.commit("src/page.js")
        self.could_not_run(self.head())  # --interrogate の無い子だけ
        self.could_not_run(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "中:普通のコード", "--not-run", self.WHY)
        self.assertEqual(rc, 6, r)
        self.assertIn("--interrogate", r["reason"])
        self.could_not_run(self.head(), interrogate=True)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", self.head(), "--risk", "中:普通のコード", "--not-run", self.WHY)[0], 0)

    def test_the_declaration_counts_an_ancestor_review_with_a_low_delta(self):
        tok = self.claim()
        self.commit("src/page.js")
        reviewed = self.head()
        self.could_not_run(reviewed)
        self.commit("docs/page.md")
        self.could_not_run(self.head(), audit=True)
        rc, r = self.publish(tok, "push:feat@1", "--reviewed", reviewed, "--delta", "低:文だけ")
        self.assertEqual(rc, 6, r)
        self.assertEqual(self.publish(tok, "push:feat@1", "--reviewed", reviewed, "--delta", "低:文だけ", "--not-run", self.WHY)[0], 0)


PREMISE_LINE = "- 仕組みの要否（審査が 3 周に達したら、直しを書く前に、目的の値で仕組みあり・なし・別の形を比べて）:"


class TestPremiseAfterRounds(unittest.TestCase):
    """task start の作業場所を --cwd にして審査役・確かめ役を立てた、互いに異なる commit が 3 つに達したら、審査を通した commit の
    push・pr は、記録の仕組みの要否の欄が空なら拒否する。審査の周ごとに仕組みへ直しを足し、仕組みが目的に要るかを誰も問わないまま
    周が止まらなかった。照らすのは欄が空かどうかだけで、比べた値の真偽は見ない。拒否は note.empty の欄の名前で見る。"""
    setUp, tearDown, w, review_record = TestAccountCheck.setUp, TestAccountCheck.tearDown, TestAccountCheck.w, TestAccountCheck.review_record
    launcher_reviews = False  # 審査役の記録は、このテストが置く

    def start(self):
        r = self.w("task", "start", "--dir", str(self.repo), "--holder", "A")[1]
        self.wt, self.tok, self.note = Path(r["dir"]), r["token"], Path(r["note"]["path"])
        return r

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], env=self.env, cwd=cwd or self.wt,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, name, amend=False):
        (self.wt / name).write_text(name, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", *(["--amend", "--no-edit"] if amend else ["-m", name]))
        return self.git("rev-parse", "HEAD")

    def publish(self, key, head, premise=None):
        self.note.write_text(FILLED_NOTE + ("" if premise is None else f"{PREMISE_LINE}{premise}\n"), encoding="utf-8")
        return self.w("op", "begin", "--dir", str(self.wt), "--token", self.tok, "--key", key, "--what", "x",
                      "--from", str(self.repo), "--verified", head, "--reviewed", head)

    def refused(self, key, head, premise=None):
        rc, res = self.publish(key, head, premise)
        return rc == 2 and res.get("note", {}).get("empty") == [PREMISE_LINE[2:-1]]

    def ops(self):
        return b"".join(p.read_bytes() for p in sorted((Path(self.tmp.name).resolve() / "state" / "work").glob("*/ops.jsonl")))

    def delta(self, key, reviewed, premise=None):
        self.note.write_text(FILLED_NOTE + ("" if premise is None else f"{PREMISE_LINE}{premise}\n"), encoding="utf-8")
        return self.w("op", "begin", "--dir", str(self.wt), "--token", self.tok, "--key", key, "--what", "x", "--from", str(self.repo),
                      "--verified", self.git("rev-parse", "HEAD"), "--reviewed", reviewed, "--delta", "低:文だけ", "--risk", "中:普通のコード")

    def test_a_review_of_the_task_base_does_not_cover_the_change_since(self):
        # 実装の前に作業場所で基点（計画）を --interrogate で審査した記録があると、--delta でタスクの変更の全部が出た（#34 の審査）
        older = self.git("rev-parse", "HEAD", cwd=self.repo)  # 基点より前の commit
        self.git("commit", "-q", "--allow-empty", "-m", "base", cwd=self.repo)
        r = self.start()
        self.commit("src.py")
        self.review_record(self.git("rev-parse", "HEAD"), audit=True)
        before = self.ops()
        for c in (r["base"], older):
            self.review_record(c, interrogate=True)
            rc, res = self.delta("push:feat@a", c)
            self.assertEqual((rc, "基点" in res.get("reason", "")), (6, True), res)
        self.git("checkout", "-q", "-b", "side", older)  # 基点より前から分かれた系統の commit を取り込み、ここで審査した
        side = self.commit("side.py")
        self.git("checkout", "-q", "-")
        self.git("merge", "-q", "--no-edit", side)
        self.review_record(side, interrogate=True)
        self.review_record(self.git("rev-parse", "HEAD"), audit=True)
        # 基点より後と確かめられないものは通さない（確かめの失敗・shallow と同じ側）。基点の確かめが 0・1 の外で失敗する場面
        # （壊れたリポジトリ）は作らない（先に HEAD の祖先の確かめが同じ object で失敗して拒否する）
        rc, res = self.delta("push:feat@a", side)
        self.assertEqual((rc, "基点" in res.get("reason", "")), (6, True), res)
        grafts = Path(self.git("rev-parse", "--path-format=absolute", "--git-path", "info/grafts"))
        grafts.parent.mkdir(parents=True, exist_ok=True)
        grafts.write_text(f"{side} {r['base']}\n")  # grafts で基点を side の親に見せても、本当の親で見る
        rc, res = self.delta("push:feat@a", side)
        self.assertEqual((rc, "基点" in res.get("reason", "")), (6, True), res)
        grafts.unlink()
        self.assertEqual(self.ops(), before)  # 拒否は何も記録しない
        # 作業場所の下の階層を --dir・--cwd にしても、同じ作業場所として基点を見る（下の階層で基点の確かめを外せた）
        (self.wt / "sub").mkdir()
        sub = self.w("claim", "--dir", str(self.wt / "sub"), "--holder", "B")[1]
        Path(sub["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        self.review_record(r["base"], interrogate=True, cwd=str(self.wt / "sub"))
        rc, res = self.w("op", "begin", "--dir", str(self.wt / "sub"), "--token", sub["token"], "--key", "push:feat@sub", "--what", "x",
                         "--from", str(self.repo), "--verified", self.git("rev-parse", "HEAD"), "--reviewed", r["base"],
                         "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual((rc, "基点" in res.get("reason", "")), (6, True), res)
        (self.wt / "sub3").mkdir()  # 下の階層に .git のファイルを置き、git の最上位をそこに変えても、同じ作業場所と見る
        (self.wt / "sub3" / ".git").write_text("gitdir: " + self.git("rev-parse", "--absolute-git-dir") + "\n")
        sub3 = self.w("claim", "--dir", str(self.wt / "sub3"), "--holder", "C")[1]
        Path(sub3["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        self.review_record(r["base"], interrogate=True, cwd=str(self.wt / "sub3"))
        rc, res = self.w("op", "begin", "--dir", str(self.wt / "sub3"), "--token", sub3["token"], "--key", "push:feat@sub3", "--what", "x",
                         "--from", str(self.repo), "--verified", self.git("rev-parse", "HEAD"), "--reviewed", r["base"],
                         "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual((rc, "基点" in res.get("reason", "")), (6, True), res)
        (self.wt / "sub3" / ".git").unlink()
        (self.wt / "sub3").rmdir()
        # タスクの外（元の checkout）は、タスクの作業場所と見ない。そこでの --delta は、タスクの基点を理由に断らない
        main = self.w("claim", "--dir", str(self.repo), "--holder", "D")[1]
        Path(main["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        self.git("commit", "-q", "--allow-empty", "-m", "later", cwd=self.repo)
        self.review_record(r["base"], interrogate=True, cwd=str(self.repo))
        self.review_record(self.git("rev-parse", "HEAD", cwd=self.repo), audit=True, cwd=str(self.repo))
        rc, res = self.w("op", "begin", "--dir", str(self.repo), "--token", main["token"], "--key", "push:main@later", "--what", "x",
                         "--from", str(self.repo), "--verified", self.git("rev-parse", "HEAD", cwd=self.repo), "--reviewed", r["base"],
                         "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual(rc, 0, res)
        reviewed = self.git("rev-parse", "HEAD")
        self.review_record(reviewed, interrogate=True)
        self.review_record(self.commit("docs.md"), audit=True)
        rc, res = self.delta("push:feat@a", reviewed, premise="比べた")  # 基点の前と別の系統の審査で、周は 3 に達している
        self.assertEqual(rc, 0, res)

    def test_a_change_since_a_review_still_needs_the_premise_after_three_rounds(self):
        # #34 の場面は 3 周を超えた作業場所からの push そのもの。--delta でも仕組みの要否を求める。下の階層の審査も周に数える
        self.start()
        heads = [self.commit(f"a{i}") for i in range(3)]
        (self.wt / "sub").mkdir()
        for h, cwd in zip(heads, (self.wt, self.wt / "sub", self.wt)):
            self.review_record(h, interrogate=True, cwd=str(cwd))
        self.review_record(self.commit("docs.md"), audit=True)
        rc, res = self.delta("push:feat@a", heads[2])
        self.assertEqual((rc, res.get("note", {}).get("empty")), (2, [PREMISE_LINE[2:-1]]), res)
        sub = self.w("claim", "--dir", str(self.wt / "sub"), "--holder", "B")[1]  # 下の階層を --dir にしても、同じ周で見る
        Path(sub["note"]["path"]).write_text(FILLED_NOTE, encoding="utf-8")
        rc, res = self.w("op", "begin", "--dir", str(self.wt / "sub"), "--token", sub["token"], "--key", "push:feat@sub", "--what", "x",
                         "--from", str(self.repo), "--verified", self.git("rev-parse", "HEAD"), "--reviewed", heads[2],
                         "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual((rc, res.get("note", {}).get("empty")), (6, None), res)  # --delta の審査の記録は --cwd が --dir と同じもの
        self.review_record(heads[2], interrogate=True, cwd=str(self.wt / "sub"))
        rc, res = self.w("op", "begin", "--dir", str(self.wt / "sub"), "--token", sub["token"], "--key", "push:feat@sub", "--what", "x",
                         "--from", str(self.repo), "--verified", self.git("rev-parse", "HEAD"), "--reviewed", heads[2],
                         "--delta", "低:文だけ", "--risk", "中:普通のコード")
        self.assertEqual((rc, res.get("note", {}).get("empty")), (2, [PREMISE_LINE[2:-1]]), res)
        self.assertEqual(self.delta("push:feat@a", heads[2], premise="比べた")[0], 0)

    def test_rounds_count_children_that_could_not_run_only_with_the_declaration(self):
        # ブラウザでテストするリポジトリでは審査がすべて not-run になり、数えないと 3 周の関門が働かない（#39）。宣言の無い push は今のとおり
        self.start()
        heads = [self.commit(f"a{i}") for i in range(3)]
        for h in heads[:2]:
            self.review_record(h, status="not-run", execution="no")
        self.review_record(heads[2], status="not-run", execution=...)  # 実行の欄の無い子と not-needed の子は、宣言があっても周に数えない
        self.review_record(heads[2], status="not-run", execution="not-needed")
        self.review_record(heads[2], status="not-run", execution="no", audit=True)
        self.note.write_text(FILLED_NOTE, encoding="utf-8")
        rc, res = self.w("op", "begin", "--dir", str(self.wt), "--token", self.tok, "--key", "push:feat@z", "--what", "x",
                         "--from", str(self.repo), "--verified", heads[2], "--reviewed", heads[1], "--delta", "低:文だけ",
                         "--not-run", "headless Chrome が子の sandbox で起動しない")
        self.assertEqual(rc, 0, res)  # 数える周は 2 つなので、仕組みの要否はまだ求めない
        self.review_record(heads[2], status="not-run", execution="no")
        def go(key, *extra, premise=None):
            self.note.write_text(FILLED_NOTE + ("" if premise is None else f"{PREMISE_LINE}{premise}\n"), encoding="utf-8")
            return self.w("op", "begin", "--dir", str(self.wt), "--token", self.tok, "--key", key, "--what", "x",
                          "--from", str(self.repo), "--verified", heads[2], "--reviewed", heads[2], *extra)
        rc, res = go("push:feat@a", "--not-run", "headless Chrome が子の sandbox で起動しない")
        self.assertEqual((rc, res.get("note", {}).get("empty")), (2, [PREMISE_LINE[2:-1]]), res)
        self.assertEqual(go("push:feat@a", "--not-run", "headless Chrome が子の sandbox で起動しない", premise="比べた")[0], 0)
        rc, res = go("push:feat@b")  # 宣言が無ければ not-run の記録は審査に数えない（周より前に止まる）
        self.assertEqual(rc, 6, res)
        self.review_record(heads[2])  # ok の審査役を足すと、宣言なしでは周は 1 つだけで、仕組みの要否は求めない
        self.assertEqual(go("push:feat@b")[0], 0)

    def test_audits_do_not_count_as_rounds(self):
        # 監査役は push ごとに立てるので、周に数えると、文書だけの PR でも 3 回目の push で仕組みの要否を求めてしまう
        self.start()
        heads = [self.commit(f"a{i}") for i in range(3)]
        for h in heads:
            self.review_record(h, audit=True)
        self.review_record(heads[1])
        self.review_record(heads[2])  # 審査は 2 周
        self.assertEqual(self.publish("push:feat@a", heads[2])[0], 0)

    def test_the_third_reviewed_commit_needs_the_premise_and_earlier_ones_do_not(self):
        r = self.start()
        self.review_record(r["base"])  # 基点そのものの審査は数えない
        heads = []
        for i in range(2):
            heads.append(self.commit(f"f{i}"))
            self.review_record(heads[-1])
        self.review_record(heads[1])  # 同じ commit を重ねて審査しても、周は増えない
        self.assertEqual(self.publish("push:feat@2", heads[1])[0], 0)  # 2 周目までは要らない
        self.w("op", "done", "--dir", str(self.wt), "--token", self.tok, "--key", "push:feat@2", "--result", "ok")
        heads.append(self.commit("f2"))
        self.review_record(heads[2])
        for premise in (None, "", "  "):  # 欄の行が無い（前の雛形の記録）、空、空白だけ
            with self.subTest(premise=premise):
                self.assertTrue(self.refused(f"push:feat@{premise!r}", heads[2], premise))
        rc, res = self.publish("push:feat@3", heads[2], " 列あり 590 秒・列なし 715 秒・job を分ける形 470 秒。別の形に替える")
        self.assertEqual(rc, 0, res)

    def test_the_field_can_use_the_short_name_and_several_lines(self):
        self.start()
        for i in range(3):
            self.review_record(head := self.commit(f"s{i}"))
        for i, body in enumerate(("- 仕組みの要否: 外す\n", f"{PREMISE_LINE}\n| 形 | 秒 |\n|---|---|\n| 列 | 590 |\n")):
            with self.subTest(body=body):
                self.note.write_text(FILLED_NOTE + body, encoding="utf-8")
                rc, res = self.w("op", "begin", "--dir", str(self.wt), "--token", self.tok, "--key", f"pr:feat@{i}", "--what", "x",
                                 "--from", str(self.repo), "--verified", head, "--reviewed", head)
                self.assertEqual(rc, 0, res)

    def test_only_ok_read_only_reviews_with_this_place_and_a_full_id_count(self):
        self.start()
        heads = [self.commit(f"o{i}") for i in range(4)]
        self.review_record(heads[0])
        self.review_record(heads[3])
        self.review_record(heads[1], status="failed")
        self.review_record(heads[2], write=True)
        self.review_record(heads[1], cwd=str(self.repo))  # ほかの場所（main の取り込みで履歴に入るほかのタスクの審査も同じ）
        with open(Path(self.env["BB_WRIT_STATE_DIR"]) / "delegations.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"head": heads[2][:12], "status": "ok", "write": False, "cwd": str(self.wt)}) + "\n")  # 短い ID
            f.write(json.dumps({"head": heads[2], "status": "ok", "write": False}) + "\n")  # cwd の無い行
        self.assertEqual(self.publish("push:feat@o", heads[3])[0], 0)  # 数えるのは 2 つだけ
        self.w("op", "done", "--dir", str(self.wt), "--token", self.tok, "--key", "push:feat@o", "--result", "ok")
        self.review_record(heads[1])
        self.assertTrue(self.refused("push:feat@o3", heads[3]))
        rel = os.path.relpath(self.wt, Path(self.tmp.name).resolve())  # 相対の --dir でも同じ作業場所として数える（w() は tmp で動く。
        # macOS の /var は /private/var への symlink で深さが違うので、実体のパスから相対にする）
        self.note.write_text(FILLED_NOTE, encoding="utf-8")
        rc, res = self.w("op", "begin", "--dir", rel, "--token", self.tok, "--key", "push:feat@rel", "--what", "x",
                         "--from", str(self.repo), "--verified", heads[3], "--reviewed", heads[3])
        self.assertEqual((rc, res.get("note", {}).get("empty")), (2, [PREMISE_LINE[2:-1]]), res)

    def test_reviews_of_commits_amended_away_still_count(self):
        self.start()
        self.review_record(self.commit("a"))
        self.review_record(self.commit("a2", amend=True))
        head = self.commit("a3", amend=True)
        self.review_record(head)
        self.assertTrue(self.refused("push:feat@amend", head))

    def test_a_reviewed_commit_merged_in_from_another_task_does_not_count(self):
        other = self.start()
        mine = self.start()  # 両方のタスクを同じ基点から始める
        self.wt, self.tok = Path(other["dir"]), other["token"]
        for i in range(2):
            self.review_record(self.commit(f"t{i}"))
        self.git("merge", "-q", "--ff-only", other["branch"], cwd=self.repo)  # ほかのタスクを main に統合した
        self.wt, self.tok, self.note = Path(mine["dir"]), mine["token"], Path(mine["note"]["path"])
        self.review_record(self.commit("m1"))
        before = self.git("rev-parse", "HEAD")
        self.git("merge", "-q", "--no-edit", "main")  # 統合の前に main を取り込む（playbook-parallel）
        head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(head, before)  # 取り込みで、ほかのタスクの審査済みの commit が履歴に入った
        self.review_record(head)
        self.assertEqual(self.publish("push:feat@merged", head)[0], 0)  # 自分の周は 2

    def test_removing_the_task_json_of_the_place_does_not_stop_the_count(self):
        self.start()
        for i in range(3):
            self.review_record(head := self.commit(f"j{i}"))
        for f in (Path(self.env["BB_WRIT_STATE_DIR"]) / "work").glob("*/task.json"):
            f.unlink()  # 書く子が書き換えうる場所。タスクは親の一覧から作業場所の dir で引く
        self.assertTrue(self.refused("push:feat@notask", head))

    def test_the_main_checkout_claimed_beside_a_task_is_not_counted(self):
        self.start()  # 同じリポジトリにタスクがある。元の checkout は task start の作業場所でない
        self.w("release", "--dir", str(self.wt), "--token", self.tok)
        self.wt = self.repo
        r = self.w("claim", "--dir", str(self.repo), "--holder", "A")[1]
        self.tok, self.note = r["token"], Path(r["note"]["path"])
        heads = [self.commit(f"c{i}") for i in range(3)]
        for h in heads:
            self.review_record(h)
        self.assertEqual(self.publish("push:main@claim", heads[2])[0], 0)

    def test_a_place_not_made_by_task_start_is_not_counted(self):
        TestAccountCheck.review_record(self, subprocess.run(["git", "rev-parse", "HEAD"], env=self.env, cwd=self.wt,
                                                            capture_output=True, text=True).stdout.strip())
        r = self.w("claim", "--dir", str(self.wt), "--holder", "A")[1]
        self.tok, self.note = r["token"], Path(r["note"]["path"])
        heads = [self.commit(f"g{i}") for i in range(3)]
        for h in heads:
            self.review_record(h)
        self.assertEqual(self.publish("push:feat@claim", heads[2])[0], 0)  # task start でない場所は数えない


class TestNoteBeforePublish(unittest.TestCase):
    """push・pr は、作業の記録の目的・制約・確かめ方・指摘の扱いが空なら出せない（指摘の扱いは、監査役をどの push・pr でも立てるので、
    --reviewed none: でも要る）。
    言い直し・記録・指摘の扱いの一覧を飛ばしたまま、長いセッションで作業が進んだ。照らすのは欄が空かどうかだけで、
    中身の真偽・書いた順・どの周の審査の指摘かは見ない（前の周の扱いが残っていれば通る）。空の欄は、拒否の文言でなく、
    拒否の JSON の note.empty（雛形の順の欄の名前）で見る。理由の文は、記録のパスと欄の名前が出ることと、読めない記録の理由だけを見る。"""
    setUp, tearDown, w, begin, head, review_record = (TestAccountCheck.setUp, TestAccountCheck.tearDown, TestAccountCheck.w,
                                                      TestAccountCheck.begin, TestVerifiedCommit.head, TestAccountCheck.review_record)
    fill_note = False

    def claim(self, body=None):
        r = self.w("claim", "--dir", str(self.wt), "--holder", "A")[1]
        self.note = Path(r["note"]["path"])
        if body is not None:
            self.note.write_text(body, encoding="utf-8")
        return r["token"], r

    def publish(self, tok, key, reviewed):
        return self.begin(tok, key, "--from", str(self.repo), "--verified", self.head(), "--reviewed", reviewed)

    def head_note(self, purpose="x", limits="x", check="x", triage="x"):
        return (f"# 作業の記録\n\n- 目的:{purpose}\n- 制約:{limits}\n- できたと分かる確かめ方（述語）:{check}\n"
                + ("" if triage is None else f"{TRIAGE_LINE}{triage}\n") + "- 決めたことと根拠: y\n")

    def test_the_template_as_claimed_is_refused_and_names_the_empty_fields(self):
        tok, r = self.claim()
        self.assertEqual(r["note"]["empty"], ["目的", "制約", "できたと分かる確かめ方（述語）"])  # 担当を取った場で知らせる
        for key in ("push:feat@1", "pr:feat"):
            rc, res = self.publish(tok, key, "none:文書だけ")
            self.assertEqual(rc, 2, key)
            self.assertIn(str(self.note), res["reason"])
            for name in ("目的", "制約", "できたと分かる確かめ方（述語）"):
                self.assertIn(name, res["reason"], key)
        self.assertEqual(self.pending(), [])  # 記録しない

    def test_each_required_field_alone_left_empty_is_refused(self):
        for empty in ("purpose", "limits", "check"):
            with self.subTest(empty=empty):
                tok, _ = self.claim(self.head_note(**{empty: "   "}))  # 空白だけは空
                rc, res = self.publish(tok, f"push:feat@{empty}", "none:文書だけ")
                self.assertEqual(rc, 2, res)
                name = {"purpose": "目的", "limits": "制約", "check": "できたと分かる確かめ方（述語）"}[empty]
                self.assertEqual(res["note"]["empty"], [name])
                self.w("release", "--dir", str(self.wt), "--token", tok)

    def test_the_triage_is_needed_even_when_no_review_is_declared(self):
        # 監査役（返す前の判定）はどの push・pr でも立てるので、その指摘の扱いを none: でも書かせる
        tok, r = self.claim(self.head_note(triage=None))
        rc, res = self.publish(tok, "push:feat@1", "none:文書だけ")
        self.assertEqual((rc, res["note"]["empty"]), (2, ["指摘の扱い（審査の指摘ごとに、対応する・記録のみ・退ける と理由を、直す前に）"]))
        self.note.write_text(self.head_note(), encoding="utf-8")
        self.assertNotIn("empty", self.w("status", "--dir", str(self.wt))[1]["note"])
        self.assertEqual(self.publish(tok, "push:feat@1", "none:文書だけ")[0], 0)

    def test_a_reviewed_commit_needs_the_triage(self):
        for triage in (None, "", "  "):  # 欄の行が無い（前の雛形の記録）、空、空白だけ
            with self.subTest(triage=triage):
                tok, _ = self.claim(self.head_note(triage=triage))
                rc, res = self.publish(tok, f"pr:feat@{triage!r}", self.head())
                self.assertEqual(rc, 2, res)
                self.assertEqual(res["note"]["empty"], ["指摘の扱い（審査の指摘ごとに、対応する・記録のみ・退ける と理由を、直す前に）"])
                self.w("release", "--dir", str(self.wt), "--token", tok)
        tok, _ = self.claim(self.head_note(triage=" F1 対応する: 実際の入力で落ちる"))
        self.assertEqual(self.publish(tok, "push:feat@ok", self.head())[0], 0)

    def test_lines_under_a_field_count_until_the_next_field_or_heading(self):
        table = "\n| 指摘 | 扱い |\n|---|---|\n| F1 | 対応する |\n  - 字下げした行"
        tok, _ = self.claim(self.head_note(purpose="\n  - 字下げした目的", triage=table))
        self.assertEqual(self.publish(tok, "push:feat@1", self.head())[0], 0)
        self.w("release", "--dir", str(self.wt), "--token", tok)
        # 見出しの下や次の欄に書いたものは、空の欄の中身に数えない
        body = self.head_note(purpose="", triage="x").replace("- 制約:x", "## 目的\n書いた\n- 制約:x")
        tok, _ = self.claim(body)
        rc, res = self.publish(tok, "push:feat@2", self.head())
        self.assertEqual((rc, res["note"]["empty"]), (2, ["目的"]))
        self.w("release", "--dir", str(self.wt), "--token", tok)
        # 字下げした行や行の途中の欄の名前は、欄に数えない（その前にあっても、雛形の行の欄を見る）
        tok, _ = self.claim(self.head_note(purpose="", triage="x").replace("# 作業の記録\n", "# 作業の記録\n  - 目的: 字下げ\n"))
        rc, res = self.publish(tok, "push:feat@3", self.head())
        self.assertEqual((rc, res["note"]["empty"]), (2, ["目的"]))
        self.w("release", "--dir", str(self.wt), "--token", tok)
        # 見出しは # の数によらず止める。欄の名前は ":" までで見る（名前で始まるだけの行は、欄でも次の欄の始まりでもない）
        for i, body in enumerate((self.head_note(purpose="", triage="x").replace("- 制約:x", "# 見出し\n書いた\n- 制約:x"),
                                  self.head_note(purpose="", triage="x").replace("# 作業の記録\n", "# 作業の記録\n- 目的外のこと: x\n"))):
            tok, _ = self.claim(body)
            rc, res = self.publish(tok, f"push:feat@h{i}", self.head())
            self.assertEqual((rc, res["note"]["empty"]), (2, ["目的"]), body)
            self.w("release", "--dir", str(self.wt), "--token", tok)
        for i, purpose in enumerate(("\n- 制約のメモも目的の中身", "\n#123 の件（見出しでない）", "\nメモ # 2（行の途中の # は見出しでない）")):
            tok, _ = self.claim(self.head_note(purpose=purpose, triage="x"))
            self.assertEqual(self.publish(tok, f"push:feat@c{i}", self.head())[0], 0, purpose)
            self.w("release", "--dir", str(self.wt), "--token", tok)
        # 欄の名前は括弧の中を省いてよい。省いた行も欄なので、前の欄の中身に数えない
        short = "- 指摘の扱い: F1 対応する\n"
        tok, _ = self.claim(self.head_note(check="").replace("- 決めたことと根拠", short + "- 決めたことと根拠"))
        rc, res = self.publish(tok, "push:feat@short", self.head())
        self.assertEqual((rc, res["note"]["empty"]), (2, ["できたと分かる確かめ方（述語）"]))
        self.w("release", "--dir", str(self.wt), "--token", tok)
        tok, _ = self.claim(self.head_note().replace("- 決めたことと根拠", short + "- 決めたことと根拠"))
        self.assertEqual(self.publish(tok, "push:feat@short-ok", self.head())[0], 0)
        self.w("release", "--dir", str(self.wt), "--token", tok)
        # 別の文言の括弧の欄（その欄の前に書いたもの）・「#」だけの空の見出しの下・2 回目の同じ欄は、空の欄を埋めない（同じ欄は最初だけを見る）
        tok, _ = self.claim(self.head_note(check="", triage="x").replace("# 作業の記録\n", "# 作業の記録\n- できたと分かる確かめ方（未定）: x\n"))
        rc, res = self.publish(tok, "push:feat@paren", self.head())
        self.assertEqual((rc, res["note"]["empty"]), (2, ["できたと分かる確かめ方（述語）"]))
        self.w("release", "--dir", str(self.wt), "--token", tok)
        for i, body in enumerate((self.head_note(purpose="", triage="x").replace("# 作業の記録\n", "# 作業の記録\n- 目的（別物）: x\n"),
                                  self.head_note(purpose="", triage="x").replace("- 制約:x", "#\n見出しの下\n- 制約:x"),
                                  self.head_note(purpose="", triage="x") + "- 目的: 後から書いた\n")):
            tok, _ = self.claim(body)
            rc, res = self.publish(tok, f"push:feat@x{i}", self.head())
            self.assertEqual((rc, res["note"]["empty"]), (2, ["目的"]), body)
            self.w("release", "--dir", str(self.wt), "--token", tok)

    def test_renew_names_the_empty_fields_without_refusing(self):
        tok, _ = self.claim()
        rc, r = self.w("renew", "--dir", str(self.wt), "--token", tok)
        self.assertEqual((rc, r["note"]["empty"]), (0, ["目的", "制約", "できたと分かる確かめ方（述語）"]))
        self.note.write_text(self.head_note(), encoding="utf-8")
        rc, r = self.w("renew", "--dir", str(self.wt), "--token", tok)
        self.assertEqual(rc, 0)
        self.assertNotIn("note", r)

    def test_status_names_the_empty_fields(self):
        self.claim()
        self.assertEqual(self.w("status", "--dir", str(self.wt))[1]["note"]["empty"], ["目的", "制約", "できたと分かる確かめ方（述語）"])

    def test_a_missing_or_unreadable_note_is_refused_with_a_reason(self):
        tok, _ = self.claim(self.head_note())
        self.note.unlink()  # 記録のファイルが無いのは、欄が無いのと同じ
        rc, res = self.publish(tok, "push:feat@gone", "none:文書だけ")
        self.assertEqual((rc, res["note"]["empty"]), (2, ["目的", "制約", "できたと分かる確かめ方（述語）",
                                                          "指摘の扱い（審査の指摘ごとに、対応する・記録のみ・退ける と理由を、直す前に）"]))
        # UTF-8 でない字があっても、欄が書いてあれば通す（置き換えて読む）
        self.note.write_bytes(self.head_note().encode("utf-8") + b"\xff\xfe\n")
        self.assertEqual(self.publish(tok, "push:feat@bytes", "none:文書だけ")[0], 0)
        if os.geteuid() == 0:
            return  # root は権限で読めなくならない
        lease = next(self.note.parent.glob("lease.json"))
        before = lease.read_bytes()
        self.note.chmod(0)
        try:
            rc, res = self.w("renew", "--dir", str(self.wt), "--token", tok, "--lease", "1")
            self.assertEqual(rc, 1)
            self.assertIn("読めない", res["reason"])  # 1 行の JSON で理由を返す
            self.assertEqual(lease.read_bytes(), before)  # 読めなければ期限を書かない
            rc, res = self.publish(tok, "push:feat@unreadable", "none:文書だけ")
            self.assertEqual(rc, 1)
            self.assertIn("読めない", res["reason"])
        finally:
            self.note.chmod(0o644)

    def test_a_note_that_is_not_a_regular_file_is_refused_before_the_lease_is_written(self):
        tok, _ = self.claim(self.head_note())
        self.w("release", "--dir", str(self.wt), "--token", tok)
        self.note.unlink()
        self.note.mkdir()
        rc, res = self.w("claim", "--dir", str(self.wt), "--holder", "A")
        self.assertEqual(rc, 1)
        self.assertIn("通常のファイルでない", res["reason"])  # 1 行の JSON で理由を返す
        self.assertFalse((self.note.parent / "lease.json").exists())  # token を受け取らない担当を残さない
        rc, res = self.w("status", "--dir", str(self.wt))
        self.assertEqual(rc, 1)
        self.assertIn("通常のファイルでない", res["reason"])
        self.note.rmdir()
        self.note.symlink_to(self.note.parent / "nowhere")  # 壊れた symlink も通常のファイルでない
        rc, res = self.w("status", "--dir", str(self.wt))
        self.assertEqual(rc, 1)
        self.assertIn("通常のファイルでない", res["reason"])
        self.assertFalse((self.note.parent / "nowhere").exists())  # 行き先に雛形を書かない
        self.note.unlink()
        if os.geteuid() == 0:
            return  # root は権限で書けなくならない
        tok, _ = self.claim()
        lease = self.note.parent / "lease.json"
        before = lease.read_bytes()
        self.note.unlink()
        self.note.parent.chmod(0o500)  # 消えた記録を作り直せない
        try:
            rc, res = self.w("renew", "--dir", str(self.wt), "--token", tok)
            self.assertEqual(rc, 1)
            self.assertIn("作れない", res["reason"])
            self.assertEqual(lease.read_bytes(), before)
        finally:
            self.note.parent.chmod(0o755)

    def test_other_operations_do_not_look_at_the_note(self):
        tok, _ = self.claim()
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:x", "--what", "x")[0], 0)
        self.assertEqual(self.begin(tok, "comment:pr-1", "--from", str(self.repo))[0], 0)

    pending = TestReviewedCommit.pending


class TestOpRun(unittest.TestCase):
    """op run は、begin の照合を通ったときだけコマンドを実行し、実際の終了コードと出力を done に記録する。
    begin とコマンドを手で並べると、begin が拒否されてもコマンドが走り、結果に打った文字（ok）が残った。"""
    setUp, w, claim, head = (TestAccountCheck.setUp, TestAccountCheck.w, TestAccountCheck.claim, TestVerifiedCommit.head)
    pending = TestReviewedCommit.pending

    def run_op(self, tok, key, *flags_and_cmd):
        return self.w("op", "run", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x",
                      "--from", str(self.repo), "--verified", self.head(), *flags_and_cmd)

    def script(self, body):
        return ["--", sys.executable, "-c", body]

    ops_file = TestReviewedCommit.ops_file

    def op(self, tok, key, *args):
        return self.w("op", "run", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x", *args)

    def test_refused_begin_does_not_run_the_command(self):
        tok = self.claim()
        marker = Path(self.tmp.name) / "ran"
        touch = self.script(f"open({str(marker)!r}, 'w')")
        before = self.ops_file()
        rc, r = self.run_op(tok, "push:feat@1", *touch)  # --reviewed が無い
        self.assertEqual(rc, 2)
        self.assertIn("--reviewed", r["reason"])
        verified = self.head()
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "after"],
                       env=self.env, cwd=self.wt, check=True)
        refusals = (
            (3, self.op("bad-token", "push:feat@1", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), *touch)),
            (5, self.op(tok, "push:feat@1", "--from", str(self.wt), "--verified", self.head(), "--reviewed", self.head(), *touch)),
            (6, self.op(tok, "push:feat@1", "--from", str(self.repo), "--verified", verified, "--reviewed", self.head(), *touch)),
        )
        for want, (rc, r) in refusals:
            self.assertEqual(rc, want, r)
        self.assertFalse(marker.exists())
        self.assertEqual(self.ops_file(), before)  # 拒否は何も記録しない
        self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:文書だけ", *self.script("print(1)"))[0], 0)
        rc, r = self.run_op(tok, "pr:feat", "--reviewed", "none:文書だけ", *touch)
        self.assertEqual(rc, 4)
        self.assertFalse(marker.exists())

    def test_failed_command_is_recorded_with_its_exit_code(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(),
                            *self.script("import sys; print('rejected by remote'); sys.exit(3)"))
        self.assertEqual(rc, 3)
        self.assertFalse(r["ok"])
        self.assertEqual(r["op"]["state"], "done")
        self.assertIn("exit 3", r["op"]["result"])
        self.assertIn("rejected by remote", r["op"]["result"])
        self.assertEqual(self.pending(), [])

    def test_successful_command_records_its_output(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "pr:feat", "--reviewed", "none:文書だけ", *self.script("print('https://example.test/pull/7')"))
        self.assertEqual(rc, 0)
        self.assertTrue(r["ok"])
        self.assertIn("exit 0", r["op"]["result"])
        self.assertIn("https://example.test/pull/7", r["op"]["result"])
        self.assertEqual(self.w("op", "run", "--dir", str(self.wt), "--token", tok, "--key", "pr:feat", "--what", "x",
                                "--from", str(self.repo), "--verified", self.head(), "--reviewed", "none:文書だけ",
                                *self.script("print('again')"))[0], 4)  # 同じ鍵は二重に実行しない

    def test_stderr_and_the_last_lines_are_recorded(self):
        tok = self.claim()
        body = "import sys\nfor i in range(30): print('line', i)\nsys.stdout.flush()\nsys.stderr.write('remote rejected\\n')\nsys.exit(1)"
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 1)
        self.assertIn("remote rejected", r["op"]["result"])
        self.assertIn("line 11\n", r["op"]["result"])  # stderr の 1 行と合わせて、末尾のちょうど 20 行
        self.assertNotIn("line 10\n", r["op"]["result"])

    def test_undecodable_output_is_still_recorded(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(),
                            *self.script("import os, sys; os.write(1, bytes([255]) + b' done'); sys.exit(2)"))
        self.assertEqual(rc, 2)
        self.assertIn("exit 2", r["op"]["result"])
        self.assertIn("\ufffd done", r["op"]["result"])  # 復号できないバイトは置き換えて残す
        self.assertEqual(self.pending(), [])

    def test_exit_codes_and_signals_are_kept(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("import sys; sys.exit(7)"))
        self.assertEqual((rc, r["ok"]), (7, False))
        rc, r = self.run_op(tok, "push:feat@2", "--reviewed", self.head(),
                            *self.script("import os, signal; os.kill(os.getpid(), signal.SIGTERM)"))
        self.assertEqual((rc, r["ok"]), (143, False))
        self.assertIn("exit 143", r["op"]["result"])
        rc, r = self.run_op(tok, "push:feat@3", "--reviewed", self.head(),
                            *self.script("import os, signal; os.kill(os.getpid(), signal.SIGKILL)"))
        self.assertEqual(rc, 137)

    def test_a_command_that_cannot_start_is_recorded_as_failed(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), "--", str(Path(self.tmp.name) / "no-such-command"))
        self.assertEqual(rc, 127)
        self.assertIn("exit 127", r["op"]["result"])
        self.assertIn("コマンドは走っていない", r["op"]["result"])  # playbook-deliver が、この句で「走っていない」と読ませる
        self.assertEqual(self.pending(), [])

    def test_release_is_refused_while_the_command_runs(self):
        """手放すと、監督役が結果を記録できず、begun が残った。"""
        tok = self.claim()
        release = (f"import subprocess, sys; print('release', subprocess.run([sys.executable, {str(WORK)!r}, 'release', '--dir', "
                   f"{str(self.wt)!r}, '--token', {tok!r}], capture_output=True).returncode)")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(release))
        self.assertEqual(rc, 0, r)
        self.assertIn("release 4", r["op"]["result"])
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.w("release", "--dir", str(self.wt), "--token", tok)[0], 0)  # 終われば手放せる

    def test_an_expired_lease_not_taken_over_still_records_the_result(self):
        tok = self.claim()
        expire = ("import json, pathlib, time; f = next(pathlib.Path(" + repr(str(Path(self.tmp.name).resolve() / "state" / "work"))
                  + ").glob('*/lease.json')); d = json.loads(f.read_text()); d['expires_at'] = time.time() - 1; f.write_text(json.dumps(d))")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(expire))
        self.assertEqual(rc, 0)
        self.assertEqual(r["op"]["state"], "done")

    def test_a_short_lease_is_extended_before_the_command_runs(self):
        tok = self.claim()
        self.assertEqual(self.w("renew", "--dir", str(self.wt), "--token", tok, "--lease", "19")[0], 0)  # 20 分を切っている
        left = ("import json, pathlib, time; f = next(pathlib.Path(" + repr(str(Path(self.tmp.name).resolve() / "state" / "work"))
                + ").glob('*/lease.json')); print('left', int(json.loads(f.read_text())['expires_at'] - time.time()))")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(left))
        self.assertEqual(rc, 0)
        self.assertGreater(int(r["op"]["result"].split("left ")[1].split()[0]), 20 * 60 - 30)

    def lease_file(self):
        return next((Path(self.tmp.name).resolve() / "state" / "work").glob("*/lease.json"))

    def raw(self, *args, stdin=None):
        return subprocess.run([sys.executable, str(WORK), *with_risk(self, args)], env=self.env, capture_output=True, text=True, input=stdin)

    def test_every_refusal_of_begin_refuses_run_the_same_way(self):
        """op run の照合は op begin と同じ。拒否の理由を手で選んで試すと、試していない拒否の後だけコマンドを走らせる退行が通った。"""
        tok = self.claim()
        old = self.head()
        (self.wt / "after.txt").write_text("after", encoding="utf-8")  # 中身を変える（中身が同じ commit の審査は引き継ぐので、拒否にならない）
        subprocess.run(["git", "add", "after.txt"], env=self.env, cwd=self.wt, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "after"],
                       env=self.env, cwd=self.wt, check=True)
        h = self.head()
        other = Path(self.tmp.name).resolve() / "personal" / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], env=self.env, cwd=other, check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/B16B1RD/demo.git"], env=self.env, cwd=other, check=True)
        repo = str(self.repo)
        cases = [
            (tok, "Push:feat", "--from", repo, "--verified", h, "--reviewed", h),
            (tok, "push:feat@1", "--verified", h, "--reviewed", h),
            (tok, "push:feat@1", "--from", str(other), "--verified", h, "--reviewed", h),
            (tok, "push:feat@1", "--from", str(self.wt), "--verified", h, "--reviewed", h),
            (tok, "push:feat@1", "--from", repo, "--reviewed", h),
            (tok, "push:feat@1", "--from", repo, "--verified", old, "--reviewed", h),
            (tok, "push:feat@1", "--from", repo, "--verified", h),
            (tok, "push:feat@1", "--from", repo, "--verified", h, "--reviewed", "HEAD"),
            (tok, "push:feat@1", "--from", repo, "--verified", h, "--reviewed", "deadbeef"),
            (tok, "push:feat@1", "--from", repo, "--verified", h, "--reviewed", "none:"),
            (tok, "push:feat@1", "--from", repo, "--verified", h, "--reviewed", old),
            ("bad-token", "push:feat@1", "--from", repo, "--verified", h, "--reviewed", h),
        ]
        marker = Path(self.tmp.name) / "ran"
        lease, before = self.lease_file().read_bytes(), self.ops_file()
        for token, key, *flags in cases:
            base = ["op", "{}", "--dir", str(self.wt), "--token", token, "--key", key, "--what", "x", *flags]
            begin = self.w(*[x.format("begin") if x == "{}" else x for x in base])[0]
            run = self.w(*[x.format("run") if x == "{}" else x for x in base], *self.script(f"open({str(marker)!r}, 'w')"))
            self.assertNotEqual(begin, 0, (key, flags))
            self.assertEqual(run[0], begin, (key, flags))
            self.assertNotIn("exit", run[1], (key, flags))  # exit が無いことで、コマンドが走らなかったと分かる
        self.assertFalse(marker.exists())
        self.assertEqual(self.ops_file(), before)
        self.assertEqual(self.lease_file().read_bytes(), lease)  # 拒否は担当の期限も延ばさない
        d = json.loads(lease)
        self.lease_file().write_text(json.dumps({**d, "expires_at": time.time() - 1}))
        self.assertEqual(self.w("claim", "--dir", str(self.wt), "--holder", "B")[0], 0)  # 期限の後に別の者が取った
        args = ["--dir", str(self.wt), "--token", tok, "--key", "pr:feat", "--what", "x", "--from", repo, "--verified", h, "--reviewed", h]
        self.assertEqual(self.w("op", "begin", *args)[0], 3)
        self.assertEqual(self.w("op", "run", *args, *self.script(f"open({str(marker)!r}, 'w')"))[0], 3)  # 取られた担当の token では走らせない
        self.assertFalse(marker.exists())

    def test_an_expired_lease_nobody_took_still_runs_and_is_extended(self):
        """期限が切れても、誰も取っていなければ、持ち主の op run は走り、担当を 20 分先に延ばす（Issue #31）。切れて間もなくても、
        24 時間（担当の期限の上限）近く経っていても同じ。"""
        tok = self.claim()
        left = ("import json, pathlib, time; f = next(pathlib.Path(" + repr(str(Path(self.tmp.name).resolve() / "state" / "work"))
                + ").glob('*/lease.json')); print('left', int(json.loads(f.read_text())['expires_at'] - time.time()))")
        for ago in (120, 24 * 3600 - 120):
            with self.subTest(ago=ago):
                d = json.loads(self.lease_file().read_text())
                self.lease_file().write_text(json.dumps({**d, "expires_at": time.time() - ago}))
                rc, r = self.op(tok, f"local:x{ago}", *self.script(left))
                self.assertEqual(rc, 0, r)
                self.assertEqual(r["op"]["state"], "done")
                self.assertGreater(int(r["op"]["result"].split("left ")[1].split()[0]), 20 * 60 - 30)

    def test_a_broken_expiry_does_not_crash_op_run_or_leave_its_lock(self):
        """期限の値が壊れた担当でも、op run は延ばす前に落ちない（落ちると、begun とロックのファイルが残った）。"""
        tok = self.claim()
        d = json.loads(self.lease_file().read_text())
        for n, broken in enumerate(({**d, "expires_at": "あした"}, {k: v for k, v in d.items() if k != "expires_at"},
                                    {**d, "expires_at": time.time() + 10 * 365 * 86400})):
            with self.subTest(broken=broken.get("expires_at", "（無い）")):
                self.lease_file().write_text(json.dumps(broken))
                rc, r = self.op(tok, f"local:x{n}", *self.script("print(1)"))
                self.assertEqual(rc, 0, r)
                self.assertEqual(r["op"]["state"], "done")
                self.assertEqual(list(self.lease_file().parent.glob("running*.lock")), [])
                left = json.loads(self.lease_file().read_text())["expires_at"] - time.time()
                self.assertTrue(19 * 60 < left <= 20 * 60, left)  # 壊れた・上限を超える期限も、20 分先に書き直す

    def test_op_run_does_not_shorten_a_longer_lease(self):
        """op run が延ばすのは、残りが 20 分を切った担当だけ。長い担当を 20 分に縮めない。"""
        tok = self.claim()
        self.assertEqual(self.w("renew", "--dir", str(self.wt), "--token", tok, "--lease", "60")[0], 0)
        rc, r = self.op(tok, "local:long", *self.script("print(1)"))
        self.assertEqual(rc, 0, r)
        self.assertGreater(json.loads(self.lease_file().read_text())["expires_at"] - time.time(), 50 * 60)

    def test_a_file_that_cannot_be_executed_is_recorded_as_failed(self):
        tok = self.claim()
        f = Path(self.tmp.name) / "not-executable"
        f.write_text("#!/bin/sh\n")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), "--", str(f))
        self.assertEqual(rc, 127)
        self.assertEqual(r["op"]["state"], "done")

    def test_the_command_gets_no_stdin_and_its_output_is_shown(self):
        tok = self.claim()
        p = self.raw("op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--what", "x", "--from", str(self.repo),
                     "--verified", self.head(), "--reviewed", self.head(),
                     *self.script("import sys; print('stdin', len(sys.stdin.read())); print('shown')"), stdin="secret\n")
        self.assertEqual(p.returncode, 0)
        self.assertIn("stdin 0", json.loads(p.stdout)["op"]["result"])
        self.assertIn("shown", p.stderr)  # 出力の全体は stderr に出す

    def record_of(self, tok, key, body):
        p = self.raw("op", "run", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x", "--from", str(self.repo),
                     "--verified", self.head(), "--reviewed", self.head(), *self.script(body))
        return json.loads(p.stdout)["op"]["result"].removeprefix("exit 0: "), p.stderr

    def test_the_record_keeps_the_last_20_lines_up_to_8_kib(self):
        tok = self.claim()
        rec, _ = self.record_of(tok, "push:feat@1", "for i in range(100): print(f'line {i} ' + 'x' * 200)\nprint('\\n' * 10, end='')")
        self.assertEqual([int(x.split()[1]) for x in rec.splitlines()], list(range(80, 100)))  # 末尾の空行は数えない
        rec, _ = self.record_of(tok, "push:feat@2", "import sys\nfor i in range(30): sys.stdout.write(f'step {i}\\r')\nprint()\nprint('end')")
        self.assertEqual(rec.splitlines()[-1], "end")
        self.assertIn("step 0", rec)  # \r では行を割らない
        rec, _ = self.record_of(tok, "push:feat@3", "for i in range(100): print(f'line {i} ' + 'x' * 3300)")
        self.assertTrue(rec.startswith("（先頭を省いた）"), rec[:40])
        self.assertLessEqual(len(rec.encode()), 8 * 1024 + 40)
        self.assertTrue(rec.rstrip().endswith("x"))
        rec, _ = self.record_of(tok, "push:feat@4", "import sys; sys.stdout.write('y' * 3_000_000)")
        self.assertLessEqual(len(rec.encode()), 8 * 1024 + 40)  # 改行の無い大きな出力でも、記録は膨らまない

    def test_trailing_blank_lines_of_any_whitespace_are_skipped(self):
        tok = self.claim()
        for n, tailer in enumerate(("'\\r\\n' * 40000", "' \\n' * 40000", "'\\t\\n' * 40000")):
            rec, _ = self.record_of(tok, f"push:feat@{n}", f"import sys\nprint('IMPORTANT: pushed abc123')\nsys.stdout.write({tailer})")
            self.assertEqual(rec.strip(), "IMPORTANT: pushed abc123", tailer)

    def test_the_whole_output_is_shown(self):
        tok = self.claim()
        _, shown = self.record_of(tok, "push:feat@1", "print('first line'); print('z' * 2_000_000); print('last line')")
        self.assertIn("first line", shown)  # 表示は全体（先頭も見える）
        self.assertIn("last line", shown)

    def test_the_command_cannot_prompt_on_the_terminal(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(),
                            *self.script(f"import os; print('prompt', os.environ.get('GIT_TERMINAL_PROMPT'), 'sid', os.getsid(0) != {os.getsid(0)})"))
        self.assertIn("prompt 0 sid True", r["op"]["result"])  # 呼んだ側の端末のセッションから切り離す

    def test_only_op_run_takes_a_command_after_double_dash(self):
        tok = self.claim()
        p = self.raw("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:x", "--what", "x", "--", "echo", "hi")
        self.assertEqual(p.returncode, 2)  # begin は -- の後ろを黙って捨てずに止まる
        self.assertEqual(self.pending(), [])

    def test_a_local_key_runs_where_from_points(self):
        tok = self.claim()
        rc, r = self.op(tok, "local:probe", "--from", str(self.repo), *self.script("import os; print(os.getcwd())"))
        self.assertEqual(rc, 0)
        self.assertIn(str(self.repo.resolve()), r["op"]["result"])

    def left(self):
        return json.loads(self.lease_file().read_text())["expires_at"] - time.time()

    def test_the_lease_is_kept_while_a_long_command_runs(self):
        """20 分を超えるコマンドでも、動いている間は担当を保つ（切れると、後任が終わっていない push を照合してやり直した）。"""
        tok = self.claim()
        shrink = ("d = json.load(open(f)); d['expires_at'] = time.time() + 1; open(f + '.t', 'w').write(json.dumps(d)); os.replace(f + '.t', f); time.sleep(2.5); "  # 20 分の経過の代わり
                  "print('left', int(json.load(open(f))['expires_at'] - time.time())); ")
        body = ("import json, os, subprocess, sys, time; f = " + repr(str(self.lease_file())) + "; " + shrink + shrink +
                f"r = subprocess.run([sys.executable, {str(WORK)!r}, 'claim', '--dir', {str(self.wt)!r}, '--holder', 'B'], capture_output=True); "
                "print('claim', r.returncode)")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 0, r)
        lefts = [int(x.split()[0]) for x in r["op"]["result"].split("left ")[1:]]
        self.assertEqual(len(lefts), 2)
        for v in lefts:  # 2 回とも、19 分を切ったら 20 分先に延ばした
            self.assertGreater(v, 19 * 60, lefts)
        self.assertIn("claim 3", r["op"]["result"])

    def test_no_one_can_claim_while_the_command_runs_even_after_release_or_expiry(self):
        tok = self.claim()
        claim = f"subprocess.run([sys.executable, {str(WORK)!r}, 'claim', '--dir', {str(self.wt)!r}, '--holder', 'B'], capture_output=True).returncode"
        body = ("import json, os, subprocess, sys, time; f = " + repr(str(self.lease_file())) + "; "
                f"print('release', subprocess.run([sys.executable, {str(WORK)!r}, 'release', '--dir', {str(self.wt)!r}, '--token', {tok!r}], capture_output=True).returncode); "
                f"print('after release', {claim}); "
                "open(f + '.t', 'w').write(json.dumps({'token': 'x', 'holder': 'X', 'expires_at': time.time() - 1})); os.replace(f + '.t', f); "
                f"print('after expiry', {claim})")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertIn("release 4", r["output"] if "output" in r else r["op"]["result"])
        self.assertIn("after release 3", r["output"] if "output" in r else r["op"]["result"])
        self.assertIn("after expiry 3", r["output"] if "output" in r else r["op"]["result"])
        self.assertEqual(self.w("claim", "--dir", str(self.wt), "--holder", "B")[0], 0)  # 終われば取れる

    def test_a_declared_stopped_holder_does_not_take_the_lease_while_the_command_runs(self):
        """op run のコマンドが動いている間は、利用者が持ち主は止まったと言ったときの claim --holder-stopped でも取らず、理由に op run の
        実行中を名指す（コマンドは token を照らさずに外部操作を続け、取ると終わっていない操作をやり直せる。#95）。期限内でも、手放した後・
        切れた後でも同じ。"""
        tok = self.claim()
        claim = (f"(lambda p: str(p.returncode) + ' ' + str(json.loads(p.stdout).get('reason', '担当を取った')))(subprocess.run([sys.executable, {str(WORK)!r}, 'claim', "
                 f"'--dir', {str(self.wt)!r}, '--holder', 'B', '--holder-stopped', '利用者が、持ち主は止まったと言った'], capture_output=True, text=True))")
        body = ("import json, os, subprocess, sys, time; f = " + repr(str(self.lease_file())) + "; "
                f"print('while live', {claim}); "
                f"print('release', subprocess.run([sys.executable, {str(WORK)!r}, 'release', '--dir', {str(self.wt)!r}, '--token', {tok!r}], capture_output=True).returncode); "
                f"print('after release', {claim}); "
                "open(f + '.t', 'w').write(json.dumps({'token': 'x', 'holder': 'X', 'expires_at': time.time() - 1})); os.replace(f + '.t', f); "
                f"print('after expiry', {claim})")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        said = r["output"] if "output" in r else r["op"]["result"]
        for when in ("while live", "after release", "after expiry"):
            self.assertIn(f"{when} 3 op run の外部操作がまだ動いている", said)  # playbook-session-pickup が引く
        self.assertIn("release 4", said)
        self.assertEqual(self.w("claim", "--dir", str(self.wt), "--holder", "B", "--holder-stopped", "止まったと言われた")[0], 0)  # 終われば取れる

    def test_a_claim_on_a_live_lease_while_the_command_runs_does_not_offer_the_declaration(self):
        """op run のコマンドが動いている間に、期限内の担当へ --holder-stopped なしで claim すると、3 で、理由に op run の実行中を名指し、
        --holder-stopped を勧めない（how の鍵も、--holder-stopped の語も無い）。勧めどおりに宣言を付けて打ち直しても、op run の理由で
        拒まれていた（#99）。語の有無で見るので、理由の文に --holder-stopped を否定の形で足す言い換えでも落ちる。"""
        tok = self.claim()
        body = ("import json, subprocess, sys; "
                f"p = subprocess.run([sys.executable, {str(WORK)!r}, 'claim', '--dir', {str(self.wt)!r}, '--holder', 'B'], capture_output=True, text=True); "
                "got = json.loads(p.stdout); "
                "print('claim', p.returncode, 'how' in got, '--holder-stopped' in p.stdout + p.stderr); print('reason', got.get('reason'))")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 0, r)
        said = r["op"]["result"]
        self.assertIn("claim 3 False False", said)
        self.assertIn("reason op run の外部操作がまだ動いている", said)

    def test_the_lease_of_another_token_is_not_extended(self):
        tok = self.claim()
        body = ("import json, os, time; f = " + repr(str(self.lease_file())) + "; "
                "open(f + '.t', 'w').write(json.dumps({'token': 'other', 'holder': 'A', 'expires_at': time.time() + 60})); os.replace(f + '.t', f); "
                "time.sleep(2.5); print('left', int(json.load(open(f))['expires_at'] - time.time()))")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 3)  # token が違うので done も書かない
        self.assertLess(int(r["output"].split("left ")[1].split()[0]), 61)  # 同じ名前でも、別の token の担当は延ばさない
        self.assertEqual(self.pending(), ["push:feat@1"])

    def test_stopping_op_run_leaves_the_command_and_its_record_to_the_supervisor(self):
        """op run が止められても、監督役がコマンドを最後まで動かし、担当を保ち、done を書く。その間、外部操作と手での done は止める。"""
        tok = self.claim()  # 2 つの場面で同じ担当を使う（片方が途中で落ちても、もう片方が動く）
        for sig in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(sig=sig):
                key = f"push:feat@{int(sig)}"
                go, done = self.go_file(f"go{int(sig)}"), Path(self.tmp.name) / f"done{int(sig)}"
                body = (f"import os, sys, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
                        "for i in range(2000): print('late output', i)\n"  # 親が止められた後に書く（パイプなら SIGPIPE で死んだ）
                        f"open({str(done)!r}, 'w')\nsys.exit(3)")
                p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", key,
                                      "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                                      *self.script(body)], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                until(lambda: [o for o in self.pending() if o == key] and self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"][0].get("running"))
                p.send_signal(sig)
                p.wait()
                self.assertEqual([(o["key"], o.get("running")) for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]],
                                 [(key, True)])  # 止められた後も、監督役が動かしていると分かる
                d = json.loads(self.lease_file().read_text())
                self.lease_file().write_text(json.dumps({**d, "expires_at": time.time() + 1}))
                time.sleep(2)  # 監督役が延ばす
                self.assertGreater(self.left(), 19 * 60)
                self.assertEqual(self.w("claim", "--dir", str(self.wt), "--holder", "B")[0], 3)
                kinds = [("begin", "--key", f"{k}:x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", "none:x")
                         for k in ("push", "pr", "comment", "merge", "release", "issue")]
                for args in (*kinds, ("done", "--key", key, "--result", "閉じる")):
                    rc, r = self.w("op", args[0], "--dir", str(self.wt), "--token", tok, "--what", "x", *args[1:])
                    self.assertEqual(rc, 4, args)
                    self.assertIn(key, r["reason"])
                self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(1)"))[0], 4)
                self.assertEqual(self.op(tok, "local:note", *self.script("print(1)"))[0], 4)  # 監督役は作業場所に 1 つ
                self.assertEqual(self.pending(), [key])  # 拒否した操作は記録しない
                go.write_text("")
                until(lambda: not self.pending())
                self.assertTrue(done.exists())
                rec = [json.loads(x) for x in self.ops_file().decode().splitlines() if json.loads(x)["key"] == key][-1]
                self.assertEqual(rec["state"], "done")
                self.assertIn("exit 3", rec["result"])
                self.assertIn("late output 1999", rec["result"])

    def test_a_broken_lease_file_does_not_stop_the_supervisor(self):
        tok = self.claim()
        body = ("import os, time; f = " + repr(str(self.lease_file())) + "; good = open(f).read(); "
                "open(f + '.t', 'w').write('{'); os.replace(f + '.t', f); time.sleep(2.5); "
                "open(f + '.t', 'w').write(good); os.replace(f + '.t', f); print('restored')")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 0, r)
        self.assertIn("restored", r["op"]["result"])

    def tearDown(self):
        for go in getattr(self, "gos", []):  # 途中で落ちても、待っているコマンドを残さない（一時ディレクトリを消す前に）
            go.exists() or go.write_text("")
        if getattr(self, "gos", []):
            time.sleep(0.5)
        self.tmp.cleanup()

    def go_file(self, name="go"):
        go = Path(self.tmp.name) / name
        self.gos = [*getattr(self, "gos", []), go]
        return go

    def start_run(self, tok, key, body, env=None, **kw):
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", key,
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script(body)], env={**self.env, **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kw)
        self.addCleanup(p.stdout.close)  # 読み切らないテストもある。閉じないと ResourceWarning が出る
        return p

    def wait_running(self, key):
        if not until(lambda: [o for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"] if o["key"] == key and o.get("running")]):
            self.fail(f"{key} が running にならない")

    def wait_done(self, key):
        def last():
            recs = [json.loads(x) for x in self.ops_file().decode().splitlines() if json.loads(x)["key"] == key]
            return recs[-1] if recs else None
        def done():
            r = last()
            return r if r and r["state"] == "done" else None
        rec = until(done)
        if not rec:  # 遅いだけか来ないのかの手がかりに、最後の state を出す
            r = last()
            self.fail(f"{key} の done が書かれない（{WAIT:g} 秒待った。記録の最後の state: {r['state'] if r else '無し'}）")
        return rec

    def wait_file(self, f):
        if not until(f.exists):
            self.fail(f"{f} ができない")

    def supervisor_of(self, ready):
        """ready を書いたコマンドの親（監督役）の pid。"""
        procs = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True).stdout.splitlines()
        cmd = [x.split() for x in procs if str(ready) in x and "_supervise" not in x and " op run " not in x]
        self.assertEqual(len(cmd), 1, cmd)
        sup = cmd[0][1]
        self.assertIn("_supervise", subprocess.run(["ps", "-o", "args=", "-p", sup], capture_output=True, text=True).stdout)
        return int(sup)

    def test_a_signal_to_the_supervisor_is_passed_on_and_the_result_still_recorded(self):
        """監督役が止められると、ロックが外れて、動いているコマンドの横で次の op run が通った。"""
        tok = self.claim()
        for n, sig in enumerate((signal.SIGTERM, signal.SIGHUP, signal.SIGINT)):
            with self.subTest(sig=sig):
                key, go, ready = f"push:feat@{n}", self.go_file(f"go{n}"), Path(self.tmp.name) / f"ready{n}"
                body = (f"import os, signal, sys, time\nsignal.signal({int(sig)}, lambda *_: print('got', {int(sig)}, flush=True))\n"
                        f"open({str(ready)!r}, 'w')\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\nsys.exit(5)")
                p = self.start_run(tok, key, body)
                self.wait_file(ready)  # コマンドが扱いを登録した
                os.kill(self.supervisor_of(ready), sig)
                time.sleep(0.3)
                self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(1)"))[0], 4)  # まだ動いている
                go.write_text("")
                rec = self.wait_done(key)
                self.assertIn("exit 5", rec["result"])
                self.assertIn(f"got {int(sig)}", rec["result"])  # コマンドに伝えた
                self.assertEqual(p.wait(), 5)

    def test_killing_the_whole_group_of_op_run_leaves_the_supervisor(self):
        tok = self.claim()
        go = self.go_file()
        p = self.start_run(tok, "push:feat@1", f"import os, sys, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\nsys.exit(4)",
                           start_new_session=True)
        self.wait_running("push:feat@1")
        os.killpg(p.pid, signal.SIGKILL)  # 子孫ごと止めるハーネスの代わり
        p.wait()
        time.sleep(0.3)
        self.wait_running("push:feat@1")
        go.write_text("")
        self.assertIn("exit 4", self.wait_done("push:feat@1")["result"])

    def test_killing_op_run_and_all_its_descendants_leaves_the_supervisor(self):
        """ハーネスは、止めるプロセスの子孫を木ごと止める（Claude Code の TaskStop で、監督役もコマンドも死んだ）。"""
        tok = self.claim()
        go = self.go_file()
        ready = Path(self.tmp.name) / "ready"
        p = self.start_run(tok, "push:feat@1", f"import os, sys, time\nopen({str(ready)!r}, 'w')\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\nsys.exit(6)")
        self.wait_file(ready)
        self.assertNotEqual(subprocess.run(["ps", "-o", "ppid=", "-p", str(self.supervisor_of(ready))], capture_output=True, text=True).stdout.strip(),
                            str(p.pid))  # 監督役は、もう op run の子ではない
        rows = [x.split() for x in subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True).stdout.splitlines()]
        tree, grew = {p.pid}, True
        while grew:
            more = {int(pid) for pid, ppid in rows if int(ppid) in tree}
            grew = bool(more - tree)
            tree |= more
        for pid in tree:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        p.wait()
        time.sleep(0.3)
        self.wait_running("push:feat@1")
        go.write_text("")
        self.assertIn("exit 6", self.wait_done("push:feat@1")["result"])

    def test_a_broken_lease_file_at_the_end_is_reported_not_silent(self):
        tok = self.claim()
        good = self.lease_file().read_text()
        for n, broken in enumerate(("'{'", "json.dumps([1])", "json.dumps({**json.loads(open(f).read()), 'token': None, 'holder': None})[:-1] + ', \"x\": 1}'")):
            with self.subTest(broken=broken):
                body = (f"import json, os, subprocess; f = {str(self.lease_file())!r}; s = {broken}; open(f + '.t', 'w').write(s); os.replace(f + '.t', f); "
                        "print('left', subprocess.Popen(['sleep', '2'], close_fds=False).pid)")  # ロックを受け継いだ残り
                rc, r = self.run_op(tok, f"push:feat@{n}", "--reviewed", self.head(), *self.script(body))
                self.assertEqual(rc, 1 if n < 2 else 3, r)
                if n < 2:
                    self.assertIn("done を書けない", r["reason"])  # 監督役は黙って落ちず、理由を返す
                self.lease_file().write_text(good)
                pend = {o["key"]: o.get("running") for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]}
                self.assertEqual(pend.get(f"push:feat@{n}", "absent"), None)  # 照合で閉じる。コマンドは終わったので、残りがあっても動いているとは数えない
                self.pid_gone(int(r["output"].split("left ")[1].split()[0]))

    def test_a_finished_op_cannot_be_closed_again(self):
        tok = self.claim()
        for _ in range(2):  # 手で閉じた操作も、閉じ直させない
            rc = self.w("op", ("begin" if _ == 0 else "done"), "--dir", str(self.wt), "--token", tok, "--key", "local:m", "--what", "x", "--result", "x")[0]
        self.assertEqual(rc, 0)
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "local:m", "--result", "y")[0], 4)
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("import sys; print('rejected'); sys.exit(1)"))
        self.assertEqual(rc, 1)
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--result", "照合した")[0], 4)
        rec = [json.loads(x) for x in self.ops_file().decode().splitlines() if json.loads(x)["key"] == "push:feat@1"][-1]
        self.assertIn("rejected", rec["result"])  # 本当の結果が残る

    def test_a_key_with_spaces_is_matched_as_written(self):
        tok = self.claim()
        go = self.go_file()
        key = "push:x "
        p = self.start_run(tok, key, f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running(key)
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", key, "--result", "x")[0], 4)
        go.write_text("")
        p.wait()

    def outputs(self):
        return sorted(x.name for x in self.lease_file().parent.iterdir()
                      if x.name not in ("lease.json", "ops.jsonl", "note.md", "evidence", "supervise.err", ".mutex", "task.json")
                      and not x.name.endswith(".lock"))

    def test_a_stop_before_the_command_starts_does_not_start_it(self):
        """監督役が起こす前に止めろと言われたら、外部操作を始めない（起こしてから殺すと、結果の分からない push を作る）。"""
        tok = self.claim()
        r = self.lease_file().parent
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(sig=sig):
                key, marker = f"local:x{int(sig)}", Path(self.tmp.name) / f"ran{int(sig)}"
                self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x")[0], 0)
                helper = (  # op run と同じく、ロックを取り、シグナルを塞いで監督役を起こす。起こす前に止めを保留させておく
                    "import fcntl, json, os, signal, sys\n"
                    f"fd = os.open({str(r / ('running-' + str(int(sig)) + '.lock'))!r}, os.O_RDWR | os.O_CREAT); fcntl.flock(fd, fcntl.LOCK_EX); os.write(fd, {key!r}.encode())\n"
                    "os.set_inheritable(fd, True)\n"
                    f"signal.pthread_sigmask(signal.SIG_BLOCK, {{{int(sig)}}}); os.kill(os.getpid(), {int(sig)})\n"
                    f"spec = json.dumps({{'dir': {str(self.wt)!r}, 'token': {tok!r}, 'key': {key!r}, 'cwd': {str(self.wt)!r}, 'lock_fd': fd}})\n"
                    f"os.execv(sys.executable, [sys.executable, {str(WORK)!r}, '_supervise', spec, '--', sys.executable, '-c', \"open({str(marker)!r}, 'w')\"])")
                p = subprocess.run([sys.executable, "-c", helper], env=self.env, capture_output=True, text=True)
                rec = self.wait_done(key)
                self.assertIn(f"exit {128 + int(sig)}", rec["result"])
                self.assertIn("起動の前に止められた", rec["result"])
                self.assertIn("コマンドは走っていない", rec["result"])  # playbook-deliver が、この句で「走っていない」と読ませる
                self.assertFalse(marker.exists())
                self.assertNotIn("Traceback", p.stderr)  # 監督役が終わり際に落ちていない
                self.assertNotIn("Traceback", (r / "supervise.err").read_text() if (r / "supervise.err").exists() else "")

    def stop_at(self, gate, at, ran):
        tok = self.claim()
        gate.mkdir(exist_ok=True)
        self.gos = [*getattr(self, "gos", []), gate / "before-check", gate / "before-start"]  # 落ちても監督役を待たせたままにしない
        key = f"push:{at}"
        for name in ("after-begin", "relay", "relay-told", "before-done", "before-print", *(["before-check"] if at == "before-start" else [])):
            (gate / name).write_text("")  # 手前の止まり所は通す
        p = self.start_run(tok, key, f"import sys, time\nopen({str(ran)!r}, 'w')\ntime.sleep(1)", env={"BB_WRIT_SUPERVISE_GATE": str(gate)})
        self.wait_file(gate / f"at-{at}")
        os.kill(int((gate / f"at-{at}").read_text()), signal.SIGTERM)  # 監督役に、窓の中で止めを送る
        time.sleep(0.2)
        for name in ("before-check", "before-start"):
            (gate / name).write_text("")
        p.wait()
        return self.wait_done(key)["result"]

    def test_a_stop_right_after_the_fork_does_not_start_the_command(self):
        ran = Path(self.tmp.name) / "ran1"
        rec = self.stop_at(Path(self.tmp.name) / "gate1", "before-check", ran)
        self.assertIn("exit 143", rec)
        self.assertIn("起動の前に止められた", rec)
        self.assertFalse(ran.exists())

    def test_a_stop_right_before_the_start_is_passed_to_the_command(self):
        ran = Path(self.tmp.name) / "ran2"
        rec = self.stop_at(Path(self.tmp.name) / "gate2", "before-start", ran)
        self.assertNotIn("exit 0", rec)  # 起こしたコマンドに伝わり、最後までは走らない
        self.assertIn("exit 143", rec)
        # 起こさずに終えたのでなく、起こしたコマンドが止まった（どちらも 143 になる）。止めは exec の直後に届き、コマンドが動き始めた印は
        # 置けないので、記録の文言で見分ける（コマンドの側を 143 で終わるものに差し替える後退は見ない）
        self.assertNotIn("起動の前に止められた", rec)

    def test_killing_the_relay_before_it_tells_does_not_start_the_command(self):
        """中継が保留を渡す前に殺されたら、止めとみなす（空の報せを「止め無し」と読んで起こした）。"""
        tok = self.claim()
        gate, ran = Path(self.tmp.name) / "gate3", Path(self.tmp.name) / "ran3"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "relay", gate / "relay-told", gate / "before-check", gate / "before-start"]
        (gate / "after-begin").write_text("")
        p = self.start_run(tok, "push:feat@1", f"open({str(ran)!r}, 'w')", env={"BB_WRIT_SUPERVISE_GATE": str(gate)}, start_new_session=True)
        self.wait_file(gate / "at-relay")
        os.kill(int((gate / "at-relay").read_text()), signal.SIGKILL)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        for name in ("relay-told", "before-check", "before-start", "before-done", "before-print"):
            (gate / name).write_text("")
        rec = self.wait_done("push:feat@1")["result"]
        self.assertIn("exit 137", rec)
        self.assertIn("起動の前に止められた", rec)
        self.assertFalse(ran.exists())

    def test_a_leftover_does_not_block_once_the_command_ended_even_if_not_recorded(self):
        """done を書けなくても、コマンドが終われば二重に走るおそれは無い。残ったもの（credential daemon など）で 15 分止めない。"""
        tok = self.claim()
        body = ("import json, os, subprocess; f = " + repr(str(self.lease_file())) + "; "
                "open(f + '.t', 'w').write(json.dumps({**json.load(open(f)), 'token': 'other'})); os.replace(f + '.t', f); "
                "print('left', subprocess.Popen(['sleep', '2'], close_fds=False).pid)")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 3)  # 担当を失って記録できなかった
        left = int(r["output"].split("left ")[1].split()[0])
        self.assertEqual([(o["key"], o.get("running")) for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]],
                         [("push:feat@1", None)])  # begun は照合のために残り、動いているとは数えない
        self.assertEqual(self.w("claim", "--dir", str(self.wt), "--holder", "B")[0], 3)  # 担当 other が生きているだけ
        self.pid_gone(left)

    def test_the_lock_file_is_removed_once_recorded(self):
        tok = self.claim()
        self.assertEqual(self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("print(1)"))[0], 0)
        self.assertEqual(list(self.lease_file().parent.glob("running*.lock")), [])

    def work_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("work_under_test", WORK)
        work = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(work)
        return work

    def test_only_the_end_of_a_huge_output_is_read(self):
        work, f, got = self.work_module(), Path(self.tmp.name) / "huge.log", []
        f.write_bytes(b"x" * (4 * 1024 * 1024) + b"\nlast line\n" + b"\n" * 200_000)  # 末尾は改行だけの塊

        def counting_open(path, mode="r", *a, **kw):  # 読んだバイト数を数える
            fh = open(path, mode, *a, **kw)
            real = fh.read
            fh.read = lambda n=-1: got.append(len(b := real(n))) or b
            return fh
        work.open = counting_open
        self.assertTrue(work.tail(f).endswith("last line"))  # 改行だけの塊を飛ばし、最後の意味のある行を残す
        self.assertLess(sum(got), 1024 * 1024)  # 全体（4 MiB 余り）は読まない
        got.clear()
        f.write_bytes(b"line\n" + b"\n" * (20 * 1024 * 1024))  # 改行だけが 20 MiB
        work.tail(f)
        self.assertLess(sum(got), 17 * 1024 * 1024)  # 16 MiB で諦める

    def test_too_long_keys_are_refused(self):
        tok = self.claim()
        for key in ("local:" + "x" * 1100, "local:" + "あ" * 400):  # 長さはバイトで数える（後者は 406 字・1206 バイト）
            self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", key, "--what", "x")[0], 2)
        self.assertEqual(self.pending(), [])

    def test_the_record_stays_small_after_json_escaping(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("import sys; sys.stdout.write('\\x01' * 20000)"))
        stored = lambda s: len(json.dumps(s, ensure_ascii=False).encode()) - 2  # ops.jsonl に書かれる形の大きさ
        self.assertLessEqual(stored(r["op"]["result"]), 8 * 1024)
        rc, r = self.run_op(tok, "push:feat@2", "--reviewed", self.head(), *self.script("import os; os.write(1, b'\\xff' * 20000)"))
        self.assertLessEqual(stored(r["op"]["result"]), 8 * 1024)  # 「exit N: 」と省いた注記を含めて 8 KiB
        rc, r = self.run_op(tok, "push:feat@3", "--reviewed", self.head(), *self.script("print('あ' * 20000)"))
        self.assertLessEqual(stored(r["op"]["result"]), 8 * 1024)
        self.assertGreater(stored(r["op"]["result"]), 7 * 1024)  # 日本語でも 8 KiB 近くまで使う（ちょうどは test_the_trim_keeps_the_longest_tail_that_fits）
        rc, r = self.run_op(tok, "push:feat@4", "--reviewed", self.head(), *self.script("print('z' * 20000)"))
        self.assertLessEqual(stored(r["op"]["result"]), 8 * 1024)  # 「exit 0: 」を含めて上限に収める
        rc, r = self.run_op(tok, "push:feat@5", "--reviewed", self.head(),
                            *self.script("import os, signal; print('z' * 20000, flush=True); os.kill(os.getpid(), signal.SIGKILL)"))
        self.assertLessEqual(stored(r["op"]["result"]), 8 * 1024)  # シグナルで終わっても（exit 137: の幅で数える）

    def test_the_test_gate_is_not_passed_to_the_command(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate4"
        gate.mkdir()
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done", "before-print"):
            (gate / name).write_text("")
        p = self.start_run(tok, "push:feat@1", "import os; print('gate', os.environ.get('BB_WRIT_SUPERVISE_GATE'))", env={"BB_WRIT_SUPERVISE_GATE": str(gate)})
        p.wait()
        self.assertIn("gate None", self.wait_done("push:feat@1")["result"])

    def test_a_second_op_run_right_after_the_first_begins_is_refused(self):
        """1 本目が begin を通った直後（監督役を起こす前）の 2 本目は拒否される。ロックを begin と同じ排他の中で作るため
        （外で作っていたころは、その間に 2 本目が通った）。止まり所 after-begin は排他を抜けた後にあるので、排他の中で作ることそのものは
        ここでは確かめない。"""
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate5"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "after-begin"]
        for name in ("relay", "relay-told", "before-check", "before-start", "before-done", "before-print"):
            (gate / name).write_text("")
        p = self.start_run(tok, "push:feat@1", "print(1)", env={"BB_WRIT_SUPERVISE_GATE": str(gate)})
        self.wait_file(gate / "at-after-begin")
        self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(2)"))[0], 4)
        (gate / "after-begin").write_text("")
        p.wait()

    def test_the_op_counts_as_running_until_done_is_written(self):
        """終わった印は done と同じ排他の中で付ける。先に付けると、手での op done が監督役より先に閉じ、本当の結果を失う。"""
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate6"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-done"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-print"):
            (gate / name).write_text("")
        p = self.start_run(tok, "push:feat@1", "print('real result')", env={"BB_WRIT_SUPERVISE_GATE": str(gate)})
        self.wait_file(gate / "at-before-done")
        self.assertEqual([(o["key"], o.get("running")) for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]],
                         [("push:feat@1", True)])
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--result", "照合")[0], 4)
        (gate / "before-done").write_text("")
        p.wait()
        self.assertIn("real result", self.wait_done("push:feat@1")["result"])

    def test_unrecorded_output_is_kept_even_if_op_run_was_stopped(self):
        """done を書けず、読む op run も居ないときの出力は、照合の唯一の材料なので残す。"""
        tok = self.claim()
        ready, go = Path(self.tmp.name) / "ready7", self.go_file("go7")
        body = (f"import json, os, time\nprint('SECRET-EVIDENCE', flush=True)\nopen({str(ready)!r}, 'w')\n"
                f"while not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
                f"f = {str(self.lease_file())!r}; open(f + '.t', 'w').write(json.dumps({{**json.load(open(f)), 'token': 'other'}})); os.replace(f + '.t', f)")
        p = self.start_run(tok, "push:feat@1", body)
        self.wait_file(ready)
        p.kill()
        p.wait()
        go.write_text("")

        def stopped():
            pend = self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]
            return pend if pend and not pend[0].get("running") else None
        pend = until(stopped) or self.fail("監督役が終わらない")
        self.assertIn("SECRET-EVIDENCE", Path(pend[0]["output"]).read_text())

    def test_unrecorded_output_is_kept_when_op_run_is_alive(self):
        tok = self.claim()
        body = ("import json, os; f = " + repr(str(self.lease_file())) + "; print('SECRET-EVIDENCE'); "
                "open(f + '.t', 'w').write(json.dumps({**json.load(open(f)), 'token': 'other'})); os.replace(f + '.t', f)")
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 3)
        pend = self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]
        self.assertIn("SECRET-EVIDENCE", Path(pend[0]["output"]).read_text())  # 別のセッションの後任にも材料を残す

    def test_a_refused_op_done_keeps_the_output(self):
        """記録されないままの出力（担当を失って done を書けなかった op run のもの）は、拒否された op done では消さず、閉じた op done で消す。"""
        tok = self.claim()
        body = ("import json, os; f = " + repr(str(self.lease_file())) + "; print('evidence'); "
                "open(f + '.t', 'w').write(json.dumps({**json.load(open(f)), 'token': 'other'})); os.replace(f + '.t', f)")
        self.assertEqual(self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))[0], 3)
        log = Path(self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"][0]["output"])
        self.assertIn("evidence", log.read_text())
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", "bad", "--key", "push:feat@1", "--result", "x")[0], 3)
        self.assertTrue(log.is_file())  # 拒否された done では消さない
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", "other", "--key", "push:feat@1", "--result", "x")[0], 0)
        self.assertFalse(log.is_file())

    def test_the_gate_gives_up_after_a_while(self):
        # テストだけが使う止まり所は、開かれなければ 60 秒（偽の時計）で先へ進む。60 秒を待たずに確かめるので、関数と時計を名前で差し替える
        # （gate・time の名前を変えたら、ここも直す）。無い場所・書けない場所では待たないことは
        # test_a_gate_place_that_is_missing_or_unwritable_does_not_hold_op_run が op run で見る
        work = self.work_module()
        clock = iter(range(0, 10_000, 10))
        work.time = type("T", (), {"time": staticmethod(lambda: next(clock)), "sleep": staticmethod(lambda s: None)})
        gate = Path(self.tmp.name) / "gate8"
        gate.mkdir()
        os.environ["BB_WRIT_SUPERVISE_GATE"] = str(gate)
        self.addCleanup(os.environ.pop, "BB_WRIT_SUPERVISE_GATE", None)
        work.gate("never")  # 60 秒（偽の時計）で先へ進む
        self.assertTrue((gate / "at-never").is_file())
        self.assertLessEqual(next(clock), 80)  # 60 秒を少し過ぎたところで諦めた

    def test_a_gate_place_that_is_missing_or_unwritable_does_not_hold_op_run(self):
        """テストだけが使う止まり所の環境変数が、無い場所か書けない場所を指していても、op run は止まり所で待たずに終わる（待つと 1 か所 60 秒）。"""
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate9"
        gate.mkdir()
        places = [("missing", gate / "missing")] + ([("unwritable", gate)] if PERMISSIONS_BIND else [])
        os.chmod(gate, 0o555)
        try:
            for n, (name, place) in enumerate(places):
                with self.subTest(name):
                    t0 = time.monotonic()
                    p = self.start_run(tok, f"push:feat@{n}", "print('ran')", env={"BB_WRIT_SUPERVISE_GATE": str(place)})
                    out = p.communicate(timeout=60)[0]
                    self.assertEqual(p.returncode, 0, out)
                    self.assertLess(time.monotonic() - t0, 30)
        finally:
            os.chmod(gate, 0o755)

    def test_a_failed_command_with_a_recorded_result_leaves_no_output(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("print('SECRET'); raise SystemExit(1)"))
        self.assertEqual((rc, r["op"]["state"]), (1, "done"))
        self.assertEqual(self.outputs(), [])  # 失敗しても、記録できたなら全体の出力は残さない
        ready = Path(self.tmp.name) / "ready-f2"
        p = self.start_run(tok, "push:feat@2", f"import time; open({str(ready)!r}, 'w'); time.sleep(1); print('SECRET'); raise SystemExit(1)")
        self.wait_file(ready)  # 監督役がコマンドを起こした
        p.kill()
        p.wait()
        self.wait_done("push:feat@2")
        until(lambda: not self.outputs())
        self.assertEqual(self.outputs(), [])  # op run が居なくても、記録できたなら監督役が消す

    def test_output_is_removed_before_it_is_shown(self):
        """表示の途中で op run が止められても、記録できた出力の全体を残さない。"""
        tok = self.claim()
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print('SECRET' * 2_000_000)")], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(p.stderr.close)
        p.stderr.read(1024)  # 表示が始まった
        p.kill()
        p.wait()
        self.wait_done("push:feat@1")
        self.assertEqual(self.outputs(), [])

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_the_supervisor_survives_when_the_mutex_cannot_be_opened(self):
        tok = self.claim()
        m = self.lease_file().parent / ".mutex"
        try:
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"import os; os.chmod({str(m)!r}, 0)"))
        finally:
            os.chmod(m, 0o644)
        self.assertEqual(rc, 1, r)
        self.assertIn("done を書けない", r["reason"])  # 黙って落ちず、理由を返す

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_losing_the_lease_and_failing_to_remove_the_lock_still_says_3(self):
        tok = self.claim()
        d = self.lease_file().parent
        body = ("import json, os; f = " + repr(str(self.lease_file())) + "; "
                "open(f + '.t', 'w').write(json.dumps({**json.load(open(f)), 'token': 'other'})); os.replace(f + '.t', f); "
                f"os.chmod({str(d)!r}, 0o555)")
        try:
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        finally:
            os.chmod(d, 0o755)
        self.assertEqual(rc, 3, r)  # 担当を失った（書くのをやめる）を「done を書けない」に化けさせない

    def test_a_lock_left_after_done_is_not_counted(self):
        """done を書いた直後に監督役が殺され、ロックのファイルが残っても（コマンドが残したものが持っていても）、その操作は終わっている。"""
        tok = self.claim()
        r = self.lease_file().parent
        rc, res = self.run_op(tok, "push:feat@1", "--reviewed", self.head(),
                              *self.script(f"import glob; print('LOCK', *glob.glob({str(r)!r} + '/running*.lock'))"))  # 動いている間のロック
        self.assertEqual(rc, 0, res)
        lock = res["op"]["result"].split("LOCK ")[1].split()[0]
        holder = subprocess.Popen([sys.executable, "-c", f"import fcntl, os, time; fd = os.open({lock!r}, os.O_RDWR | os.O_CREAT); "
                                   "os.write(fd, b'push:feat@1'); fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)"],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        try:
            self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(2)"))[0], 0)
        finally:
            holder.kill()
        holder.wait()

    def test_the_key_limit_is_exactly_1024_bytes(self):
        tok = self.claim()
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:" + "x" * 1018, "--what", "x")[0], 0)
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:" + "x" * 1019, "--what", "x")[0], 2)

    def test_the_trim_keeps_the_longest_tail_that_fits(self):
        """改行の無い長い出力は、記録の result（exit の前置きを含む）が 8 KiB に収まる最も長い末尾になる（多バイトの文字でも、大きさは記録の形で数える）。"""
        tok = self.claim()
        text = "".join(chr(0x3042 + i % 80) for i in range(5000))
        rc, res = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"import sys; sys.stdout.write({text!r})"))
        result = res["op"]["result"]
        size = lambda s: len(json.dumps(s, ensure_ascii=False).encode()) - 2  # ops.jsonl に書かれる形での大きさ
        mark = "exit 0: （先頭を省いた）"
        self.assertTrue(result.startswith(mark), result[:30])
        body = result[len(mark):]
        self.assertTrue(text.endswith(body))
        self.assertLessEqual(size(result), 8 * 1024)
        self.assertGreater(size(mark + text[-(len(body) + 1):]), 8 * 1024)  # もう 1 字足すと超える

    def test_tail_gives_up_after_16_mib_of_blank_lines(self):
        tok = self.claim()
        rec, _ = self.record_of(tok, "push:feat@1", f"import sys; sys.stdout.write('A\\n' + '\\n' * {16 * 1024 * 1024 + 30 * 1024})")
        self.assertEqual(rec, "")  # 16 MiB 遡った先の 64 KiB には A が入るが、16 MiB で諦めたら、その先は読まない

    def test_the_record_drops_only_the_trailing_blank_part(self):
        """出力の末尾の空白（改行を含む ASCII の空白）は記録しない。行の中の空白・行頭の空白・全角の空白・間の空行は変えず、壊れたバイトは
        黙って消さず置き換えて残す。読む窓（64 KiB）の先頭の扱い（行の途中か・文字の途中か）は、記録の上限（8 KiB）で先頭が省かれるので、
        記録には出ない（見ない）。"""
        tok = self.claim()
        for n, (data, want) in enumerate((("b'  first  \\n  CODE  \\n \\n\\t\\n'", "  first  \n  CODE"), ("b'abc   '", "abc"),
                                          ("b'  \\n'", ""), ("b' \\t \\n\\n'", ""),
                                          ("b' ' * 100000", ""), ("b' ' * 100000 + b'\\n'", ""), ("b'\\t' * 70000 + b'\\n\\n'", ""),  # 空白だけは空
                                          ("b'ERROR: x' + b' ' * 70000", "ERROR: x"),  # 行末の空白が 64 KiB を超えても中身を残す
                                          ("b'abc' + b' ' * (70 * 1024) + b'\\n' + b' \\n' * 40000", "abc"),
                                          ("b'ab\\n' * 30000", "\n".join(["ab"] * 20)),
                                          ("'ok\\u3000\\u3000\\n'.encode()", "ok\u3000\u3000"),  # 全角の空白は残す（落とすのは ASCII の空白だけ）
                                          ("b'\\xff\\xfeA\\n'", "\ufffd\ufffdA"), ("b'A\\n\\n\\nB\\n'", "A\n\n\nB"))):
            with self.subTest(data=data[:30]):
                p = subprocess.run([sys.executable, str(WORK), *with_risk(self, (
                    "op", "run", "--dir", str(self.wt), "--token", tok, "--key", f"push:feat@{n}", "--what", "x", "--from", str(self.repo),
                    "--verified", self.head(), "--reviewed", self.head(), *self.script(f"import sys; sys.stdout.buffer.write({data})")))],
                    env=self.env, capture_output=True, text=True, errors="replace")  # 表示する出力は UTF-8 とは限らない
                self.assertEqual(json.loads(p.stdout)["op"]["result"], "exit 0: " + want)
        rec, _ = self.record_of(tok, "push:feat@x", "import sys; sys.stdout.write('x' * 100000)")  # 1 行が上限より長い
        self.assertTrue(rec.startswith("（先頭を省いた）"), rec[:12])

    def test_a_lock_file_that_vanishes_while_checking_is_skipped(self):
        """ロックを並べた後、開く前に監督役が消したロックは、動いているとみなさない（op run を止めない）。消える時機は、work.py のプロセスの
        os.open が、テストの置いたロックを開くときに作る。"""
        tok = self.claim()
        lock = self.lease_file().parent / "running-x.lock"
        lock.write_text("push:x")
        site = Path(self.tmp.name) / "site-vanish"
        site.mkdir()
        (site / "sitecustomize.py").write_text(textwrap.dedent(f"""
            import errno, os, sys
            if os.path.basename(sys.argv[0]) == "work.py":
                import pathlib  # Python 3.9 の pathlib は読み込むときに os.open を写して持つので、差し替えの前に読む
                _real = os.open
                def _vanish(path, *a, **kw):  # glob の後、開く前に消えた
                    if str(path) == {str(lock)!r}:
                        open({str(lock) + '.tried'!r}, "w").close()
                        raise FileNotFoundError(errno.ENOENT, "消えた", str(path))
                    return _real(path, *a, **kw)
                os.open = _vanish
        """))
        p = subprocess.run([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "pr:feat", "--what", "x",
                            "--from", str(self.repo), "--verified", self.head(), "--reviewed", "none:x", "--risk", "低:テストの外",
                            *self.script("print(1)")], env={**self.env, "PYTHONPATH": str(site)}, capture_output=True, text=True)
        self.assertTrue(Path(str(lock) + ".tried").exists(), "消える場面を作れなかった")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr[-500:])

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_the_supervisor_survives_when_neither_done_nor_the_lock_removal_works(self):
        tok = self.claim()
        d, m = self.lease_file().parent, self.lease_file().parent / ".mutex"
        try:
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"import os; os.chmod({str(m)!r}, 0); os.chmod({str(d)!r}, 0o555)"))
        finally:
            os.chmod(d, 0o755)
            os.chmod(m, 0o644)
        self.assertEqual(rc, 1, r)
        self.assertIn("done を書けない", r["reason"])

    def test_closing_an_already_finished_op_removes_its_output(self):
        tok = self.claim()
        go = self.go_file("go-out")
        p = self.start_run(tok, "push:feat@1", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running("push:feat@1")
        log = Path(next(o["output"] for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"] if o["key"] == "push:feat@1"))
        go.write_text("")
        p.wait()
        self.wait_done("push:feat@1")
        log.write_text("left by a stopped op run")  # 止められた op run が残した出力
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--result", "x")[0], 4)
        self.assertFalse(log.is_file())  # 既に終わっていた。誰も消さない出力を残さない

    def test_a_supervisor_lost_after_done_returns_the_recorded_result(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate10"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-print"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
            (gate / name).write_text("")
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print('SECRET')")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-print")
        os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
        r = json.loads(p.communicate()[0])
        self.assertEqual(r["op"]["state"], "done")  # 照合を求めず、記録の結果を返す
        self.assertIn("SECRET", r["op"]["result"])
        self.assertEqual(self.outputs(), [])

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_an_unreadable_record_still_returns_the_result(self):
        tok = self.claim()
        f = self.lease_file().parent / "ops.jsonl"
        try:
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"import os; print('OUT'); os.chmod({str(f)!r}, 0)"))
        finally:
            os.chmod(f, 0o644)
        self.assertEqual(rc, 1)
        self.assertIn("done を書けない", r["reason"])  # 結果の JSON が届く
        self.assertIn("OUT", r["output"])

    def test_a_paused_op_run_does_not_keep_recorded_output(self):
        """op run が一時停止（Ctrl-Z）されても、done を書けた出力は監督役が消す。"""
        tok = self.claim()
        p = self.start_run(tok, "push:feat@1", "import time; time.sleep(0.5); print('SECRET-AFTER-DONE')")
        self.wait_running("push:feat@1")
        p.send_signal(signal.SIGSTOP)
        try:
            self.wait_done("push:feat@1")
            until(lambda: not self.outputs())
            self.assertEqual(self.outputs(), [])
        finally:
            p.send_signal(signal.SIGCONT)
            p.wait()

    def test_a_lock_that_cannot_be_opened_or_read_counts_as_running(self):
        """動いている op run のロックが読めなくなっても（権限を落とした・ディレクトリに替わった）、動いているとみなし、鍵は始めた記録から引く
        （ファイル名でなく鍵で出す）。"""
        tok = self.claim()
        r = self.lease_file().parent
        for n, broken in enumerate(("chmod", "dir")):
            with self.subTest(broken=broken):
                key, go = f"push:y{n}", self.go_file(f"go-lock{n}")
                p = self.start_run(tok, key, f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
                self.wait_running(key)
                lock, = r.glob("running*.lock")
                if broken == "chmod":
                    lock.chmod(0)
                else:  # 開けるが読めない
                    lock.rename(r / "held-elsewhere")
                    lock.mkdir()
                try:
                    pend = {o["key"]: o.get("running") for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]}
                    self.assertEqual(pend, {key: True})  # 鍵で「動いている」と出る
                    self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", key, "--result", "x")[0], 4)
                finally:
                    if broken == "chmod":
                        lock.chmod(0o644)
                    else:
                        lock.rmdir()
                        (r / "held-elsewhere").rename(lock)
                    go.write_text("")
                p.wait()
                self.assertEqual(self.wait_done(key)["by"], "supervise")

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_a_failed_done_without_the_mutex_still_releases_the_lock_for_leftovers(self):
        """.mutex を開けずに done を書けなくても、ロックのファイルは排他なしで消す。残りがロックを持っていても次の操作を止めない。"""
        tok = self.claim()
        m = self.lease_file().parent / ".mutex"
        body = (f"import os, subprocess; os.chmod({str(m)!r}, 0); "
                "print('left', subprocess.Popen(['sleep', '3'], close_fds=False).pid)")
        try:
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        finally:
            os.chmod(m, 0o644)
        self.assertEqual(rc, 1, r)
        left = int(r["output"].split("left ")[1].split()[0])
        self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(2)"))[0], 0)
        self.pid_gone(left)

    def test_tail_reads_back_exactly_16_mib(self):
        tok = self.claim()
        rec, _ = self.record_of(tok, "push:feat@1", f"import sys; sys.stdout.write('A\\n' + '\\n' * {16 * 1024 * 1024 - 32 * 1024})")
        self.assertEqual(rec, "A")  # A は 16 MiB の内側

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_output_that_cannot_be_removed_does_not_hold_the_lock_or_break_op_done(self):
        tok = self.claim()
        d = self.lease_file().parent
        try:  # 出力を消せない（置き場に書けない）。ロックも消せないが、op_step の結果を保ち（done の失敗として報告しない）、次の操作は数えない
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"import os; print('x'); os.chmod({str(d)!r}, 0o555)"))
        finally:
            os.chmod(d, 0o755)
        self.assertEqual((rc, r["op"]["state"]), (0, "done"))
        self.assertIn("出力のファイルを消せない", (d / "supervise.err").read_text())
        left = self.outputs()
        self.assertEqual(len(left), 1, left)  # 消せなかった出力
        os.chmod(d, 0o555)
        try:  # 既に終わった操作の op done で、出力を消せなくても、4 と結果を返す
            rc, r = self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--result", "x")
        finally:
            os.chmod(d, 0o755)
        self.assertEqual(rc, 4)
        self.assertIn("消せない", r["warning"])
        self.assertEqual(self.outputs(), left)

    def test_an_output_file_that_cannot_be_made_closes_the_op(self):
        """出力のファイルか監督役の置き場（supervise.err）を作れなければ、コマンドを走らせず、走っていないと記録して閉じる。"""
        tok = self.claim()
        (self.lease_file().parent / "supervise.err").mkdir()  # 監督役の出力の置き場を開けない
        marker = Path(self.tmp.name) / "ran-o"
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"open({str(marker)!r}, 'w')"))
        self.assertEqual(rc, 127, r)
        self.assertFalse(marker.exists())
        self.assertEqual(self.pending(), [])  # 走っていないと記録して閉じる

    def test_a_supervisor_lost_after_done_returns_the_exit_code(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate11"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-print"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
            (gate / name).write_text("")
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("raise SystemExit(7)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-print")
        os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
        r = json.loads(p.communicate()[0])
        self.assertEqual((p.returncode, r["exit"], r["ok"]), (7, 7, False))  # 記録の終了コードを返す
        for name in ("before-print",):
            (gate / name).unlink(missing_ok=True)
            (gate / f"at-{name}").unlink(missing_ok=True)
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@2",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print('fine')")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-print")
        os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
        r = json.loads(p.communicate()[0])
        self.assertEqual((p.returncode, r["exit"], r["ok"]), (0, 0, True))
        self.assertTrue(r["op"]["result"].startswith("exit 0:"))

    def test_a_lost_supervisor_and_an_unreadable_record_still_return_json(self):
        tok = self.claim()
        f = self.lease_file().parent / "ops.jsonl"
        for n, broken in enumerate(("{broken\n", '{"x": 1}\n', "[1]\n", '{"key": 1, "state": "begun"}\n', '{"key": ["a"]}\n', "[" * 200000 + "\n", None)):
            with self.subTest(broken=broken):
                gate = Path(self.tmp.name) / f"gate12-{n}"
                gate.mkdir()
                self.gos = [*getattr(self, "gos", []), gate / "before-print"]
                for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
                    (gate / name).write_text("")
                key = f"push:feat@{n}"
                p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", key,
                                      "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                                      *self.script("print(1)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                self.wait_file(gate / "at-before-print")
                good = f.read_text()
                if broken is None:  # 形は正しいが result が文字列でない
                    f.write_text(good + json.dumps({"key": key, "state": "done", "result": None}) + "\n")
                else:
                    f.write_text(broken)
                try:
                    os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
                    r = json.loads(p.communicate()[0])  # 落ちずに JSON を返す
                    self.assertIsNone(r["exit"])
                    if broken is None:  # 読めた記録は op に添える
                        self.assertEqual(r["op"]["state"], "done")
                    else:  # 読めなければ、直す行を案内する
                        self.assertIn("行目", r["reason"])
                        self.assertIn("その行を直して", r["reason"])
                finally:
                    f.write_text(good)  # 1 つ落ちても、後の subTest を道連れにしない

    @unittest.skipUnless(Path("/dev/fd").is_dir(), "開いた fd を数えられない")
    def test_run_holder_does_not_leak_fds_on_unreadable_locks(self):
        work, r = self.work_module(), Path(self.tmp.name) / "rh3"
        r.mkdir()
        (r / "running-d.lock").mkdir()  # 開けるが読めない
        before = len(os.listdir("/dev/fd"))
        for _ in range(50):
            work.run_holder(r)
        self.assertLessEqual(len(os.listdir("/dev/fd")), before + 1)

    def test_an_unreadable_lock_of_a_done_op_is_not_counted(self):
        """監督役がロックのファイルを消せずに done を書いた（ロックの場所がディレクトリに替わった）。読めないロックが残っても、鍵が done なら数えない。"""
        tok = self.claim()
        r = self.lease_file().parent
        go = self.go_file("go-done")
        p = self.start_run(tok, "push:feat@1", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running("push:feat@1")
        lock, = r.glob("running*.lock")
        lock.rename(r / "held-elsewhere")
        lock.mkdir()
        self.addCleanup(lambda: lock.is_dir() and lock.rmdir())
        go.write_text("")
        p.wait()
        self.wait_done("push:feat@1")
        self.assertTrue(lock.is_dir())  # 読めないロックが残った（鍵は done）
        self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(2)"))[0], 0)

    def test_an_unreadable_lock_is_matched_to_its_own_key_among_several(self):
        tok = self.claim()
        r = self.lease_file().parent
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "push:a", "--what", "x",
                                "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head())[0], 0)
        go = self.go_file("go-b")
        p = self.start_run(tok, "push:b", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running("push:b")
        lock, = r.glob("running*.lock")
        lock.chmod(0)  # push:b のロックだけが読めない
        try:
            pend = {o["key"]: o.get("running") for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]}
            self.assertEqual(pend, {"push:a": None, "push:b": True})
            self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:b", "--result", "x")[0], 4)
            self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:a", "--result", "x")[0], 0)
        finally:
            lock.chmod(0o644)
            go.write_text("")
            p.wait()

    def test_an_unreadable_lock_without_a_record_still_counts(self):
        tok = self.claim()
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:other", "--what", "x")[0], 0)  # ほかの記録があっても
        lock = self.lease_file().parent / "running.lock"  # 0.11.12 の名前。始めた記録に鍵が無い
        lock.mkdir()
        try:
            self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "pr:feat", "--what", "x",
                                    "--from", str(self.repo), "--verified", self.head(), "--reviewed", "none:x")[0], 4)
        finally:
            lock.rmdir()

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_a_lost_supervisor_with_a_record_that_cannot_be_read_by_permission(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate13"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-print"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
            (gate / name).write_text("")
        f = self.lease_file().parent / "ops.jsonl"
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print(1)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-print")
        f.chmod(0)
        try:
            os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
            r = json.loads(p.communicate()[0])
        finally:
            f.chmod(0o644)
        self.assertIsNone(r["exit"])
        self.assertIn("記録を読めない", r["reason"])  # 行の形でなく、読めないことを伝える
        self.assertNotIn("その行を直して", r["reason"])

    def test_a_lost_supervisor_with_a_hand_written_result_does_not_invent_an_exit_code(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate14"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-print"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
            (gate / name).write_text("")
        f = self.lease_file().parent / "ops.jsonl"
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print(1)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-print")
        with open(f, "a", encoding="utf-8") as fh:  # 別の人が照合の文で閉じ直した記録
            fh.write(json.dumps({"key": "push:feat@1", "state": "done", "result": "照合した: exit 0: 外部に出ていた", "by": None}, ensure_ascii=False) + "\n")
        os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
        r = json.loads(p.communicate()[0])
        self.assertIsNone(r["exit"])  # 終了コードをこしらえない
        self.assertEqual(p.returncode, 1)
        self.assertFalse(r["ok"])
        self.assertEqual(r["op"]["result"], "照合した: exit 0: 外部に出ていた")  # 記録を添える（途中の exit 0: は読まない）

    def test_locks_still_count_when_the_record_cannot_be_read(self):
        """記録（ops.jsonl）が壊れていても、読めないロックはファイル名で、取られているロックは中の鍵で、動いているとみなして op run を止める。"""
        tok = self.claim()
        r = self.lease_file().parent
        run = lambda: self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(1)"))
        (r / "running-u.lock").mkdir()  # 読めないロック。鍵も引けない
        for bad in ("{broken\n", '{"x": 1}\n', "[1]\n", "null\n", '{"key": ["a"]}\n', '{"key": 1, "state": "begun"}\n', "[" * 200000 + "\n"):
            with self.subTest(bad=bad[:20]):
                (r / "ops.jsonl").write_text(bad)
                rc, res = run()
                self.assertEqual(rc, 4, res)
                self.assertIn("running-u.lock", res["reason"])
        (r / "running-u.lock").rmdir()
        lock = r / "running-h.lock"
        lock.write_text("push:h")
        holder = subprocess.Popen([sys.executable, "-c", f"import fcntl, os, time; fd = os.open({str(lock)!r}, os.O_RDWR); "
                                   "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)"], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            rc, res = run()
            self.assertEqual(rc, 4, res)
            self.assertIn("push:h", res["reason"])  # 取られているロックは、記録が読めなくても数える
        finally:
            holder.kill()
            holder.wait()

    def test_a_full_width_exit_in_a_hand_written_result_is_not_an_exit_code(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate15"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-print"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
            (gate / name).write_text("")
        f = self.lease_file().parent / "ops.jsonl"
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print(1)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-print")
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": "push:feat@1", "state": "done", "result": "exit ０: 照合した", "by": None}, ensure_ascii=False) + "\n")
        os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
        r = json.loads(p.communicate()[0])
        self.assertIsNone(r["exit"])  # 全角の数字は終了コードと読まない

    def test_hand_written_results_that_look_like_exit_codes_are_not_read(self):
        tok = self.claim()
        f = self.lease_file().parent / "ops.jsonl"
        cases = [(r, {"by": None}) for r in ("exit 12abc", "exit " + "9" * 5000 + ": x", "exit 0: 照合で、外部に無かった", "exit 0 照合した", " exit 0: x")]
        cases += [("exit 0: 手で書いた", {}), ("exit 0: 手で書いた", {"state": "-"})]  # by の無い行（state も無い行）。前の行（監督役）の印を引き継がない
        cases += [(r, {"by": "supervise"}) for r in ("exit 256: x", "exit 1000: x", "exit " + "9" * 5000 + ": x")]  # 終了コードの値域の外
        for n, (result, by) in enumerate(cases):
            with self.subTest(result=result[:12], by=by):
                gate = Path(self.tmp.name) / f"gate16-{n}"
                gate.mkdir()
                self.gos = [*getattr(self, "gos", []), gate / "before-print"]
                for name in ("after-begin", "relay", "relay-told", "before-check", "before-start", "before-done"):
                    (gate / name).write_text("")
                key = f"push:feat@{n}"
                p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", key,
                                      "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                                      *self.script("print(1)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                self.wait_file(gate / "at-before-print")
                with open(f, "a", encoding="utf-8") as fh:
                    line = {"key": key, "state": "done", "result": result, **by}
                    fh.write(json.dumps({k: v for k, v in line.items() if v != "-"}) + "\n")
                os.kill(int((gate / "at-before-print").read_text()), signal.SIGKILL)
                r = json.loads(p.communicate()[0])
                self.assertIsNone(r["exit"])

    def test_a_record_broken_while_running_is_reported_and_the_lock_is_released(self):
        tok = self.claim()
        go = self.go_file("go-broken")
        p = self.start_run(tok, "push:feat@1", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running("push:feat@1")
        f = self.lease_file().parent / "ops.jsonl"
        good = f.read_text()
        f.write_text(good + '{"key": 1}\n')
        go.write_text("")
        r = json.loads(p.communicate()[0].decode().strip().split("\n")[-1])
        f.write_text(good)
        self.assertIn("done を書けない", r["reason"])  # 監督役は落ちずに結果を返す
        self.assertIn("行目", r["reason"])
        self.assertEqual(list(f.parent.glob("running-*.lock")), [])  # ロックを明け渡す

    def test_op_run_answers_in_json_when_the_record_is_broken(self):
        tok = self.claim()
        f = self.lease_file().parent / "ops.jsonl"
        f.write_text('{"key": 1}\n')
        touched = Path(self.tmp.name) / "ran"
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"open({str(touched)!r}, 'w')"))
        self.assertEqual(rc, 1)
        self.assertIn("1 行目", r["reason"])
        self.assertFalse(touched.exists())  # 記録を読めないまま走らせない

    def test_a_claim_does_not_leave_a_lease_when_the_record_is_broken(self):
        tok = self.claim()
        lease = self.lease_file()
        self.assertEqual(self.w("release", "--dir", str(self.wt), "--token", tok)[0], 0)
        (lease.parent / "ops.jsonl").write_text('{"key": 1, "state": "begun"}\n')
        rc, r = self.w("claim", "--dir", str(self.wt), "--holder", "B")
        self.assertEqual(rc, 1)
        self.assertIn("1 行目", r["reason"])
        self.assertFalse(lease.exists())  # 誰も token を受け取らない担当を残さない

    def test_output_with_unicode_line_separators_keeps_the_record_readable(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("print('a\\u2028b\\x85c\\x1cd\\u2029e')"))
        self.assertEqual(rc, 0, r)
        rc, p = self.w("op", "pending", "--dir", str(self.wt))
        self.assertEqual((rc, p["pending_ops"]), (0, []))  # 記録を 1 行として読める
        rc, r = self.run_op(tok, "push:feat@2", "--reviewed", self.head(), *self.script("print(1)"))
        self.assertEqual(rc, 0, r)  # 次の操作も通る

    def test_a_last_record_line_without_a_newline_is_read(self):
        self.claim()
        (self.lease_file().parent / "ops.jsonl").write_text(json.dumps({"key": "push:x", "state": "begun"}))  # 改行で終わらない
        rc, r = self.w("op", "pending", "--dir", str(self.wt))
        self.assertEqual((rc, [o["key"] for o in r["pending_ops"]]), (0, ["push:x"]))  # 黙って捨てない

    def test_a_malformed_record_is_refused_with_the_line_number(self):
        tok = self.claim()
        f = self.lease_file().parent / "ops.jsonl"
        for bad in ('{"key": ["a"], "state": "begun"}', '{"key": 1}', "[1]", "{broken", '{"key": "push:\xff"}', "", "   "):
            with self.subTest(bad=bad):
                f.write_bytes((json.dumps({"key": "push:ok", "state": "begun"}) + "\n" + bad + "\n").encode("latin-1"))
                for args in (["op", "done", "--token", tok, "--key", "push:ok", "--result", "x"], ["op", "pending"], ["status"]):
                    rc, r = self.w(*args[:1 + (args[0] == "op")], "--dir", str(self.wt), *args[1 + (args[0] == "op"):])
                    self.assertEqual(rc, 1, args)  # 黙って続けず、直す場所を返す（トレースバックでなく JSON）
                    self.assertIn("2 行目", r["reason"])

    def test_a_supervisor_lost_while_running_returns_the_begun_record(self):
        tok = self.claim()
        gate = Path(self.tmp.name) / "gate17"
        gate.mkdir()
        self.gos = [*getattr(self, "gos", []), gate / "before-done"]
        for name in ("after-begin", "relay", "relay-told", "before-check", "before-start"):
            (gate / name).write_text("")
        p = subprocess.Popen([sys.executable, str(WORK), "op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1",
                              "--what", "x", "--from", str(self.repo), "--verified", self.head(), "--reviewed", self.head(), "--risk", "低:テストの外",
                              *self.script("print(1)")], env={**self.env, "BB_WRIT_SUPERVISE_GATE": str(gate)},
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.wait_file(gate / "at-before-done")
        os.kill(int((gate / "at-before-done").read_text()), signal.SIGKILL)
        r = json.loads(p.communicate()[0])
        self.assertIsNone(r["exit"])
        self.assertEqual(r["op"]["state"], "begun")  # 始めた記録を添える（壊れたのではない）

    def test_a_claim_refused_for_a_running_op_still_answers_when_the_record_is_broken(self):
        tok = self.claim()
        go = self.go_file("go-c")
        p = self.start_run(tok, "push:feat@1", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running("push:feat@1")
        f = self.lease_file().parent / "ops.jsonl"
        good = f.read_text()
        d = json.loads(self.lease_file().read_text())
        self.lease_file().write_text(json.dumps({**d, "expires_at": time.time() - 1}))
        try:
            f.write_text("{broken\n")
            rc, r = self.w("claim", "--dir", str(self.wt), "--holder", "B")
            self.assertEqual(rc, 1)  # 落ちずに、直す行を返す
            self.assertIn("1 行目", r["reason"])
            self.assertIn("push:feat@1", r["reason"])  # 走っている操作を伝え、終わってから直させる
            self.assertNotEqual(json.loads(self.lease_file().read_text())["holder"], "B")
        finally:
            f.write_text(good)
            go.write_text("")
            p.wait()

    def test_a_supervisor_that_cannot_start_closes_the_op(self):
        tok = self.claim()
        (self.lease_file().parent / "supervise.err").mkdir()  # 監督役の stderr を開けない
        marker = Path(self.tmp.name) / "ran"
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(f"open({str(marker)!r}, 'w')"))
        self.assertEqual(rc, 127)
        self.assertIn("起動の準備ができない", r["op"]["result"])
        self.assertIn("コマンドは走っていない", r["reason"])  # 入口はこの句で「走っていない」と読む
        self.assertFalse(marker.exists())
        self.assertEqual(self.pending(), [])  # 走っていないと記録して閉じる
        self.assertEqual(self.outputs(), [])  # 空の出力のファイルも残さない

    @unittest.skipUnless(PERMISSIONS_BIND, "権限の制限が効かない（root など）")
    def test_unreadable_output_keeps_the_exit_code_of_the_command(self):
        tok = self.claim()
        body = "import glob, os, sys; [os.chmod(f, 0) for f in glob.glob(" + repr(str(self.lease_file().parent) + "/*.log") + ")]; sys.exit(9)"
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script(body))
        self.assertEqual(rc, 9)  # 走ったコマンドを「起動できない」にしない
        self.assertIn("出力を読めない", r["op"]["result"])
        for f in self.lease_file().parent.glob("*.log"):
            f.chmod(0o600)

    def test_the_output_is_removed_when_op_run_was_stopped(self):
        tok = self.claim()
        go = self.go_file()
        p = self.start_run(tok, "push:feat@1", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\nprint('secret')")
        self.wait_running("push:feat@1")
        p.kill()
        p.wait()
        go.write_text("")
        self.assertIn("secret", self.wait_done("push:feat@1")["result"])  # 末尾は記録に残る
        until(lambda: not self.outputs())
        self.assertEqual(self.outputs(), [])

    def test_only_external_begin_and_the_running_done_are_refused_while_running(self):
        tok = self.claim()
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:old", "--what", "x")[0], 0)
        go = self.go_file()
        p = self.start_run(tok, "push:feat@1", f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_running("push:feat@1")
        got = {o["key"]: o.get("running") for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]}
        self.assertEqual(got, {"local:old": None, "push:feat@1": True})  # 動いているのは監督役の操作だけ
        self.assertEqual(self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "local:y", "--what", "x")[0], 0)
        rc, r = self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "comment:1", "--what", "x", "--from", str(self.repo))
        self.assertEqual(rc, 4, r)  # 外部操作の begin は拒否する（動いていなければ通る begin。下で確かめる）
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--result", "x")[0], 4)
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "local:old", "--result", "x")[0], 0)  # 動いていない操作は閉じてよい
        go.write_text("")
        p.wait()
        rc, r = self.w("op", "begin", "--dir", str(self.wt), "--token", tok, "--key", "comment:1", "--what", "x", "--from", str(self.repo))
        self.assertEqual(rc, 0, r)  # 終わった後は、同じ begin が通る（拒否は、動いている間だけ）

    def pid_gone(self, pid):
        def gone():  # ゾンビ（親が刈り取っていない）も終わったとみなす
            st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            return not st or st.startswith("Z")
        if not until(gone):
            self.fail(f"{pid} が終わらない")

    def test_a_process_the_command_leaves_behind_does_not_block_once_recorded(self):
        """コマンドが残したもの（git の credential daemon など）はロックを受け継ぐ。記録の後は次の操作を止めない（15 分待たされた）。"""
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), "--", "sh", "-c", "sleep 3 >/dev/null 2>&1 & echo left $!")
        self.assertEqual(rc, 0)
        left = int(r["op"]["result"].split("left ")[1].split()[0])
        self.assertEqual(self.run_op(tok, "pr:feat", "--reviewed", "none:x", *self.script("print(1)"))[0], 0)  # 残りが動いていても始められる
        self.assertEqual(self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"], [])
        self.pid_gone(left)

    def test_killing_the_supervisor_with_sigkill_does_not_let_the_op_run_twice(self):
        """監督役が kill -9 されても、コマンドがロックを持つので、後任は取れず、やり直せない。"""
        tok = self.claim()
        go, ready = self.go_file(), Path(self.tmp.name) / "ready"
        p = self.start_run(tok, "push:feat@1", f"import os, time\nopen({str(ready)!r}, 'w')\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)")
        self.wait_file(ready)
        sup = self.supervisor_of(ready)
        os.kill(sup, signal.SIGKILL)
        self.pid_gone(sup)
        d = json.loads(self.lease_file().read_text())
        self.lease_file().write_text(json.dumps({**d, "expires_at": time.time() - 1}))  # 延ばす者がいなくなり、期限が切れた
        rc, r = self.w("claim", "--dir", str(self.wt), "--holder", "B")
        self.assertEqual(rc, 3, r)
        self.assertIn("op run の外部操作がまだ動いている", r["reason"])  # playbook-session-pickup が、この句で「消えるまで待って取り直す」と分ける
        self.assertEqual(self.run_op(tok, "push:feat@1:retry", "--reviewed", self.head(), *self.script("print(1)"))[0], 4)  # やり直せない
        self.assertEqual([(o["key"], o.get("running")) for o in self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]],
                         [("push:feat@1", True)])
        self.assertIsNone(json.loads(p.stdout.read())["exit"])  # 結果を返さずに終わった。走ったかは分からない
        self.assertEqual(p.wait(), 1)  # 記録が begun のまま（終了コードが無い）なので 1（work.py の使い方の文）
        go.write_text("")
        until(lambda: not self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"][0].get("running"))
        pend = self.w("op", "pending", "--dir", str(self.wt))[1]["pending_ops"]
        self.assertEqual([(o["key"], o.get("running")) for o in pend], [("push:feat@1", None)])  # 終われば、後任が外部の状態と照合する
        self.assertTrue(Path(pend[0]["output"]).is_file())  # 照合の材料として出力を残す
        d = json.loads(self.lease_file().read_text())
        self.lease_file().write_text(json.dumps({**d, "expires_at": time.time() + 600}))
        self.assertEqual(self.w("op", "done", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@1", "--result", "照合した")[0], 0)
        self.assertEqual(self.outputs(), [])  # 照合で閉じたら消す
        self.assertEqual(list(self.lease_file().parent.glob("*.lock")), [])  # 外れたロックのファイルも残さない

    def test_the_lease_is_extended_below_19_minutes_and_after_expiry_with_the_same_token(self):
        tok = self.claim()
        for shift in (5 * 60, -1):
            with self.subTest(shift=shift):
                body = ("import json, os, time; f = " + repr(str(self.lease_file())) + "; d = json.load(open(f)); "
                        f"d['expires_at'] = time.time() + {shift}; open(f + '.t', 'w').write(json.dumps(d)); os.replace(f + '.t', f); "
                        "time.sleep(2.5); print('left', int(json.load(open(f))['expires_at'] - time.time()))")
                rc, r = self.run_op(tok, f"push:feat@{shift}", "--reviewed", self.head(), *self.script(body))
                self.assertEqual(rc, 0, r)
                # 20 分先まで（延ばさなければ 5 分か切れたまま）。19 分で見る（WSL2 の壁時計は約 35 秒ごとに +2.3 秒飛び、5 秒の余裕では揺れた）
                self.assertGreater(int(r["op"]["result"].split("left ")[1].split()[0]), 19 * 60)

    def test_the_output_file_is_removed_after_it_is_read(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *self.script("print('first secret')"))
        self.assertEqual(rc, 0, r)  # 1 回目が走ったうえで（走らなければ、下の 2 つは何も確かめない）
        self.assertEqual(self.outputs(), [])  # 名前を問わず、出力のファイルを残さない
        p = self.raw("op", "run", "--dir", str(self.wt), "--token", tok, "--key", "push:feat@2", "--what", "x", "--from", str(self.repo),
                     "--verified", self.head(), "--reviewed", self.head(), *self.script("print('second')"))
        self.assertIn("second", p.stderr)
        self.assertNotIn("first secret", p.stderr)

    def test_a_lease_file_without_an_expiry_does_not_stop_the_supervisor(self):
        tok = self.claim()
        for n, broken in enumerate(("d['expires_at'] = None", "del d['expires_at']", "d = [1]")):
            body = ("import json, os, time; f = " + repr(str(self.lease_file())) + "; good = open(f).read(); d = json.loads(good); "
                    f"{broken}; open(f + '.t', 'w').write(json.dumps(d)); os.replace(f + '.t', f); time.sleep(2.5); "
                    "open(f + '.t', 'w').write(good); os.replace(f + '.t', f)")
            rc, r = self.run_op(tok, f"push:feat@{n}", "--reviewed", self.head(), *self.script(body))
            self.assertEqual(rc, 0, (broken, r))
        errs = (self.lease_file().parent / "supervise.err").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(errs), len(set(errs)), errs)  # 毎秒の失敗でも、同じ文言は 1 回だけ
        self.assertIn("担当の期限を延ばせない", (self.lease_file().parent / "supervise.err").read_text(encoding="utf-8"))

    def test_command_runs_in_the_from_directory_without_a_shell(self):
        tok = self.claim()
        rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), "--", "echo", "a | false", "--", "b")
        self.assertEqual(rc, 0)
        self.assertIn("a | false -- b", r["op"]["result"])  # 最初の -- だけで切る
        rc, r = self.run_op(tok, "push:feat@2", "--reviewed", self.head(), *self.script("import os; print(os.getcwd())"))
        self.assertIn(str(self.repo.resolve()), r["op"]["result"])

    def test_missing_command_is_refused_before_begin(self):
        tok = self.claim()
        before = self.ops_file()
        for tail in ((), ("--",)):
            rc, r = self.run_op(tok, "push:feat@1", "--reviewed", self.head(), *tail)
            self.assertEqual(rc, 2, tail)
        self.assertEqual(self.ops_file(), before)

    def test_a_local_key_without_from_runs_in_the_workspace(self):
        tok = self.claim()
        rc, r = self.op(tok, "local:probe", *self.script("import os; print(os.getcwd())"))
        self.assertEqual(rc, 0)
        self.assertIn(str(self.wt.resolve()), r["op"]["result"])


class TestQuietGit(unittest.TestCase):
    """書く子が書けた作業場所で、work.py の git（task cleanup の status・ls-files・index の写しを書く update-index・worktree remove）は、子が仕込んだ設定・hooks・入れ子の
    リポジトリの命令を走らせない（#64。git 2.43 で測った出どころごと）。仕込みが本物であることは、素の git status で確かめる。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.repo, self.marker = t / "repo", t / "planted-ran"
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env = {**env, "BB_WRIT_STATE_DIR": str(t / "state"), "HOME": str(t), "XDG_CONFIG_HOME": str(t / ".config"),
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main", cwd=self.repo)
        (self.repo / "a.txt").write_text("a\n")
        self.git("add", "a.txt", cwd=self.repo)
        self.git("commit", "-q", "-m", "init", cwd=self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], env=self.env, cwd=cwd, check=True,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60).stdout.strip()

    def work(self, *args):
        p = subprocess.run([sys.executable, str(WORK), *args], env=self.env, capture_output=True, text=True, timeout=120)
        return p.returncode, json.loads(p.stdout)

    def test_task_cleanup_runs_no_git_command_a_child_planted(self):
        touch = f"#!/bin/sh\ntouch '{self.marker}'\n"
        # 段: 作業場所の片付けの結果（6 = 未保存の変更で拒む。0 = worktree remove まで進んで消す）
        expected = {"script": 6, "hooks": 6, "hooks-committed": 0, "submodule": 6, "worktree-config": 0}
        for case in expected:
            with self.subTest(case=case):
                rc, started = self.work("task", "start", "--dir", str(self.repo), "--holder", "A")
                wt, token = Path(started["dir"]), started["token"]
                exclude = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=wt)) / "info" / "exclude"
                exclude.parent.mkdir(exist_ok=True)
                if case == "script":  # 前からある利用者の設定が作業場所の中のスクリプトを指し、子がそれを書き換える
                    self.git("config", "core.fsmonitor", "./fsmon.sh", cwd=self.repo)
                    exclude.write_text("fsmon.sh\n")
                    (wt / "fsmon.sh").write_text(touch)
                    (wt / "fsmon.sh").chmod(0o755)
                elif case == "hooks-committed":  # husky の形: 追跡する置き場の hook を、子が commit する（作業ツリーはきれい）
                    self.git("config", "core.hooksPath", ".githooks", cwd=self.repo)
                    (wt / ".githooks").mkdir()
                    (wt / ".githooks" / "post-index-change").write_text(touch)  # worktree remove の中の status が走らせる
                    (wt / ".githooks" / "post-index-change").chmod(0o755)
                    self.git("add", ".githooks", cwd=wt)
                    self.git("commit", "-q", "-m", "hooks", cwd=wt)
                    self.git("branch", "-f", "saved-" + case, "HEAD", cwd=wt)  # 保存先は checkout していない枝（統合の merge を通らない）
                elif case == "hooks":
                    self.git("config", "core.hooksPath", ".hk", cwd=self.repo)
                    exclude.write_text(".hk/\n")
                    (wt / ".hk").mkdir()
                    (wt / ".hk" / "post-index-change").write_text(touch)
                    (wt / ".hk" / "post-index-change").chmod(0o755)
                elif case == "submodule":  # 子が入れ子のリポジトリの設定に filter を置き、サブモジュールとして index に足す
                    nested = wt / "nested"  # （fsmonitor=false の -c は入れ子にも伝わるので、入れ子に入るかは filter で見る）
                    self.git("init", "-q", "nested", cwd=wt)
                    (nested / "b.txt").write_text("b\n")
                    (nested / ".gitattributes").write_text("b.txt filter=y\n")
                    self.git("add", "b.txt", ".gitattributes", cwd=nested)
                    self.git("commit", "-q", "-m", "x", cwd=nested)
                    self.git("config", "filter.y.clean", f"sh -c 'touch {self.marker}; cat'", cwd=nested)
                    self.git("add", "nested", cwd=wt)
                    os.utime(nested / "b.txt", (time.time() + 5, time.time() + 5))
                else:  # 子が自分の git dir の config.worktree に fsmonitor を置く（作業場所の外なので clean は通り、worktree remove まで進む）
                    self.git("config", "extensions.worktreeConfig", "true", cwd=self.repo)
                    own = Path(self.git("rev-parse", "--absolute-git-dir", cwd=wt))
                    (own / "config.worktree").write_text(f"[core]\n\tfsmonitor = touch {self.marker}\n")
                os.utime(wt / "a.txt", (time.time() + 5, time.time() + 5))  # 大きさは同じで更新時刻だけ進める（filter・index の書き直し）
                self.marker.unlink(missing_ok=True)
                saved = "saved-" + case if case == "hooks-committed" else "main"
                try:
                    rc, out = self.work("task", "cleanup", "--dir", str(wt), "--token", token, "--saved", saved)
                    self.assertFalse(self.marker.exists(), (case, out))  # 印を先に見る（落ちた理由が読めるように）
                    self.assertEqual(rc, expected[case], (case, out))
                    if wt.exists():  # 仕込みが本物であることの確かめ（片付けで作業場所が消えた段は、素の status を動かせない）
                        subprocess.run(["git", "status", "--porcelain"], cwd=wt, env=self.env, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
                        self.assertTrue(self.marker.exists(), case)
                finally:  # 次の段に設定を残さない
                    for key in ("core.fsmonitor", "core.hooksPath", "extensions.worktreeConfig"):
                        subprocess.run(["git", "config", "--unset", key], cwd=self.repo, env=self.env, capture_output=True)

    def test_integrate_runs_no_git_command_from_a_nested_repository(self):
        # 統合の前の確かめ（clean(a.dir, child=True)）も、子が gitlink にした入れ子のリポジトリの設定を読まない
        rc, started = self.work("task", "start", "--dir", str(self.repo), "--holder", "A")
        wt, token = Path(started["dir"]), started["token"]
        nested = wt / "nested"
        self.git("init", "-q", "nested", cwd=wt)
        (nested / "b.txt").write_text("b\n")
        (nested / ".gitattributes").write_text("b.txt filter=y\n")
        self.git("add", "b.txt", ".gitattributes", cwd=nested)
        self.git("commit", "-q", "-m", "x", cwd=nested)
        self.git("config", "filter.y.clean", f"sh -c 'touch {self.marker}; cat'", cwd=nested)
        self.git("add", "nested", cwd=wt)
        self.git("commit", "-q", "-m", "nested", cwd=wt)
        os.utime(nested / "b.txt", (time.time() + 5, time.time() + 5))
        self.marker.unlink(missing_ok=True)
        head, target = self.git("rev-parse", "HEAD", cwd=wt), self.git("rev-parse", "main", cwd=self.repo)
        self.wt = wt
        TestAccountCheck.review_record(self, head, audit=True)  # 統合の監査の関門（#97）を通す
        rc, out = self.work("integrate", "--dir", str(wt), "--token", token, "--expected", target, "--verified", head)
        self.assertEqual(rc, 0, out)  # 統合まで進んだ
        self.assertFalse(self.marker.exists(), out)
        subprocess.run(["git", "status", "--porcelain"], cwd=wt, env=self.env, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertTrue(self.marker.exists())  # 仕込みが本物であることの確かめ（素の status は走らせる）

    HIDDEN = "skip-worktree か assume-unchanged の付いた追跡ファイルに、status に出ない変更がある: a.txt。作業場所を保持する"

    def hide_a_change(self, wt):
        """作業場所の a.txt に skip-worktree を付けて書き換え、片付けがフラグを外して見る（index の写しを書く update-index と、比べる status）
        ところまで進む形にする。フラグと実物は、命令を走らせない git で確かめる。"""
        self.git("update-index", "--skip-worktree", "a.txt", cwd=wt)
        (wt / "a.txt").write_text("changed\n")
        self.assertEqual(self.git("-c", "core.fsmonitor=false", "ls-files", "-v", "--", "a.txt", cwd=wt), "S a.txt")
        self.assertTrue((wt / "a.txt").is_file())

    def test_task_cleanup_runs_no_planted_fsmonitor_while_it_checks_flagged_files(self):
        # 子が自分の git dir の config.worktree に fsmonitor を置き、フラグを付けた追跡ファイルに変更を隠す。片付けは、フラグを外して見る
        # git（写しを書く update-index、比べる status）でも、その fsmonitor を走らせずに、隠れた変更を理由に拒む
        rc, started = self.work("task", "start", "--dir", str(self.repo), "--holder", "A")
        wt, token = Path(started["dir"]), started["token"]
        self.hide_a_change(wt)  # 仕込みの前に（ここで動かす git が fsmonitor を走らせないように）
        self.git("config", "extensions.worktreeConfig", "true", cwd=self.repo)
        own = Path(self.git("rev-parse", "--absolute-git-dir", cwd=wt))
        (own / "config.worktree").write_text(f"[core]\n\tfsmonitor = touch {self.marker}\n")
        self.marker.unlink(missing_ok=True)
        rc, out = self.work("task", "cleanup", "--dir", str(wt), "--token", token, "--saved", "main")
        self.assertFalse(self.marker.exists(), f"片付けの間に、子が config.worktree に置いた fsmonitor が走った: {out}")  # 印を先に見る
        self.assertEqual((rc, out.get("reason")), (6, self.HIDDEN))  # フラグを外して見る status まで進んだ
        subprocess.run(["git", "status", "--porcelain"], cwd=wt, env=self.env, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertTrue(self.marker.exists())  # 仕込みが本物であることの確かめ（素の status は走らせる）

    def test_task_cleanup_runs_no_git_command_from_a_nested_repository_while_it_checks_flagged_files(self):
        # 子が gitlink にした入れ子のリポジトリの設定に filter を置き（commit して、外から見て変更の無い形）、フラグを付けた追跡ファイルに
        # 変更を隠す。片付けは、フラグを外して比べる status でも入れ子に入らずに、隠れた変更を理由に拒む
        rc, started = self.work("task", "start", "--dir", str(self.repo), "--holder", "A")
        wt, token = Path(started["dir"]), started["token"]
        nested = wt / "nested"
        self.git("init", "-q", "nested", cwd=wt)
        (nested / "b.txt").write_text("b\n")
        (nested / ".gitattributes").write_text("b.txt filter=y\n")
        self.git("add", "b.txt", ".gitattributes", cwd=nested)
        self.git("commit", "-q", "-m", "x", cwd=nested)
        self.git("config", "filter.y.clean", f"sh -c 'touch {self.marker}; cat'", cwd=nested)
        self.git("add", "nested", cwd=wt)
        self.git("commit", "-q", "-m", "nested", cwd=wt)
        self.hide_a_change(wt)
        os.utime(nested / "b.txt", (time.time() + 5, time.time() + 5))
        self.marker.unlink(missing_ok=True)
        rc, out = self.work("task", "cleanup", "--dir", str(wt), "--token", token, "--saved", "main")
        self.assertFalse(self.marker.exists(), f"片付けの間に、入れ子のリポジトリの filter が走った: {out}")  # 印を先に見る
        self.assertEqual((rc, out.get("reason")), (6, self.HIDDEN))  # フラグを外して見る status まで進んだ
        subprocess.run(["git", "status", "--porcelain"], cwd=wt, env=self.env, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertTrue(self.marker.exists())  # 仕込みが本物であることの確かめ（素の status は走らせる）

if __name__ == "__main__":
    unittest.main()
