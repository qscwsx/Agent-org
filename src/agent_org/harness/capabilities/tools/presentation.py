'''根据工具快照组装本步提示词，定义调用目的扩展。'''
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .scope import WorkerSnapshot

from .extensions import InputExtension


class PurposeExtension(InputExtension):
    '''给技能加载入口以外的工具添加 purpose。示例：PurposeExtension().tools([read])。'''

    def __init__(self) -> None:
        '''定义调用目的的字段说明和校验约束。示例：state.extensions.add(PurposeExtension())。'''
        super().__init__(
            id='presentation.purpose',
            field='purpose',
            applies_to=lambda function: not getattr(function, 'loads_skills', False),
            annotation=str,
            schema={
                'type': 'string',
                'minLength': 1,
                'pattern': r'\S',
                'description': '用一句简短中文说明本次调用的具体目的，不预先声称结果。',
            },
            error_code='INVALID_TOOL_PURPOSE',
        )


def call_purpose(call):
    args = call.arguments if isinstance(call.arguments, dict) else {}
    purpose = args.get('purpose')
    if isinstance(purpose, str) and purpose.strip():
        return purpose.strip()
    raise ValueError('工具未执行：必须由你在调用参数对象内生成非空字符串 purpose，结合当前任务说明本次调用的具体目的；请补充说明后重新调用。')


def tool_instructions(
    snapshot: 'WorkerSnapshot', *, strict: bool = False, environment: str = '',
) -> str:
    '''以冻结的声明生成模型说明。例如 tool_instructions(snapshot, strict=True)。'''
    from .documentation import render_documentation

    schemas = {
        item['function']['name']: item['function']['parameters'] for item in snapshot.model_tools()
    }
    sections = ['## 本轮已启用的工具与 Skill']
    if environment:
        sections.append(environment)
    if strict:
        sections.append(
            '当前为严格参数模式。声明字段须列全。可空字段有非空默认值时，'
            '按字段说明填写默认值，null 表示明确指定空值。其余未使用的可选字段填 null。'
            '下列示例已转换为本轮格式。'
        )
    for spec in snapshot.specs:
        if spec.instructions:
            sections.append(f'### {spec.name}\n' + render_documentation(spec.instructions, schemas, strict=strict))
    if snapshot.catalog:
        sections.append('## 当前可加载 Skill 目录\n' + '\n'.join(f'- {name}：{description}' for name, description in snapshot.catalog))
    return '\n\n'.join(sections)
