'''校验自定义提供商、模型目录和协议地址；示例：ProviderConfig.model_validate(payload)。'''

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

Protocol = Literal['openai-completions', 'openai-responses', 'anthropic-messages']
PROTOCOLS: dict[str, str] = {
    'openai-completions': 'OpenAI Chat Completions',
    'openai-responses': 'OpenAI Responses',
    'anthropic-messages': 'Anthropic Messages',
}


def validate_base_url(value: str) -> str:
    """验证端点并保留网关路径；示例：validate_base_url('http://localhost:8000/v1/')。"""
    value = value.strip().rstrip('/')
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError as exc:
        raise ValueError('API 地址无效') from exc
    if (
        parsed.scheme not in {'http', 'https'}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError('API 地址必须为 HTTP(S) 地址，且不能包含账号、查询参数或片段')
    return value


def protocol_url(base_url: str, protocol: Protocol, resource: str) -> str:
    """按协议拼接路径；示例：protocol_url('https://host/v1', 'anthropic-messages', 'models')。"""
    root = validate_base_url(base_url)
    if protocol == 'anthropic-messages':
        if root.endswith('/v1'):
            root = root[:-3]
        return f'{root}/v1/{resource}'
    return f'{root}/{resource}'


def validate_api_key(value: str) -> str:
    """拒绝无法放入 HTTP 头的密钥；示例：validate_api_key(' key ') 返回 'key'。"""
    key = value.strip()
    if any(ord(char) < 33 or ord(char) > 126 for char in key):
        raise ValueError('API 密钥包含无效字符，请仅填写原始密钥')
    return key


class ReasoningOptions(BaseModel):
    """模型实际支持的模式；enabled 表示只有开关，没有强度档位。"""

    model_config = ConfigDict(extra='forbid')
    levels: list[str] = Field(min_length=1, max_length=32)
    default: str

    @field_validator('levels')
    @classmethod
    def check_levels(cls, values: list[str]) -> list[str]:
        '''接受目录声明的新档位；示例：levels=['low', 'xhigh']。'''
        import re

        if any(not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', value) for value in values):
            raise ValueError('思考档位必须是小写字母、数字、下划线或连字符')
        return values

    @model_validator(mode='after')
    def check_default(self):
        if self.default not in self.levels or len(set(self.levels)) != len(self.levels):
            raise ValueError('默认思考档位必须在支持列表中，档位不能重复')
        return self


class ModelEntry(BaseModel):
    """保存模型能力声明；示例：ModelEntry(id='vision-model', input=['text', 'image'])。"""

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=256)
    name: str = Field(default='', max_length=256)
    context_window: int | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, gt=0)
    input: list[Literal['text', 'image']] = Field(default_factory=lambda: ['text'])
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    reasoning: ReasoningOptions | None = None

    @field_validator('input')
    @classmethod
    def check_input(cls, value: list[Literal['text', 'image']]) -> list[Literal['text', 'image']]:
        """至少声明一种输入；示例：['text', 'image'] 保持声明顺序。"""
        if not value:
            raise ValueError('至少选择一种输入类型')
        return list(dict.fromkeys(value))


class ProviderConfig(BaseModel):
    """定义一个通用协议端点；密钥由仓库保存，公开配置不携带密钥。"""

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    id: str = Field(pattern=r'^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$', max_length=80)
    name: str = Field(min_length=1, max_length=128)
    base_url: str
    protocol: Protocol
    models: list[ModelEntry] = Field(min_length=1, max_length=2000)

    @field_validator('base_url')
    @classmethod
    def check_url(cls, value: str) -> str:
        """规范化端点；示例：ProviderConfig.model_validate(form)。"""
        return validate_base_url(value)

    @field_validator('models')
    @classmethod
    def unique_models(cls, value: list[ModelEntry]) -> list[ModelEntry]:
        """拒绝重复模型 ID，避免能力声明相互覆盖。"""
        if len({model.id for model in value}) != len(value):
            raise ValueError('模型 ID 不能重复')
        return value
