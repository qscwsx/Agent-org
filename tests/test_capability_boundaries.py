"""逐模块检查架构依赖，另起解释器验证能力层能脱离上层运行。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch

from agent_org.harness.capabilities import CapabilityManager
from agent_org.harness.capabilities.domain import CapabilityDomain
from agent_org.harness.capabilities.plugins.manager import PluginManager
from agent_org.harness.capabilities.skills.manager import SkillManager
from agent_org.harness.capabilities.tools.adapter import ToolAdapter
from agent_org.harness.capabilities.tools.registry import ToolRegistry
from agent_org.host import Host
from check_capabilities import ROOT, check, scan


class BoundaryTest(TestCase):
    """正向扫描真实源码，反向用新模块、嵌套导入和间接访问检验规则。"""

    def test_whole_package(self) -> None:
        self.assertEqual(scan(), [])

    def test_upper_layer_examples(self) -> None:
        for code in (
            'def create():\n from ...runtime import WorkerRuntime as R\n return R()',
            'if TYPE_CHECKING:\n from agent_org.host import Host as Application',
            'def inspect(x: "dict[str, WorkerRuntime]") -> "WorkerTools": pass',
            'def bind(x): x.open_worker("a")',
            'def bind(self, x): self._worker = x',
            'getattr(obj, "register_tools")([])',
            'import agent_org.harness.runtime as r',
            'from importlib import import_module as fetch\nfetch("agent_org.harness.session")',
            'def load(path): return __import__(path)',
            'def create(x): return x.worker_state()',
            'def lookup(state): return state.scope.registry',
            'def lookup(obj): return obj.get_skill_descriptions()',
            'def bind(obj): return getattr(obj, "_worker")',
            'from ... import worker_tools as tools',
        ):
            for module in ('skills/extra.py', 'mcp/extra.py', 'tools/helper.py'):
                with self.subTest(code=code, module=module):
                    self.assertTrue(check(Path(module), code))
        self.assertTrue(check(Path('manager.py'), 'from ..runtime import WorkerRuntime'))

    def test_component_examples(self) -> None:
        for module, code in (
            ('plugins/manager.py', 'from ..skills.manager import SkillManager as S'),
            ('tools/adapter.py', 'from . import registry as storage'),
            ('tools/registry.py', 'def f(x: "ToolAdapter"): pass'),
            ('plugins/new.py', 'def f(x): x.skill_manager.read("abc")'),
            ('skills/loader.py', 'def load():\n from ..plugins.loader import read_plugin'),
            ('mcp/client.py', 'def connect(x): x.registry.register(())'),
            ('skills/helper.py', 'from .. import CapabilityManager'),
            ('plugins/new.py', 'import agent_org.harness.capabilities.mcp.client as api'),
            ('tools/helper.py', 'def run(x): x.plugins.prepare()'),
        ):
            with self.subTest(module=module, code=code):
                self.assertTrue(check(Path(module), code))
        self.assertFalse(check(Path('skills/manager.py'), 'from .loader import directory_skills'))
        self.assertFalse(check(Path('manager.py'), 'from .skills.manager import SkillManager'))

    def test_size_and_responsibility(self) -> None:
        for body in (
            ' def parse(self, x): return json.loads(x)',
            ''.join(f' def task{i}(self): pass\n' for i in range(11)),
            ' def build(self):\n' + '  x = 1\n' * 90,
            ' def load(self):\n' + '  if enabled: pass\n' * 9,
        ):
            self.assertTrue(check(Path('manager.py'), 'class CapabilityManager:\n' + body))
        self.assertTrue(check(Path('tools/new.py'), 'class Large:\n' + ' x = 1\n' * 122))

    def test_import_every_module_without_upper_layer(self) -> None:
        # 新进程可以捕捉被测试进程模块缓存掩盖的间接导入。
        script = """
import importlib, pkgutil, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import agent_org.harness.capabilities as package
from agent_org.harness.capabilities.domain import CapabilityDomain
for item in pkgutil.walk_packages(package.__path__, package.__name__ + '.'):
    importlib.import_module(item.name)
cm = package.CapabilityManager(CapabilityDomain())
cm.close()
for name in sys.modules:
    if name.startswith(('agent_org.host', 'agent_org.router', 'agent_org.worker',
                        'agent_org.harness.runtime', 'agent_org.harness.worker_',
                        'agent_org.harness.tool_scope', 'agent_org.harness.session',
                        'agent_org.harness.mcp_services', 'agent_org.harness.agent_loop')):
        raise RuntimeError(name)
"""
        subprocess.run(
            [sys.executable, '-s', '-c', script, str(ROOT.parents[2])], check=True, timeout=30,
        )


class DomainTest(TestCase):
    """同域拒绝重复构造，跨域和私有视图彼此独立。"""

    def test_one_set_per_host(self) -> None:
        with Host(sandbox_directory=None) as host, Host(sandbox_directory=None) as other:
            first, second = host.open_worker('甲'), host.open_worker('乙')
            self.assertIsNot(first.registry, second.registry)
            self.assertIs(first.capabilities, second.capabilities)
            for key in ('skills', 'plugins', 'registry'):
                actual = getattr(first.capabilities, key)
                self.assertIs(actual, getattr(second.capabilities, key))
                self.assertIsNot(actual, getattr(other.capabilities, key))
            for cls in (CapabilityManager, SkillManager, PluginManager, ToolRegistry):
                with self.assertRaisesRegex(ValueError, 'DUPLICATE_CAPABILITY_COMPONENT'):
                    cls(host.capabilities.domain)
            host.close_worker(first)
            self.assertIs(host.open_worker('甲').capabilities, second.capabilities)
        with Host(sandbox_directory=None) as fresh:
            self.assertIsNot(fresh.capabilities, host.capabilities)

    def test_concurrent_creation(self) -> None:
        domain = CapabilityDomain()

        def create(_: int) -> CapabilityManager | None:
            try:
                return CapabilityManager(domain)
            except ValueError as error:
                if 'DUPLICATE_CAPABILITY_COMPONENT' not in str(error):
                    raise
                return None

        with ThreadPoolExecutor(8) as pool:
            results = [item for item in pool.map(create, range(24)) if item is not None]
        self.assertEqual(len(results), 1)
        results[0].close()

    def test_adapter_has_no_registry(self) -> None:
        with patch.object(ToolRegistry, '__init__', side_effect=AssertionError):
            self.assertEqual(ToolAdapter().snapshot().schemas(), {})
