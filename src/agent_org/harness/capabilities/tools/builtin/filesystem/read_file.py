'''按页读取 UTF-8 文件。推迟求值参数注解，让每个宿主按自己的配置生成读取上限。'''

from __future__ import annotations

from typing import Annotated

from agent_org.harness import configuration as cfg
from ..arguments import Invoke, PathArgument, Reply


# 宿主调用示例：read_file('报价.txt', invoke=run, auth=sid) 返回第一页文本。
def read_file(
    path: PathArgument,
    offset: Annotated[int, {'minimum': 0, 'description': 'UTF-8 字节偏移，默认从 0 开始。'}] = 0,
    max_bytes: Annotated[int | None, {
        'minimum': 1, 'maximum': cfg.FILE_READ_MAX_BYTES,
        'description': f'本页字节上限，省略时为 {cfg.FILE_READ_PAGE_BYTES} 字节。',
    }] = None,
    *,
    invoke: Invoke,
    auth: str | None,
) -> Reply:
    '''按页读取 UTF-8 文件。返回内容、完整标记及下一字节偏移。覆盖前须完整读取。'''
    arguments = {'path': path, 'offset': offset, 'max_bytes': max_bytes}
    return invoke('read_file', arguments, auth=auth)
