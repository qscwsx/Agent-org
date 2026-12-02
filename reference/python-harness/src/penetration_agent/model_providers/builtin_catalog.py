"""随版本维护的官方 Chat 模型目录；更新模型时集中修改此文件。

核对日期：2026-11-06。仅覆盖当前应用的对话模型，不包含图像生成、语音或向量接口。
DeepSeek 数值来自 /models；智谱容量依据官方目录及公开模型配置。
GLM-5/4.7 的 200K 窗口实际为 202752，而非简单乘以 1024。
"""
from .config import ModelEntry, ReasoningOptions

CATALOG_VERSION = '2026-11-06'
DEEPSEEK_SOURCE = 'https://api-docs.deepseek.com/api/list-models/'
ZHIPU_SOURCE = 'https://docs.bigmodel.cn/cn/guide/start/model-overview'
ZHIPU_REASONING_SOURCE = 'https://docs.bigmodel.cn/api-reference/模型-api/对话补全'


def _entry(id, context, output, levels, default, *, images=False, source=ZHIPU_SOURCE, name=None):
    return ModelEntry(
        id=id, name=name or id.upper(), context_window=context, max_tokens=output,
        input=['text', 'image'] if images else ['text'],
        reasoning=ReasoningOptions(levels=levels, default=default),
        metadata={'catalog_version': CATALOG_VERSION, 'source': source},
    )


_CATALOG = {
    'deepseek': [
        _entry('deepseek-flash', 1048576, 393216, ['off', 'low', 'high', 'max'], 'high',
               images=True, source=DEEPSEEK_SOURCE, name='DeepSeek-V4.1-Flash'),
        _entry('deepseek-v4-pro', 1048576, 393216, ['off', 'low', 'high', 'max'], 'high',
               source=DEEPSEEK_SOURCE, name='DeepSeek-V4-Pro'),
    ],
    'zhipu': [
        *[_entry(id, 1048576, 131072, ['low', 'high', 'max'], 'max', images=id != 'glm-5.3')
          for id in ('glm-5.3', 'glm-5.3-flash', 'glm-5.3-flashx', 'glm-5.3-flashx-legal')],
        # 5.2 的 low/medium 实际映射到 high，xhigh 映射到 max；界面只列有效档位。
        _entry('glm-5.2', 1048576, 131072, ['off', 'high', 'max'], 'max'),
        *[_entry(id, 202752, 131072, ['off', 'enabled'], 'enabled')
          for id in ('glm-5.1', 'glm-5', 'glm-5-turbo', 'glm-4.7', 'glm-4.7-flash', 'glm-4.7-flashx', 'glm-4.6')],
        *[_entry(id, 131072, 98304, ['off', 'enabled'], 'enabled')
          for id in ('glm-4.5', 'glm-4.5-air', 'glm-4.5-airx', 'glm-4.5-flash')],
    ],
}


def builtin_models(provider: str) -> list[ModelEntry]:
    """返回隔离副本，用户草稿不会修改随版本安装的目录。"""
    return [row.model_copy(deep=True) for row in _CATALOG.get(provider, [])]


def builtin_model(provider: str, model_id: str) -> ModelEntry | None:
    return next((row for row in builtin_models(provider) if row.id == model_id), None)


def enrich_model(provider: str, row: ModelEntry) -> ModelEntry:
    """旧目录缺失能力时补全；显式手工配置优先，未知 ID 保持未知。"""
    base = builtin_model(provider, row.id)
    if base is None:
        return row.model_copy(deep=True)
    data = row.model_dump(exclude_none=True, exclude_unset=True)
    if 'reasoning' in row.model_fields_set:
        data['reasoning'] = row.reasoning.model_dump() if row.reasoning else None
    # 旧目录的默认 text 不应覆盖内置视觉能力；显式保存仍可覆盖。
    if 'input' not in row.model_fields_set:
        data.pop('input', None)
    return ModelEntry.model_validate({**base.model_dump(), **data})
