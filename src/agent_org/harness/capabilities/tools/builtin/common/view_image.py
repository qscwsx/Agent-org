'''读取当前 Worker 已保存的截图，返回模型可用的图片引用。'''

from functools import partial
from typing import Annotated

from agent_org.harness.model.browser_paths import resolve_screenshot_reference
from agent_org.harness.model.image_base64 import read_image
from agent_org.harness.runtime import WorkerRuntime
from agent_org.harness.capabilities.tools.contracts import worker_tool


# 模型调用示例：view_image(path="/workspace/evidence/screenshots/result.png") 返回截图引用。
@worker_tool
def view_image(
    path: Annotated[str, {
        "description": "已保存截图的逻辑路径，例如 /workspace/evidence/screenshots/page.png。",
        "minLength": 1,
    }],
    *,
    state: WorkerRuntime,
    auth: str | None,
) -> dict[str, object]:
    '''查看本次运行的 PNG/JPEG 截图，成功时将图片随下一次请求交给支持图像输入的模型。'''
    if state.context_directory is None:
        return {"success": False, "error": {"code": "IMAGE_CONTEXT_NOT_BOUND"}}
    if not state.image_inputs_enabled:
        return {"success": False, "error": {"code": "IMAGE_INPUT_UNAVAILABLE"}}
    directory = state.context_directory / "screenshots"
    try:
        local_path = resolve_screenshot_reference(path, directory)
    except (ValueError, RuntimeError, OSError):
        return {"success": False, "error": {"code": "INVALID_IMAGE_PATH"}}
    try:
        bound = state.sandbox_tools
        reader = partial(bound.read_screenshot, auth=auth) if bound is not None else None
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


# 装卸沙箱时截图读取端口随之改变，先前签发的调用只能使用原绑定。
view_image.uses_binding_reader = True
