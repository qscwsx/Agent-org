'''维护单个 Worker 的 Skill 内容、配套工具及激活状态。'''

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

from .log import LogWriteError, record
from .capabilities.sources import DirectoryEntry
from .capabilities.tools.contracts import SkillSpec, ToolSpec, tool_spec
from .capabilities.tools.documentation import render_documentation, strict_tool_examples

if TYPE_CHECKING:
    from .runtime import WorkerRuntime
    from .plugin_access import PluginAccess


class SkillState:
    '''按会话加载并撤销 Skill。例如 state.skills.read_skill('tax') 返回正文。'''

    def __init__(self, worker: WorkerRuntime, access: PluginAccess) -> None:
        '''借用只读公共索引。例如 SkillState(worker, access) 按共享授权数据筛选技能。'''
        self.worker: WorkerRuntime = worker
        self._access: PluginAccess = access
        self._lock = worker.scope._lock
        self._skills: Mapping[str, DirectoryEntry | SkillSpec] = worker.capabilities.skills.entries
        self._sandbox_skill_tools: dict[str, tuple[ToolSpec, ...]] = {}
        self._contributed_skills: dict[str, SkillSpec] = {}
        self._skill_disposers: dict[str, Callable[[], None]] = {}
        self._loaded_skills: dict[str, SkillSpec] = {}

    def close(self) -> None:
        '''工具作用域退出时清理私有引用。例如 state.skills.close()。'''
        with self._lock, self.worker.capabilities.domain.lock:
            for remove in tuple(self._skill_disposers.values()):
                remove()
            self._loaded_skills.clear()
            self._skill_disposers.clear()
            self._contributed_skills.clear()
            self._sandbox_skill_tools.clear()

    def forget(self, ids: Sequence[str]) -> None:
        """移除已失效插件的激活记录。例如 forget(('office/quote',)) 使重启后需要重读。"""
        for key in ids:
            self._loaded_skills.pop(key, None)
            self._skill_disposers.pop(key, None)

    def loaded(self) -> tuple[SkillSpec, ...]:
        '''列出仍有效的 Skill。例如在构造本步快照时调用 loaded()。'''
        with self._lock, self.worker.capabilities.domain.lock:
            return tuple(s for s in self._loaded_skills.values() if self._skill_enabled(s.id))

    @property
    def active_skill_ids(self) -> frozenset[str]:
        '''返回当前仍启用的已加载 Skill，供检查点恢复。例如 state.active_skill_ids。'''
        with self._lock, self.worker.capabilities.domain.lock:
            return frozenset(skill for skill in self._loaded_skills if self._skill_enabled(skill))

    def release_skill_tools(self, bindings: Mapping[str, Sequence[ToolSpec]]) -> None:
        """撤销给定绑定。例如 release_skill_tools(bindings) 只移除匹配的注册。"""
        with self._lock, self.worker.capabilities.domain.lock:
            for identifier, specs in bindings.items():
                if self._sandbox_skill_tools.get(identifier) == tuple(specs):
                    self._sandbox_skill_tools.pop(identifier)
                    self._loaded_skills.pop(identifier, None)
                    remove = self._skill_disposers.pop(identifier, None)
                    if remove:
                        remove()

    def bind_skill_tools(self, bindings: Mapping[str, Sequence[ToolSpec]]) -> None:
        '''绑定新启用插件的授权入口；示例：state.bind_skill_tools({'search': specs})。'''
        with self._lock, self.worker.capabilities.domain.lock:
            pending = {}
            for identifier, values in bindings.items():
                plugin = self._get_skill(identifier)
                specs = tuple(tool_spec(value) for value in values)
                if (
                    isinstance(plugin, SkillSpec)
                    or tuple(spec.name for spec in specs) != plugin.function_names
                ):
                    raise ValueError('SKILL_TOOL_CATALOG_MISMATCH: ' + identifier)
                existing = self._sandbox_skill_tools.get(identifier)
                if existing is not None and existing != specs:
                    raise ValueError('SKILL_TOOL_BINDING_CONFLICT: ' + identifier)
                pending[identifier] = specs
            self._sandbox_skill_tools.update(pending)

    def register_skills(self, skills: Sequence[SkillSpec]) -> Callable[[], None]:
        """登记正文与配套定义。例如 remove = register_skills([skill])。"""
        with self._lock, self.worker.capabilities.domain.lock:
            if self.worker.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            pending = {}
            for skill in skills:
                if not isinstance(skill, SkillSpec):
                    raise TypeError('INVALID_PLUGIN_SKILL')
                if (
                    skill.id in self._skills
                    or skill.id in self._contributed_skills
                    or skill.id in pending
                ):
                    raise ValueError('Duplicate plugin ID: ' + skill.id)
                pending[skill.id] = skill
            # 同名公共条目已卸载时，不能把旧正文视作本次登记已激活的凭据。
            self.forget(tuple(pending))
            self._contributed_skills.update(pending)

        def dispose() -> None:
            """移除本次登记。例如关闭插件时调用 remove()。"""
            with self._lock, self.worker.capabilities.domain.lock:
                for identifier, skill in pending.items():
                    if self._contributed_skills.get(identifier) is skill:
                        self._contributed_skills.pop(identifier)
                        self._loaded_skills.pop(identifier, None)
                        remove_tools = self._skill_disposers.pop(identifier, None)
                        if remove_tools:
                            remove_tools()

        return dispose

    def get_skill_descriptions(self) -> list[dict[str, str]]:
        """取得可用目录。例如 get_skill_descriptions() 无需加载正文。"""
        with self._lock, self.worker.capabilities.domain.lock:
            entries = [
                {"id": plugin.id, "description": plugin.description}
                for plugin in self._skills.values()
                if isinstance(plugin, SkillSpec) or not plugin.function_names
                or self.worker.runtime_services is None
                or plugin.id in self._sandbox_skill_tools
            ]
            entries.extend(
                {'id': skill.id, 'description': skill.description}
                for skill in self._contributed_skills.values()
            )
            return [entry for entry in entries if self._skill_enabled(entry['id'])]

    def _skill_enabled(self, skill_id: str) -> bool:
        '''按工具选择检查整个 Skill 激活单元；示例：关闭 search 后隐藏其目录和正文。'''
        if skill_id not in self._skills and skill_id not in self._contributed_skills:
            return False
        plugin = self._get_skill(skill_id)
        if not self._access.permits_skill(skill_id):
            return False
        names = (
            tuple(tool_spec(tool).name for tool in plugin.tools)
            if isinstance(plugin, SkillSpec)
            else plugin.function_names
        )
        disabled = set(names).intersection(self.worker.scope.disabled)
        if disabled and len(disabled) != len(names):
            raise ValueError('SKILL_TOOL_SELECTION_INCOMPLETE: ' + skill_id)
        return not disabled

    # 只按完整 ID 查找，未命中时不在工具结果中展开目录。
    def _get_skill(self, skill_id: str) -> DirectoryEntry | SkillSpec:
        """按完整编号查找。例如 _get_skill('tax') 返回对应定义。"""
        if (
            not isinstance(skill_id, str)
            or skill_id not in self._skills
            and skill_id not in self._contributed_skills
        ):
            raise ValueError('技能不存在，请使用当前会话技能目录中的准确名称。')
        return self._contributed_skills.get(skill_id) or self._skills[skill_id]

    def get_skill_path(self, skill_id: str) -> Path:
        """定位宿主文件。例如 get_skill_path("tax") 不会激活工具。"""
        with self._lock, self.worker.capabilities.domain.lock:
            if self.worker.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            plugin = self._get_skill(skill_id)
            if not self._skill_enabled(skill_id):
                raise ValueError('SKILL_DISABLED: ' + skill_id)
            return self.worker.capabilities.skills.path(plugin)

    def read_skill(self, skill_id: str, *, include_location: bool = False) -> str:
        '''读取获准的正文。例如 read_skill('报价', include_location=True) 同时提供文件位置。

        宿主直接读取时默认只返回正文。内存注册的 Skill 没有文件位置，始终只返回正文。
        '''
        try:
            with self._lock, self.worker.capabilities.domain.lock:
                previous = self._loaded_skills.get(skill_id)
                path = self.on_skill_read(skill_id)
                try:
                    # 激活后再取实际可见的工具，正文可以引用刚注册的配套工具。
                    schemas = {
                        spec.name: spec.model_schema()['function']['parameters']
                        for spec in self.worker.validate_catalog().specs
                    }
                    content = render_documentation(
                        self._loaded_skills[skill_id].content,
                        schemas,
                        strict=strict_tool_examples.get(),
                    )
                    if not include_location or path is None:
                        return content
                    # 用本次成功读取的文件定位配套资源，避免相对路径误指向任务工作区。
                    return (
                        f'<skill_content name="{escape(skill_id)}">\n'
                        '<skill_resources>\n'
                        f'技能文件：{path}\n'
                        f'基础目录：{path.parent}\n'
                        '正文中的相对路径以此目录为基准，按需读取引用的资源。\n'
                        '</skill_resources>\n\n'
                        f'<skill_instructions>\n{content}\n</skill_instructions>\n'
                        '</skill_content>'
                    )
                except BaseException:
                    # 示例无法按当前权限或协议交付时，撤销此次读取产生的状态变化。
                    if previous is None:
                        self._skill_disposers.pop(skill_id)()
                        del self._loaded_skills[skill_id]
                    else:
                        self._loaded_skills[skill_id] = previous
                    raise
        except LogWriteError:
            raise
        except Exception as exc:
            record(
                "skill.activation_failed",
                component="tool",
                level="ERROR",
                reason="读取或激活 Skill 失败",
                exception=exc,
                skill_id=skill_id,
            )
            if self.worker.runtime_services is not None:
                raise ValueError('SKILL_UNAVAILABLE: cannot read or activate this Skill') from None
            raise

    def validate_content(self, content: str, specs: tuple[ToolSpec, ...]) -> None:
        '''发布前校验整个 Skill 的示例；示例：state.validate_content(content, tools)。'''
        functions = self.worker.scope.extensions.tools(
            [spec.function for spec in (*self.worker.scope.registry.specs(), *specs)]
        )
        from .capabilities.tools.schema import function_to_tool

        schemas = {
            function.__name__: function_to_tool(function)['function']['parameters']
            for function in functions
        }
        render_documentation(content, schemas)
        for spec in specs:
            if set(spec.requires_tools) - schemas.keys():
                raise ValueError('TOOL_DEPENDENCY_MISSING: ' + spec.name)

    def on_skill_read(self, skill_id: str) -> Path | None:
        '''激活获准工具并返回实际读取的路径。例如 on_skill_read('tax') 对内存正文返回 None。'''
        with self._lock, self.worker.capabilities.domain.lock:
            if self.worker.closed:
                raise ValueError('TOOL_ADAPTER_CLOSED')
            plugin = self._get_skill(skill_id)
            if not self._skill_enabled(skill_id):
                raise ValueError('SKILL_DISABLED: ' + skill_id)
            content, path = self.worker.capabilities.skills.read(plugin)
            if skill_id in self._loaded_skills:
                # 显式重读可更新文档，但不能重复注册或替换已发布的实现。
                self.validate_content(content, ())
                self._loaded_skills[skill_id] = replace(
                    self._loaded_skills[skill_id], content=content
                )
                return path
            if isinstance(plugin, SkillSpec):
                specs = tuple(replace(tool_spec(tool), instructions='') for tool in plugin.tools)
                self.validate_content(content, specs)
                remove = self.worker.register_tools(specs)
            elif not plugin.function_names:
                specs = ()
                self.validate_content(content, specs)
                remove = lambda: None
            elif self.worker.runtime_services is not None:
                functions = self._sandbox_skill_tools.get(skill_id)
                if functions is None:
                    record(
                        "integration.not_bound",
                        component="tool",
                        level="WARNING",
                        reason="宿主未绑定此 Skill 的授权工具服务，已拒绝激活",
                        skill_id=skill_id,
                    )
                    raise ValueError('SKILL_TOOL_SERVICE_UNAVAILABLE: ' + skill_id)
                specs = tuple(replace(tool_spec(tool), instructions='') for tool in functions)
                self.validate_content(content, specs)
                remove = self.worker.register_tools(specs)
            else:
                remove = self.worker.install_local(plugin, content)
                specs = tuple(
                    spec
                    for spec in self.worker.scope.registry.specs()
                    if spec.name in plugin.function_names
                )
            self._skill_disposers[skill_id] = remove
            self._loaded_skills[skill_id] = SkillSpec(skill_id, plugin.description, content, specs)
            return path
