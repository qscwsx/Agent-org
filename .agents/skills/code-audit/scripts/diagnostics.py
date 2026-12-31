"""计算生产与测试可达集、孤岛和模块循环，合并项目规则与第三方告警。"""

from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import subprocess
import sys

from sources import SKILL, Settings, Source
from symbols_graph import Edges, Graph, build, closure


@dataclass
class Finding:
    """一条可独立比较的诊断。行号和证据变化不会产生新的符号身份。"""

    rule: str
    symbol: str
    kind: str
    file: str
    line: int
    reason: str
    callers: list[str] = field(default_factory=list)
    callees: list[str] = field(default_factory=list)
    island: str | None = None
    evidence: list[str] = field(default_factory=list)

    def identity(self) -> tuple[str, str, str, str]:
        detail = self.reason if self.rule in {"boundary", "cycle"} else ""
        return self.rule, self.file, self.symbol, detail


def reverse(edges: Edges) -> Edges:
    """反转直接边，例 reverse({"a": {"b"}})["b"] 等于 {"a"}。"""
    result: Edges = defaultdict(set)
    for start, targets in edges.items():
        for target in targets:
            result[target].add(start)
    return result


def _potential(g: Graph, roots: set[str], certain: set[str]) -> dict[str, str]:
    """沿可能的调用和后续引用传播不确定性，记录每个候选的首条证据。

    roots 分别取生产或测试已知可达集，certain 中的节点已有确定路径，不重复入队。
    未知接收者只能产生同一源码域内的候选，不能将猜测写成真实调用。
    """
    by_name: dict[tuple[bool, str], set[str]] = defaultdict(set)
    for name, node in g.nodes.items():
        if not node.file.test and node.kind in ("method", "attribute"):
            by_name[node.file.path.startswith(".agents/"), name.rpartition(".")[2]].add(name)
    reasons: dict[str, str] = {}
    pending = deque(sorted(roots))
    while pending:
        owner = pending.popleft()
        candidates: dict[str, str] = {}
        if owner not in roots:
            candidates.update(dict.fromkeys(g.refs.get(owner, ()), "不确定路径的下游引用"))
        candidates.update(dict.fromkeys(g.annotations.get(owner, ()), "类型注解引用"))
        candidates.update(dict.fromkeys(g.possible.get(owner, ()), "动态分派或反射"))
        domain = g.nodes[owner].file.path.startswith(".agents/")
        for attr in g.unresolved.get(owner, ()):
            # 每个名字只需展开一次，避免对同一批候选重复扫描。
            for key in by_name.pop((domain, attr), ()):
                candidates.setdefault(key, "同名成员的接收者类型未知")
        for key in sorted(candidates):
            if key not in g.nodes or key in certain or key in reasons:
                continue
            reasons[key] = f"{candidates[key]} ← {owner}"
            pending.append(key)
    return reasons


def _islands(graph: Graph, dead: set[str]) -> dict[str, str]:
    # 只有先去除可达节点，再忽略方向，才不会沿公用函数把不同孤岛连起来。
    links: Edges = defaultdict(set)
    for key in dead:
        peers = graph.refs.get(key, set()) | graph.related.get(key, set())
        if graph.nodes[key].kind in ("method", "attribute"):
            peers = peers | {key.rpartition(".")[0]}
        for other in peers & dead:
            links[key].add(other)
            links[other].add(key)
    ids: dict[str, str] = {}
    for key in sorted(dead):
        if key not in ids:
            for item in closure(links, {key}):
                ids[item] = "island:" + key
    return ids


def _closed_path(edges: Edges, group: set[str], start: str) -> list[str]:
    """从目标模块出发，在同一强连通分量内寻找经过它的闭环。"""
    pending = deque([start])
    previous = {start: start}
    while pending:
        current = pending.popleft()
        for key in sorted(edges[current] & group):
            if key == start and current != start:
                path = [start, current]
                while path[-1] != start:
                    path.append(previous[path[-1]])
                return path[::-1]
            if key not in previous:
                previous[key] = current
                pending.append(key)
    raise ValueError(f"未能还原强连通分量中的闭环 {start}")


def _cycles(edges: Edges, focus: set[str] | None) -> list[list[str]]:
    """先在完整导入图中找强连通分量，再按目标选取每组的闭环起点。"""
    order: list[str] = []
    visited: set[str] = set()
    for start in sorted(edges):
        stack = [(start, False)]
        while stack:
            key, finish = stack.pop()
            if finish:
                order.append(key)
            elif key not in visited:
                visited.add(key)
                stack.append((key, True))
                stack.extend((i, False) for i in sorted(edges.get(key, ())))
    incoming = reverse(edges)
    seen: set[str] = set()
    result: list[list[str]] = []
    for start in reversed(order):
        if start in seen:
            continue
        group = {start}
        todo = [start]
        while todo:
            for key in incoming[todo.pop()] - group - seen:
                group.add(key)
                todo.append(key)
        seen.update(group)
        if len(group) < 2:
            continue
        eligible = group if focus is None else group & focus
        if eligible:
            result.append(_closed_path(edges, group, min(eligible)))
    return result


def _boundaries(files: dict[str, str]) -> list[Finding]:
    """仅加载本 Skill 随仓库提供的规则，历史快照和用户选择的目标一律作为文本输入。"""
    path = SKILL.parents[2] / "tests/check_capabilities.py"
    spec = spec_from_file_location("audit_boundaries", path)
    if spec is None or spec.loader is None:
        raise ValueError("无法读取能力层规则")
    checks = module_from_spec(spec)
    spec.loader.exec_module(checks)
    harness = "src/agent_org/harness/"
    base = harness + "capabilities/"
    messages = []
    for name, text in files.items():
        if name.startswith(base) and name.endswith(".py"):
            messages.extend((base, m) for m in checks.check(Path(name[len(base):]), text))
    wiring = {f: files[harness + f] for f in checks.WIRING if harness + f in files}
    messages.extend((harness, m) for m in checks.check_wiring_sources(wiring))
    result = []
    for folder, message in messages:
        file, _, detail = message.partition(":")
        line, _, reason = detail.partition(" ")
        name = folder + Path(file).as_posix()
        result.append(Finding("boundary", name, "module", name, int(line), reason))
    return result


def _ruff(file: Source) -> list[Finding]:
    # 通过标准输入传入同一份源码，避免 Ruff 自行发现其他文件或读取项目配置。
    exe = Path(sys.executable).with_name("ruff.exe" if sys.platform == "win32" else "ruff")
    proc = subprocess.run(
        [str(exe), "check", "--isolated", "--no-cache", "--select", "F401,F841",
         "--output-format", "json", "--stdin-filename", file.path, "-"],
        input=file.text, text=True, encoding="utf-8", capture_output=True, check=False,
    )
    if proc.returncode not in (0, 1):
        raise ValueError(f"Ruff 检查失败 {file.path} {proc.stderr}")
    result = []
    for row in json.loads(proc.stdout):
        location = row["location"]
        line = location["row"]
        start = location["column"] - 1
        end = row["end_location"]["column"] - 1
        token = file.text.splitlines()[line - 1][start:end].split()[-1]
        kind = "import" if row["code"] == "F401" else "local"
        name = file.module + "." + token.split(".")[-1]
        result.append(Finding(row["code"], name, kind, file.path, line, row["message"]))
    return result


def _external(graph: Graph, files: list[Source]) -> tuple[list[Finding], dict[str, str]]:
    import vulture

    scan = vulture.Vulture()
    for file in files:
        scan.scan(file.text, filename=file.path)
    locations = {(s.file.path, s.line, k.split(".")[-1]): k for k, s in graph.nodes.items()}
    hints = {}
    for item in scan.get_unused_code(min_confidence=60):
        key = locations.get((Path(item.filename).as_posix(), item.first_lineno, item.name))
        if key:
            hints[key] = f"Vulture {item.typ} {item.confidence}%"
    results = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for rows in pool.map(_ruff, files):
            for row in rows:
                # 索引先记录外层再记录内层，反向找最小作用域。行号仅用于定位。
                for first, last, owner in reversed(graph.scopes[row.file]):
                    if first <= row.line <= last:
                        row.symbol = owner + "." + row.symbol.rpartition(".")[2]
                        break
                users = graph.access.get(row.symbol, set())
                if row.kind == "import" and users:
                    row.rule = "reexport"
                    row.reason = "存在模块属性访问，保留导入并复核导出约定"
                    row.evidence = sorted(users)
                results.append(row)
    return results, hints


class Analysis:
    """保存一次分析的符号状态和证据，文本、JSON 和调用图共用此结果。

    files 是快照，cfg 是对应版本的配置，local 表示不读取包外源码。
    cycle_paths 可指定跨模块核对的目标文件，默认从每个循环分量中选一个代表。
    例如 Analysis(files, cfg, False).findings 返回全量候选。分析失败由命令行上报。
    """

    def __init__(
        self, files: dict[str, str], cfg: Settings, local: bool,
        *, cycle_paths: set[str] | None = None,
    ) -> None:
        self.graph: Graph = build(files, cfg)
        g = self.graph
        self.skipped: list[str] = []
        self.findings: list[Finding] = []
        self.suppressed: dict[str, str] = {}
        self.live: set[str] = closure(g.refs, g.entries)
        self.tested: set[str] = closure(g.refs, g.tests) - self.live
        production = _potential(g, self.live, self.live)
        tests = _potential(g, self.tested, self.live | self.tested)
        self.reasons: dict[str, str] = {k: "测试路径 " + v for k, v in tests.items()}
        self.reasons.update(production)
        self.possible: set[str] = set(self.reasons)
        self.production: set[str] = {k for k, v in g.nodes.items() if not v.file.test}
        dead = self.production - self.live - self.possible - self.tested
        self.islands: dict[str, str] = _islands(g, dead)
        self.incoming: Edges = reverse(g.calls)
        modules = [v.file for v in g.nodes.values() if v.kind == "module" and not v.file.test]
        checks, hints = _external(g, modules)
        self.findings.extend(checks)
        self._symbols(local, hints)
        focus = None
        if cycle_paths is not None:
            focus = {m.file.module for m in g.nodes.values() if m.file.path in cycle_paths}
        for cycle in _cycles(g.imports, focus):
            node = g.nodes[cycle[0]]
            self.findings.append(Finding(
                "cycle", cycle[0], "module", node.file.path, 1, " → ".join(cycle)
            ))
        if local:
            self.skipped.extend(["范围外引用和测试", "跨范围循环", "能力层全包检查", "过期豁免"])
        else:
            self.findings.extend(_boundaries(files))
        self._exemptions(cfg, local)

    def _symbols(self, local: bool, hints: dict[str, str]) -> None:
        g = self.graph
        relations = reverse(g.related)
        for key in sorted(self.production - self.live):
            sym = g.nodes[key]
            evidence = []
            if key in hints:
                evidence.append(hints[key])
            peers = g.related.get(key, set()) | relations[key]
            if peers:
                evidence.append("继承、重写或协议候选 " + ", ".join(sorted(peers)))
            kind = "interface" if key in g.contracts else sym.kind
            if key in self.possible:
                rule, reason = "uncertain", self.reasons[key]
            elif key in self.tested:
                rule, reason = "test_only", "仅从测试入口可达"
            elif local:
                rule, reason = "local", "范围内未见入口路径，外部引用未知"
            else:
                rule, reason = "unreachable", "未发现从已知生产或测试入口到达的路径"
            if key in self.tested and key in self.possible:
                evidence.append("存在测试路径")
            if sym.kind in ("attribute", "variable"):
                evidence.append("字段和数据绑定可能被框架间接读取")
            self.findings.append(Finding(
                rule, key, kind, sym.file.path, sym.line, reason,
                sorted(self.incoming[key]), sorted(g.calls.get(key, ())),
                self.islands.get(key), evidence,
            ))

    def _exemptions(self, cfg: Settings, local: bool) -> None:
        kept = []
        for row in self.findings:
            if row.symbol in cfg.exemptions and row.rule not in ("cycle", "boundary", "reexport"):
                self.suppressed[row.symbol] = cfg.exemptions[row.symbol]
            else:
                kept.append(row)
        if not local:
            for key in cfg.exemptions.keys() - self.suppressed.keys():
                sym = self.graph.nodes.get(key)
                kept.append(Finding(
                    "stale_exemption", key, "config", sym.file.path if sym else "",
                    sym.line if sym else 0, "未匹配候选的豁免 " + cfg.exemptions[key]
                ))
        self.findings = kept
