'''内置等待工具，使用适配器所属会话的任务通知和取消信号。'''

from time import monotonic
from typing import Annotated

from agent_org.harness.configuration import WAIT_MAX_SECONDS
from agent_org.harness.tools.adapter import ToolAdapter


_adapter: ToolAdapter | None = None


def bind_tool_adapter(adapter: ToolAdapter) -> None:
    '''绑定本会话的适配器。示例：加载插件时调用 bind_tool_adapter(adapter)。'''
    global _adapter
    _adapter = adapter


def wait(
    seconds: Annotated[float, {
        "description": "最长等待秒数；0 表示立即检查。",
        "minimum": 0,
        "maximum": WAIT_MAX_SECONDS,
    }],
    task_id: Annotated[str | None, {
        "description": "宿主公布的本会话任务 ID；省略或填 null 时仅计时。",
    }] = None,
) -> dict[str, object]:
    '''等待任务就绪或计时结束，返回状态和实际耗时。宿主中断等待时返回 cancelled。同批独立工作宜先执行。'''
    if _adapter is None:
        raise RuntimeError("WAIT_NOT_CONFIGURED")
    if type(seconds) not in (int, float) or not 0 <= seconds <= WAIT_MAX_SECONDS:
        return {"success": False, "error": {"code": "INVALID_WAIT_SECONDS"}}
    started = monotonic()
    status = _adapter.task_waits.wait(task_id, seconds)
    result: dict[str, object] = {
        "success": status not in {"cancelled", "unknown_task"},
        "status": status,
        "task_id": task_id,
        "requested_seconds": seconds,
        "elapsed_seconds": monotonic() - started,
    }
    if status == "unknown_task":
        result["error"] = {"code": "UNKNOWN_WAIT_TASK", "message": "请使用本会话已公布的任务 ID。"}
    return result


# 等待前先收齐本批之前的结果，避免占用独立工具的并发执行位置。
wait.scheduling_barrier = True
