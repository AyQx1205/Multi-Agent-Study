"""把 CI 失败信息转成 GitHub annotation。

为什么需要它：Actions 的原始日志要登录才能下载，而 annotation 通过公开 API
就能读（`/check-runs/{id}/annotations`）。失败时把"哪个用例、什么原因"写进
annotation，定位问题不用再翻整段日志。

两个子命令：

    # pytest 失败用例（读 junit.xml）
    python scripts/ci_annotate.py junit reports/junit.xml

    # 构建/启动日志的尾部（读 compose 输出）
    python scripts/ci_annotate.py log /tmp/compose.log --tail 8
"""

from __future__ import annotations

import argparse
import xml.etree.ElementTree as ET
from pathlib import Path

# GitHub 每个步骤最多展示 10 条 error annotation，多了会被截断
MAX_ANNOTATIONS = 10


def emit(message: str, *, title: str | None = None, file: str | None = None) -> None:
    """输出一条工作流命令；换行必须转义，否则 annotation 会被截断。"""
    text = (message or "").replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    text = text.strip()[:900]
    if not text:
        return
    attrs = []
    if file:
        attrs.append(f"file={file}")
    if title:
        attrs.append(f"title={title.replace('%', '%25').replace(',', '，')[:120]}")
    suffix = f" {','.join(attrs)}" if attrs else ""
    print(f"::error{suffix}::{text}")


def annotate_junit(path: Path) -> int:
    if not path.exists():
        print(f"::warning::找不到 {path}，跳过失败用例标注")
        return 0

    failures: list[tuple[str, str, str]] = []
    for case in ET.parse(path).iter("testcase"):
        for node in list(case.findall("failure")) + list(case.findall("error")):
            failures.append(
                (
                    case.get("classname") or "tests",
                    case.get("name") or "unknown",
                    node.get("message") or (node.text or ""),
                )
            )

    for classname, name, message in failures[:MAX_ANNOTATIONS]:
        # tests.test_jobs -> tests/test_jobs.py（GitHub 据此定位到文件）
        file_hint = classname.replace(".", "/")
        if not file_hint.endswith(".py"):
            file_hint += ".py"
        emit(message, title=name, file=file_hint)

    if len(failures) > MAX_ANNOTATIONS:
        print(f"::warning::共 {len(failures)} 条失败，只标注了前 {MAX_ANNOTATIONS} 条")
    print(f"失败用例数: {len(failures)}")
    return 0


def annotate_log(path: Path, tail: int) -> int:
    if not path.exists():
        print(f"::warning::找不到 {path}")
        return 0
    lines = [line for line in path.read_text(errors="replace").splitlines() if line.strip()]
    for line in lines[-tail:]:
        emit(line)
    print(f"已标注 {min(tail, len(lines))} 行日志")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    junit = sub.add_parser("junit")
    junit.add_argument("path", nargs="?", default="reports/junit.xml")

    log = sub.add_parser("log")
    log.add_argument("path")
    log.add_argument("--tail", type=int, default=8)

    args = parser.parse_args(argv)
    if args.command == "junit":
        return annotate_junit(Path(args.path))
    return annotate_log(Path(args.path), args.tail)


if __name__ == "__main__":
    raise SystemExit(main())
