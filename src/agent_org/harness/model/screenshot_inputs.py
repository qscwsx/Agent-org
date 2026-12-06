'''统一将浏览器和 view_image 工具结果投影为图片输入，不改变历史或压缩图像。'''

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .base import ModelAdapter
from .. import configuration as cfg
from .image_base64 import image_to_base64
from .browser_paths import public_browser_result, resolve_screenshot_reference


class ScreenshotInputs:
    """提供协议无关的截图请求投影；模型组合此类后调用 project_screenshots(messages)。"""

    include_screenshots: bool
    screenshot_directory: Path | None
    screenshot_reader: Callable[[Path, int], bytes] | None = None
    max_request_images: int | None = cfg.SCREENSHOT_MAX_REQUEST_IMAGES
    _parse_tool_arguments = staticmethod(ModelAdapter._parse_tool_arguments)

    def bind_screenshot_directory(self, directory: str | Path) -> None:
        """绑定可信截图目录；示例：model.bind_screenshot_directory(run_dir)。"""
        self.screenshot_directory = Path(directory)

    def bind_screenshot_reader(self, reader: Callable[[Path, int], bytes] | None) -> None:
        '''绑定本轮实际读取端口。例如 model.bind_screenshot_reader(session.read_screenshot)。'''
        self.screenshot_reader = reader

    def project_screenshots(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """复用现有截图回传，保留工具批次的配对和顺序。"""
        return self._append_screenshot_messages(self._public_browser_messages(messages))

    def _public_browser_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """清理浏览器工具结果；即使本轮不携带图片也保留公开路径。"""
        calls: dict[str, str] = {}
        output = []
        for message in messages:
            if message.get('role') == 'assistant':
                calls.clear()
                for call in message.get('tool_calls') or []:
                    function = call.get('function', {})
                    arguments = self._parse_tool_arguments(function.get('arguments'))
                    if function.get('name') == 'browser' and isinstance(arguments, dict):
                        calls[call.get('id')] = arguments.get('operation', '')
                    elif function.get('name') == 'view_image' and isinstance(arguments, dict):
                        calls[call.get('id')] = 'browser_screenshot'
            if message.get('role') == 'tool' and message.get('tool_call_id') in calls:
                content = message.get('content')
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except ValueError:
                        content = None
                if isinstance(content, dict):
                    content = public_browser_result(
                        calls[message['tool_call_id']],
                        content,
                        self.screenshot_directory,
                    )
                    message = {**message, 'content': json.dumps(content, ensure_ascii=False)}
            output.append(message)
        return output

    def _append_screenshot_messages(
        self,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """仅在请求视图中附加截图，不改历史；示例：self._append_screenshot_messages(messages)。"""
        if not self.include_screenshots or self.screenshot_directory is None:
            return messages
        output: list[dict[str, Any]] = []
        pending: set[str] = set()
        screenshot_calls: set[str] = set()
        parts: list[dict[str, Any]] = []
        seen: set[str] = set()
        image_count = sum(
            1
            for message in messages
            if isinstance(message.get('content'), list)
            for part in message['content']
            if isinstance(part, dict) and part.get('type') == 'image_url'
        )

        def flush() -> None:
            if parts:
                if pending:
                    raise ValueError('Screenshot input requires all tool results in the batch')
                output.append({'role': 'user', 'content': list(parts)})
                parts.clear()

        for message in messages:
            if message.get('role') != 'tool':
                flush()
                pending.clear()
                screenshot_calls.clear()
                seen.clear()
            if message.get('role') == 'assistant':
                for call in message.get('tool_calls') or []:
                    call_id = call.get('id')
                    if not isinstance(call_id, str):
                        continue
                    pending.add(call_id)
                    function = call.get('function', {})
                    arguments = self._parse_tool_arguments(function.get('arguments'))
                    if (
                        function.get('name') == 'browser'
                        and isinstance(arguments, dict)
                        and arguments.get('operation') in ('browser_screenshot', 'browser_observe')
                    ):
                        screenshot_calls.add(call_id)
                    elif function.get('name') == 'view_image' and isinstance(arguments, dict):
                        screenshot_calls.add(call_id)
            output.append(message)
            if message.get('role') != 'tool':
                continue
            call_id = message.get('tool_call_id')
            pending.discard(call_id)
            if call_id not in screenshot_calls:
                continue
            content = message.get('content')
            if isinstance(content, str):
                try:
                    content = json.loads(content)
                except ValueError:
                    continue
            if not isinstance(content, dict) or content.get('success') is not True:
                continue
            evidence = content.get('evidence')
            if not isinstance(evidence, list):
                continue
            for artifact in evidence:
                if not isinstance(artifact, dict) or artifact.get('type') != 'screenshot':
                    continue
                path = artifact.get('path')
                if not isinstance(path, str) or not path or path in seen:
                    continue
                seen.add(path)
                try:
                    local_path = resolve_screenshot_reference(path, self.screenshot_directory)
                    url = image_to_base64(
                        local_path,
                        allowed_directory=self.screenshot_directory,
                        data_url=True,
                        reader=self.screenshot_reader,
                    )
                except (OSError, ValueError, SyntaxError, RuntimeError):
                    parts.append(
                        {
                            'type': 'text',
                            'text': (
                                f'调用 {call_id} 的截图 {path} 未能附入请求。请重新截取 PNG/JPEG，'
                                f'小于 {cfg.SCREENSHOT_MAX_BYTES} 字节，'
                                f'宽高分别在 {cfg.SCREENSHOT_MAX_DIMENSION} 像素以内。'
                            ),
                        }
                    )
                    continue
                image_count += 1
                if self.max_request_images is not None and image_count > self.max_request_images:
                    raise ValueError(f'当前适配器单次请求最多携带 {self.max_request_images} 张图片')
                parts.extend(
                    [
                        {'type': 'text', 'text': f'Saved screenshot from tool call {call_id}:'},
                        {'type': 'image_url', 'image_url': {'url': url}},
                    ]
                )
        flush()
        return output
