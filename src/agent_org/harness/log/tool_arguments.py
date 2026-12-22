"""将调用参数转换成可供日志和事件观察者使用的副本。"""
from ..context.messages import ToolCall


def diagnostic_arguments(call: ToolCall, *, redact: bool = False) -> dict[str, object] | str:
    """为诊断日志遮蔽标准输入。redact=True 时隐藏全部参数，原生调用不变。"""
    if redact:
        return '[已省略工具参数]'
    if isinstance(call.arguments, str):
        if call.name == 'write_stdin':
            return '[已省略未解析的输入]'
        return call.arguments
    arguments = dict(call.arguments)
    if 'auth' in arguments:
        arguments['auth'] = '[已省略凭证]'
    if call.name == 'write_stdin':
        arguments['input'] = '[已省略输入正文]'
    return arguments
