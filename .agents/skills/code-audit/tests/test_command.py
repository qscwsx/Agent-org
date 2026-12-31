"""在隔离 Git 仓库验证扫描边界、基线比较、退出码和离线调用图。"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from sources import Settings, working

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class CommandTests(unittest.TestCase):
    """每个用例独占一份临时仓库，不读取真实会话。"""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root: Path = Path(temp.name).resolve()
        self.write("audit.toml", 'entries=["main.run"]\nexclude=["skip.py","vendor"]')
        self.write("src/main.py", "from lib import a\ndef run(): a()")
        self.write("src/lib.py", "def a(): b()\ndef b(): pass\ndef old(): pass")
        self.git("init", "--quiet")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "隔离基线")

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "\n", encoding="utf-8")

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.root, check=True, capture_output=True,
        )

    def audit(self, *args: str, status: int = 0) -> dict[str, object]:
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "audit.py"), "--config", "audit.toml",
             "--json", *args],
            cwd=self.root, capture_output=True, encoding="utf-8", check=False, timeout=10,
        )
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:400])
        return json.loads(result.stdout)

    def test_baseline_and_moved_lines(self) -> None:
        self.assertEqual(self.audit()["status"], "unchanged")
        self.write("src/lib.py", "\n\ndef a(): b()\ndef b(): pass\ndef old(): pass")
        self.assertFalse(self.audit("--base", "HEAD", "--fail-on-findings")["findings"])

    def test_same_name_package_export_terminates(self) -> None:
        self.write("src/pkg/__init__.py", "from .send import send\n__all__=['send']")
        self.write("src/pkg/send.py", "def send(): pass\ndef retired(): pass")
        self.write("src/main.py", "from pkg import send\ndef run(): send()")
        result = self.audit("--all")
        names = {row["symbol"] for row in result["findings"]}
        self.assertNotIn("pkg.send", names)
        self.assertNotIn("pkg.send.send", names)
        self.assertIn("pkg.send.retired", names)

    def test_local_move_between_functions(self) -> None:
        self.write("src/a.py", "def first():\n    x = 1\ndef second(): pass")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "同名局部变量")
        self.write("src/a.py", "\n\ndef first():\n    x = 1\ndef second(): pass")
        self.assertFalse(self.audit()["findings"])
        self.write("src/a.py", "def first(): pass\ndef second():\n    x = 1")
        added = self.audit("--fail-on-findings", status=1)["findings"]
        self.assertEqual([(r["rule"], r["symbol"]) for r in added], [("F841", "a.second.x")])

    def test_cross_check_finds_cycle_through_target(self) -> None:
        self.write("src/a.py", "import b")
        self.write("src/b.py", "import a\nimport c")
        self.write("src/c.py", "import b")
        self.write("src/d.py", "import e")
        self.write("src/e.py", "import d")
        self.assertNotIn("cycle", self.audit("--scope", "c")["counts"])
        rows = self.audit("--scope", "c", "--cross-check")["findings"]
        cycles = [r for r in rows if r["rule"] == "cycle"]
        self.assertEqual([r["file"] for r in cycles], ["src/c.py"])
        self.assertEqual(cycles[0]["reason"], "c → b → c")

    def test_removed_caller_and_new_files(self) -> None:
        self.write("src/main.py", "def run(): pass")
        self.git("add", "src/main.py")
        self.write("src/extra.py", "def new(): pass")
        delta = self.audit("--changed", "--fail-on-findings", status=1)
        symbols = {row["symbol"] for row in delta["findings"]}
        self.assertIn("extra.new", symbols)
        self.assertTrue({"lib.a", "lib.b"} <= symbols)
        self.assertNotIn("lib.old", symbols)
        full = self.audit("--all")["findings"]
        self.assertEqual(symbols, {row["symbol"] for row in full} - {"lib.old"})

    def test_deleted_and_renamed(self) -> None:
        self.git("mv", "src/main.py", "src/retired.py")
        self.assertIn("lib.b", {f["symbol"] for f in self.audit()["findings"]})
        (self.root / "src/retired.py").unlink()
        self.assertIn("lib.b", {f["symbol"] for f in self.audit()["findings"]})

    def test_local_never_reads_external_sources(self) -> None:
        cfg = Settings.parse("")
        original = Path.read_text
        reads: list[str] = []

        def record(path: Path, encoding: str) -> str:
            reads.append(path.relative_to(self.root).as_posix())
            return original(path, encoding=encoding)

        with patch.object(Path, "read_text", record):
            working(self.root, cfg, ["lib"])
        self.assertEqual(reads, ["src/lib.py"])
        self.write("src/invalid.py", "not python!")
        report = self.audit("--scope", "lib")
        self.assertEqual(report["scanned"], ["src/lib.py"])
        self.assertTrue(report["skipped"])
        self.assertIn("local", report["counts"])
        self.audit("--scope", "lib", "--cross-check", status=2)
        self.audit("--scope", "missing", status=2)

    def test_cross_check_and_exclusions(self) -> None:
        for name in ["skip.py", "vendor/no.py", ".venv/x.py", "cache/pyvenv.cfg", "cache/x.py"]:
            self.write("src/" + name, "bad !!!")
        report = self.audit("--scope", "src/lib.py", "--cross-check")
        self.assertEqual([row["symbol"] for row in report["findings"]], ["lib.old"])
        self.assertEqual(set(report["scanned"]), {"src/main.py", "src/lib.py"})

    def test_graph(self) -> None:
        self.audit("--all", "--graph", "out.html")
        page = (self.root / "out.html").read_text(encoding="utf-8")
        raw = page.split('id="data">', 1)[1].split("</script>", 1)[0]
        nodes = {n["name"]: n for n in json.loads(raw)["nodes"]}
        self.assertIn("lib.b", nodes["lib.a"]["calls"])
        self.assertEqual(nodes["lib.old"]["status"], "dead")
        self.assertNotIn("https://", page)
        self.write("out.html", "用户文件")
        self.audit("--all", "--graph", "out.html", status=2)
        self.assertEqual((self.root / "out.html").read_text(encoding="utf8"), "用户文件\n")

    def test_optional_test_filename_filter(self) -> None:
        self.write("tests/testlib.py", "from lib import old\nold()")
        self.write("src/test_case.py", "from lib import old")
        self.write("tests/helper.py", "pass")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "包含测试调用")
        self.assertIn("test_only", self.audit("--all")["counts"])
        self.write("src/test_case.py", "not python!")
        self.assertEqual(self.audit("--exclude-tests")["status"], "unchanged")
        report = self.audit("--all", "--exclude-tests", "--graph", "filtered.html")
        self.assertEqual(set(report["scanned"]), {"src/main.py", "src/lib.py", "tests/helper.py"})
        self.assertNotIn("test_only", report["counts"])
        self.assertNotIn("testlib", (self.root / "filtered.html").read_text(encoding="utf8"))
        self.assertTrue((self.root / "src/test_case.py").exists())
        self.audit("--scope", "src", "--exclude-tests")
        self.audit("--scope", "lib", "--cross-check", "--exclude-tests")

    def test_errors(self) -> None:
        self.audit("--base", "unknown-commit", status=2)
        self.write("src/lib.py", "def broken(")
        self.assertEqual(self.audit("--all", status=2)["status"], "error")
        for config in ["oops = 1", 'dynamic = ["wrong"]', '[exemptions]\n"x"=""']:
            self.write("audit.toml", config)
            self.audit("--all", status=2)
