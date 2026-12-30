'''从 Harness 统一的技能目录和插件技能目录读取索引，正文在模型点名后再交付。'''

from collections.abc import Iterator
from pathlib import Path

from ..sources import DirectoryEntry, plugin_file


def _metadata(path: Path) -> tuple[str, str]:
    '''读取可选的单行名称和简介。例如“# 报价核对”可作为无元数据文件的简介。'''
    fields: dict[str, str] = {}
    with path.open(encoding='utf-8-sig') as source:
        first = source.readline().strip()
        if first == '---':
            for line in source:
                if line.strip() == '---':
                    break
                key, separator, value = line.partition(':')
                if separator and key in ('name', 'description'):
                    value = value.strip()
                    if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
                        value = value[1:-1].strip()
                    fields[key] = value
        elif first.startswith('# '):
            fields['description'] = first[2:].strip()
    name = fields.get('name') or path.parent.name
    return name, fields.get('description') or name


def directory_skills(root: Path, *, plugin_id: str | None = None) -> Iterator[DirectoryEntry]:
    '''只检索直接子目录中的 SKILL.md。例如插件 office 下的 quote 发布为 office/quote。

    文件型技能复用现有正文读取和路径检查。只索引文档，不导入目录中的 Python 文件。
    '''
    root = root.resolve()
    for path in sorted(root.glob('*/SKILL.md')):
        directory = path.parent.resolve()
        if not directory.is_relative_to(root):
            raise ValueError(f'技能目录超出指定范围：{path.parent}')
        name, description = _metadata(plugin_file(directory, path))
        identifier = f'{plugin_id}/{name}' if plugin_id is not None else name
        yield DirectoryEntry(
            id=identifier,
            name=name,
            description=description,
            root=directory,
            skill=path,
            registry_path=None,
            function_names=(),
        )
