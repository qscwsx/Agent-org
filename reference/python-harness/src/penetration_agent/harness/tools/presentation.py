"""Call intent is a reusable input extension, independent of business tools."""
from .extensions import InputExtension


class PurposeExtension(InputExtension):
    def __init__(self):
        super().__init__(id='presentation.purpose', field='purpose', annotation=str,
            schema={'type': 'string', 'minLength': 1, 'pattern': r'\S',
                    'description': '用一句简短中文说明本次调用的具体目的，与业务字段同级。'},
            error_code='INVALID_TOOL_PURPOSE',
            description='每次调用必须提供非空 purpose，用一句简短中文说明具体目的，不预先声称结果。')


def describe_tools(functions):
    # Compatibility for callers presenting standalone functions. Adapter-owned
    # extensions are idempotent and already carry the same contract.
    return PurposeExtension().tools(functions)


def call_purpose(call):
    args = call.arguments if isinstance(call.arguments, dict) else {}
    purpose = args.get('purpose')
    if isinstance(purpose, str) and purpose.strip():
        return purpose.strip()
    raise ValueError('工具未执行：必须由你在调用参数对象内生成非空字符串 purpose，结合当前任务说明本次调用的具体目的；请补充说明后重新调用。')
