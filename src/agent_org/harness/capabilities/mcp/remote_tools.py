'''校验远端工具目录并构造会话代理；工具实现与输入 Schema 由服务端提供。'''

from dataclasses import dataclass
from uuid import uuid4
from copy import deepcopy
import re

from jsonschema import Draft7Validator, SchemaError
from mcp import types
from pydantic import BaseModel, ConfigDict

from ..tools.contracts import ToolSpec
from ..tools.validation import RUNTIME_FIELDS
from . import TOOL_PREFIX


class RemoteTool(BaseModel):
    '''业务层可展示的目录项。示例：item.model_dump() 返回名称、用途和可用性。'''

    model_config = ConfigDict(frozen=True)
    name: str
    public_name: str
    description: str
    input_schema: dict[str, object]
    issue: str | None = None


def _fields(node: dict, root: dict, path: str, refs: tuple[str, ...] = ()) -> dict:
    '''展开本地类型引用，校验首版可移植的字段约束。示例：_fields(schema, schema, "$")。'''
    if not isinstance(node, dict):
        raise ValueError(f"{path} 需要对象形式的 Schema")
    if "$ref" in node:
        ref = node["$ref"]
        if not isinstance(ref, str) or not re.fullmatch(r"#/(?:\$defs|definitions)/[^/~]+", ref):
            raise ValueError(f"{path} 仅支持本地类型引用")
        _, group, name = ref.split("/")
        definitions = root.get(group)
        if not isinstance(definitions, dict) or name not in definitions or ref in refs:
            raise ValueError(f"{path} 包含循环或缺失的类型引用")
        if node.keys() - {"$ref", "description", "title"}:
            raise ValueError(f"{path} 引用旁包含额外约束")
        Draft7Validator.check_schema(definitions[name])
        base = _fields(definitions[name], root, path, (*refs, ref))
        return {**base, **{k: v for k, v in node.items() if k != "$ref"}}
    allowed = {
        "$schema", "$defs", "definitions", "type", "properties", "required", "items",
        "additionalProperties", "title", "description", "default", "examples", "enum",
        "const", "pattern", "minLength", "maxLength", "minimum", "maximum",
        "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems",
        "uniqueItems", "anyOf", "format",
    }
    unknown = node.keys() - allowed
    if unknown:
        raise ValueError(f"{path} 暂不支持 {sorted(unknown)[0]}")
    result = {
        k: deepcopy(v) for k, v in node.items() if k not in {"$defs", "definitions", "$schema"}
    }
    if "properties" in node:
        result["properties"] = {
            k: _fields(v, root, f"{path}.{k}", refs) for k, v in node["properties"].items()
        }
    for key in ("items", "additionalProperties"):
        if isinstance(node.get(key), dict):
            result[key] = _fields(node[key], root, f"{path}.{key}", refs)
    if "anyOf" in node:
        result["anyOf"] = [_fields(v, root, f"{path}.anyOf", refs) for v in node["anyOf"]]
    return result


def describe_remote(server: str, tool: types.Tool) -> RemoteTool:
    '''保留上游身份及诊断，名称冲突由目录统一处理。示例：describe_remote("quotes", tool)。'''
    name = TOOL_PREFIX + server + "__" + re.sub(r"[^A-Za-z0-9_-]", "_", tool.name)
    issue: str | None = None
    schema = tool.inputSchema
    try:
        if len(name) > 64:
            raise ValueError("公开名称超过 64 字符")
        Draft7Validator.check_schema(schema)
        schema = _fields(schema, schema, "$")
        if schema.get("type") != "object" or "anyOf" in schema:
            raise ValueError("顶层需要明确的对象字段")
        if "purpose" in schema.get("properties", {}) or "purpose" in schema.get("required", []):
            raise ValueError("上游 purpose 与会话扩展字段冲突")
        reserved = RUNTIME_FIELDS.intersection(schema.get("properties", {}))
        if reserved:
            raise ValueError("上游字段与宿主调用数据冲突：" + "、".join(sorted(reserved)))
    except (SchemaError, ValueError) as exc:
        issue = "输入 Schema 无效" if isinstance(exc, SchemaError) else str(exc)
    return RemoteTool(
        name=tool.name, public_name=name, description=tool.description or "",
        input_schema=schema, issue=issue,
    )


@dataclass(frozen=True)
class RemoteRequest:
    '''已校验的远端请求。ticket 只匹配本次登记，不携带连接或调用入口。'''

    service: str
    ticket: str
    arguments: dict[str, object]


def remote_spec(tool: RemoteTool, service: str) -> ToolSpec:
    '''根据 tool 和服务 ID service 建立请求定义，只捕获两个字符串。

    例如 remote_spec(tool, 'quotes') 返回带远端 Schema 的本地定义。
    重连、重新选择时分配新身份，旧请求不转给后来的同名工具。
    '''
    if type(service) is not str or not service:
        raise ValueError('MCP_SERVICE_ID_REQUIRED')
    ticket = uuid4().hex

    def forward(**arguments: object) -> RemoteRequest:
        return RemoteRequest(service, ticket, arguments)

    forward.__name__ = tool.public_name
    forward.__doc__ = tool.description
    forward.mcp_input_schema = deepcopy(tool.input_schema)
    forward.remote_ticket = ticket
    return ToolSpec("mcp." + tool.public_name, forward)
