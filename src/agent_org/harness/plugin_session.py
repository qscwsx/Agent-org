'''兼容显式工厂的私有会话，由上层独占装配、停用与清理。'''

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING

from .capabilities.tools.contracts import SkillSpec, ToolSpec, tool_spec
from .capabilities.tools.plugins import (
    ToolContribution,
    ToolPluginContext,
    ToolPluginManifest,
    ToolPluginRegistry,
)

if TYPE_CHECKING:
    from .worker_tools import WorkerTools
    from .runtime import WorkerRuntime


@dataclass
class _Mounted:
    """已创建的工厂、配置和资源。"""

    context: ToolPluginContext
    contribution: ToolContribution
    selection: dict
    manifest: ToolPluginManifest


class ToolPluginSession:
    """兼容显式工厂的会话。registry 提供受信的工厂登记。

    例如 plugins = ToolPluginSession(registry)，在 plugins.mount(selections, services)
    内用 attach 连接当前会话，调用方排空在途操作后负责 close()。
    """

    def __init__(self, registry: ToolPluginRegistry) -> None:
        self.registry: ToolPluginRegistry = registry
        self._mounted: dict[str, _Mounted] = {}
        self._lock: RLock = RLock()
        self._closing: RLock = RLock()
        self._cleanup_error: Exception | None = None
        self._attachments: dict[WorkerRuntime, dict[str, Callable[[], None]]] = {}

    def state(self, identifier: str) -> object:
        """查询 identifier 对应的状态。例如 state('quote') 对未挂载项返回 None。"""
        with self._lock:
            mounted = self._mounted.get(identifier)
            return mounted.contribution.state if mounted else None

    @contextmanager
    def mount(
        self,
        selections: Sequence[dict[str, object]],
        services: Mapping[str, object],
    ) -> Iterator[ToolPluginSession]:
        """根据 selections 和可用 services 装配，失败时逆序释放新增资源。

        例如 with plugins.mount([{'id': 'quote'}], {})，成功挂载的资源保留到 close()。
        """
        if self._cleanup_error is not None:
            raise RuntimeError('TOOL_PLUGIN_CLEANUP_UNCONFIRMED') from self._cleanup_error
        resolved = self.registry.resolve(selections, services)
        selected = {row['id'] for _, row in resolved}
        if set(self._mounted) - selected:
            raise ValueError('TOOL_PLUGIN_COMPOSITION_CHANGED')
        created = []
        try:
            for plugin, selection in resolved:
                identifier = plugin.manifest.id
                existing = self._mounted.get(identifier)
                if existing:
                    if existing.selection != selection:
                        raise ValueError('TOOL_PLUGIN_COMPOSITION_CHANGED: ' + identifier)
                    continue
                context = ToolPluginContext(
                    {key: services[key] for key in plugin.manifest.requires}
                )
                try:
                    contribution = plugin.create(context, deepcopy(selection['config']))
                    if not isinstance(contribution, ToolContribution):
                        raise TypeError('INVALID_TOOL_PLUGIN_CONTRIBUTION: ' + identifier)
                    # 同时核对常驻和延迟工具，防止激活后重名。
                    contribution = ToolContribution(
                        tuple(tool_spec(tool, plugin_id=identifier) for tool in contribution.tools),
                        MappingProxyType(
                            {
                                key: tuple(tool_spec(tool, plugin_id=identifier) for tool in values)
                                for key, values in contribution.skill_tools.items()
                            }
                        ),
                        contribution.state,
                        tuple(
                            SkillSpec(
                                skill.id,
                                skill.description,
                                skill.content,
                                tuple(
                                    tool_spec(tool, plugin_id=identifier) for tool in skill.tools
                                ),
                            )
                            for skill in contribution.skills
                        ),
                        contribution.before_disable,
                    )
                    actual = {
                        spec.name
                        for spec in (
                            *contribution.tools,
                            *(
                                spec
                                for values in contribution.skill_tools.values()
                                for spec in values
                            ),
                            *(spec for skill in contribution.skills for spec in skill.tools),
                        )
                    }
                    if plugin.manifest.tools and actual != {
                        tool.id for tool in plugin.manifest.tools
                    }:
                        raise ValueError('TOOL_CATALOG_MISMATCH: ' + identifier)
                    actual_skills = {
                        *contribution.skill_tools,
                        *(skill.id for skill in contribution.skills),
                    }
                    if plugin.manifest.skills and actual_skills != set(plugin.manifest.skills):
                        raise ValueError('SKILL_CATALOG_MISMATCH: ' + identifier)
                except BaseException as startup_error:
                    try:
                        context.close()
                    except Exception as cleanup_error:
                        self._cleanup_error = cleanup_error
                        raise BaseExceptionGroup(
                            'TOOL_PLUGIN_SETUP_AND_CLEANUP_FAILED', [startup_error, cleanup_error]
                        )
                    raise
                with self._lock:
                    self._mounted[identifier] = _Mounted(
                        context, contribution, selection, plugin.manifest
                    )
                created.append(identifier)
            # 确认不同插件间的成员也没有重名。
            names, skills = set(), set()
            for mounted in self._mounted.values():
                contribution = mounted.contribution
                for skill_id in (
                    *contribution.skill_tools,
                    *(skill.id for skill in contribution.skills),
                ):
                    if skill_id in skills:
                        raise ValueError('DUPLICATE_TOOL_PLUGIN_SKILL: ' + skill_id)
                    skills.add(skill_id)
                for spec in (
                    *contribution.tools,
                    *(spec for values in contribution.skill_tools.values() for spec in values),
                    *(spec for skill in contribution.skills for spec in skill.tools),
                ):
                    if spec.name in names:
                        raise ValueError('Duplicate tool name: ' + spec.name)
                    names.add(spec.name)
            # 完成整组检查后才清除上次停止标记。
            for mounted in self._mounted.values():
                mounted.context.cancel.clear()
            yield self
        except BaseException as startup_error:
            try:
                self._close_ids(created)
            except Exception as cleanup_error:
                raise BaseExceptionGroup(
                    'TOOL_PLUGIN_SETUP_AND_CLEANUP_FAILED', [startup_error, cleanup_error]
                )
            raise

    def skill_tools(self) -> dict[str, tuple[ToolSpec | Callable, ...]]:
        return {
            key: specs
            for mounted in self._mounted.values()
            for key, specs in mounted.contribution.skill_tools.items()
        }

    def _attach_one(
        self,
        worker: WorkerRuntime,
        mounted: _Mounted,
    ) -> Callable[[], None]:
        """先核对插件停用条件，成功撤销工具后才消耗技能和绑定的清理句柄。"""
        contribution = mounted.contribution
        with ExitStack() as owned:
            worker.bind_skill_tools(contribution.skill_tools)
            owned.callback(worker.release_skill_tools, contribution.skill_tools)
            owned.callback(worker.register_skills(contribution.skills))
            lazy_tools = tuple(
                spec for values in contribution.skill_tools.values() for spec in values
            ) + tuple(spec for skill in contribution.skills for spec in skill.tools)
            remove_plugin = worker.register_plugin(
                mounted.manifest,
                contribution.tools,
                before_disable=contribution.before_disable,
                lazy_tools=lazy_tools,
                skill_ids=(*contribution.skill_tools, *(s.id for s in contribution.skills)),
            )
            resources = owned.pop_all()

        def detach() -> None:
            with worker.scope._lock:
                remove_plugin()
                resources.close()

        return detach

    def attach(
        self,
        adapter: WorkerTools,
        *,
        state: WorkerRuntime,
    ) -> Callable[[], None]:
        """用 adapter 核对必填关键字 state 的归属后增量装配。

        例如 detach = plugins.attach(host.tools, state=quote)。停用被拒后可以重试 detach()。
        """
        worker = adapter.worker_state(state)
        with self._closing, ExitStack() as rollback:
            existing = self._attachments.get(worker, {})
            handles = dict(existing)
            for identifier, mounted in self._mounted.items():
                if identifier not in existing:
                    handles[identifier] = self._attach_one(worker, mounted)
                    rollback.callback(handles[identifier])
            worker.validate_catalog()

            def detach() -> None:
                with self._closing:
                    remaining = self._attachments.get(worker, {})
                    for key in reversed(tuple(remaining)):
                        remaining[key]()
                        del remaining[key]
                    self._attachments.pop(worker, None)

            if not existing:
                worker.add_cleanup(detach)
            self._attachments[worker] = handles
            rollback.pop_all()
            return detach

    def request_cancel(self) -> None:
        with self._lock:
            contexts = [item.context for item in self._mounted.values()]
        errors = []
        for context in contexts:
            try:
                context.request_cancel()
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup('TOOL_PLUGIN_CANCEL_FAILED', errors)

    def close_transient(self) -> None:
        self._close_ids(
            [key for key, item in self._mounted.items() if item.manifest.restart_on_stop]
        )

    def close(self) -> None:
        self._close_ids(list(self._mounted))

    def _close_ids(self, identifiers: Sequence[str]) -> None:
        with self._closing:
            self._close_serial(identifiers)

    def _close_serial(self, identifiers: Sequence[str]) -> None:
        previous = self._cleanup_error
        errors: list[Exception] = []
        for identifier in reversed(identifiers):
            # 拒绝停用时保留该实例、剩余登记与资源，允许调用方再次关闭。
            for handles in self._attachments.values():
                if identifier in handles:
                    handles[identifier]()
                    del handles[identifier]
            with self._lock:
                mounted = self._mounted.pop(identifier, None)
            if mounted:
                try:
                    mounted.context.close()
                except Exception as error:
                    errors.append(error)
        with self._lock:
            self._attachments = {
                key: handles for key, handles in self._attachments.items() if handles
            }
        if errors:
            self._cleanup_error = ExceptionGroup('TOOL_PLUGIN_CLEANUP_FAILED', errors)
            raise self._cleanup_error
        if previous is not None:
            raise RuntimeError('TOOL_PLUGIN_CLEANUP_UNCONFIRMED') from previous
