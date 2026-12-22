'''共享内置文件、命令和作业工具的业务参数约束。'''

from typing import Annotated

PathArgument = Annotated[str, {
    'minLength': 1,
    'description': '目标文件路径。相对路径从当前会话工作目录解析。',
}]
JobNumber = Annotated[int, {'minimum': 1, 'description': '本 Agent 已收到的正整数作业编号。'}]
InteractionNumber = Annotated[int | None, {
    'minimum': 1,
    'description': '可选。指定作业当前明确交互的短编号，过期答复会被拒绝。',
}]
Reply = dict[str, object]
