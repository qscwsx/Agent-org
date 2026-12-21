"""从指定的截图目录和读取接口取得图片，返回模型可用的图片引用。"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Annotated, Protocol

from agent_org.harness.model.browser_paths import resolve_screenshot_reference
from agent_org.harness.model.image_base64 import read_image
from agent_org.harness.capabilities.tools.contracts import runtime_tool


class ScreenshotReader(Protocol):
    """受控截图读取接口，由调用者显式提供读取凭证。"""

    def __call__(self, path: Path, limit: int, *, auth: str | None) -> bytes:
        """按本次 auth 读取 path，最多 limit 个字节。"""
        ...


@dataclass(frozen=True)
class ScreenshotSource:
    """截图来源。directory 是运行目录，enabled 控制图片输入，reader 默认为本地读取。

    例如 ScreenshotSource(root, True, session.read_image_bytes) 从沙箱读取。
    """

    directory: Path | None
    enabled: bool
    reader: ScreenshotReader | None = None


# 模型调用示例：view_image(path="/workspace/evidence/screenshots/result.png") 返回截图引用。
def view_image(
    path: Annotated[str, {
        "description": "已保存截图的逻辑路径，例如 /workspace/evidence/screenshots/page.png。",
        "minLength": 1,
    }],
    *,
    source: ScreenshotSource | None,
    auth: str | None,
) -> dict[str, object]:
    '''查看本次运行的 PNG/JPEG 截图，成功时将图片随下一次请求交给支持图像输入的模型。'''
    if source is None or source.directory is None:
        return {"success": False, "error": {"code": "IMAGE_CONTEXT_NOT_BOUND"}}
    if not source.enabled:
        return {"success": False, "error": {"code": "IMAGE_INPUT_UNAVAILABLE"}}
    directory = source.directory / "screenshots"
    try:
        local_path = resolve_screenshot_reference(path, directory)
    except (ValueError, RuntimeError, OSError):
        return {"success": False, "error": {"code": "INVALID_IMAGE_PATH"}}
    try:
        reader = partial(source.reader, auth=auth) if source.reader is not None else None
        read_image(local_path, allowed_directory=directory, reader=reader)
    except FileNotFoundError:
        return {"success": False, "error": {"code": "IMAGE_NOT_FOUND"}}
    except PermissionError:
        return {"success": False, "error": {"code": "IMAGE_READ_DENIED"}}
    except (OSError, ValueError, SyntaxError, RuntimeError):
        return {"success": False, "error": {"code": "IMAGE_INVALID_OR_TOO_LARGE"}}
    # 消息历史只存逻辑路径；模型适配器在真正发送请求时读取并编码。
    return {
        "success": True,
        "data": {"path": path},
        "evidence": [{"type": "screenshot", "path": path}],
    }


def bind_view_image(source: ScreenshotSource | None = None) -> Callable:
    """包装截图工具，独立使用时传入 source，省略时由宿主逐次提供。

    例如 ToolAdapter([bind_view_image(ScreenshotSource(root, True))]) 读取本地截图。
    """
    def supply(
        current: ScreenshotSource | ScreenshotReader | None, auth: str | None,
    ) -> dict[str, object]:
        """宿主提供完整来源，独立调用若指定沙箱，必须使用该沙箱的读取入口。"""
        selected = source
        if isinstance(current, ScreenshotSource):
            selected = current
        elif current is not None and source is not None:
            selected = replace(source, reader=current)
        return {'source': selected, 'auth': auth}

    published = runtime_tool(_view_image, ('source', 'auth'), supply)
    published.uses_binding_reader = True
    return published


_view_image = view_image
view_image = bind_view_image()
