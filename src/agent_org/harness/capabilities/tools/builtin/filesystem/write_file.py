'''按已观测版本原子保存文件。'''

from typing import Annotated

from agent_org.sandbox import operations as sandbox
from ...decorators import tool
from ..arguments import PathArgument, Reply


# 已绑定的工具调用示例：write_file('报价.txt', '含税') 返回写入结果。
@tool(backend="sandbox")
def write_file(
    path: PathArgument,
    content: Annotated[str, {'description': '完整的新文件内容，使用 UTF-8 编码。'}],
) -> Reply:
    '''按已观测版本原子保存文件。未读取过的目标仅可新建。版本冲突后请完整重读。'''
    return sandbox.write_file(path, content)
