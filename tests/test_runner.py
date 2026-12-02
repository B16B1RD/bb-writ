"""並べて回す tests/run.py: 小さな偽のテストの包みで、終了コード・落ちたテストの名前と出力・集計を見る。"""

import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); import process_limit  # noqa: E402,F401  テストに上限を掛ける（直に走らせても）

RUN = Path(__file__).resolve().parent / "run.py"


def run_on(files, *args, ran=None):
    """一時ディレクトリに tests の包み（files の名前と中身）を作り、その根で run.py を回す。ran に集合を渡すと、テストが根の ran/ に
    残した印の名前を足す。"""
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "tests").mkdir()
        (Path(d) / "tests" / "__init__.py").write_text("")
        (Path(d) / "ran").mkdir()
        for name, src in files.items():
            (Path(d) / "tests" / name).write_text(textwrap.dedent(src))
        r = subprocess.run([sys.executable, "-B", str(RUN), "-j", "2", *args], cwd=d, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=120)
        if ran is not None:
            ran.update(p.name for p in (Path(d) / "ran").iterdir())
        return r


PASS_AND_SKIP = """
    import unittest
    class T(unittest.TestCase):
        def test_pass(self):
            pass
        @unittest.skip("飛ばす")
        def test_skip(self):
            pass
"""


class TestRunner(unittest.TestCase):
    def test_a_failure_makes_it_fail_and_shows_the_test_and_its_output(self):
        r = run_on({"test_a.py": PASS_AND_SKIP, "test_b.py": """
            import unittest
            class U(unittest.TestCase):
                def test_fail(self):
                    print("出力の印-7f3a")
                    self.assertEqual(1, 2)
        """})
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("tests.test_b.U.test_fail", r.stdout)
        self.assertIn("出力の印-7f3a", r.stdout)
        self.assertRegex(r.stdout, r"(?m)^Ran 3 tests in ")
        self.assertRegex(r.stdout, r"(?m)^FAILED \(failures=1, skipped=1\)$")

    def test_all_passing_with_a_skip_exits_zero(self):
        r = run_on({"test_a.py": PASS_AND_SKIP})
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"(?m)^Ran 2 tests in ")
        self.assertRegex(r.stdout, r"(?m)^OK \(skipped=1\)$")

    def test_a_module_that_cannot_be_imported_fails(self):
        r = run_on({"test_a.py": PASS_AND_SKIP, "test_c.py": "import no_such_module_for_the_runner_test\n"})
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("no_such_module_for_the_runner_test", r.stdout)
        self.assertFalse(re.search(r"(?m)^OK", r.stdout), r.stdout)

    def test_shards_run_every_test_exactly_once(self):
        marks = {f"test_{i}": f"""
            import unittest
            class T(unittest.TestCase):
                def test_mark(self):
                    open("ran/{i}", "x").close()
        """ for i in range(5)}
        seen = []
        for k in (1, 2, 3):
            ran = set()
            r = run_on({f"{m}.py": src for m, src in marks.items()}, "--shard", f"{k}/3", ran=ran)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertTrue(ran, r.stdout)
            seen += ran
        self.assertEqual(sorted(seen), [str(i) for i in range(5)])

    def test_a_shard_outside_its_count_is_refused(self):
        for bad in ("0/2", "3/2", "1", "a/b"):
            r = run_on({"test_a.py": PASS_AND_SKIP}, "--shard", bad)
            self.assertEqual(r.returncode, 2, (bad, r.stdout))
            self.assertFalse(re.search(r"(?m)^Ran ", r.stdout), r.stdout)


if __name__ == "__main__":
    unittest.main()
