"""从仓库根目录运行的只读代码审计入口，支持 Git 增量比较、局部分析及离线调用图。"""

from argparse import ArgumentParser, Namespace
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path
import sys

from diagnostics import Analysis, Finding
from sources import CONFIG, Settings, baseline, targets, working
from visual import write_graph


def _arguments() -> Namespace:
    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--changed", action="store_true", help="只报相对基线的新增项（默认）")
    modes.add_argument("--all", action="store_true", help="检查全部源码")
    modes.add_argument("--scope", action="append", help="限定文件、目录或包，可重复")
    parser.add_argument("--cross-check", action="store_true", help="允许查询指定范围外的引用")
    parser.add_argument("--exclude-tests", action="store_true", help="跳过文件名以 test 开头的源码")
    parser.add_argument("--base", help="增量比较的 Git 版本，默认 HEAD")
    parser.add_argument("--config", type=Path, help="替换项目配置的 TOML 路径")
    parser.add_argument("--json", action="store_true", help="输出结构化报告")
    parser.add_argument("--graph", type=Path, help="另存可交互的 HTML 调用图")
    parser.add_argument("--fail-on-findings", action="store_true", help="有候选时返回 1")
    args = parser.parse_args()
    if args.cross_check and not args.scope:
        parser.error("--cross-check 需要 --scope")
    if args.base and (args.scope or args.all):
        parser.error("--base 仅用于增量检查")
    return args


def _delta(current: list[Finding], old: list[Finding]) -> list[Finding]:
    # 使用多重集，保留同一限定名下新增的重复违例，忽略纯行号移动。
    previous = Counter(item.identity() for item in old)
    added = []
    for item in current:
        key = item.identity()
        if previous[key]:
            previous[key] -= 1
        else:
            added.append(item)
    return added


def _audit(args: Namespace) -> tuple[dict[str, object], list[Finding]]:
    root = Path.cwd()
    config = args.config or root / CONFIG
    cfg = Settings.parse(config.read_text(encoding="utf-8-sig"))
    if args.exclude_tests:
        cfg = cfg.without_tests()
    scopes = args.scope or []
    local = bool(scopes) and not args.cross_check
    if args.all:
        mode = "all"
    elif scopes:
        mode = "cross-check" if args.cross_check else "scope"
    else:
        mode = "changed"
    selected = targets(root, scopes, cfg)
    files = working(root, cfg, scopes if local else [])
    if not any(name.endswith(".py") for name in files):
        raise ValueError("未找到 Python 源码，请在仓库根目录运行")
    paths = {
        name for name in files
        if any((root / name).is_relative_to(folder) for folder in selected)
    }
    if not paths:
        raise ValueError("未找到目标源码")
    summary: dict[str, object] = {
        "version": 1, "mode": mode, "status": "ok", "base": None,
        "scanned": sorted(files), "scope": scopes, "skipped": [],
        "unknown": [], "suppressed": {}, "graph": None,
        "exclude_tests": args.exclude_tests,
    }
    before = None
    if mode == "changed":
        previous, old_cfg, rev = baseline(
            root, args.base or "HEAD", cfg, args.config is not None, args.exclude_tests
        )
        summary["base"] = rev
        changed = sorted(
            k for k in files.keys() | previous.keys() if files.get(k) != previous.get(k)
        )
        if cfg != old_cfg:
            changed.append(CONFIG)
        summary["changed_files"] = changed
        if not changed and not args.graph:
            summary["status"] = "unchanged"
            return summary, []
        before = Analysis(previous, old_cfg, False)
    analysis = Analysis(files, cfg, local, cycle_paths=paths if args.cross_check else None)
    findings = analysis.findings
    if before is not None:
        findings = _delta(findings, before.findings)
    if args.cross_check:
        findings = [item for item in findings if item.file in paths]
    summary["skipped"] = analysis.skipped
    summary["unknown"] = sorted(
        msg for msg in analysis.graph.unknown
        if not scopes or msg.partition(":")[0] in paths
    )
    summary["suppressed"] = {
        k: reason for k, reason in analysis.suppressed.items()
        if not scopes or (k in analysis.graph.nodes and analysis.graph.nodes[k].file.path in paths)
    }
    if args.graph:
        write_graph(analysis, paths, args.graph, mode, args.exclude_tests)
        summary["graph"] = str(args.graph)
    findings.sort(key=lambda item: (item.file, item.line, item.rule, item.symbol))
    return summary, findings


def _text(report: dict[str, object], rows: list[Finding]) -> None:
    print(f"审计 {report['mode']} · {report['status']} · {report['counts']}")
    if report["exclude_tests"]:
        print("已排除 test*.py，无法据此确认仅测试可达的定义。")
    if report["skipped"]:
        print("未检查", report["skipped"])
    if report["unknown"]:
        print("待核对", report["unknown"])
    if report["suppressed"]:
        print("已豁免", report["suppressed"])
    if report["graph"]:
        print("调用图", report["graph"])
    for item in rows:
        print(f"{item.file}:{item.line} [{item.rule}] {item.kind} {item.symbol} {item.reason}")
        if item.island or item.callers or item.callees:
            print("  ", item.island or "—", "调用方", item.callers, "被调用方", item.callees)
        for evidence in item.evidence:
            print("  ", evidence)


def main() -> int:
    """解析命令行并打印审计结果，例 python audit.py --all --json。

    默认只报告，显式要求失败且存在候选时返回 1，输入或分析失败时返回 2。
    """
    args = _arguments()
    try:
        report, rows = _audit(args)
    except (ValueError, OSError, ImportError, SyntaxError, RecursionError) as error:
        if args.json:
            print(json.dumps({"version": 1, "status": "error", "error": str(error)}))
        else:
            print(f"审计未完成，{error}", file=sys.stderr)
        return 2
    report["counts"] = dict(Counter(row.rule for row in rows))
    if args.json:
        report["findings"] = [asdict(row) for row in rows]
        print(json.dumps(report, ensure_ascii=False))
    else:
        _text(report, rows)
    return int(args.fail_on_findings and any(row.rule != "reexport" for row in rows))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
