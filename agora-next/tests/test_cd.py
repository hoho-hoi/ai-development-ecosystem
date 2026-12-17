import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import cd  # noqa: E402

URL = "https://example.invalid/modules"


class CD(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.origin, self.place, self.n = Path(t.name, "origin"), Path(t.name, "modules"), 0
        self.git("init", "-q", "-b", "main", str(self.origin), at=".")
        for m, branch in (("one", "main"), ("two", "main"), ("elsewhere", "other")):
            d = self.origin / m / "execution"
            d.mkdir(parents=True)
            (d / "module.yaml").write_text(f"name: {m}\nharness: codex\nrepository: {{url: {URL}.git, branch: {branch}, path: {m}/execution}}\n")
            (d / "tools.py").write_text("tools = []\n")
            (d / "AGENTS.md").write_text("first")
        self.commit()
        for m in ("one", "two", "elsewhere"):
            subprocess.run(["bash", cd.DEPLOY, self.origin, "main", f"{m}/execution", self.place / m], check=True, capture_output=True)

    def git(self, *a, at=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=at or self.origin, check=True, capture_output=True, text=True).stdout

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")
        return self.git("log", "-1", "--format=%h").strip()

    def version(self, m):
        return (self.place / m / "VERSION").read_text().strip()

    def run_cd(self):
        """As actions/checkout leaves it: one commit deep, on the branch."""
        self.n += 1
        work = self.origin.with_name(f"work{self.n}")
        self.git("clone", "-q", "--depth", "1", f"file://{self.origin}", str(work))
        self.git("remote", "set-url", "origin", URL, at=work)
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            return cd.place(work, self.place), err.getvalue()

    def test_places_only_what_changed(self):
        first = self.version("two")
        self.assertEqual(self.run_cd(), (True, ""))
        self.assertEqual(self.version("one"), first)
        (self.origin / "one/execution/skills/s").mkdir(parents=True)
        (self.origin / "one/execution/skills/s/SKILL.md").write_text("s")
        (self.origin / "elsewhere/execution/AGENTS.md").write_text("second")  # placed from another branch
        head = self.commit()
        self.assertEqual(self.run_cd(), (True, ""))
        self.assertEqual((self.version("one"), self.version("two"), self.version("elsewhere")), (head, first, first))
        self.assertTrue((self.place / "one/skills/s/SKILL.md").is_file())

    def test_a_broken_one_stays_out_and_the_others_go_in(self):
        old = self.version("one")
        (self.origin / "one/execution/tools.py").write_text("tools = [\n")
        (self.origin / "two/execution/AGENTS.md").write_text("second")
        head = self.commit()
        ok, said = self.run_cd()
        self.assertFalse(ok)
        self.assertIn("one: not placed", said)
        self.assertEqual((self.version("one"), (self.place / "one/tools.py").read_text(), self.version("two")), (old, "tools = []\n", head))
        (self.origin / "one/execution/tools.py").write_text("tools = []  # fixed\n")
        head = self.commit()
        self.assertTrue(self.run_cd()[0])
        self.assertEqual(self.version("one"), head)

    def test_a_flat_one_becomes_a_whole_folder(self):
        d = self.origin / "one"
        (d / "requirements").mkdir()
        (d / "requirements/r.yaml").write_text("requirements: []\n")
        f = d / "execution/module.yaml"
        f.write_text(f.read_text().replace("path: one/execution", "path: one"))
        head = self.commit()
        self.assertEqual(self.run_cd(), (True, ""))
        self.assertEqual(self.version("one"), head)
        self.assertTrue((self.place / "one/execution/module.yaml").is_file() and (self.place / "one/requirements/r.yaml").is_file())
        self.assertFalse((self.place / "one/module.yaml").exists())
        (d / "execution/AGENTS.md").write_text("second")
        head = self.commit()
        self.assertEqual(self.run_cd(), (True, ""))
        self.assertEqual((self.place / "one/execution/AGENTS.md").read_text(), "second")

    def test_a_removed_one_stays(self):
        old = self.version("one")
        self.git("rm", "-rq", "one")
        self.commit()
        ok, said = self.run_cd()
        self.assertFalse(ok)
        self.assertIn("one/execution is not in the repository", said)
        self.assertEqual(self.version("one"), old)


if __name__ == "__main__":
    unittest.main()
