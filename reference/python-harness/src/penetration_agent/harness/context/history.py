'''维护消息顺序、组合操作和 UTF-8 JSONL 追加记录，统一序列化可选宿主元数据。'''
from __future__ import annotations

import json

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .messages import Message, message_record


@dataclass(slots=True)
class MessageHistory:
    messages: list[Message] = field(
        default_factory=list
    )

    # 校验消息类型后追加到当前历史，不创建新容器。
    def append(
        self,
        message: Message,
    ) -> None:
        if not isinstance(message, Message):
            raise TypeError(
                "MessageHistory can only append Message"
            )

        self.messages.append(message)

    # 按左右顺序生成新的历史容器，保留原消息对象。
    def __add__(
        self,
        other: Message | MessageHistory,
    ) -> MessageHistory:
        if isinstance(other, Message):
            return MessageHistory([
                *self.messages,
                other,
            ])

        if isinstance(other, MessageHistory):
            return MessageHistory([
                *self.messages,
                *other.messages,
            ])

        return NotImplemented

    # 处理消息位于加号左侧的情况，将其前置到新历史中。
    def __radd__(
        self,
        other: Message,
    ) -> MessageHistory:
        if isinstance(other, Message):
            return MessageHistory([
                other,
                *self.messages,
            ])

        return NotImplemented

    # 原地追加消息或历史并返回当前容器。
    def __iadd__(
        self,
        other: Message | MessageHistory,
    ) -> MessageHistory:
        if isinstance(other, Message):
            self.messages.append(other)
            return self

        if isinstance(other, MessageHistory):
            self.messages.extend(
                other.messages
            )
            return self

        return NotImplemented

    # 将 dataclass 字段和角色标识合并为可写入日志的记录。
    def _message_to_record(
        self,
        message: Message,
    ) -> dict[str, Any]:
        '''使用统一持久化格式；示例：history._message_to_record(message)。'''
        return message_record(message)

    # 创建父目录并追加一条 JSON 记录；不同时修改内存历史。
    def append_jsonl(
        self,
        file_path: str | Path,
        message: Message,
    ) -> Path:
        path = Path(file_path)

        path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        with path.open(
            "a",
            encoding="utf-8",
        ) as file:
            file.write(
                json.dumps(
                    self._message_to_record(message),
                    ensure_ascii=False,
                    default=str,
                )
            )
            file.write("\n")

        return path

    # 返回历史中当前存储的消息条数。
    def __len__(self) -> int:
        return len(self.messages)

    # 按写入顺序迭代当前历史中的消息。
    def __iter__(self):
        return iter(self.messages)

    # 将索引访问交给底层列表，保留列表的越界行为。
    def __getitem__(
        self,
        index: int,
    ) -> Message:
        return self.messages[index]
