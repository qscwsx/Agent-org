'''恢复会话消息和宿主能力标记，不重放未完成的工具调用。'''
import json
from pathlib import Path

from .messages import AssistantMessage, SystemMessage, ToolCall, ToolMessage, UserMessage


def decode_message(row):
    data = dict(row)
    role = data.pop('role')
    if role == 'assistant':
        data['tool_calls'] = [ToolCall(**call) for call in data.get('tool_calls', [])]
        return AssistantMessage(**data)
    if role == 'tool' and data.get('tool_capabilities') is not None:
        capabilities = data['tool_capabilities']
        if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
            raise ValueError('invalid tool capabilities in saved message')
        data['tool_capabilities'] = tuple(capabilities)
    classes = {'system': SystemMessage, 'user': UserMessage, 'tool': ToolMessage}
    return classes[role](**data)


def load_records(path: Path):
    checkpoint = path.with_suffix('.checkpoint.json')
    saved = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.exists() else {}
    if saved and saved.get('version') != 1:
        raise ValueError('unsupported conversation checkpoint')
    journal = []
    raw = b''
    if path.exists():
        # Refuse damaged data rather than silently discard or overwrite history.
        raw = path.read_bytes()
        # JSONL records are delimited by LF only. Unicode NEL/LS/PS may occur
        # unescaped inside valid JSON strings and must not split a record.
        journal = [json.loads(line) for line in raw.decode('utf-8').split('\n') if line.strip()]
    rows = saved.get('messages', [])
    # A crash can leave complete tool messages newer than the last turn checkpoint.
    offset = saved.get('journal_bytes')
    if type(offset) is int:
        if offset < 0 or offset > len(raw) or (offset and raw[offset - 1:offset] != b'\n'):
            raise ValueError('checkpoint journal offset is invalid')
        rows = rows + [json.loads(line) for line in raw[offset:].decode('utf-8').split('\n') if line.strip()]
    elif len(journal) > len(rows):
        rows = journal
    return [decode_message(row) for row in rows], saved
