'''驱动模型流、工具执行与会话记录，具体上下文处理由注入的策略负责。'''
from __future__ import annotations

from ..tools.presentation import describe_tools, PurposeExtension
from ..tools.schema import validation_schema
from ..tools.documentation import PROMPT_MARKER, strict_tool_examples
from ..tools.validation import RUNTIME_FIELDS, validate_call, FormatRecovery, ToolFormatRecoveryExhausted

import json
from collections.abc import Callable, Collection
from contextlib import ExitStack
from time import monotonic, time
from threading import Event, Lock
from dataclasses import asdict

import httpx
import openai

from .. import configuration
from ..log import record, observed

from datetime import datetime
from pathlib import Path

from ..context.history import MessageHistory
from ..context.policy import ContextPolicy
from ..context.messages import (
    AssistantMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from ..model.base import ModelAdapter
from ..model import stream_policy
from ..model.stream_policy import IncompleteModelResponse, StreamRetriesExhausted
from ..model.context_usage import usage_snapshot, ContextWindowFull
from ..tools.adapter import ToolAdapter, WorkerToolState, diagnostic_arguments
from .lifecycle import AgentLifecycle, lifecycle_scope


OUTPUT_DIRECTORY = Path(__file__).resolve().parents[4] / "var" / "sessions"

# 流式读取可安全重试的传输层错误：读超时、连接中断等。
# 流式 HTTP 状态与传输错误共用预算，避免 SDK 和 AgentLoop 叠加重试。
RETRYABLE_STREAM_ERRORS = (
    openai.APITimeoutError,
    openai.APIConnectionError,
    httpx.TimeoutException,
    httpx.TransportError,
    ConnectionError,
    TimeoutError,
)

# 单轮模型流式请求的最大尝试次数（首轮 + 重试）。
MAX_STREAM_ATTEMPTS = stream_policy.MAX_STREAM_ATTEMPTS


def _is_retryable_stream_error(exc: BaseException) -> bool:
    if isinstance(exc, (openai.APIStatusError, httpx.HTTPStatusError)):
        status = exc.status_code if isinstance(exc, openai.APIStatusError) else exc.response.status_code
        return status in {408, 409, 429} or status >= 500
    return isinstance(exc, RETRYABLE_STREAM_ERRORS)


class AgentLoop:
    '''执行模型与工具循环；上下文准备、任务生命周期分别遵守注入接口。

    示例：AgentLoop(model, '系统提示', adapter, context_policy=policy).run('用户消息')。
    直接嵌入时调用方负责进入策略的 turn()；ConversationSession 会自动管理。
    '''
    # 绑定当前工具集合，保存模型、系统提示词和日志输出目录。
    def __init__(
        self,
        model: ModelAdapter,
        system_prompt: str,
        tool_adapter: ToolAdapter,
        output_directory: str | Path = OUTPUT_DIRECTORY,
        *,
        state: WorkerToolState | None = None,
        select_tools: Callable[[int], Collection[str] | None] | None = None,
        on_event: Callable[[dict], None] | None = None,
        console_output: bool = True,
        cancel_event: Event | None = None,
        on_tool_results: Callable[[], list[UserMessage]] | None = None,
        request_allowed: Callable[[], bool] | None = None,
        context_policy: ContextPolicy | None = None,
    ) -> None:
        self.tool_state = (
            tool_adapter.worker_state(state) if isinstance(tool_adapter, ToolAdapter) else tool_adapter
        )
        extensions = getattr(self.tool_state, 'extensions', None)
        if extensions is not None:
            if 'presentation.purpose' not in extensions:
                extensions.add(PurposeExtension())
            extensions.freeze()
        self._extended_tools = extensions is not None
        self.model = (model if getattr(tool_adapter, 'shared', False)
                      else model.bind_tools(describe_tools(self.tool_state.get_tools())))
        self.system_prompt = system_prompt
        self.tool_adapter = tool_adapter
        self.select_tools = select_tools
        self.managed_run: str | None = None
        self.lifecycle = getattr(self.tool_state, "lifecycle", None) or AgentLifecycle(getattr(self.tool_state, "review_locks", None))
        self.output_directory = Path(output_directory)
        self.on_event = on_event
        self.console_output = console_output
        self.cancel_event = cancel_event or Event()
        self.on_tool_results = on_tool_results
        self.request_allowed = request_allowed
        self.context_policy = context_policy
        from ..configuration import env_int, env_delays, env_seconds
        self.max_stream_attempts = env_int("PA_MODEL_STREAM_ATTEMPTS", MAX_STREAM_ATTEMPTS)
        self.stream_retry_delays = env_delays("PA_MODEL_STREAM_RETRY_DELAYS", stream_policy.STREAM_RETRY_DELAYS)
        self.max_retry_after_seconds = env_seconds("PA_MODEL_MAX_RETRY_AFTER_SECONDS", configuration.MAX_RETRY_AFTER_SECONDS, allow_zero=True)
        self.tool_format_retry_limit = env_int("PA_TOOL_FORMAT_RETRY_LIMIT", configuration.TOOL_FORMAT_RETRY_LIMIT)
        self._stream_lock = Lock()
        self._active_stream = None

    def request_cancel(self) -> None:
        '''中断模型流及可取消的工具调用。示例：宿主调用 loop.request_cancel()。'''
        self.cancel_event.set()
        interrupt = getattr(self.tool_state, "interrupt_calls", None)
        if interrupt is not None:
            interrupt()
        with self._stream_lock:
            stream = self._active_stream
        cancel = getattr(stream, "cancel", None)
        if cancel is not None:
            cancel()

    def _is_cancelled(self):
        return self.cancel_event.is_set() or getattr(self.tool_state, "closed", False)

    def _request_is_current(self):
        if self._is_cancelled() or not self.lifecycle.request_allowed():
            return False
        return self.request_allowed is None or self.request_allowed()

    def _completed(self, history):
        content = self.lifecycle.completion_text()
        if content is None:
            return None
        final = AssistantMessage(content=content, finish_reason='stop')
        history.append(final)
        history.append_jsonl(self.output_path, final)
        self._emit('text_delta', id='agent-completed', channel='content', text=content)
        self._emit('text_end', id='agent-completed', channel='content', final=True)
        return final

    def _end_partial_output(self, message, message_id):
        for field, channel in (('reasoning_content', 'reasoning'), ('content', 'content')):
            if getattr(message, field, None):
                self._emit('text_end', id=message_id, channel=channel, interrupted=True)

    def _interrupted(self, history, message=None, message_id=None):
        message = message or AssistantMessage(content="Task cancelled.")
        message.finish_reason = "interrupted"
        self.lifecycle.record_message(message, interrupted=True)
        # Incomplete tool argument fragments must never become executable calls.
        message.tool_calls = []
        record("model.interrupted", component="model", reason="输出中断，保留已经收到的文本，不执行未完成工具调用",
               turn_id=message_id, content_chars=len(message.content or ''), reasoning_chars=len(message.reasoning_content or ''))
        history.append(message)
        history.append_jsonl(self.output_path, message)
        if message_id is not None:
            for field, channel in (("reasoning_content", "reasoning"), ("content", "content")):
                if getattr(message, field, None):
                    self._emit("text_end", id=message_id, channel=channel, interrupted=True)
        self.lifecycle.after_interruption(history, self.output_path)
        return message

    def _emit(self, kind: str, **payload) -> None:
        if self.on_event is not None:
            self.on_event({"type": kind, **payload})

    def _print(self, *args, **kwargs) -> None:
        if self.console_output:
            print(*args, **kwargs)

    # 消费完整模型流后执行工具，持续循环至助手正常结束，并逐条保存历史。
    @lifecycle_scope
    @observed("agent", "agent.run")
    def run(
        self,
        user_prompt: str | UserMessage,
        *,
        output_path: str | Path | None = None,
        history: MessageHistory | None = None,
    ) -> AssistantMessage:
        # 可信运行管理模块可指定私有上下文 JSONL 路径。
        # 未传入路径时，保持原有按时间戳在 output_directory 下生成日志的行为。
        timestamp = datetime.now().strftime(
            "%Y%m%d_%H%M%S_%f"
        )
        self.output_path = (
            Path(output_path) if output_path is not None else
            self.output_directory / f"{timestamp}.jsonl"
        )

        # Trusted host state; never a model-controlled browser argument.
        self.tool_state.context_directory = self.output_path.resolve().parent
        self.tool_state.image_inputs_enabled = bool(getattr(self.model, "include_screenshots", False))
        bind_screenshots = getattr(self.model, "bind_screenshot_directory", None)
        if bind_screenshots is not None:
            bind_screenshots(self.tool_state.context_directory / "screenshots")
        sandbox = getattr(self.tool_state, 'sandbox_tools', None)
        bind_reader = getattr(self.model, 'bind_screenshot_reader', None)
        if bind_reader is not None:
            bind_reader(sandbox.read_screenshot if sandbox is not None else None)

        bind_attachments = getattr(self.model, 'bind_attachment_directory', None)
        if bind_attachments is not None:
            bind_attachments(self.tool_state.context_directory / 'attachments')

        # Session ownership belongs to the caller; this loop only consumes messages.
        history = history if history is not None else MessageHistory()
        initial_messages = ([] if len(history) else [SystemMessage(self.system_prompt)]) + [user_prompt if isinstance(user_prompt, UserMessage) else UserMessage(user_prompt)]

        record("agent.input", component="agent", reason="开始本次 Agent 循环，原始输入保存在会话记录",
               message_count=len(initial_messages))
        for message in initial_messages:
            history.append(message)
            history.append_jsonl(
                self.output_path,
                message,
            )

        step = 0
        last_tool_presentation = None
        format_recovery = FormatRecovery(limit=self.tool_format_retry_limit)
        while True:
            final = self._completed(history)
            if final is not None:
                return final
            if not self._request_is_current():
                return self._interrupted(history)
            if self._is_cancelled():
                return self._interrupted(history)
            if configuration.MAX_MODEL_STEPS is not None and step >= configuration.MAX_MODEL_STEPS:
                raise RuntimeError(f"已达到本次运行的模型轮数上限（{step} 轮）")
            step += 1
            message_id = f"turn-{step}"
            # 上一轮读取 Skill 后可能激活新工具，因此每轮重新绑定工具列表。
            if isinstance(self.tool_adapter, ToolAdapter):
                selection = self.select_tools(step) if self.select_tools else None
                tool_snapshot = self.tool_adapter.snapshot(state=self.tool_state, selection=selection)
            else:
                tool_snapshot = self.tool_adapter.snapshot() if hasattr(self.tool_adapter, 'snapshot') else None
            presented_tools = describe_tools(tool_snapshot.functions if tool_snapshot else self.tool_state.get_tools())
            bind_snapshot = getattr(self.model, 'bind_snapshot', None)
            if isinstance(self.tool_adapter, ToolAdapter) and bind_snapshot is not None:
                bind_snapshot(tool_snapshot.model_tools())
            else:
                self.model.bind_tools(presented_tools)
            call_schemas = (tool_snapshot.schemas() if isinstance(self.tool_adapter, ToolAdapter)
                            else {tool.__name__: validation_schema(tool) for tool in presented_tools})
            self.lifecycle.before_request(history, self.output_path, self.model)
            strict = bool(getattr(self.model, 'strict_tools', False))
            if tool_snapshot is not None:
                instructions = tool_snapshot.instructions(strict=strict)
                # 只更新本轮请求视图；每次从基础提示重新组装，不累积旧插件说明。
                for message in history:
                    if isinstance(message, SystemMessage):
                        message.content = message.content.split(PROMPT_MARKER, 1)[0] + PROMPT_MARKER + instructions
                        break
                schemas = (self.model.tool_schemas() if hasattr(self.model, 'tool_schemas')
                           else [spec.model_schema() for spec in tool_snapshot.specs])
                presentation = {'instructions': instructions, 'tools': schemas}
                if presentation != last_tool_presentation:
                    # 私有会话记录保留真正发布的说明与 Schema，便于定位模型调用差异。
                    presentation_path = self.output_path.with_name('tool-presentations-' + self.output_path.name)
                    with presentation_path.open('a', encoding='utf-8') as output:
                        output.write(json.dumps({'at': time(), 'step': message_id, **presentation}, ensure_ascii=False) + '\n')
                    last_tool_presentation = presentation
            context_policy = self.context_policy
            self.model.on_request_accepted = (
                (lambda request: context_policy.remember_request(self.model, request, history))
                if context_policy is not None else None)
            previous_usage = getattr(self, 'context_usage', None)
            model_history = history
            if context_policy is not None:
                try:
                    model_history = context_policy.prepare(
                        history, model=self.model, previous_usage=previous_usage,
                        cancelled=self._is_cancelled,
                    )
                except InterruptedError:
                    return self._interrupted(history)
                if self._is_cancelled():
                    return self._interrupted(history)
            record("model.request", component="model", reason="发起本轮模型流式请求",
                   turn_id=message_id, model=getattr(self.model, "model", type(self.model).__name__),
                   message_count=len(model_history), tool_count=len(self.tool_state.get_tools()))
            if context_policy is None and previous_usage and previous_usage.get('model') == getattr(self.model, 'model', None) and previous_usage.get('status') == 'full':
                raise ContextWindowFull('上下文已达到模型上限，请新建会话，旧记录会保留。')
            stream_attempt = 0
            status_id = f'model-{timestamp}-{step}'
            context_recovery_attempted = False
            pending_user_ids: set[int] = set()
            while True:
                if not self._request_is_current():
                    return self._completed(history) or self._interrupted(history)
                stream_attempt += 1
                message_id = f'turn-{step}' + (f'-retry-{stream_attempt}' if stream_attempt > 1 else '')
                assistant_message = AssistantMessage()
                pending_calls: dict[int, dict[str, str]] = {}
                announced_edits = set()
                output_kind = None
                stream = None
                retry_stream = False
                received_progress = False
                retry_delay = self.stream_retry_delays[min(stream_attempt - 1, len(self.stream_retry_delays) - 1)]
                delivery_scope = ExitStack()
                try:
                    self.model.diagnostic_turn_id = message_id
                    self.model.diagnostic_stream_attempt = stream_attempt
                    request_view = model_history
                    if sandbox is not None:
                        # 压缩和重试均可改变实际请求，逐次核对最终发送的工具页与运行时通知。
                        from ..sandbox_notifications import receipt_scope
                        pending_user_ids = {row['id'] for row in sandbox.ledger.user_messages()}
                        request_view = delivery_scope.enter_context(receipt_scope(
                            sandbox, self.model, model_history, history, self.output_path,
                        ))
                        if not self._request_is_current():
                            return self._interrupted(history)
                    stream = self.model.stream(request_view)
                    with self._stream_lock:
                        self._active_stream = stream
                    if self._is_cancelled():
                        self.request_cancel()
                    else:
                        self._emit('model_status', id=status_id, status='waiting',
                                   attempt=stream_attempt, max_attempts=self.max_stream_attempts,
                                   timeout_seconds=getattr(stream, '_first_timeout', None),
                                   started_at=int(time() * 1000))
                    for chunk in stream:
                        if self._is_cancelled():
                            break
                        # 统一流携带不透明重放元数据；协议细节仍由模型适配器管理。
                        provider_data = getattr(chunk, 'provider_data', None)
                        if provider_data is not None:
                            assistant_message.provider_data = provider_data
                        if not received_progress and stream_policy.stream_progress(chunk)[0]:
                            received_progress = True
                            self._emit('model_status', id=status_id, status='receiving',
                                       attempt=stream_attempt, max_attempts=self.max_stream_attempts)
                        usage = usage_snapshot(
                            getattr(self.model, 'model', ''), getattr(chunk, 'usage', None),
                            context_window=getattr(self.model, 'context_window', None),
                        )
                        if usage is not None:
                            self.context_usage = usage
                            self._emit('usage', usage=usage)
                        if not chunk.choices:
                            continue
                        choice = chunk.choices[0]
                        delta = choice.delta
                        for field, heading in (
                            ("reasoning_content", "ASSISTANT · REASONING"),
                            ("content", "ASSISTANT · CONTENT"),
                        ):
                            text = getattr(delta, field, None)
                            if text:
                                if output_kind != field:
                                    if output_kind is not None:
                                        self._print()
                                    self._print(f"[{heading}]", flush=True)
                                    output_kind = field
                                self._print(text, end="", flush=True)
                                self._emit("text_delta", id=message_id,
                                           channel="reasoning" if field == "reasoning_content" else "content",
                                           text=text)
                                setattr(
                                    assistant_message, field,
                                    (getattr(assistant_message, field) or "") + text,
                                )
                        for fragment in getattr(delta, "tool_calls", None) or []:
                            # 同一调用的参数可能跨多个片段；先按 index 归并，整轮结束后才解析。
                            call = pending_calls.setdefault(
                                fragment.index,
                                {"id": "", "name": "", "arguments": ""},
                            )
                            if fragment.id:
                                call["id"] = fragment.id
                            function = fragment.function
                            if function is not None:
                                if function.name:
                                    call["name"] = function.name
                                if function.arguments:
                                    call["arguments"] += function.arguments
                            if call['name'] == 'apply_patch' and call['id'] and call['id'] not in announced_edits:
                                announced_edits.add(call['id'])
                                self._emit('tool_preparing', id=call['id'], name='apply_patch')
                        if choice.finish_reason is not None:
                            assistant_message.finish_reason = choice.finish_reason
                    if not self._is_cancelled():
                        expected_finish = 'tool_calls' if pending_calls else 'stop'
                        if assistant_message.finish_reason != expected_finish:
                            record('model.response.invalid_finish', component='model', level='ERROR',
                                   reason='模型响应不完整，拒绝执行未完成工具调用', expected=expected_finish,
                                   received=assistant_message.finish_reason, turn_id=message_id,
                                   content_chars=len(assistant_message.content or ''), pending_call_count=len(pending_calls))
                            raise IncompleteModelResponse(assistant_message.finish_reason)
                except Exception as exc:
                    record("model.stream.exception", component="model", level="WARNING" if self._is_cancelled() else "ERROR",
                           reason="取消期间流读取抛出异常" if self._is_cancelled() else "模型流读取抛出异常",
                           exception=exc, turn_id=message_id,
                           model_request_id=getattr(self.model, "last_request_id", None),
                           content_chars=len(assistant_message.content or ''), pending_call_count=len(pending_calls))
                    if not self._request_is_current():
                        self._emit('model_status', id=status_id, status='cancelled')
                        return self._completed(history) or self._interrupted(history, assistant_message, message_id)
                    if not self._is_cancelled():
                        partial = bool(assistant_message.content or assistant_message.reasoning_content or pending_calls)
                        expected_finish = 'tool_calls' if pending_calls else 'stop'
                        retryable = (_is_retryable_stream_error(exc) or
                                     isinstance(exc, IncompleteModelResponse) and exc.finish_reason in {None, 'insufficient_system_resource'})
                        if _is_retryable_stream_error(exc) and assistant_message.finish_reason == expected_finish:
                            # Generation already ended; loss of the usage/DONE trailer
                            # is not a reason to regenerate or replay tool calls.
                            pass
                        elif (not partial and context_policy is not None and not context_recovery_attempted
                              and stream_attempt < self.max_stream_attempts and context_policy.can_recover(exc)):
                            context_recovery_attempted = True
                            try:
                                model_history = context_policy.prepare(
                                    history, model=self.model, cancelled=self._is_cancelled, force=True,
                                )
                            except InterruptedError:
                                return self._interrupted(history)
                            record("model.context_compressed_retry", component="model",
                                   reason="供应商拒绝超限上下文，压缩历史后重试一次",
                                   message_count=len(model_history))
                            retry_stream = True
                        elif retryable and stream_attempt < self.max_stream_attempts:
                            headers = getattr(getattr(exc, 'response', None), 'headers', {})
                            try:
                                retry_after = float(headers.get('retry-after', '0'))
                            except (TypeError, ValueError):
                                retry_after = 0
                            if 0 < retry_after <= self.max_retry_after_seconds:
                                retry_delay = max(retry_delay, retry_after)
                            record("model.stream.retry", component="model", level="WARNING",
                                   reason="模型流中断；关闭旧流后使用本轮原始上下文重试，不执行部分工具调用",
                                   exception=exc, turn_id=message_id, attempt=stream_attempt,
                                   max_attempts=self.max_stream_attempts)
                            self._end_partial_output(assistant_message, message_id)
                            self._emit('model_status', id=status_id, status='retrying',
                                       attempt=stream_attempt, max_attempts=self.max_stream_attempts,
                                       reason='timeout' if isinstance(exc, (TimeoutError, httpx.TimeoutException, openai.APITimeoutError)) else 'connection',
                                       phase=getattr(exc, 'phase', None),
                                       timeout_seconds=getattr(exc, 'seconds', None),
                                       retry_delay=retry_delay, started_at=int(time() * 1000))
                            retry_stream = True
                        else:
                            if partial:
                                self._interrupted(history, assistant_message, message_id)
                            if retryable:
                                self._emit('model_status', id=status_id, status='failed',
                                           attempt=stream_attempt, max_attempts=self.max_stream_attempts,
                                           reason='timeout' if isinstance(exc, (TimeoutError, httpx.TimeoutException, openai.APITimeoutError)) else 'connection')
                                raise StreamRetriesExhausted(f'Model stream failed after {stream_attempt} attempts') from exc
                            self._emit('model_status', id=status_id, status='failed',
                                       attempt=stream_attempt, max_attempts=self.max_stream_attempts, reason='request')
                            raise
                finally:
                    delivery_scope.close()
                    with self._stream_lock:
                        self._active_stream = None
                    try:
                        close = getattr(stream, "close", None)
                        if close is not None:
                            close()
                    finally:
                        if self._is_cancelled():
                            self._emit('model_status', id=status_id, status='cancelled')
                        if output_kind is not None:
                            self._print(flush=True)
                if not retry_stream:
                    break
                # close() above must finish before another HTTP request can start.
                # Cancellation and node/reviewer ownership are checked again after backoff.
                if self.cancel_event.wait(retry_delay):
                    self._emit('model_status', id=status_id, status='cancelled')
                    return self._completed(history) or self._interrupted(history)

            if not self._request_is_current():
                return self._completed(history) or self._interrupted(history, assistant_message, message_id)

            ids: set[str] = set()
            for index in sorted(pending_calls):
                call = pending_calls[index]
                if not call["id"].strip() or not call["name"].strip() or call["id"] in ids:
                    raise ValueError("Tool calls require unique IDs and non-empty names")
                ids.add(call["id"])
                assistant_message.tool_calls.append(ToolCall(
                    id=call["id"],
                    name=call["name"],
                    arguments=self.model._parse_tool_arguments(call["arguments"]),
                ))
            if assistant_message.tool_calls:
                self._print("[ASSISTANT · TOOL CALLS]", flush=True)
                self._print(json.dumps(
                    [
                        {"id": call.id, "name": call.name, "arguments": diagnostic_arguments(call)}
                        for call in assistant_message.tool_calls
                    ],
                    ensure_ascii=False,
                    indent=2,
                ), flush=True)
            record("model.message", component="model", reason="本轮模型响应已完整接收并通过校验",
                   turn_id=message_id, model_request_id=getattr(self.model, "last_request_id", None),
                   content_chars=len(assistant_message.content or ''), reasoning_chars=len(assistant_message.reasoning_content or ''),
                   tool_call_ids=[call.id for call in assistant_message.tool_calls], finish_reason=assistant_message.finish_reason)
            self.lifecycle.record_message(assistant_message)
            history.append(assistant_message)
            history.append_jsonl(
                self.output_path,
                assistant_message,
            )

            for field, channel in (("reasoning_content", "reasoning"), ("content", "content")):
                if getattr(assistant_message, field, None):
                    self._emit("text_end", id=message_id, channel=channel,
                               final=channel == 'content' and not assistant_message.has_tool_calls)
            if not assistant_message.has_tool_calls:
                if (sandbox is not None and not self._is_cancelled()
                        and any(row['id'] not in pending_user_ids for row in sandbox.ledger.user_messages())):
                    # 已被宿主接收的用户插话可在完整回复边界开启下一步，保持本次提示的来源与顺序。
                    # 已尝试送出的消息回执丢失时保留待核实状态，避免重试同一请求形成空转。
                    continue
                if context_policy is not None:
                    try:
                        context_policy.prepare(
                            history, model=self.model,
                            previous_usage=getattr(self, 'context_usage', None),
                            cancelled=self._is_cancelled,
                        )
                    except InterruptedError:
                        pass  # The completed reply is already journaled; no new summary was committed.
                return assistant_message

            if self._is_cancelled():
                return self._interrupted(history)
            started = monotonic()
            executable_calls = []
            rejected = {}
            for raw_call in assistant_message.tool_calls:
                # Keep the provider reply intact in history. Only the execution
                # view removes optional nulls / decodes declared JSON fields.
                normalize = getattr(self.model, 'normalize_tool_arguments', None)
                call = (ToolCall(raw_call.id, raw_call.name, normalize(raw_call.name, raw_call.arguments))
                        if normalize else raw_call)
                failure = validate_call(
                    call, call_schemas.get(call.name),
                    reserved=RUNTIME_FIELDS if getattr(self.tool_adapter, 'shared', False) else (),
                )
                purpose = None
                if isinstance(call.arguments, dict):
                    value = call.arguments.get('purpose')
                    purpose = value.strip() if isinstance(value, str) and value.strip() else None
                if failure is not None:
                    rejected[call.id] = ToolMessage(call.id, failure)
                    record('tool.rejected', component='tool', level='ERROR', reason=failure['error']['message'],
                           stage='schema_validation', turn_id=message_id,
                           model_request_id=getattr(self.model, 'last_request_id', None),
                           code=failure['error']['code'], issues=failure['error']['issues'],
                           tool_call_id=call.id, name=call.name, arguments=diagnostic_arguments(call))
                else:
                    executable_calls.append(ToolCall(
                        id=call.id, name=call.name,
                        arguments=call.arguments if self._extended_tools else
                            {key: value for key, value in call.arguments.items() if key != 'purpose'},
                    ))
                self._emit("tool_start", id=call.id, name=call.name,
                           arguments=diagnostic_arguments(call), purpose=purpose)
            exhausted = format_recovery.observe(assistant_message.tool_calls, rejected)
            if rejected:
                record('tool.format_recovery', component='tool', level='WARNING',
                       reason='格式错误已返回字段路径，等待模型纠正；达到上限后停止本次运行',
                       turn_id=message_id, counts=dict(format_recovery.counts),
                       limit=format_recovery.limit, exhausted=exhausted,
                       tool_call_ids=list(rejected))
            execution_options = {'snapshot': tool_snapshot} if tool_snapshot is not None else {}
            # Skill 正文随工具结果交付，示例使用发起这批调用的模型格式。
            token = strict_tool_examples.set(strict)
            try:
                if executable_calls and isinstance(self.tool_adapter, ToolAdapter):
                    with self.tool_adapter.before_tool_batch(
                        executable_calls, state=self.tool_state, snapshot=tool_snapshot,
                        cancelled=self._is_cancelled,
                    ) as dispatch:
                        executed = dispatch()
                else:
                    executed = (
                        self.tool_adapter.execute_tool_calls(executable_calls, **execution_options)
                        if executable_calls else []
                    )
            finally:
                strict_tool_examples.reset(token)
            results_by_id = {message.tool_call_id: message for message in executed}
            results_by_id.update(rejected)
            tool_messages = [results_by_id[call.id] for call in assistant_message.tool_calls]
            after_batch = getattr(self.lifecycle, 'after_tool_batch', None)
            if after_batch is None:
                after_batch = self.lifecycle.decorate_results
            after_batch(tool_messages)
            for tool_message in tool_messages:
                changes = tool_message.content.pop('file_changes', None) if isinstance(tool_message.content, dict) else None
                self._emit("tool_end", id=tool_message.tool_call_id,
                           output=tool_message.content, elapsed=round(monotonic() - started, 2), **({"changes": changes} if changes is not None else {}))
                history.append(tool_message)
                history.append_jsonl(
                    self.output_path,
                    tool_message,
                )
            if sandbox is not None:
                sandbox.ledger.finish_batch([message.tool_call_id for message in tool_messages])
            if exhausted:
                message = ('工具参数格式连续错误，已停止本次运行以避免重复调用：' + '、'.join(exhausted)
                           + f'（连续 {format_recovery.limit} 轮）。工具结果和错误路径已保留，可修正后继续。')
                record('tool.format_recovery.exhausted', component='tool', level='ERROR',
                       reason=message, turn_id=message_id, tools=exhausted,
                       counts=dict(format_recovery.counts), limit=format_recovery.limit)
                raise ToolFormatRecoveryExhausted(message)
            # Deliver host-queued user guidance only after the complete tool batch
            # is journaled. Never cancel an in-flight model stream for guidance.
            if self.on_tool_results is not None and not self._is_cancelled():
                for message in self.on_tool_results():
                    history.append(message)
                    history.append_jsonl(self.output_path, message)
            if context_policy is not None:
                try:
                    context_policy.prepare(
                        history, model=self.model,
                        previous_usage=getattr(self, 'context_usage', None),
                        cancelled=self._is_cancelled,
                    )
                except InterruptedError:
                    return self._interrupted(history)
