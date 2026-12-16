'''用临时状态目录与可观测的启动顺序检查宿主生命周期，全程不调用模型。'''

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent_org.__main__ import main
from agent_org.harness.runtime import WorkerRuntime
from agent_org.host import Host
from agent_org.router import Router
from agent_org.sandbox import PermissionProfile, SessionBinding


class HostLifecycleTest(TestCase):
    '''覆盖启动、隔离、关闭和回滚。例如运行 test_entrypoint 验证项目统一入口。'''

    def test_entrypoint(self) -> None:
        '''入口先启动宿主，再按参数打开报价和纪要，检查完成后关闭宿主。'''
        output = StringIO()
        with TemporaryDirectory() as directory, redirect_stdout(output):
            result = main([
                "--sandbox-directory", directory,
                "--worker", "报价",
                "--worker", "纪要",
                "--check",
            ])
            self.assertEqual(result, 0)
            self.assertIn("已打开 2 个 Worker", output.getvalue())

    def test_ownership_and_restart(self) -> None:
        '''同一 ID 重新打开后，旧对象和快照均不能访问新 Worker。'''
        with Host(sandbox_directory=None) as host:
            self.assertTrue(host.router.running)
            for component in (host.capabilities, host.tools):
                self.assertFalse(hasattr(component, "open_worker"))
                self.assertFalse(hasattr(component, "close_worker"))
            quote = host.open_worker("报价")
            self.assertIs(quote.capabilities, host.capabilities)
            before = host.tools.snapshot(state=quote)
            with self.assertRaisesRegex(ValueError, "WORKER_SCOPE_UNAVAILABLE"):
                host.open_worker("报价")
            host.close_worker(quote)
            current = host.open_worker("报价")
            self.assertFalse(host.owns_scope(quote.scope))
            self.assertTrue(host.owns_scope(current.scope))
            with self.assertRaisesRegex(ValueError, "TOOL_SNAPSHOT_OWNER_MISMATCH"):
                host.tools.execute_tool_calls([], state=current, snapshot=before)
        self.assertTrue(host.closed)
        self.assertTrue(current.closed)
        self.assertFalse(host.router.running)
        with self.assertRaisesRegex(ValueError, "WORKER_SCOPE_UNAVAILABLE"):
            host.open_worker("纪要")

    def test_router_failure_rolls_back_services(self) -> None:
        '''模拟 Router 启动失败，按相反顺序回收已创建的服务。'''
        calls: list[str] = []
        with (
            patch("agent_org.host.application.CapabilityManager") as capabilities,
            patch("agent_org.host.application.SandboxManager") as sandbox,
            patch.object(Router, "start", side_effect=RuntimeError("启动失败")),
            patch.object(Router, "close", side_effect=lambda: calls.append("Router")),
        ):
            sandbox.return_value.shutdown.side_effect = lambda: calls.append("沙箱")
            capabilities.return_value.close.side_effect = lambda: calls.append("能力")
            with self.assertRaisesRegex(RuntimeError, "启动失败"):
                Host(sandbox_directory=Path("模拟目录"))
        self.assertEqual(calls, ["Router", "沙箱", "能力"])

    def test_binding_rejection_releases_id(self) -> None:
        '''错配的沙箱不能启动，原预留身份在失败后可以重新打开。'''
        with TemporaryDirectory() as directory, Host(sandbox_directory=None) as host:
            binding = SessionBinding(
                "采购", "报价", "报价员", Path(directory), PermissionProfile.READ_ONLY
            )
            with self.assertRaisesRegex(ValueError, "SANDBOX_WORKER_MISMATCH"):
                host.open_worker("纪要员", binding=binding)
            with self.assertRaisesRegex(ValueError, "SANDBOX_UNAVAILABLE"):
                host.open_worker("报价员", binding=binding)
            self.assertTrue(host.owns_scope(host.open_worker("报价员").scope))

    def test_shutdown_during_worker_setup(self) -> None:
        '''关闭时等待正在初始化的 Worker 回滚，避免关闭后仍发布新的运行状态。'''
        host = Host(sandbox_directory=None)
        self.addCleanup(host.close)
        entered = Event()
        stopped = Event()
        release = Event()
        initialized: list[WorkerRuntime] = []
        original = WorkerRuntime.configure_plugins

        def pause_setup(state: WorkerRuntime, plugins: dict[str, bool]) -> None:
            '''暂停测试装配。例如 release.set() 后继续应用此次插件选择。'''
            initialized.append(state)
            entered.set()
            if not release.wait(5):
                raise TimeoutError("测试装配未放行")
            original(state, plugins)

        current = host.open_worker("纪要")
        current.add_cleanup(lambda: None, interrupt=stopped.set)
        with (
            patch.object(WorkerRuntime, "configure_plugins", pause_setup),
            ThreadPoolExecutor() as pool,
        ):
            opening = pool.submit(host.open_worker, "报价", plugins={})
            try:
                self.assertTrue(entered.wait(5))
                closing = pool.submit(host.close)
                self.assertTrue(stopped.wait(5))
                self.assertFalse(closing.done())
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "HOST_STOPPING"):
                opening.result(timeout=5)
            closing.result(timeout=5)
        self.assertTrue(initialized[0].closed)
        self.assertTrue(host.closed)
