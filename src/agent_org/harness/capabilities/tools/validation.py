'''在执行前验证模型参数，并返回字段路径和修正提示。'''
from collections import defaultdict
from collections.abc import Collection, Sequence
from copy import deepcopy
import json

from jsonschema import Draft7Validator, validators

from ...context.messages import ToolCall
from ...configuration import TOOL_FORMAT_RETRY_LIMIT

# Execution services require actual integers, not integral JSON floats or booleans.
ArgumentValidator = validators.extend(Draft7Validator, type_checker=Draft7Validator.TYPE_CHECKER.redefine(
    'integer', lambda checker, value: type(value) is int,
))


class ToolFormatRecoveryExhausted(RuntimeError):
    pass


def _invalid_arguments(args):
    """Diagnose preserved raw JSON without repairing, executing or echoing it."""
    if isinstance(args, str):
        try:
            json.loads(args)
        except json.JSONDecodeError as exc:
            issue = {'path': '$', 'rule': 'json_syntax', 'reason': exc.msg,
                     'line': exc.lineno, 'column': exc.colno, 'position': exc.pos}
            hint = '请检查双引号、逗号和括号是否完整，并重新提交合法 JSON 对象。'
            if exc.msg.startswith('Invalid \\escape'):
                hint = (r'JSON 字符串包含非法反斜杠转义；Shell/正则中的 \.、\d、\s 等'
                        r'不能直接写入 JSON，反斜杠必须写成 \\。'
                        r'例如正则 V[0-9]\.[0-9] 在 JSON 字符串中应写成 V[0-9]\\.[0-9]。'
                        '只修正 JSON 转义，保持命令原意；也可用 JSON 序列化器生成参数。')
            elif exc.msg.startswith('Invalid control character'):
                hint = (r'JSON 字符串中不能直接包含换行、制表符等控制字符；请使用 \n、\t 等 JSON 转义。')
            elif exc.msg.startswith('Invalid \\u'):
                hint = r'JSON Unicode 转义必须是 \u 后接四位十六进制数字；字面反斜杠请写成 \\。'
            return _error('INVALID_TOOL_ARGUMENTS',
                          f'工具未执行：参数 JSON 解析失败，第 {exc.lineno} 行、第 {exc.colno} 列'
                          f'（字符偏移 {exc.pos}，从 0 开始）：{exc.msg}。{hint}', [issue])
        except (ValueError, RecursionError):
            # Keep decoder limits and other rejected values on the rejection path.
            pass
    return _error('INVALID_TOOL_ARGUMENTS', '工具未执行：参数必须是有效的 JSON 对象；请修正 JSON 后重新调用。',
                  [{'path': '$', 'rule': 'type', 'expected': 'object'}])


RUNTIME_FIELDS = frozenset({'auth', 'worker_id', 'conversation_id', 'run_id', 'batch_id', 'snapshot'})


def copy_calls(calls: Sequence[ToolCall]) -> tuple[ToolCall, ...]:
    """固定一批调用及其关联号，在任何准备或执行前拒绝空号和重复号。"""
    result = tuple(deepcopy(call) for call in calls)
    ids: set[str] = set()
    for call in result:
        if not isinstance(call, ToolCall) or not isinstance(call.id, str) or not call.id.strip():
            raise ValueError('Each tool call must have a non-empty ID')
        if call.id in ids:
            raise ValueError('Duplicate tool call ID: ' + call.id)
        ids.add(call.id)
    return result


def validate_call(
    call: ToolCall, schema: dict | None = None, *, require_purpose: bool = True,
    reserved: Collection[str] = (),
) -> dict | None:
    """按步骤快照验证业务字段。例如验证成功返回 None，拒绝时返回结构化错误。"""
    args = call.arguments
    if not isinstance(args, dict):
        return _invalid_arguments(args)
    internal = sorted(set(reserved).intersection(args))
    if internal:
        return _error('INVALID_TOOL_ARGUMENTS', '工具未执行：这些字段由宿主提供。',
                      [{'path': '$.' + key, 'rule': 'reserved'} for key in internal])
    if (schema is not None and 'arguments' in args
            and 'arguments' not in schema.get('properties', {})):
        return _error('TOOL_ARGUMENT_NESTING',
                      '工具未执行：已改为扁平参数。请移除内层 arguments 包装，将 operation、command、'
                      'query 等本次 Schema 声明的字段直接放入 function.arguments 编码的同一个 JSON 对象。'
                      '字段顺序不影响层级；只调整包装，不要重写业务内容。',
                      [{'path': '$.arguments', 'rule': 'unexpected_wrapper', 'expected_path': '$'}])
    purpose = args.get('purpose')
    if require_purpose and (not isinstance(purpose, str) or not purpose.strip()):
        return _error('INVALID_TOOL_PURPOSE', '工具未执行：参数对象中的 purpose 必须是说明本次具体目的的非空字符串。',
                      [{'path': '$.purpose', 'rule': 'nonempty_string'}])
    if schema is None:
        return _error('UNKNOWN_TOOL', '当前工具列表没有此工具，请使用本轮提供的工具名称。',
                      [{'path': '$.name', 'rule': 'registered_tool'}])
    errors = list(ArgumentValidator(schema).iter_errors(args))
    if not errors:
        return None
    issues = []
    for error in errors:
        path = '$' + ''.join(f'.{part}' for part in error.absolute_path)
        if error.validator == 'required':
            for name in error.validator_value:
                if name not in error.instance:
                    issues.append({'path': f'{path}.{name}', 'rule': 'required'})
        elif error.validator == 'additionalProperties' and isinstance(error.instance, dict):
            for name in error.instance.keys() - error.schema.get('properties', {}).keys():
                issues.append({'path': f'{path}.{name}', 'rule': 'unexpected'})
        else:
            # Do not echo commands, credentials or full instance values in errors.
            issues.append({'path': path, 'rule': error.validator, 'expected': error.validator_value})
    code = 'INVALID_TOOL_ARGUMENTS'
    for extension in schema.get('x-input-extensions', {}).values():
        name = extension['field']
        selected = extension['operations']
        operation = args.get('operation')
        known_operations = schema.get('properties', {}).get('operation', {}).get('enum', [])
        if selected is not None and (not isinstance(operation, str) or operation not in known_operations):
            continue
        if selected is not None and operation not in selected and name in args:
            code = extension.get('forbidden_code', extension['error_code'])
            issues = [{'path': '$.' + name, 'rule': 'forbidden_for_operation', 'operation': args.get('operation')}]
            break
        if any(i['path'] == '$.' + name or i['path'].startswith('$.' + name + '.') for i in issues):
            code = extension['error_code']
            break
    # 根对象和操作分支可能重复报告同一字段；保留不同约束，但同一问题只报一次。
    unique_issues = []
    for issue in issues:
        if issue not in unique_issues:
            unique_issues.append(issue)
    return _error(code, '工具未执行：参数不符合工具定义，请按 issues 中的路径和规则修正后重新调用。', unique_issues[:12])


def _error(code, message, issues):
    return {'success': False, 'error': {'code': code, 'message': message, 'issues': issues}}


class FormatRecovery:
    """Count rejected rounds per tool; valid siblings cannot mask another tool's loop."""
    def __init__(self, limit=TOOL_FORMAT_RETRY_LIMIT):
        self.limit = limit
        self.counts = defaultdict(int)

    def observe(self, calls, rejected):
        names = {call.name for call in calls}
        failed = {call.name for call in calls if call.id in rejected}
        exhausted = []
        for name in names:
            if name not in failed:
                self.counts.pop(name, None)
            else:
                self.counts[name] += 1
                if self.counts[name] >= self.limit:
                    exhausted.append(name)
        for call in calls:
            if call.id in rejected:
                rejected[call.id].content['error']['recovery'] = {
                    'rejected_rounds': self.counts[call.name], 'limit': self.limit,
                    'action': 'stop' if call.name in exhausted else 'correct_arguments',
                }
        return sorted(exhausted)
