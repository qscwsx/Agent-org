"""把当前分析的直接调用和可能分派写成无需联网的交互图。"""

import json
from pathlib import Path

from diagnostics import Analysis
from sources import SKILL


def write_graph(
    analysis: Analysis, paths: set[str], output: Path, mode: str, exclude_tests: bool = False
) -> None:
    """将 analysis 中属于 paths 的节点写到 output，mode 标记审计范围。

    exclude_tests 默认关闭，开启时在图中注明测试文件过滤条件。
    例 write_graph(result, paths, Path("var/calls.html"), "all") 生成独立 HTML。
    只更新本工具生成的图，不覆盖其他文件。
    """
    template = (SKILL / "graph.html").read_text(encoding="utf-8")
    if output.suffix.lower() != ".html" or output.is_symlink():
        raise ValueError("调用图输出必须是普通 .html 文件")
    if output.exists():
        with output.open(encoding="utf-8") as stream:
            if stream.readline() != template.splitlines(keepends=True)[0]:
                raise ValueError("目标已存在且不是本工具生成的调用图")
    graph = analysis.graph
    types = {"function", "method", "class", "module"}
    names = {
        name for name, sym in graph.nodes.items()
        if sym.file.path in paths and sym.kind in types
    }
    nodes = []
    for name in sorted(names):
        sym = graph.nodes[name]
        status = "dead"
        if sym.file.test:
            status = "test"
        elif name in analysis.live:
            status = "live"
        elif name in analysis.possible:
            status = "maybe"
        elif name in analysis.tested:
            status = "tested"
        elif mode == "scope":
            status = "local"
        island = analysis.islands.get(name, "")
        nodes.append({
            "name": name, "kind": sym.kind, "status": status,
            "path": f"{sym.file.path}:{sym.line}", "island": island,
            "calls": sorted(graph.calls.get(name, set()) & names),
            "possible": sorted(graph.possible.get(name, set()) & names),
        })
    # 源码路径可来自不受信任的仓库，避免 JSON 结束当前 script 元素。
    data = {"mode": mode, "nodes": nodes, "excludeTests": exclude_tests}
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(template.replace("__GRAPH_DATA__", payload), encoding="utf-8", newline="\n")
