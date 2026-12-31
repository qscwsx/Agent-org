"""建立带限定名的定义、引用与调用图，分开记录可证实的边和可能的动态目标。"""

import ast
from collections import defaultdict
from dataclasses import dataclass
from importlib.util import resolve_name
import json
from typing import TypeAlias

from sources import Settings, Source, source


Function = ast.FunctionDef | ast.AsyncFunctionDef
Edges: TypeAlias = dict[str, set[str]]


@dataclass(frozen=True)
class Symbol:
    """描述一个模块、类型、函数、常量或字段的声明位置。"""

    file: Source
    kind: str
    line: int


def _outer(name: str) -> str:
    return name.rpartition(".")[0]


def _qualified(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _qualified(node.value)
        if prefix:
            return prefix + "." + node.attr
    return ""


def _type_name(node: ast.expr | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _type_name(node.left)
    if isinstance(node, ast.Subscript):
        if _qualified(node.value).split(".")[-1] == "Optional":
            return _type_name(node.slice)
        return _qualified(node.value)
    return _qualified(node) if node else ""


class Graph:
    """保存一个快照内的定义索引和有向边，不跨快照共享状态。

    cfg 指定入口和有依据的动态关系。用 build(files, cfg) 完成收集和解析后再查询。
    """

    def __init__(self, cfg: Settings) -> None:
        self.cfg: Settings = cfg
        self.nodes: dict[str, Symbol] = {}
        self.aliases: dict[str, str] = {}
        self.types: dict[str, str] = {}
        self.elements: dict[str, str] = {}
        self.returns: dict[str, str] = {}
        self.bases: dict[str, list[str]] = {}
        self.members: Edges = defaultdict(set)
        self.validators: Edges = defaultdict(set)
        self.imports: Edges = defaultdict(set)
        self.refs: Edges = defaultdict(set)
        self.calls: Edges = defaultdict(set)
        self.possible: Edges = defaultdict(set)
        self.related: Edges = defaultdict(set)
        self.access: Edges = defaultdict(set)
        self.entries: set[str] = set()
        self.tests: set[str] = set()
        self.unknown: set[str] = set()
        self.locals: set[str] = set()
        self.scopes: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
        self.annotations: Edges = defaultdict(set)
        self.unresolved: Edges = defaultdict(set)
        self.contracts: set[str] = set()
        self.implementations: Edges = defaultdict(set)

    def bind(self, owner: str, dotted: str) -> str:
        """按词法作用域解析首段，保留后续的属性路径供再导出查询。"""
        head, _, tail = dotted.partition(".")
        origin = owner
        while owner and head:
            # 类体可见自己的名称，方法和嵌套函数的裸名称查找跳过外层类。
            if owner != origin and owner in self.bases:
                owner = _outer(owner)
                continue
            prefix = owner + "." + head
            if prefix in self.nodes or prefix in self.aliases or prefix in self.locals:
                return prefix + ("." + tail if tail else "")
            if prefix in self.types:
                return prefix + ("." + tail if tail else "")
            if owner in self.nodes and self.nodes[owner].kind == "module":
                break
            owner = _outer(owner)
        return dotted

    def resolve(self, target: str, caller: str = "") -> str:
        """展开可能跨多个包的别名，同时记录外部通过模块访问的导入别名。"""
        seen: set[str] = set()
        while target:
            if target in self.nodes and self.nodes[target].kind != "module":
                break
            prefix = target
            while prefix and prefix not in self.aliases:
                prefix = _outer(prefix)
            # 包从 .x 再导出同名 x 时目标不断变长。每条别名绑定至多展开一次。
            if not prefix or prefix in seen:
                break
            seen.add(prefix)
            if caller:
                self.access[prefix].add(caller)
            target = self.aliases[prefix] + target[len(prefix):]
        return target

    def receiver_type(self, key: str) -> str:
        """沿实例字段和工厂返回注解推断接收者，循环绑定止于已访问的字段。

        例 g.receiver_type("tests.C.worker") 可通过 self.host.open_worker() 找到返回类。
        key 是限定名，未能确定类型时返回剩余的路径，供上层记录不确定性。
        """
        seen: set[str] = set()
        key = self.resolve(key)
        while key:
            prefix = key
            while prefix not in self.types and prefix not in self.returns and prefix:
                prefix = _outer(prefix)
            if not prefix or prefix in seen:
                break
            seen.add(prefix)
            target = self.types.get(prefix) or self.returns.get(prefix, "")
            if not target:
                break
            key = self.resolve(target + key[len(prefix):])
        return key

    def member(self, cls: str, attr: str) -> str:
        """按声明顺序查找最近的重写或继承实现，避免递归访问循环的基类声明。"""
        stack = [cls]
        seen: set[str] = set()
        while stack:
            item = stack.pop()
            if item in seen:
                continue
            seen.add(item)
            target = item + "." + attr
            if target in self.nodes or target in self.types:
                return target
            stack.extend(reversed(self.bases.get(item, [])))
        return ""

    def inheritance(self) -> None:
        """先收集显式继承，再按协议成员集合关联可能的结构化实现。"""
        for cls, names in self.bases.items():
            parents = [self.resolve(name) for name in names]
            self.bases[cls] = parents
            if any(p.split(".")[-1] in {"Protocol", "ABC"} for p in parents):
                self.contracts.add(cls)
            for parent in parents:
                if parent in self.bases:
                    self.refs[cls].add(parent)
                    self.implementations[parent].add(cls)
                if parent in ("ast.NodeVisitor", "ast.NodeTransformer"):
                    for name in self.members[cls]:
                        if name.startswith("visit_") or name == "generic_visit":
                            self.refs[cls].add(cls + "." + name)
        for cls in self.bases:
            self.implementations[cls].update(closure(self.implementations, {cls}) - {cls})
        inherited = {base: set(children) for base, children in self.implementations.items()}
        for cls, parents in self.bases.items():
            for parent in parents:
                if parent not in {"pydantic.BaseModel", "yaml.SafeLoader", "yaml.Loader"}:
                    continue
                for subtype in {cls} | inherited.get(cls, set()):
                    if parent == "pydantic.BaseModel":
                        self.refs[subtype].update(self.validators.get(subtype, ()))
                    else:
                        for hook in ("construct_mapping", "construct_sequence", "construct_scalar"):
                            if hook in self.members[subtype]:
                                self.refs[subtype].add(subtype + "." + hook)
        for contract in self.contracts:
            if not any(p.endswith(".Protocol") for p in self.bases[contract]):
                continue
            methods = {m for m in self.members[contract] if not m.startswith("_")}
            if not methods:
                continue
            for cls in self.bases:
                if cls != contract and all(self.member(cls, m) for m in methods):
                    self.implementations[contract].add(cls)
        for base, classes in self.implementations.items():
            for cls in classes:
                self.related[base].add(cls)
                for method in self.members[base] & self.members[cls]:
                    declared = base + "." + method
                    override = cls + "." + method
                    self.related[declared].add(override)
                    # 实现可达时仍需保留显式的接口约束，不把结构相似当成实际继承。
                    if base in self.contracts and cls in inherited.get(base, ()):
                        self.refs[override].add(declared)


class _Index(ast.NodeVisitor):
    """第一遍收集嵌套定义与导入，避免前向引用受文件遍历顺序影响。"""

    def __init__(self, graph: Graph, file: Source) -> None:
        self.g: Graph = graph
        self.file: Source = file
        self.owner: str = file.module
        self.package: str = _outer(self.owner)
        if file.path.endswith("/__init__.py"):
            self.package = self.owner

    def _name(self, node: ast.expr | None) -> str:
        return self.g.bind(self.owner, _type_name(node))

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            name = item.asname or item.name.split(".")[0]
            self.g.aliases[self.owner + "." + name] = item.name if item.asname else name

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = resolve_name("." * node.level + (node.module or ""), self.package)
        for item in node.names:
            alias = self.owner + "." + (item.asname or item.name)
            self.g.aliases[alias] = base + "." + item.name

    def _define(self, node: ast.ClassDef | Function, kind: str) -> str:
        name = self.owner + "." + node.name
        self.g.nodes[name] = Symbol(self.file, kind, node.lineno)
        self.g.scopes[self.file.path].append((node.lineno, node.end_lineno or node.lineno, name))
        if self.owner in self.g.bases:
            self.g.members[self.owner].add(node.name)
        for dec in node.decorator_list:
            raw = _qualified(dec.func if isinstance(dec, ast.Call) else dec)
            full = self.g.resolve(self.g.bind(self.owner, raw))
            if raw in self.g.cfg.decorators or full in self.g.cfg.decorators:
                roots = self.g.tests if self.file.test else self.g.entries
                roots.add(name)
            if full.endswith(".abstractmethod"):
                self.g.contracts.add(self.owner)
            if full in {
                "pydantic.field_validator", "pydantic.model_validator",
                "pydantic.functional_validators.field_validator",
                "pydantic.functional_validators.model_validator",
            }:
                self.g.validators[self.owner].add(name)
        return name

    def _body(self, name: str, statements: list[ast.stmt]) -> None:
        old, self.owner = self.owner, name
        for stmt in statements:
            self.visit(stmt)
        self.owner = old

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        name = self._define(node, "class")
        self.g.bases[name] = [self._name(base) for base in node.bases]
        self._body(name, node.body)
        model = any(
            self.g.resolve(base) == "pydantic.BaseModel" for base in self.g.bases[name]
        )
        if model:
            self.g.refs[name].add(name + ".model_config")
        if model or any(_qualified(d.func if isinstance(d, ast.Call) else d).endswith("dataclass")
                        for d in node.decorator_list):
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    self.g.refs[name].add(name + "." + stmt.target.id)
                    # 模型构造和校验会读取字段的嵌套模型类型，普通函数注解不沿用此规则。
                    if model:
                        for part in ast.walk(stmt.annotation):
                            if isinstance(part, ast.Name):
                                self.g.refs[name].add(self._name(part))

    def visit_FunctionDef(self, node: Function) -> None:
        method = self.owner in self.g.bases
        name = self._define(node, "method" if method else "function")
        args = node.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            key = name + "." + arg.arg
            self.g.locals.add(key)
            if method and arg.arg in ("self", "cls"):
                self.g.types[key] = self.owner
            elif arg.annotation:
                self.g.types[key] = self._name(arg.annotation)
                if isinstance(arg.annotation, ast.Subscript):
                    if _qualified(arg.annotation.value).split(".")[-1] in {
                        "list", "set", "Sequence", "Iterable", "Iterator",
                    }:
                        self.g.elements[key] = self._name(arg.annotation.slice)
        if node.returns:
            self.g.returns[name] = self._name(node.returns)
        self._body(name, node.body)

    visit_AsyncFunctionDef = visit_FunctionDef

    def _store(self, target: ast.expr, value: ast.expr | None, hint: ast.expr | None) -> None:
        if isinstance(target, ast.Name):
            key = self.owner + "." + target.id
            if target.id == "__all__" and isinstance(value, (ast.Tuple, ast.List)):
                for item in value.elts:
                    if isinstance(item, ast.Constant) and isinstance(item.value, str):
                        self.g.refs[self.owner].add(self.owner + "." + item.value)
            if self.owner == self.file.module or self.owner in self.g.bases:
                if not target.id.startswith("__"):
                    alias = _qualified(hint).split(".")[-1] == "TypeAlias" if hint else False
                    kind = "type_alias" if alias else "variable"
                    self.g.nodes[key] = Symbol(self.file, kind, target.lineno)
                    if self.owner in self.g.bases and target.id.startswith("visit_"):
                        self.g.members[self.owner].add(target.id)
            else:
                self.g.locals.add(key)
        elif isinstance(target, ast.Attribute) and _qualified(target.value) == "self":
            if _outer(self.owner) not in self.g.bases:
                return
            key = _outer(self.owner) + "." + target.attr
            self.g.nodes.setdefault(key, Symbol(self.file, "attribute", target.lineno))
        else:
            return
        if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
            # 保留下游兜底构造器的类型线索，不执行条件表达式。
            value = value.values[-1]
        if isinstance(value, ast.Call) and _qualified(value.func):
            factory = self._name(value.func)
            if self.g.resolve(factory) == "importlib.import_module" and value.args:
                module = value.args[0]
                if isinstance(module, ast.Constant) and isinstance(module.value, str):
                    self.g.types[key] = resolve_name(module.value, self.package)
                    return
            if not factory.startswith(key + "."):
                self.g.types[key] = factory
        elif isinstance(value, ast.Name) and self._name(value) in self.g.types:
            self.g.types[key] = self.g.types[self._name(value)]
        elif hint is not None:
            self.g.types[key] = self._name(hint)
        elif isinstance(value, ast.Attribute) and _qualified(value):
            self.g.types[key] = self._name(value)

    def visit_For(self, node: ast.For) -> None:
        if isinstance(node.target, ast.Name):
            item = self.owner + "." + node.target.id
            self.g.locals.add(item)
            element = self.g.elements.get(self._name(node.iter))
            if element:
                self.g.types[item] = element
        self.generic_visit(node)

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            if item.optional_vars:
                self._store(item.optional_vars, item.context_expr, None)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._store(target, node.value, None)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._store(node.target, node.value, node.annotation)


def closure(edges: Edges, roots: set[str]) -> set[str]:
    """只顺着 edges 从 roots 前进。例 closure({"D": {"C"}}, {"C"}) 得到 {"C"}。"""
    seen = set(roots)
    pending = list(roots)
    while pending:
        for target in edges.get(pending.pop(), ()):
            if target not in seen:
                seen.add(target)
                pending.append(target)
    return seen


class _Links(ast.NodeVisitor):
    """第二遍仅把实际引用接到所属作用域，声明本身不让函数体可达。"""

    def __init__(self, graph: Graph, file: Source) -> None:
        self.g: Graph = graph
        self.file: Source = file
        self.owner: str = file.module
        self.package: str = _outer(file.module)
        if file.path.endswith("/__init__.py"):
            self.package = file.module

    def _edge(self, target: str, call: bool = False) -> None:
        if target not in self.g.nodes:
            return
        self.g.refs[self.owner].add(target)
        if call:
            self.g.calls[self.owner].add(target)

    def _module(self, target: str) -> None:
        while target and target not in self.g.nodes:
            target = _outer(target)
        if target and self.g.nodes[target].kind == "module":
            self._edge(target)
            if target != self.file.module:
                self.g.imports[self.file.module].add(target)

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            self._module(item.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = resolve_name("." * node.level + (node.module or ""), self.package)
        self._module(base)
        for item in node.names:
            self._module(base + "." + item.name)
            if item.name == "*":
                self._unknown(node, "通配符导入")

    def visit_If(self, node: ast.If) -> None:
        if _qualified(node.test).split(".")[-1] == "TYPE_CHECKING":
            for stmt in node.orelse:
                self.visit(stmt)
            return
        if isinstance(node.test, ast.Compare) and _qualified(node.test.left) == "__name__":
            if any(isinstance(c, ast.Constant) and c.value == "__main__"
                   for c in node.test.comparators):
                if not self.file.test:
                    self.g.entries.add(self.owner)
        self.generic_visit(node)

    def _body(self, node: ast.ClassDef | Function) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        if isinstance(node, Function):
            for default in [*node.args.defaults, *node.args.kw_defaults]:
                if default:
                    self.visit(default)
        old = self.owner
        self.owner += "." + node.name
        if isinstance(node, Function):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                self._annotation(arg.annotation)
            self._annotation(node.returns)
        for stmt in node.body:
            self.visit(stmt)
        self.owner = old

    visit_ClassDef = _body
    visit_FunctionDef = _body
    visit_AsyncFunctionDef = _body

    def _annotation(self, annotation: ast.expr | None) -> None:
        if annotation:
            for part in ast.walk(annotation):
                if isinstance(part, ast.Name | ast.Attribute):
                    self.g.annotations[self.owner].add(self._target(part))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._annotation(node.annotation)
        if node.value:
            self.visit(node.value)

    def _unknown(self, node: ast.AST, reason: str) -> None:
        self.g.unknown.add(f"{self.file.path}:{node.lineno} {self.owner} {reason}")

    def _receiver(self, expr: ast.expr) -> str:
        g = self.g
        if isinstance(expr, ast.Call) and _qualified(expr.func) == "super":
            return next(iter(g.bases.get(_outer(self.owner), [])), "")
        raw = expr.func if isinstance(expr, ast.Call) else expr
        key = self._target(raw)
        return g.receiver_type(key)

    def _member(self, cls: str, attr: str, dispatch: bool = True) -> str:
        g = self.g
        if cls in g.bases:
            found = g.member(cls, attr)
            for sub in g.implementations.get(cls, ()) if dispatch else ():
                override = g.member(sub, attr)
                if override and override != found:
                    g.possible[self.owner].add(override)
            return found
        if cls:
            return g.resolve(cls + "." + attr, self.owner)
        return ""

    def _target(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self.g.resolve(self.g.bind(self.owner, node.id), self.owner)
        if isinstance(node, ast.Attribute):
            expr = node.value
            exact = isinstance(expr, ast.Call) and (
                _qualified(expr.func) == "super" or self._target(expr.func) in self.g.bases
            )
            return self._member(self._receiver(expr), node.attr, not exact)
        return ""

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._edge(self._target(node))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            target = self._target(node)
            self._edge(target)
            if target not in self.g.nodes and self._receiver(node.value) not in self.g.bases:
                self.g.unresolved[self.owner].add(node.attr)
        self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Call) and self._target(node.func.func) == "getattr":
            args = node.func.args
            if len(args) >= 2 and isinstance(args[1], ast.Constant):
                if isinstance(args[1].value, str):
                    self._edge(self._member(self._receiver(args[0]), args[1].value), True)
        target = self._target(node.func)
        self._edge(target, True)
        if target in self.g.bases:
            self._edge(self.g.member(target, "__init__"), True)
        if target in ("getattr", "setattr", "hasattr") and len(node.args) >= 2:
            attr = node.args[1]
            cls = self._receiver(node.args[0])
            if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                member = self._member(cls, attr.value)
                self._edge(member)
                if member not in self.g.nodes:
                    self.g.unresolved[self.owner].add(attr.value)
            else:
                self._unknown(node, "反射名称未知")
                for name in self.g.members.get(cls, ()):
                    self.g.possible[self.owner].add(cls + "." + name)
        if target in ("importlib.import_module", "__import__") and node.args:
            name = node.args[0]
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                self._module(resolve_name(name.value, self.package))
            else:
                self._unknown(node, "动态导入需核对清单或配置")
        self.generic_visit(node)


def _manifest(g: Graph, path: str, text: str) -> None:
    if not path.endswith("/tools/builtin/manifest.json"):
        return
    package = source(path, text).module.removesuffix(".manifest")
    rows = json.loads(text)
    if not isinstance(rows, dict) or not isinstance(rows.get("plugins"), list):
        raise ValueError(f"{path} 缺少插件列表")
    for row in rows["plugins"]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str) for k in ("module", "function_name")
        ):
            raise ValueError(f"{path} 无效的工具入口")
        g.entries.add(f"{package}.{row['module']}.{row['function_name']}")


def build(files: dict[str, str], cfg: Settings) -> Graph:
    """从 files 的相对路径和源码、cfg 的入口与动态边建立图，语法错误直接上报。

    例如 build({"src/m.py": "def f(): pass"}, cfg).nodes 含 m 和 m.f。
    """
    g = Graph(cfg)
    trees: list[tuple[Source, ast.Module]] = []
    for path, text in sorted(files.items()):
        if not path.endswith(".py"):
            _manifest(g, path, text)
            continue
        file = source(path, text)
        mod = file.module
        if mod in g.nodes:
            raise ValueError(f"模块名重复 {mod}，请核对 {path}")
        tree = ast.parse(text, filename=path)
        g.nodes[mod] = Symbol(file, "module", 1)
        _Index(g, file).visit(tree)
        trees.append((file, tree))
        if mod.endswith(".__main__") or mod == "__main__":
            g.entries.add(mod)
    # __all__ 中的导出名需要解析。后续导入边已经指向模块，不能再按同名导出替换。
    for owner, refs in g.refs.items():
        g.refs[owner] = {g.resolve(name, owner) for name in refs}
    g.inheritance()
    for file, tree in trees:
        _Links(g, file).visit(tree)
    for key, sym in g.nodes.items():
        if sym.file.test:
            g.tests.add(key)
        if sym.kind == "module":
            parent = _outer(key)
            if parent in g.nodes:
                g.refs[key].add(parent)
            if key + ".__getattr__" in g.nodes:
                g.refs[key].add(key + ".__getattr__")
        elif sym.kind == "method":
            g.refs[key].add(_outer(key))
            if key.split(".")[-1].startswith("__"):
                g.refs[_outer(key)].add(key)
    for owner, target in cfg.dynamic:
        if owner in g.nodes and target in g.nodes:
            g.refs[owner].add(target)
            g.calls[owner].add(target)
        else:
            g.unknown.add(f"动态边端点不在索引中 {owner} → {target}")
    for start in cfg.entries + cfg.public:
        g.entries.add(g.resolve(start))
    g.tests.update(cfg.test_entries)
    for owner, annotations in g.annotations.items():
        for name in annotations:
            if name in g.nodes and g.nodes[name].kind == "type_alias":
                g.refs[owner].add(name)
    for refs in g.refs.values():
        refs.intersection_update(g.nodes)
    for root in [g.entries, g.tests]:
        for key in list(root):
            if key in g.nodes:
                root.add(g.nodes[key].file.module)
            else:
                g.unknown.add(f"入口不在索引中 {key}")
                root.discard(key)
    return g
