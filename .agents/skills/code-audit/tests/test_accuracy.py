"""用最小对照样本检查别名终止、词法作用域、动态边和框架调用。"""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from diagnostics import Analysis
from sources import Settings
from symbols_graph import closure


def analyze(code: str, test: str = "") -> Analysis:
    files = {"src/m.py": code}
    if test:
        files["tests/test_case.py"] = test
    return Analysis(files, Settings.parse('entries=["m.main"]'), False)


class ResolutionTests(unittest.TestCase):
    """核对裸名、成员和框架调用的区别，保留负例防止扩大入口。"""

    def test_method_bare_name_and_explicit_receiver(self) -> None:
        a = analyze("""
def f(): pass
class Item:
    def f(self): pass
    def bare(self): f()
    def explicit(self): self.f()
def main(): Item().bare()
""")
        self.assertEqual(a.graph.calls["m.Item.bare"], {"m.f"})
        self.assertEqual(a.graph.calls["m.Item.explicit"], {"m.Item.f"})
        self.assertIn("m.Item.f", a.islands)
        self.assertIn("m.f", a.live)

    def test_nested_method_keeps_enclosing_function(self) -> None:
        a = analyze("""
def main():
    def f(): pass
    class Item:
        def f(self): pass
        def method(self):
            def use(): f()
            use()
    Item().method()
""")
        self.assertEqual(a.graph.calls["m.main.Item.method.use"], {"m.main.f"})
        self.assertIn("m.main.Item.f", a.islands)

    def test_test_setup_factory_and_shadow(self) -> None:
        a = analyze("""
class Worker:
    def run(self): helper()
class Other:
    def run(self): pass
def helper(): pass
class Host:
    def open(self) -> Worker: return Worker()
def main(): pass
""", """
from m import Host
class Case:
    def setUp(self):
        self.host = Host()
        self.worker = self.host.open()
    def test_run(self): self.worker.run()
""")
        self.assertIn("m.Worker.run", a.graph.calls["tests.test_case.Case.test_run"])
        self.assertTrue({"m.Worker.run", "m.helper"} <= a.tested)
        self.assertIn("m.Other.run", a.islands)
        self.assertNotIn("m.Worker.run", a.live)

    def test_test_unknown_receiver(self) -> None:
        a = analyze("""
class Worker:
    def run(self): helper()
def helper(): pass
def main(): pass
""", "def test_run(worker): worker.run()")
        self.assertTrue({"m.Worker.run", "m.helper"} <= a.possible)
        self.assertNotIn("m.Worker.run", a.tested)
        self.assertIn("测试路径", a.reasons["m.helper"])

    def test_framework_callbacks_require_owner(self) -> None:
        a = analyze("""
from pydantic import BaseModel, field_validator as check, model_validator
import yaml
class Base(BaseModel): pass
class Model(Base):
    @check('x')
    @classmethod
    def validate_x(cls, value): return normalize(value)
    @model_validator(mode='after')
    def finish(self): return self
    def unused(self): pass
class Loader(yaml.SafeLoader):
    def construct_mapping(self, node): pass
class Inactive(BaseModel):
    @check('x')
    def validate_x(cls, value): return value
class Unrelated:
    def construct_mapping(self, node): pass
def normalize(v): return v
def main():
    Model(x=1)
    yaml.load('x', Loader=Loader)
    Unrelated()
""")
        self.assertTrue({
            "m.Model.validate_x", "m.Model.finish", "m.normalize", "m.Loader.construct_mapping",
        } <= a.live)
        self.assertTrue({
            "m.Model.unused", "m.Inactive.validate_x", "m.Unrelated.construct_mapping",
        } <= a.islands.keys())

    def test_indirect_uncertainty_reaches_fixed_point(self) -> None:
        a = analyze("""
def main(obj): obj.c()
class Receiver:
    def c(self): d()
def d(): e()
def e():
    d()
    dispatch(get_port())
class Port:
    def write(self): pass
class Adapter(Port):
    def write(self): leaf()
def dispatch(port: Port): port.write()
def leaf(): pass
def isolated(): d()
""")
        expected = {"m.Receiver.c", "m.d", "m.e", "m.Adapter.write", "m.leaf"}
        self.assertTrue(expected <= a.possible)
        self.assertFalse(a.live & a.possible)
        self.assertFalse(closure(a.graph.refs, a.possible) & a.islands.keys())
        self.assertIn("m.isolated", a.islands)
        self.assertIn("m.d", a.reasons["m.e"])

    def test_annotation_is_not_execution(self) -> None:
        a = analyze("""
class Option:
    def __init__(self): prepare()
def prepare(): pass
def main(x: Option): pass
""")
        self.assertTrue({"m.Option", "m.Option.__init__", "m.prepare"} <= a.possible)
        self.assertNotIn("m.prepare", a.live)
