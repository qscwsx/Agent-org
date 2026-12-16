'''兼容已安装插件的旧截图路径导入；新调用使用 harness.model.browser_paths。'''

from ...model.browser_paths import (
    SCREENSHOT_PREFIX,
    public_browser_result,
    resolve_screenshot_reference,
    screenshot_reference,
)

__all__ = [
    "SCREENSHOT_PREFIX",
    "public_browser_result",
    "resolve_screenshot_reference",
    "screenshot_reference",
]
