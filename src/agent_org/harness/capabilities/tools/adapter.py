"""从工具定义发布目录，按调用名转发并返回原调用号的回执。"""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from functools import partial
from typing import cast

from ...context.messages import ToolCall, ToolMessage
from ...log import LogWriteError, observed, record
from ...log.tool_arguments import diagnostic_arguments
from .batch import BoundTarget, CredentialHook, finish_call, preparation_failure
from .contracts import ToolSpec, invoke_tool, prepare_definitions, tool_spec
from .snapshot import ToolSnapshot
from .validation import copy_calls


class ToolAdapter:
    """独立的工具目录和路由。tools 可选，默认空目录，名称和定义 ID 不得冲突。

    例如给定普通函数 echo(value: str)，adapter = ToolAdapter([echo])，
    adapter.snapshot().schemas() 包含 echo。调用无需创建会话或连接后端。
    """

    __slots__ = ('_specs',)

    def __init__(self, tools: Sequence[ToolSpec | Callable] = ()) -> None:
        pairs = prepare_definitions(tuple(tool_spec(tool) for tool in tools))
        self._specs: tuple[ToolSpec, ...] = tuple(published for _, published in pairs)

    def snapshot(self, selection: Collection[str] | None = None) -> ToolSnapshot:
        """返回独立目录的发布定义和本地校验视图。

        selection 默认 None 表示全部，空集合表示不发布。缺少声明依赖时抛出 ValueError。
        例如 adapter.snapshot(['echo']).model_tools() 只列出 echo。
        """
        return ToolSnapshot(owner=self, specs=self.select(self._specs, selection))

    @staticmethod
    def select(
        specs: Sequence[ToolSpec], selection: Collection[str] | None,
    ) -> tuple[ToolSpec, ...]:
        """从上层提供的有序目录选出名称匹配的定义，None 保留全部。"""
        return tuple(spec for spec in specs if selection is None or spec.name in selection)

    def execute_tool_calls(
        self,
        tool_calls: Sequence[ToolCall],
        *,
        snapshot: ToolSnapshot | None = None,
        auth: str | Mapping[str, str | None] | None = None,
        binding: CredentialHook | None = None,
    ) -> list[ToolMessage]:
        """在独立目录中按序执行 tool_calls 并返回同序回执。

        snapshot 可指定本实例发布的子集，默认使用完整目录。auth 默认为空，单项可传
        字符串，多项按调用 ID 提供，只有声明内部凭证参数的工具会收到对应值。
        binding 默认为空。提供时只为匹配的合法调用准备本批入口，返回前释放。
        快照归属错误或调用 ID 空白、重复会抛出 ValueError。
        例如 adapter.execute_tool_calls([ToolCall('1', 'echo', {'value': '甲'})])
        返回一条内容为甲的回执。
        """
        view = self.snapshot() if snapshot is None else snapshot
        if view.owner is not self:
            raise ValueError('TOOL_SNAPSHOT_OWNER_MISMATCH')
        calls = copy_calls(tool_calls)
        functions = {spec.name: spec.function for spec in view.specs}
        credentials = credentials_for(calls, functions, auth)
        failures = {call.id: view.validate(call) for call in calls}
        results: list[ToolMessage] = []
        with ExitStack() as resources:
            enter = None
            targets: set[str] = set()
            if binding is not None:
                targets = {s.name for s in view.specs if binding.matches(s)}
                selected = tuple(
                    c for c in calls if failures[c.id] is None and c.name in targets
                )
                if selected:
                    try:
                        batch = binding.for_calls(selected, credentials, functions)
                        enter = resources.enter_context(batch)
                    except Exception:
                        # 只让依赖这个入口的项失败，仍须结算同批普通工具。
                        for call in selected:
                            failures[call.id] = preparation_failure()
            for call in calls:
                failure = failures[call.id]
                if failure is not None:
                    results.append(ToolMessage(call.id, failure))
                    continue
                scope = nullcontext()
                if enter is not None and call.name in targets:
                    scope = enter(deepcopy(call))
                with scope as target:
                    context = target.context if isinstance(target, BoundTarget) else target
                    message = self.route(
                        call, functions, auth=credentials.get(call.id),
                        invoke=partial(invoke_tool, context=context),
                    )
                    results.append(finish_call(message, target))
        return results

    @staticmethod
    @observed("tool", "tool.dispatch")
    def route(
        call: ToolCall,
        functions: dict[str, Callable],
        *,
        auth: str | None = None,
        invoke: Callable[[Callable, dict[str, object], str | None], object] = invoke_tool,
    ) -> ToolMessage:
        """调用已通过校验的工具，将结果与原调用号配对。

        call 是业务调用，functions 是本次允许的函数表。可选关键字 auth 默认为空。
        invoke 默认调用独立工具，宿主可传入已关联本次运行环境的执行入口。
        例如 ToolAdapter.route(call, {'echo': echo}) 返回带 call.id 的业务回执。
        """
        function = functions.get(call.name)
        record(
            "tool.input",
            component="tool",
            reason="记录工具调用与诊断参数",
            tool_call_id=call.id,
            name=call.name,
            arguments=diagnostic_arguments(
                call, redact=getattr(function, 'redact_arguments', False),
            ),
        )

        # 为当前工具调用构造带原始 ID 的结构化失败结果。
        def failure(code: str, message: str, *, uncertain: bool = False) -> ToolMessage:
            record(
                "tool.rejected",
                component="tool",
                level="ERROR",
                reason=message,
                code=code,
                tool_call_id=call.id,
                name=call.name,
            )
            return ToolMessage(
                tool_call_id=call.id,
                content={
                    "success": False,
                    "error": {"code": code, "message": message},
                    **({"outcome": "unknown"} if uncertain else {}),
                },
            )

        if function is None:
            return failure("UNKNOWN_TOOL", f"Unknown tool: {call.name}")
        try:
            # 快照的工具校验已拒绝未解析的字符串。复制结果以隔离后续调用。
            arguments = cast(dict[str, object], call.arguments)
            content = deepcopy(invoke(function, arguments, auth))
        except LogWriteError:
            raise
        except TimeoutError as error:
            record(
                "tool.exception",
                component="tool",
                level="ERROR",
                reason="工具调用超时",
                exception=error if auth is None else None,
                tool_call_id=call.id,
            )
            message = str(error) if auth is None else "工具调用超时，执行结果待核实。"
            return failure("TOOL_TIMEOUT", message, uncertain=True)
        except Exception as error:
            record(
                "tool.exception",
                component="tool",
                level="ERROR",
                reason="工具调用抛出异常",
                exception=error if auth is None else None,
                tool_call_id=call.id,
            )
            # 可信工具的异常文本也可能包含凭证，不能直接回传或记录调用栈。
            message = str(error) if auth is None else "工具执行异常，执行结果待核实。"
            return failure("TOOL_EXECUTION_ERROR", message, uncertain=True)
        # 能力来源是可信注册定义；工具输出中的同名字段不参与判断。
        capabilities = ('execution',) if getattr(function, 'execution_job', False) else ()
        return ToolMessage(tool_call_id=call.id, content=content, tool_capabilities=capabilities)


def credentials_for(
    calls: Sequence[ToolCall],
    functions: Mapping[str, Callable],
    auth: str | Mapping[str, str | None] | None,
) -> dict[str, str | None]:
    """按可信定义挑选本次能接收凭证的目标，复制调用号映射以隔离后续修改。"""
    if isinstance(auth, str):
        if len(calls) != 1:
            raise ValueError('多项调用请按调用 ID 传入凭证')
        auth = {calls[0].id: auth}
    if auth is None:
        return {}
    return {
        call.id: auth.get(call.id) for call in calls
        if isinstance(call.name, str) and getattr(functions.get(call.name), 'accepts_auth', False)
    }
