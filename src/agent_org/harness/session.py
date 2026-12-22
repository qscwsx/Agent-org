'''维护会话历史、恢复和回合生命周期，通过上下文策略接入可选能力。'''
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING, TypeVar
from uuid import uuid4

from .agent_loop.loop import AgentLoop
from .context.history import MessageHistory
from .context.messages import AssistantMessage, ToolCall, ToolMessage, SystemMessage, UserMessage, message_record
from .context.recovery import load_records
from .context.policy import ContextPolicy, ContextTurn
from .context.plugins import ContextBinding
from .capabilities.mcp import TOOL_PREFIX, unknown_result

if TYPE_CHECKING:
    from .model.base import ModelAdapter
    from .worker_tools import WorkerTools
    from .runtime import WorkerRuntime

T = TypeVar('T')


class SessionStateError(RuntimeError):
    """A conversation checkpoint could not be saved; continuation is unsafe."""


class _TurnInterrupted(Exception):
    pass


class ConversationSession:
    '''保存一段可恢复会话，负责回合互斥及策略的进入和退出。

    示例：session = ConversationSession('系统提示', Path('messages.jsonl'))；
    session.run('用户消息', model=model, adapter=adapter, state=state, cancel_event=Event())。
    '''

    def __init__(self, system_prompt: str, output_path: Path) -> None:
        '''创建空会话；示例：ConversationSession('系统提示', Path('messages.jsonl'))。'''
        self.system_prompt = system_prompt
        self.output_path = Path(output_path)
        self.history = MessageHistory()
        self._turn_lock = Lock()
        self._active_lock = Lock()
        self._active = None
        self._pending_tools = set()
        self.active_skills = set()
        self.usage = None
        self.context_policy: ContextPolicy | None = None
        self.context_binding: ContextBinding | None = None
        self.context_facts: Callable[[], dict[str, object]] | None = None
        self._maintenance_cancel: Event | None = None
        self._tool_state: WorkerRuntime | None = None
        self._worker_id: str | None = None
        # 新实例只能写空记录。恢复实例必须先核对自己读到的日志尾和检查点版本。
        self._loaded_version: tuple[int, int, int] = (0, 0, 0)
        self._saved_owner: tuple[str | None, str | None] = (None, None)
        self._sandbox_agent: str | None = None
        self._sandbox_task: tuple[str, str] | None = None

    @classmethod
    def restore(
        cls, system_prompt: str, output_path: Path, *, adapter: WorkerTools | None = None,
        state: WorkerRuntime | None = None,
    ) -> ConversationSession:
        '''从检查点恢复，可显式关联已核实的沙箱。示例：restore(prompt, path, adapter=adapter, state=state)。'''
        session = cls(system_prompt, output_path)
        try:
            session._loaded_version = session._record_version()
            messages, saved = load_records(session.output_path)
            session._require_current()
            session.history.messages = messages
            session.active_skills = set(saved.get('active_skills', []))
            # 检查点已有激活集合，只用尚未写入检查点的工具结果补全崩溃前的读取。
            checkpoint_count = len(saved.get('messages', [])) if 'active_skills' in saved else 0
            reads: dict[str, str] = {}
            for index, message in enumerate(messages):
                if isinstance(message, AssistantMessage):
                    for call in message.tool_calls:
                        if call.name == 'skill' and isinstance(call.arguments, dict):
                            # 新请求只接受 name。旧日志使用 query，旧版读取时曾去除首尾空格。
                            name = call.arguments.get('name')
                            if isinstance(name, str):
                                reads[call.id] = name
                            elif isinstance(legacy := call.arguments.get('query'), str):
                                reads[call.id] = legacy.strip()
                elif (index >= checkpoint_count and isinstance(message, ToolMessage)
                      and message.tool_call_id in reads):
                    if (
                        isinstance(message.content, str)
                        and not message.content.startswith('[Sandbox Skill: documentation only.')
                    ):
                        session.active_skills.add(reads[message.tool_call_id])
            session.usage = saved.get('usage')
            session._sandbox_agent = saved.get('sandbox_agent')
            if 'sandbox_task' in saved:
                project, task = saved['sandbox_task']
                session._sandbox_task = (project, task)
            session._worker_id = saved.get('worker_id')
            session._saved_owner = (session._worker_id, session._sandbox_agent)
            if adapter is not None:
                session._tool_state = session._select_worker(adapter, state)
                session._tool_state.bind_history(session.output_path)
            elif state is not None:
                raise ValueError('WORKER_ADAPTER_REQUIRED')
            session._settle_tool_results(session._tool_state, defer_sandbox=adapter is None)
        except Exception as exc:
            raise SessionStateError('会话记录无法恢复，原文件已保留，请检查记录完整性。') from exc
        return session

    def _select_worker(
        self, adapter: WorkerTools, state: WorkerRuntime | None,
    ) -> WorkerRuntime:
        """将历史与宿主分配的 Worker 核对，例如恢复报价时拒绝纪要的状态。"""
        selected = adapter.worker_state(state or self._tool_state)
        if self._worker_id is not None and self._worker_id != selected.worker_id:
            raise SessionStateError('会话记录属于另一个 Worker')
        if self._sandbox_agent is not None:
            self._require_binding(selected)
        self._worker_id = selected.worker_id
        return selected

    def _sandbox_adapter(self, adapter: WorkerTools | None) -> WorkerRuntime:
        '''核对可信控制操作的对象。示例：pause() 默认访问本会话上次使用的适配器。'''
        selected = self._select_worker(adapter, None) if adapter else self._tool_state
        return self._require_binding(selected)

    def _require_binding(self, selected: WorkerRuntime | None) -> WorkerRuntime:
        """先核实历史身份再声明记录路径；失败的恢复操作不会占用另一 Worker 的记录。"""
        if selected is None or selected.sandbox_tools is None:
            raise SessionStateError('会话尚未绑定沙箱')
        if self._sandbox_agent is not None and selected.sandbox_tools.agent_id != self._sandbox_agent:
            raise SessionStateError('沙箱绑定属于另一个 Agent')
        binding = selected.sandbox_tools.session.binding
        if self._sandbox_task is not None and self._sandbox_task != (binding.project_id, binding.task_id):
            raise SessionStateError('沙箱绑定属于另一事项')
        return selected

    def pause(self, *, adapter: WorkerTools | None = None) -> str:
        '''请求用户主动暂停，已启动作业保留在后台。示例：conversation.pause()。'''
        return self._sandbox_adapter(adapter).sandbox_tools.session.pause()

    def resume(self, *, adapter: WorkerTools | None = None) -> None:
        '''用户主动恢复当前已确认绑定。示例：conversation.resume(adapter=rebound_adapter)。'''
        self._sandbox_adapter(adapter).sandbox_tools.session.resume()

    def interject(self, text: str, *, adapter: WorkerTools | None = None) -> None:
        '''保存一条用户提示并解除前台等待。示例：conversation.interject('报价统一按含税口径')。'''
        bound = self._sandbox_adapter(adapter).sandbox_tools
        bound.ledger.enqueue_user(text)
        bound.session.interrupt_wait()

    def request_cancel(self):
        with self._active_lock:
            if self._maintenance_cancel is not None:
                self._maintenance_cancel.set()
            if self._active is not None:
                self._active.request_cancel()
        if self.context_binding is not None:
            self.context_binding.context.request_cancel()

    def run_maintenance(self, operation: Callable[[Callable[[], bool]], T], cancel: Event) -> T:
        '''与回合共用执行锁，不能在模型或工具执行中进入；示例：run_maintenance(compact, cancel)。'''
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError('CONTEXT_BUSY: 会话正在执行，请稍后重试')
        local = Event()
        with self._active_lock:
            self._maintenance_cancel = local
        try:
            if self.context_binding is not None:
                self.context_binding.context.cancel.clear()
            cancelled = lambda: cancel.is_set() or local.is_set()
            if cancelled():
                raise InterruptedError('CONTEXT_CANCELLED')
            self._require_current()
            result = operation(cancelled)
            try:
                self.checkpoint('ready')
            except Exception as error:
                raise SessionStateError('维护结果无法写入会话检查点，请检查存储后恢复。') from error
            return result
        finally:
            with self._active_lock:
                self._maintenance_cancel = None
            self._turn_lock.release()

    def close_context(self) -> None:
        '''等待方确认执行已退出后关闭上下文资源；示例：session.close_context()。'''
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError('CONTEXT_BUSY: 尚有会话执行未退出')
        try:
            if self.context_binding is not None:
                self.context_binding.close()
                self.context_binding = None
                self.context_policy = None
            self.context_facts = None
        finally:
            self._turn_lock.release()

    def _settle_tool_results(
        self, adapter: WorkerRuntime | None = None, *, defer_sandbox: bool = False,
    ) -> None:
        '''在原生协议要求的位置补齐未配对回执。示例：重启后依据原调用记录，不重放启动。'''
        # 普通工具保留原有中断语义。沙箱工具只能根据可信意图或原作业回执判断。
        bound = getattr(adapter, 'sandbox_tools', None)
        pending: dict[str, ToolCall] = {}
        repaired = []

        def settle() -> None:
            '''补齐同一助手批次。示例：挂起的 powershell 与同时完成的文件结果分别配对。'''
            if not pending:
                return
            # 先恢复历史时可能还不能读取台账。旧记录没有宿主归属，沿用内置目录识别。
            if adapter is None:
                from .capabilities.tools.builtin import sandbox_definitions

                specs = sandbox_definitions()
            else:
                specs = adapter.scope.registry.specs()
            protected = {
                spec.name for spec in specs if getattr(spec.function, 'requires_sandbox', False)
            }
            for call in pending.values():
                row = bound.ledger.find_call(call.id) if bound is not None else None
                recorded = row is not None and row['tool'] == call.name
                if bound is not None and (recorded or call.name in protected):
                    repaired.append(bound.recovered(call))
                elif call.name.startswith(TOOL_PREFIX):
                    repaired.append(ToolMessage(call.id, unknown_result(
                        'MCP_CALL_UNCONFIRMED', '会话缺少原工具回执，发送和执行状态待核实。',
                    )))
                elif not defer_sandbox or (
                    self._sandbox_agent is None and call.name not in protected
                ):
                    repaired.append(ToolMessage(call.id, {
                        'success': False, 'status': 'cancelled', 'error': {'code': 'TASK_CANCELLED'},
                    }))
            pending.clear()

        for message in self.history:
            if not isinstance(message, ToolMessage) and pending:
                settle()
            repaired.append(message)
            if isinstance(message, AssistantMessage):
                pending.update({call.id: call for call in message.tool_calls})
            elif isinstance(message, ToolMessage):
                pending.pop(message.tool_call_id, None)
        settle()
        self.history.messages[:] = repaired

    def _record_version(self) -> tuple[int, int, int]:
        '''记录日志尾与原子替换的检查点身份。例如恢复前后比较 _record_version()。'''
        size = self.output_path.stat().st_size if self.output_path.exists() else 0
        try:
            info = self.output_path.with_suffix('.checkpoint.json').stat()
        except FileNotFoundError:
            return (size, 0, 0)
        return (size, info.st_ino, info.st_mtime_ns)

    def _require_current(self) -> None:
        '''在取得回合所有权后检查旧实例。例如调用 _require_current() 防止旧历史覆盖新进度。'''
        if self._loaded_version != self._record_version():
            raise SessionStateError('会话已有更新，请从最新检查点重新恢复。')

    def checkpoint(self, status: str) -> None:
        '''手动保存当前会话。例如 session.checkpoint('ready') 拒绝旧实例覆盖较新记录。'''
        self._require_current()
        self._save_checkpoint(status)

    def _save_checkpoint(self, status: str) -> None:
        '''持有回合写入权时原子保存。例如 _save_checkpoint('running') 先登记首轮归属。'''
        path = self.output_path.with_suffix('.checkpoint.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"version": 1, "status": status, "active_skills": sorted(self.active_skills), "usage": self.usage,
                "journal_bytes": self.output_path.stat().st_size if self.output_path.exists() else 0,
                "messages": [message_record(m) for m in self.history]}
        if self._worker_id is not None:
            data['worker_id'] = self._worker_id
        if self._sandbox_agent is not None:
            data['sandbox_agent'] = self._sandbox_agent
        if self._sandbox_task is not None:
            data['sandbox_task'] = self._sandbox_task
        pending = path.with_suffix('.pending')
        pending.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding='utf-8')
        pending.replace(path)
        self._loaded_version = self._record_version()
        self._saved_owner = (self._worker_id, self._sandbox_agent)

    def run(
        self,
        prompt: str | UserMessage,
        *,
        model: ModelAdapter,
        adapter: WorkerTools,
        state: WorkerRuntime | None = None,
        select_tools: Callable[[int], Collection[str] | None] | None = None,
        cancel_event: Event,
        on_event: Callable[[dict[str, object]], None] | None = None,
        node_id: str | None = None,
        trusted_authorization: Mapping[str, object] | None = None,
        on_tool_results: Callable[[], list[UserMessage]] | None = None,
    ) -> AssistantMessage:
        '''运行一轮并保存检查点，失败或取消也撤销上下文绑定。

        示例：session.run('继续', model=model, adapter=adapter, state=state, cancel_event=Event())。
        node_id 由宿主提供给策略；本层不解释节点或审核规则。
        '''
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError('Previous conversation turn has not exited')
        context_scope = ExitStack()
        try:
            state = self._select_worker(adapter, state)
            # 只有取得回合所有权的一方可以保存检查点，包括异常退出时的检查点。
            context_scope.enter_context(state.turn(self.request_cancel))
            # 旧实例在进入模型或工具之前退出，且不能触发收尾检查点。
            self._require_current()
            state.bind_history(self.output_path)
            self._tool_state = state
        except BaseException:
            context_scope.close()
            self._turn_lock.release()
            raise
        status = 'failed'
        request_history = None
        prior_count = 0
        context_policy = self.context_policy
        try:
            bound = state.sandbox_tools
            if bound is not None:
                self._sandbox_agent = bound.agent_id
                self._sandbox_task = (bound.session.binding.project_id, bound.session.binding.task_id)
                context_scope.enter_context(bound.session.dispatch_scope())
            if self.context_binding is not None:
                if self.context_binding.closed or self.context_binding.cleanup_error is not None:
                    raise SessionStateError('上下文插件资源已关闭或清理失败')
                self.context_binding.context.cancel.clear()
            self._settle_tool_results(state)
            if self._saved_owner != (self._worker_id, self._sandbox_agent):
                # 第一条用户消息之前保留归属。无身份的旧检查点首次续聊时一并升级。
                self._save_checkpoint('running')
            # 只保留宿主公开的只读事实出口，维护操作无需重建工具或访问任务内部对象。
            self.context_facts = state.context_facts
            capabilities = getattr(model, 'capabilities', None)
            if capabilities is not None and isinstance(prompt, UserMessage):
                for attachment in prompt.attachments:
                    capabilities.require_attachment(attachment['name'], kind=attachment['kind'])
            model.historical_attachment_ids = {
                attachment['id'] for message in self.history if isinstance(message, UserMessage)
                for attachment in message.attachments
            }
            if context_policy is not None:
                try:
                    context_scope.enter_context(context_policy.turn(ContextTurn(
                        history=self.history,
                        adapter=adapter, tool_state=state,
                        cancelled=cancel_event.is_set,
                        previous_usage=self.usage,
                        segment_id=node_id,
                        authorization=trusted_authorization,
                        on_event=on_event,
                    )))
                except InterruptedError:
                    raise _TurnInterrupted() from None
            # 重建请求视图时丢弃旧系统消息中的动态段；Skill 正文由原工具消息承接。
            system_prompt = self.system_prompt
            # Keep the audit history verbatim. An interrupted reasoning block is
            # incomplete, so do not claim it is a complete preserved-thinking turn.
            request_history = MessageHistory()
            system_replaced = False
            for original in self.history:
                message = deepcopy(original)
                if isinstance(message, SystemMessage) and not system_replaced:
                    message.content = system_prompt
                    system_replaced = True
                if context_policy is None and isinstance(message, AssistantMessage) and message.finish_reason == 'interrupted':
                    message.reasoning_content = None
                    if not message.content and not message.tool_calls:
                        continue
                request_history.append(message)
            prior_count = len(request_history)
            if self.active_skills:
                # 恢复前重新核对当前宿主的目录，忽略已移除或停用的 Skill。
                available = {entry['id'] for entry in state.get_skill_descriptions()}
                for skill in (self.active_skills & available) - state.active_skill_ids:
                    state.on_skill_read(skill)
            prefix = uuid4().hex

            def emit(event: dict[str, object]) -> None:
                '''记录用量与在途工具，再转发界面事件；示例：emit(event)。'''
                if event['type'] == 'usage':
                    self.usage = event['usage']
                with self._active_lock:
                    if event['type'] == 'tool_start':
                        if cancel_event.is_set():
                            raise _TurnInterrupted()
                        self._pending_tools.add(event['id'])
                    elif event['type'] == 'tool_end':
                        self._pending_tools.discard(event['id'])
                # 外部回调可能同步发起取消，不能持有该回调会再次获取的锁。
                if on_event:
                    on_event({**event, **({'id': f'{prefix}:{event["id"]}'} if 'id' in event else {})})

            loop = AgentLoop(model, system_prompt, adapter, state=state, on_event=emit,
                             select_tools=select_tools,
                             console_output=False, cancel_event=cancel_event,
                             on_tool_results=on_tool_results, context_policy=context_policy)
            loop.managed_run = state.run_id
            loop.context_usage = self.usage
            with self._active_lock:
                self._active = loop
            result = loop.run(prompt, output_path=self.output_path, history=request_history)
            status = 'interrupted' if cancel_event.is_set() else 'completed'
            return result
        except _TurnInterrupted:
            status = 'interrupted'
            return AssistantMessage(finish_reason='interrupted')
        finally:
            with self._active_lock:
                self._active = None
                self._pending_tools.clear()
            try:
                if request_history is not None:
                    self.history.messages.extend(request_history.messages[prior_count:])
                    # 持久化当前激活集合，撤销的 Skill 不能在恢复时被旧并集重新激活。
                    self.active_skills = set(state.active_skill_ids)
                self._settle_tool_results(state)
                try:
                    self._save_checkpoint(status)
                except Exception as exc:
                    raise SessionStateError('会话状态保存失败，已停止续接，请检查日志和磁盘空间。') from exc
            finally:
                try:
                    context_scope.close()
                finally:
                    self._turn_lock.release()
