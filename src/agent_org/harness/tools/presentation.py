'''为工具添加调用目的参数，并从已校验的调用中读取目的。'''
from .extensions import InputExtension


class PurposeExtension(InputExtension):
    '''为已发布的工具添加 purpose 字段。示例：PurposeExtension().tools([read])。'''

    def __init__(self) -> None:
        '''定义调用目的的字段说明和校验约束。示例：adapter.extensions.add(PurposeExtension())。'''
        super().__init__(
            id='presentation.purpose',
            field='purpose',
            annotation=str,
            schema={
                'type': 'string',
                'minLength': 1,
                'pattern': r'\S',
                'description': '用一句简短中文说明本次调用的具体目的，不预先声称结果。',
            },
            error_code='INVALID_TOOL_PURPOSE',
        )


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
