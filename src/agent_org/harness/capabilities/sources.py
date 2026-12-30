'''共享文件索引记录与路径校验，不持有目录或会话。'''
from dataclasses import dataclass
from pathlib import Path

from .tools.plugins import ToolPluginManifest


@dataclass(frozen=True)
class DirectoryEntry:
    '''已校验的目录插件；示例：read_plugin(path) 返回该索引记录。'''

    id: str
    name: str
    description: str
    root: Path
    skill: Path | None
    registry_path: Path | None
    function_names: tuple[str, ...]
    instructions: tuple[tuple[str, Path], ...] = ()
    dependencies: tuple[tuple[str, tuple[str, ...]], ...] = ()
    manifest: ToolPluginManifest | None = None
    before_disable: str = ''


def plugin_file(root: Path, path: Path) -> Path:
    '''按已解析的目录核对文件归属。例如 plugin_file(plugin.root, path) 返回真实文件。'''
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Plugin file is outside its root: {path}")
    if not resolved.is_file():
        raise FileNotFoundError(path)
    return resolved
