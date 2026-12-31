"""用隔离的源码字符串验证有向可达性、入口、方法分派与架构规则。"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from diagnostics import Analysis
from sources import Settings
from symbols_graph import build, closure


def analyze(code: str, options: str = "") -> Analysis:
    return Analysis({"src/m.py": code}, Settings.parse('entries=["m.main"]\n' + options), False)


class ReachabilityTests(unittest.TestCase):
    """检验可达集和报告，不导入样本代码。"""

    def test_shared_sink(self) -> None:
        code = """
def main(): b()
def b(): c()
def c(): pass
def d(): c(); e()
def e(): pass
def f(): c()
"""
        report = analyze(code)
        self.assertEqual(report.live, {"m", "m.main", "m.b", "m.c"})
        self.assertEqual(report.islands["m.d"], report.islands["m.e"])
        self.assertNotEqual(report.islands["m.d"], report.islands["m.f"])
        rows = {f.symbol: f for f in report.findings}
        self.assertEqual(rows["m.d"].callees, ["m.c", "m.e"])
        self.assertEqual(rows["m.e"].callers, ["m.d"])
        self.assertEqual(report.islands, analyze(code).islands)

    def test_recursive_chain_and_entry(self) -> None:
        code = """
def main(): pass
def alone(): pass
def a(): b()
def b(): c()
def c(): b()
"""
        before = analyze(code)
        self.assertEqual(len(set(before.islands.values())), 2)
        after = analyze(code, 'public=["m.a"]')
        self.assertEqual(set(after.islands), {"m.alone"})

    def test_test_only_and_unused_module(self) -> None:
        files = {
            "src/start.py": "from pkg import f as do\nif __name__ == '__main__': do()",
            "src/pkg/__init__.py": "from .logic import f\n__all__=['f']",
            "src/pkg/logic.py": "def f(): pass\ndef helper(): pass",
            "src/extra.py": "raise RuntimeError('不得执行')",
            "tests/test_pkg.py": "from pkg.logic import helper\ndef test_case(): helper()",
        }
        a = Analysis(files, Settings.parse(""), False)
        self.assertIn("pkg.logic.f", a.live)
        self.assertIn("pkg.logic.helper", a.tested)
        self.assertIn("extra", a.islands)
        self.assertNotIn("pkg.logic", a.islands)
        self.assertIn("pkg.logic.f", a.graph.calls["start"])

    def test_use_of_constant_is_not_call_of_neighbor(self) -> None:
        files = {
            "src/main.py": "from lib import VALUE\nprint(VALUE)",
            "src/lib.py": "VALUE = 1\ndef old(): impl()\ndef impl(): pass",
        }
        a = Analysis(files, Settings.parse('entries=["main"]'), False)
        self.assertIn("lib.VALUE", a.live)
        self.assertEqual(set(a.islands), {"lib.old", "lib.impl"})

    def test_abc_dispatch(self) -> None:
        a = analyze("""
from abc import ABC, abstractmethod
class Store(ABC):
    @abstractmethod
    def get(self): pass
class Disk(Store):
    def get(self): super().get()
    def base(self): pass
class Remote(Disk):
    def get(self): pass
class Other:
    def get(self): pass
def use(port: Store): port.get()
def main():
    obj = Disk()
    obj.get()
    Remote().base()
    use(obj)
""")
        self.assertIn("m.Store", a.graph.contracts)
        self.assertIn("m.Store.get", a.graph.calls["m.use"])
        self.assertIn("m.Disk.get", a.graph.calls["m.main"])
        self.assertIn("m.Store.get", a.graph.calls["m.Disk.get"])
        self.assertIn("m.Disk.base", a.live)
        self.assertIn("m.Remote.get", a.possible)
        self.assertIn("m.Other.get", a.islands)

    def test_protocol_and_retired_implementations(self) -> None:
        a = analyze("""
from typing import Protocol
class API(Protocol):
    def read(self): ...
    def send(self): ...
class Adapter:
    def read(self): pass
    def send(self): pass
class Unrelated:
    def read(self): pass
class OldAPI(Protocol):
    def old(self): ...
class Removed(OldAPI):
    def old(self): pass
def main(api: API): api.read()
""")
        self.assertIn("m.Adapter.read", a.possible)
        self.assertIn("m.Unrelated.read", a.islands)
        self.assertEqual(a.islands["m.OldAPI"], a.islands["m.Removed.old"])
        old = next(f for f in a.findings if f.symbol == "m.OldAPI")
        self.assertEqual(old.kind, "interface")
        self.assertTrue(any("m.Removed" in e for e in old.evidence))

    def test_active_override_keeps_declared_contract(self) -> None:
        for base in ("Protocol", "ABC"):
            a = analyze(f"""
from typing import Protocol
from abc import ABC
class Reader({base}):
    def read(self): ...
class File(Reader):
    def read(self): pass
def main(): File().read()
""")
            self.assertTrue({"m.Reader.read", "m.File.read"} <= a.live)
            self.assertNotIn("m.Reader.read", a.graph.calls["m.main"])

    def test_registration_callbacks_and_annotations(self) -> None:
        a = analyze("""
def entry(fn): return fn
@entry
def plugin(): pass
class Box:
    def task(self): pass
    def other(self): pass
def helper(): pass
def main(name):
    b = Box()
    def callback(): helper()
    listen(message_handler=callback)
    getattr(b,'task')()
    getattr(b,name)()
""", 'decorators=["entry"]')
        self.assertTrue({"m.plugin", "m.main.callback", "m.helper", "m.Box.task"} <= a.live)
        self.assertIn("m.Box.other", a.possible)
        self.assertTrue(a.graph.unknown)

    def test_manifest_and_dynamic_import(self) -> None:
        files = {
            "src/tools/builtin/manifest.json":
                '{"plugins":[{"module":"x","function_name":"published"}]}',
            "src/tools/builtin/x.py": "def published(): pass",
            "src/other.py": "def used(): pass\ndef unused(): pass",
            "src/main.py": "from importlib import import_module as load\nx=load('other')\nx.used()",
        }
        graph = build(files, Settings.parse('entries=["main"]'))
        live = closure(graph.refs, graph.entries)
        self.assertIn("tools.builtin.x.published", live)
        self.assertIn("other", live)
        self.assertIn("other.used", live)
        self.assertNotIn("other.unused", live)

    def test_known_receiver_does_not_activate_override(self) -> None:
        a = analyze("""
class Base:
    def run(self): pass
class Old(Base):
    def run(self): pass
def main(): Base().run()
""")
        self.assertIn("m.Old.run", a.islands)
        self.assertIn("m.Base.run", a.live)

    def test_dynamic_edges_and_exemptions(self) -> None:
        a = analyze("""
def main(): pass
def on_event(): pass
def ignored(): child()
def child(): pass
""", """
dynamic=[["m.main","m.on_event"]]
[exemptions]
"m.ignored"="外部兼容"
"m.gone"="已删除"
""")
        self.assertIn("m.on_event", a.live)
        self.assertIn("m.child", a.islands)
        self.assertNotIn("m.ignored", {r.symbol for r in a.findings})
        self.assertIn(("stale_exemption", "m.gone"), {(r.rule, r.symbol) for r in a.findings})

    def test_type_checking_and_cycle(self) -> None:
        files = {
            "src/a.py": "import b",
            "src/b.py": "import a",
            "src/c.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING: import a",
        }
        a = Analysis(files, Settings.parse('entries=["c"]'), False)
        self.assertNotIn("a", a.live)
        self.assertEqual([r.reason for r in a.findings if r.rule == "cycle"], ["a → b → a"])

    def test_capability_rule_on_snapshot(self) -> None:
        files = {
            "src/agent_org/harness/capabilities/tools/bad.py": "from agent_org.host import Host",
            "src/agent_org/harness/runtime.py": "offer.bind()",
        }
        a = Analysis(files, Settings.parse(""), False)
        self.assertEqual({r.file for r in a.findings if r.rule == "boundary"}, set(files))
        self.assertNotIn("boundary", {r.rule for r in Analysis(files, a.graph.cfg, True).findings})

    def test_reexport_and_unused_local(self) -> None:
        files = {
            "src/policy.py": "from defaults import TIMEOUT",
            "src/main.py": "import policy\ndef main():\n    forgotten = policy.TIMEOUT",
        }
        a = Analysis(files, Settings.parse('entries=["main.main"]'), False)
        row = next(r for r in a.findings if r.rule == "reexport")
        self.assertEqual(row.evidence, ["main.main"])
        self.assertIn("F841", {r.rule for r in a.findings})

    def test_visitor_and_with_target(self) -> None:
        a = analyze("""
import ast
class Visitor(ast.NodeVisitor):
    def visit_Name(self, node): pass
class Host:
    def open(self): pass
def main():
    with Host() as host: host.open()
    Visitor()
""")
        self.assertIn("m.Host.open", a.live)
        self.assertIn("m.Visitor.visit_Name", a.live)

    def test_model_fields_and_nested_type(self) -> None:
        a = analyze("""
from pydantic import BaseModel as Model
class Child(Model):
    value: str
class Parent(Model):
    model_config = {}
    children: list[Child]
    def unused(self): pass
def main(): Parent()
""")
        self.assertTrue({"m.Child.value", "m.Parent.model_config", "m.Parent.children"} <= a.live)
        self.assertIn("m.Parent.unused", a.islands)
