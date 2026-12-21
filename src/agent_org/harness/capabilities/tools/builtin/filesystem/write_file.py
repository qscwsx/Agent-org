'''按已观测版本原子保存文件。'''

from typing import Annotated

from ..arguments import Invoke, PathArgument, Reply


# 宿主调用示例：write_file('报价.txt', '含税', invoke=run, auth=sid) 返回写入结果。
def write_file(
    path: PathArgument,
    content: Annotated[str, {'description': '完整的新文件内容，使用 UTF-8 编码。'}],
    *,
    invoke: Invoke,
    auth: str | None,
) -> Reply:
    '''按已观测版本原子保存文件。未读取过的目标仅可新建。版本冲突后请完整重读。'''
    return invoke('write_file', {'path': path, 'content': content}, auth=auth)
