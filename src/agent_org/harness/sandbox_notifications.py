'''在真实模型请求前投递用户插话、原工具回执和仍有效的作业提醒，按回执去重。'''
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from agent_org.sandbox.contracts import SandboxError

from . import configuration
from .context.history import MessageHistory
from .context.messages import ToolMessage, UserMessage
from .sandbox_delivery import original_result, quiet_generation, result_digest, result_pages

if TYPE_CHECKING:
    from .model.base import ModelAdapter
    from .sandbox_tools import SandboxTools


@dataclass
class _Notice:
    '''拟加入本次请求的独立消息。示例：_Notice(text, page) 保存可结算的实际输出页。'''

    content: str
    page: dict[str, object]
    resume: tuple[str, str] | None = None
    user_id: int | None = None


_MISSING = object()


def _delivered(value: object, digest: str) -> object:
    """按业务摘要匹配原值或协议封装后的文本，区分合法空值与未送达。"""
    if result_digest(value) == digest:
        return value
    if isinstance(value, list):
        value = ''.join(part['text'] for part in value
                        if isinstance(part, dict) and isinstance(part.get('text'), str))
        if result_digest(value) == digest:
            return value
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return _MISSING
        if result_digest(value) == digest:
            return value
    return _MISSING


def _briefs(
    bound: SandboxTools, batch: int, shown: list[dict[str, object]], allow_control: bool,
) -> list[_Notice]:
    '''按当前权威快照选出未送达或已到重复间隔的事件。示例：第 4 轮可再提醒第 1 轮的交互。'''
    notices: list[_Notice] = []
    if not allow_control:
        return notices
    seen_prompts = {page.get('interaction_id') for page in shown
                    if page.get('interaction_required') and isinstance(page.get('prompt'), str)}
    seen_quiet = {(page.get('job_id'), quiet_generation(page)) for page in shown}
    candidates = set(bound.candidate_jobs())
    former: dict[int, list[dict[str, object]]] = {}
    for page in shown:
        number = page.get('job_id')
        if type(number) is int and (quiet_generation(page) is not None or page.get('interaction_required')):
            former.setdefault(number, []).append(page)
            candidates.add(bound.ledger.resolve('job', number)['internal'])
    for internal in sorted(candidates):
        try:
            raw = bound.session.get_status(internal)
        except (SandboxError, LookupError):
            continue
        if raw.get('success') is False:
            continue
        page = bound.project(raw)
        job = page['job_id']
        interaction = page.get('interaction_id')
        quiet = quiet_generation(page)
        expired = any(
            (quiet_generation(old) is not None and quiet_generation(old) != quiet)
            or (old.get('interaction_required') and (
                not page.get('interaction_required') or old.get('interaction_id') != interaction
            )) for old in former.get(job, [])
        )
        if (interaction is not None and page.get('interaction_required') and
                isinstance(page.get('prompt'), str)):
            if interaction in seen_prompts:
                continue
            last = bound.ledger.resolve('interaction', interaction)['last_round']
            if last is not None and batch - last < configuration.INTERACTION_REMINDER_INTERVAL_ROUNDS:
                continue
            kind = '待答交互'
        elif quiet is not None:
            if ((job, quiet) in seen_quiet or quiet <= bound.ledger.resolve('job', job)['quiet']):
                continue
            kind = '无新增输出'
        elif expired:
            # 原工具回执保留其观测时刻。实际投递前发生了新输出或退出时，同时给出最新事实。
            kind = '状态已更新'
        else:
            continue
        # 通知只携带决策所需事实。未附上的 stdout/stderr 不得推进输出游标。
        fields = {
            'job_id', 'status', 'interaction_id', 'interaction_required', 'prompt', 'choices',
            'output_generation', 'last_no_change_notified_generation', 'no_change_timeout_seconds',
            'seconds_since_last_output', 'last_output_at', 'source', 'detected_at',
        }
        notice = {key: value for key, value in page.items() if key in fields}
        text = (f'【宿主作业通知 · {kind} · 工具批次 {batch}】下列提示与输出来自作业。\n'
                + json.dumps(notice, ensure_ascii=False))
        notices.append(_Notice(text, notice))
    return notices


def _resume_notices(bound: SandboxTools, allow_control: bool) -> list[_Notice]:
    '''将原工具回执排在本次用户提示后。示例：旧绑定只按历史展示，不查询或操作旧作业。'''
    notices: list[_Notice] = []
    for row in bound.ledger.pending(resume=True):
        original = json.loads(row['result'])
        if result_digest(original) != row['business_digest']:
            continue
        info: dict[str, object] = {
            '工具': row['tool'], '原调用返回时刻': row['observed'], '原调用结果': original,
        }
        page: dict[str, object] = {}
        if not original_result(row):
            # 加工后的业务结果可能恰好含 job_id，不能据此补查或投递任何作业内容。
            notices.append(_Notice(
                '【宿主附加的原工具结果】\n' + json.dumps(info, ensure_ascii=False),
                page, resume=(row['session'], row['call']),
            ))
            continue
        if row['session'] != bound.session.session_id or not row['live']:
            info['绑定'] = '旧绑定历史' if row['session'] != bound.session.session_id else '重启前作业历史'
            known: list[dict[str, object]] = []
            for previous in result_pages(original):
                short_id = previous['job_id']
                internal = bound.ledger.historical_job(row['session'], short_id)
                facts = bound.session.historical_status(row['session'], internal) if internal else None
                if facts is not None:
                    # 已核实终态继续显示原编号。不能将旧对象分配为新代的可操作引用。
                    known.append({**facts, 'job_id': short_id})
            if known:
                info['已核实的历史状态'] = known
        elif allow_control:
            current: list[dict[str, object]] = []
            for previous in result_pages(original):
                try:
                    job = bound.ledger.resolve('job', previous['job_id'])
                    current.append(bound.project(bound.session.get_status(job['internal'])))
                except (SandboxError, LookupError):
                    current.append({'job_id': previous['job_id'], 'status': 'state_unknown'})
            info['当前状态'] = current
            page = {'jobs': [*result_pages(original), *current]}
        else:
            page = original
        text = '【宿主附加的原工具结果】\n' + json.dumps(info, ensure_ascii=False)
        notices.append(_Notice(text, page, resume=(row['session'], row['call'])))
    return notices


def request_view(
    bound: SandboxTools, model_history: MessageHistory, audit: MessageHistory, path: Path,
) -> tuple[MessageHistory, Callable[[Mapping[str, object]], None]]:
    '''在上下文整理后生成请求视图和对应送达回调。示例：view, accept = request_view(...)。'''
    batch = bound.ledger.round()
    pending = {row['call']: row for row in bound.ledger.pending()}
    # 仅本次请求真实保留的工具页可以抑制同批后台提醒，压缩后的旧回执不足以证明送达。
    shown: list[dict[str, object]] = []
    for message in model_history:
        if not isinstance(message, ToolMessage) or message.tool_call_id not in pending:
            continue
        row = pending[message.tool_call_id]
        if not row['live'] or not original_result(row):
            continue
        value = _delivered(message.content, row['business_digest'])
        if isinstance(value, dict):
            shown.extend(result_pages(value))
    notices = [_Notice(row['content'], {}, user_id=row['id']) for row in bound.ledger.user_messages()]
    allow_control = bound.description()['operations'].get('command.control') == 'allow'
    resumes = _resume_notices(bound, allow_control)
    for notice in resumes:
        shown.extend(result_pages(notice.page))
    notices.extend(resumes)
    notices.extend(_briefs(bound, batch, shown, allow_control))
    prior_texts = Counter(message.content for message in model_history if isinstance(message, UserMessage))
    acknowledged: set[int] = set()
    ack_lock = Lock()
    view = MessageHistory([*model_history, *(UserMessage(notice.content) for notice in notices)])

    def accepted(receipt: Mapping[str, object]) -> None:
        '''只确认协议端实际送出的工具 JSON 和用户文本。示例：SDK 响应建立后调用 accepted。'''
        text_parts: list[str] = []
        for message in receipt.get('messages', []):
            role = message.get('role')
            content = message.get('content')
            if role == 'tool':
                call = message.get('tool_call_id')
                if call in pending and 'content' in message:
                    value = _delivered(content, pending[call]['business_digest'])
                    if value is not _MISSING:
                        bound.confirm_result(call, value)
            elif role == 'user':
                if isinstance(content, str):
                    text_parts.append(content)
                elif isinstance(content, list):
                    text_parts.extend(part['text'] for part in content
                                      if isinstance(part, dict) and isinstance(part.get('text'), str))
        # 历史中可能已有完全相同的用户文字，只确认本次新增的次数。
        delivered = Counter(text_parts) - prior_texts
        with ack_lock:
            for index, notice in enumerate(notices):
                if delivered[notice.content] < 1:
                    continue
                delivered[notice.content] -= 1
                if index in acknowledged:
                    continue
                message = UserMessage(notice.content)
                # 用户消息与附加段均按真实顺序记入原始历史，原生 tool 结果仍只有一份。
                audit.append_jsonl(path, message)
                audit.append(message)
                if notice.user_id is not None:
                    bound.ledger.user_received(notice.user_id)
                else:
                    bound.ledger.received(notice.page, batch, resumed=notice.resume)
                acknowledged.add(index)
    return view, accepted


@contextmanager
def receipt_scope(
    bound: SandboxTools, model: ModelAdapter, model_history: MessageHistory,
    audit: MessageHistory, path: Path,
) -> Iterator[MessageHistory]:
    '''为单次流尝试绑定真实回执，结束后归还原回调。示例：with receipt_scope(...) as view: ...。'''
    view, accept = request_view(bound, model_history, audit, path)
    previous = getattr(model, 'on_request_sent', None)

    def received(body: Mapping[str, object]) -> None:
        '''同时通知原投递服务与沙箱。示例：模型确认已发送包含本页的请求时调用。'''
        if previous is not None:
            previous(body)
        if getattr(model, 'diagnostic_purpose', 'conversation') == 'conversation':
            accept(body)

    model.on_request_sent = received
    try:
        yield view
    finally:
        model.on_request_sent = previous
