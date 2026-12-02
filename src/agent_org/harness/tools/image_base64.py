"""Encode local PNG/JPEG images for the Zhipu multimodal API."""

from __future__ import annotations

import base64
import io
import warnings
from pathlib import Path

from PIL import Image


# Use decimal MB conservatively for the API's documented "below 5M" limit.
MAX_IMAGE_BYTES = 5_000_000
MAX_IMAGE_DIMENSION = 6000


def read_image(
    path: str | Path, *, allowed_directory: str | Path | None = None,
) -> tuple[bytes, str]:
    """Return validated image bytes and MIME type, without encoding or sending.

    Browser callers must supply their host-managed screenshot directory.
    Validate actual image contents rather than trusting the file extension.
    This function reads a local file and does not make network requests.
    """
    image_path = Path(path).resolve(strict=True)
    if allowed_directory is not None:
        root = Path(allowed_directory).resolve(strict=True)
        if not image_path.is_relative_to(root):
            raise ValueError("Image is outside the current screenshot directory")
    if not image_path.is_file():
        raise ValueError("Image path must be a regular file")
    # Bound both the initial size and the read, including files growing mid-read.
    if image_path.stat().st_size >= MAX_IMAGE_BYTES:
        raise ValueError("Image must be smaller than 5 MB; capture a smaller viewport")
    with image_path.open("rb") as source:
        raw = source.read(MAX_IMAGE_BYTES)
    if len(raw) >= MAX_IMAGE_BYTES:
        raise ValueError("Image must be smaller than 5 MB; capture a smaller viewport")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=('PNG', 'JPEG')) as picture:
                mime = {"PNG": "image/png", "JPEG": "image/jpeg"}.get(picture.format)
                if mime is None:
                    raise ValueError("Only PNG and JPEG images are supported")
                if not all(0 < size <= MAX_IMAGE_DIMENSION for size in picture.size):
                    raise ValueError("Image dimensions must not exceed 6000 x 6000; capture a smaller viewport")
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
) -> str:
    """Return validated PNG/JPEG Base64, optionally with its MIME data URL prefix."""
    raw, mime = read_image(path, allowed_directory=allowed_directory)
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{encoded}" if data_url else encoded
