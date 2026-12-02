"""Detect configured API capabilities without sending paid probe requests.

This is the application's supported adapter matrix, not a claim about every
model offered by a provider. Unknown models default to text-only operation.
"""
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
from urllib.parse import urlsplit


class UnsupportedAttachment(ValueError):
    """A configured adapter cannot accept this attachment; continuation is safe."""


@dataclass(frozen=True)
class ModelCapabilities:
    api_type: str
    images: bool = False
    pdf: bool = False
    screenshots: bool = False
    audio: bool = False
    video: bool = False

    def public(self) -> dict:
        return asdict(self)

    def require_attachment(self, name: str, *, kind: str = 'file', raw: bytes = b'') -> None:
        suffix = PurePosixPath(name.replace('\\', '/')).suffix.casefold()
        feature = None
        if kind == 'image' or suffix in {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.svg', '.heic', '.avif'}:
            feature = 'images'
        elif suffix == '.pdf' or raw.lstrip().startswith(b'%PDF-'):
            feature = 'pdf'
        elif suffix in {'.mp3', '.wav', '.ogg', '.flac', '.m4a', '.aac', '.opus'}:
            feature = 'audio'
        elif suffix in {'.mp4', '.webm', '.mov', '.avi', '.mkv', '.mpeg', '.mpg'}:
            feature = 'video'
        if feature and not getattr(self, feature):
            label = {'images': '图片输入', 'pdf': 'PDF 输入', 'audio': '音频输入', 'video': '视频输入'}[feature]
            raise UnsupportedAttachment(f'当前 API（{self.api_type}）未启用{label}，请切换支持该功能的模型')


def detect_api_capabilities(provider: str, model_id: str, base_url: str = '') -> ModelCapabilities:
    provider, model_id = provider.strip().casefold(), model_id.strip().casefold()
    from penetration_agent.model_providers.builtin_catalog import builtin_model
    try:
        host = (urlsplit(base_url.strip()).hostname or '').casefold()
    except ValueError:
        host = ''
    # Use API IDs, not display names. Unknown deployments stay text-only.
    if (provider == 'deepseek' or model_id.rsplit('/', 1)[-1].startswith('deepseek-')
            or host == 'deepseek.com' or host.endswith('.deepseek.com')):
        enabled = model_id in {
            'deepseek-flash', 'deepseek-v4-flash', 'deepseek-v4-flash-vision-exp',
        }
        return ModelCapabilities('deepseek', images=enabled, screenshots=enabled)
    if provider == 'zhipu':
        known = builtin_model(provider, model_id)
        enabled = bool(known and 'image' in known.input)
        return ModelCapabilities('zhipu', images=enabled, pdf=enabled, screenshots=enabled)
    return ModelCapabilities(provider or 'unknown')
