"""检查能力层全部 Python 模块的依赖方向、协调职责和类规模。"""
import ast
from collections.abc import Iterator, Mapping
from dataclasses import fields, is_dataclass
from functools import partial
from types import FunctionType, MethodType, ModuleType
from importlib.util import resolve_name
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1] / 'src/agent_org/harness/capabilities'
BASE = 'agent_org.harness.capabilities'
SHARED = (
    'agent_org.harness.configuration', 'agent_org.harness.context.messages',
    'agent_org.harness.plugin_metadata', 'agent_org.harness.log',
    'agent_org.harness.model.image_base64', 'agent_org.harness.model.browser_paths',
    'agent_org.sandbox.operations', 'agent_org.sandbox.session',
)
UPPER = {
    'WorkerRuntime', 'WorkerTools', 'WorkerSnapshot', 'ToolScope', 'Host', 'AgentLoop',
    'ConversationSession', 'Router', 'MCPServices', 'SkillState', 'PluginBindings',
    'worker', 'worker_runtime', 'worker_tools', 'host', 'worker_state', 'owns_scope',
    'open_worker', 'close_worker', 'attach_mcp', 'detach_mcp', 'claim_history',
    'configure_plugins', 'register_skills', 'register_tools', 'on_skill_read',
    'register_plugin', 'replace_tool_set', 'validate_catalog', 'read_skill',
    'Worker', 'WorkerState', 'ToolPluginSession', 'open_mcp', 'attach_sandbox', 'bind_history',
    'add_cleanup', 'interrupt_calls', 'get_tools', 'available_tools', 'get_skill_descriptions',
    'bind_skill_tools', 'release_skill_tools', 'get_skill_path', 'active_skill_ids',
    'describe_tools', 'tool_context', 'environment_for', 'before_tool_batch', 'restrict_tools',
    'add_batch_hook', 'configure_tools', 'install_local', 'plugin_details',
}
COMPONENTS = {
    'CapabilityManager': 'manager', 'SkillManager': 'skills', 'PluginManager': 'plugins',
    'ToolAdapter': 'tools.adapter', 'ToolRegistry': 'tools.registry',
    'ToolNamespace': 'tools.registry',
}
ROLES = ('manager', 'skills', 'plugins', 'mcp', 'tools.adapter', 'tools.registry')
# 协调器只允许调用已审查的装配、交接与清理接口。新增业务必须归属组件。
ORCHESTRATION = {
    'claim', 'tuple', 'frozenset', 'SkillManager', 'PluginManager', 'ToolRegistry', 'ExitStack',
    'check_tool_fields',
    '_discover', 'factory_for', 'verify_sources', 'directory_source', 'callback',
    '_publish', 'tool_spec', '_legacy', 'builtin_definitions',
    '_register', 'index', 'packages', 'get', '_mount', 'close', 'describe_plugin',
    'register', 'legacy_entries', 'load_local', 'append', 'ToolPluginContext', 'prepare',
    'pop_all', 'check_unload', 'set', 'pop', 'clear',
}


def role(path: str) -> str:
    """识别受保护的组件和它的子模块。例如 skills.loader 归入 skills。"""
    return next((r for r in ROLES if path == r or path.startswith(r + '.')), path)


def imports(tree: ast.Module, package: str) -> Iterator[tuple[int, str]]:
    """解析所有层级的绝对、相对、别名、条件导入与动态导入。"""
    aliases = {'__import__', 'import_module'}
    for item in ast.walk(tree):
        if isinstance(item, ast.ImportFrom):
            raw = '.' * item.level + (item.module or '')
            module = resolve_name(raw, package) if item.level else raw
            for entry in item.names:
                if module == 'importlib' and entry.name == 'import_module':
                    aliases.add(entry.asname or entry.name)
                yield item.lineno, f'{module}.{entry.name}'
        elif isinstance(item, ast.Import):
            for entry in item.names:
                yield item.lineno, entry.name
    for item in ast.walk(tree):
        if not isinstance(item, ast.Call):
            continue
        name = ast.unparse(item.func).split('.')[-1]
        if name not in aliases:
            continue
        first = item.args[0] if item.args else None
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            yield item.lineno, resolve_name(first.value, package)
        elif not (
            package == BASE + '.tools.builtin'
            and isinstance(first, ast.JoinedStr)
            and len(first.values) >= 2
            and isinstance(first.values[0], ast.FormattedValue)
            and ast.unparse(first.values[0].value) == '__package__'
            and isinstance(first.values[1], ast.Constant)
            and first.values[1].value == '.'
        ):
            yield item.lineno, '<动态导入>'


def dependency(source: str, target: str) -> str | None:
    if target == '<动态导入>':
        return '动态导入无法确定依赖'
    if target == BASE or target.startswith(BASE + '.'):
        path = target.removeprefix(BASE).lstrip('.')
        other = role(path)
        if source == 'manager':
            return None
        if not source and other == 'manager':
            return None
        if not path or path == 'CapabilityManager' or (other in ROLES and source != other):
            return '同级或反向依赖'
    elif target.split('.')[0] == 'agent_org':
        if not any(target == p or target.startswith(p + '.') for p in SHARED):
            return '上层依赖'
    return None


def identifiers(tree: ast.Module) -> Iterator[tuple[int, str]]:
    """同时检查对象成员、参数、别名、字符串注解、反射名称和类型注释。"""
    for item in ast.walk(tree):
        if isinstance(item, ast.Name):
            yield item.lineno, item.id
        elif isinstance(item, ast.Attribute):
            yield item.lineno, item.attr
        elif isinstance(item, ast.arg):
            yield item.lineno, item.arg
        elif isinstance(item, ast.alias):
            yield item.lineno, item.name.split('.')[-1]
        elif isinstance(item, ast.keyword) and item.arg:
            yield item.lineno, item.arg
        if comment := getattr(item, 'type_comment', None):
            for name in re.findall(r'\w+', comment):
                yield item.lineno, name
        if (
            isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
            and item.func.id in {'getattr', 'setattr', 'hasattr'} and len(item.args) > 1
            and isinstance(item.args[1], ast.Constant) and isinstance(item.args[1].value, str)
        ):
            yield item.lineno, item.args[1].value
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            value = item.value
            if value in UPPER - {'host', 'worker'} or value in COMPONENTS:
                yield item.lineno, value
        annotations = (getattr(item, 'annotation', None), getattr(item, 'returns', None))
        for annotation in annotations:
            if annotation:
                for name in re.findall(r'\w+', ast.unparse(annotation)):
                    yield item.lineno, name


def class_limits(node: ast.ClassDef) -> Iterator[tuple[int, str]]:
    """按语法节点计数，中文说明、空行和换行不计入规模。"""
    methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    count = sum(
        isinstance(n, ast.stmt)
        and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))
        for n in ast.walk(node)
    )
    coordinator = node.name == 'CapabilityManager'
    max_methods, max_statements = (10, 85) if coordinator else (15, 120)
    if len(methods) > max_methods or count > max_statements:
        yield node.lineno, f'类规模过大 {node.name}，方法 {len(methods)}，语句 {count}'
    for method in methods:
        branches = sum(
            isinstance(n, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp,
                           ast.comprehension, ast.match_case, ast.BoolOp))
            for n in ast.walk(method)
        )
        if branches > (8 if coordinator else 16):
            yield method.lineno, f'方法分支过多 {node.name}.{method.name}，分支 {branches}'


def check(relative: Path, source: str) -> list[str]:
    """分析单个文件。例如 check(Path('skills/extra.py'), text) 返回带行号的违例。"""
    parts = relative.with_suffix('').parts
    module = '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)
    current = role(module)
    package = '.'.join((BASE, *parts[:-1]))
    tree = ast.parse(source, filename=str(relative), type_comments=True)
    issues: set[tuple[int, str]] = set()
    for line, target in imports(tree, package):
        if reason := dependency(current, target):
            issues.add((line, f'{reason} {target}'))
    for line, name in identifiers(tree):
        token = name.strip('_')
        if token in UPPER:
            issues.add((line, '上层接口 ' + name))
        owner = COMPONENTS.get(token)
        if owner and current != owner and current != 'manager' and not (
            module == '' and token == 'CapabilityManager'
        ):
            issues.add((line, '同级组件 ' + name))
    for item in ast.walk(tree):
        if isinstance(item, ast.Constant) and item.value == 'bind_tool_adapter':
            issues.add((item.lineno, '能力层不得按名称查找旧插件身份回调'))
        if isinstance(item, ast.ClassDef):
            issues.update(class_limits(item))
            if item.name.endswith(('Manager', 'Registry', 'Adapter')):
                if COMPONENTS.get(item.name) != current:
                    issues.add((item.lineno, '未声明组件归属 ' + item.name))
        if isinstance(item, ast.Attribute):
            receiver = ast.unparse(item.value).split('.')[-1].strip('_')
            peers = {
                'registry': 'tools.registry', 'adapter': 'tools.adapter',
                'skill_manager': 'skills', 'plugin_manager': 'plugins',
                'tool_registry': 'tools.registry', 'tool_adapter': 'tools.adapter',
                'skills': 'skills', 'plugins': 'plugins', 'capabilities': 'manager',
            }
            if receiver in {'state', 'runtime', 'ctx', 'context'} and item.attr in {
                'scope', 'engine', 'capabilities', 'plugins', 'skills', 'worker_id', 'registry',
            }:
                issues.add((item.lineno, '上层对象访问 ' + ast.unparse(item)))
            if receiver == 'capabilities' and item.attr == 'tools' and current == 'mcp':
                continue  # MCP 握手响应的协议字段。
            if receiver in peers and current not in ('manager', peers[receiver]):
                issues.add((item.lineno, '同级调用 ' + ast.unparse(item)))
        if module == 'manager' and isinstance(item, ast.Call):
            target = ast.unparse(item.func).split('.')[-1]
            if target not in ORCHESTRATION:
                issues.add((item.lineno, '协调器包含未审查的调用 ' + target))
    return [f'{relative}:{line} {reason}' for line, reason in sorted(issues)]


def check_wiring(root: Path = ROOT.parent) -> list[str]:
    """读取 root 下的装配点。默认检查当前 Harness，例 check_wiring() 返回违例列表。"""
    return check_wiring_sources({
        name: (root / name).read_text(encoding='utf-8-sig') for name in WIRING
    })


WIRING: dict[str, str | None] = {
    'worker_plugins.py': 'skills', 'worker_skills.py': 'plugins', 'runtime.py': None,
}


def check_wiring_sources(sources: Mapping[str, str]) -> list[str]:
    """检查快照内装配点的同级访问和旧回调，避免把历史版本与工作区混用。

    sources 按文件名提供源码，调用方负责选择范围。语法错误直接上报。
    例如 check_wiring_sources({'runtime.py': 'offer.bind'}) 返回一项违例。
    """
    problems: list[str] = []
    for name, text in sources.items():
        forbidden = WIRING[name]
        file = Path(name)
        tree = ast.parse(text, filename=name)
        for node in ast.walk(tree):
            if forbidden and isinstance(node, ast.Attribute):
                if node.attr == forbidden:
                    problems.append(f'{file.name}:{node.lineno} 访问同级 {forbidden}')
            if forbidden and isinstance(node, ast.ImportFrom):
                if (node.module or '').split('.')[-1] == 'worker_' + forbidden:
                    problems.append(f'{file.name}:{node.lineno} 引用了同级模块')
            if isinstance(node, ast.Attribute) and ast.unparse(node) == 'offer.bind':
                problems.append(f'{file.name}:{node.lineno} 旧插件绑定入口已移除')
    return problems


def captured_upper(value: object) -> list[str]:
    '''检查具体对象持有的实例、绑定方法、闭包、默认参数和偏函数。

    例如 captured_upper(spec.function) 返回通向上层的路径。跳过模块全局表和解释器栈，
    避免把同一进程已导入的模块误认为当前对象的持有关系。
    '''
    pending = [('入口', value)]
    seen: set[int] = set()
    found: list[str] = []
    while pending:
        path, item = pending.pop()
        if id(item) in seen or isinstance(item, (type, ModuleType)):
            continue
        seen.add(id(item))
        if type(item).__name__ in UPPER:
            found.append(f'{path} -> {type(item).__name__}')
            continue
        if isinstance(item, MethodType):
            pending.append((path + '.__self__', item.__self__))
            pending.append((path + '.__func__', item.__func__))
        elif isinstance(item, FunctionType):
            pending.append((path + '.defaults', item.__defaults__))
            pending.append((path + '.kwdefaults', item.__kwdefaults__))
            for name, cell in zip(item.__code__.co_freevars, item.__closure__ or ()):
                try:
                    pending.append((path + '.closure.' + name, cell.cell_contents))
                except ValueError:
                    continue  # 尚未写入的闭包槽。
        elif isinstance(item, partial):
            pending.extend([
                (path + '.func', item.func), (path + '.args', item.args),
                (path + '.keywords', item.keywords),
            ])
        elif isinstance(item, Mapping):
            pending.extend((path + '[值]', child) for child in item.values())
            pending.extend((path + '[键]', key) for key in item)
        elif isinstance(item, (tuple, list, set, frozenset)):
            pending.extend((path + '[]', child) for child in item)
        if is_dataclass(item):
            pending.extend(
                (path + '.' + field.name, getattr(item, field.name)) for field in fields(item)
            )
        if hasattr(item, '__dict__'):
            pending.extend((path + '.' + k, v) for k, v in vars(item).items())
    return found


def scan(root: Path = ROOT) -> list[str]:
    """递归检查 root 下全部模块，默认使用仓库能力层。空目录也视为失败。"""
    files = sorted(root.rglob('*.py'))
    if not files:
        return ['没有找到能力模块']
    return [
        issue for file in files
        for issue in check(file.relative_to(root), file.read_text(encoding='utf-8-sig'))
    ]


if __name__ == '__main__':
    problems = scan() + check_wiring()
    print('\n'.join(problems) if problems else '能力层依赖和类规模检查通过')
    sys.exit(bool(problems))
