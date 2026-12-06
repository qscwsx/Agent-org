'''校验本地 PNG/JPEG 并编码为模型或 MCP 的图片输入。'''

from __future__ import annotations

import base64
import io
import warnings
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from .. import configuration as cfg

# 保留已安装插件的公开常量名，运行时检查从同一份配置读取。
MAX_IMAGE_BYTES = cfg.SCREENSHOT_MAX_BYTES
MAX_IMAGE_DIMENSION = cfg.SCREENSHOT_MAX_DIMENSION


def read_image(
    path: str | Path, *, allowed_directory: str | Path | None = None,
    reader: Callable[[Path, int], bytes] | None = None,
) -> tuple[bytes, str]:
    '''在宿主指定目录内有界读取并校验实际图片。例如绑定沙箱时传 reader=session.read_screenshot。'''
    image_path = Path(path).resolve(strict=reader is None)
    if allowed_directory is not None:
        root = Path(allowed_directory).resolve(strict=True)
        if not image_path.is_relative_to(root):
            raise ValueError("Image is outside the current screenshot directory")
    if reader is None:
        if not image_path.is_file():
            raise ValueError("Image path must be a regular file")
        if image_path.stat().st_size >= cfg.SCREENSHOT_MAX_BYTES:
            raise ValueError(f'截图大小须小于 {cfg.SCREENSHOT_MAX_BYTES} 字节')
        with image_path.open("rb") as source:
            raw = source.read(cfg.SCREENSHOT_MAX_BYTES)
    else:
        # 校验、模型投递和入站 MCP 投递均通过此读取端口。
        raw = reader(image_path, cfg.SCREENSHOT_MAX_BYTES)
    if len(raw) >= cfg.SCREENSHOT_MAX_BYTES:
        raise ValueError(f'截图大小须小于 {cfg.SCREENSHOT_MAX_BYTES} 字节')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=('PNG', 'JPEG')) as picture:
                mime = {"PNG": "image/png", "JPEG": "image/jpeg"}.get(picture.format)
                if mime is None:
                    raise ValueError("Only PNG and JPEG images are supported")
                if not all(0 < size <= cfg.SCREENSHOT_MAX_DIMENSION for size in picture.size):
                    raise ValueError(f'截图宽高分别须在 {cfg.SCREENSHOT_MAX_DIMENSION} 像素以内')
                picture.verify()
            # Verify also needs a decode pass to detect truncated JPEG/pixel data.
            with Image.open(io.BytesIO(raw), formats=('PNG', 'JPEG')) as picture:
                picture.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ValueError("Image dimensions exceed the supported limit") from error
    return raw, mime


def image_to_base64(
    path: str | Path, *, allowed_directory: str | Path | None = None,
    data_url: bool = False,
    reader: Callable[[Path, int], bytes] | None = None,
) -> str:
    '''编码已校验的 PNG/JPEG。例如 image_to_base64(path, data_url=True, reader=reader)。'''
    raw, mime = read_image(path, allowed_directory=allowed_directory, reader=reader)
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}" if data_url else encoded
