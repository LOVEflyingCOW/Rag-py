"""mypy 门禁: 类型错误只减不增

用法 (在仓库任意位置执行均可):
    python backend/scripts/typecheck.py            检查: 出现基线以外的新错误 → 退出码 1
    python backend/scripts/typecheck.py --update   重新生成基线 (修掉一批错误之后运行, 并把基线一起提交)
    python backend/scripts/typecheck.py --top 15   额外列出错误最多的文件 (决定先修哪里)

基线 backend/mypy-baseline.txt 每行一条「文件: [错误码] 错误信息」, 不记行号 —— 代码改动挪动了行数
不会被当成新错误。比对按条数进行: 同一条错误出现的次数变多, 同样算新增。
基线里有、这次没再报出来的条目说明已经修掉了, 检查会失败并提示更新基线 —— 基线始终等于真实情况,
旧条目不会被拿来给新错误「抵账」。

检查哪些文件由 pyproject.toml 的 [tool.mypy] 决定, 这里不重复配置。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple


REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_FILE = REPO_ROOT / "backend" / "mypy-baseline.txt"
BASELINE_HEADER = "# mypy 基线, 由 backend/scripts/typecheck.py --update 生成。只删不增, 不要手工添加条目。"

# 形如 app/x.py:12:5: error: 消息  [错误码]   (列号可选; 错误码在 show_error_codes 打开时才有)
_ERROR_LINE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+):(?:(?P<col>\d+):)? error: (?P<msg>.*?)(?:\s+\[(?P<code>[\w-]+)\])?$"
)

Key = Tuple[str, str, str]  # (文件, 错误码, 错误信息)


class TypeIssue(NamedTuple):
    path: str
    line: int
    code: str
    message: str

    @property
    def key(self) -> Key:
        return (self.path, self.code, self.message)

    def where(self) -> str:
        return "%s:%d" % (self.path, self.line)


def run_mypy() -> Tuple[List[TypeIssue], str, int]:
    """跑 mypy, 返回 (错误列表, 原始输出, 退出码)。mypy 自己的用法错误 / 崩溃原样交给调用方处理。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--config-file",
                "pyproject.toml",
                "--no-pretty",
                "--no-error-summary",
                "--hide-error-context",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
    except OSError as exc:  # mypy 没装
        return [], "无法运行 mypy: %s\n请先安装开发依赖: pip install -r backend/requirements-dev.txt" % exc, 2

    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode not in (0, 1):
        # 2 = 用法错误 / 配置文件有问题 / 内部崩溃, 不是「有类型错误」
        return [], output, proc.returncode

    errors: List[TypeIssue] = []
    current: Optional[TypeIssue] = None
    for raw in output.splitlines():
        match = _ERROR_LINE.match(raw)
        if match:
            current = TypeIssue(
                path=match.group("path").replace("\\", "/"),
                line=int(match.group("line")),
                code=match.group("code") or "-",
                message=match.group("msg").strip(),
            )
            errors.append(current)
        elif current is not None and raw[:1].isspace():
            # 过长的错误信息会折行, 续行接在上一条后面
            current = current._replace(message=current.message + " " + raw.strip())
            errors[-1] = current
        else:
            current = None
    return errors, output, proc.returncode


def load_baseline() -> Counter:
    counts: Counter = Counter()
    if not BASELINE_FILE.exists():
        return counts
    for raw in BASELINE_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        path, _, rest = line.partition(": ")
        code, _, message = rest.partition("] ")
        counts[(path, code.lstrip("["), message)] += 1
    return counts


def write_baseline(errors: List[TypeIssue]) -> None:
    lines = sorted("%s: [%s] %s" % error.key for error in errors)
    content = "\n".join([BASELINE_HEADER, *lines]) + "\n"
    BASELINE_FILE.write_text(content, encoding="utf-8", newline="\n")


def describe(counter: Counter, locate: Dict[Key, List[TypeIssue]]) -> List[str]:
    """一行一条; 已经不存在的条目没有行号, 只写文件"""
    rows = []
    for (path, code, message), count in sorted(counter.items()):
        found = locate.get((path, code, message))
        rows.append("  %s  [%s] %s  x%d" % (found[0].where() if found else path, code, message, count))
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="mypy 基线检查: 类型错误只减不增")
    parser.add_argument("--update", action="store_true", help="用当前结果覆盖基线文件")
    parser.add_argument("--top", type=int, default=0, metavar="N", help="列出错误最多的 N 个文件")
    args = parser.parse_args(argv)

    errors, output, code = run_mypy()
    if code not in (0, 1):
        sys.stdout.write(output)
        return 2

    if args.update:
        write_baseline(errors)
        print("基线已更新: %d 条 (%s)" % (len(errors), BASELINE_FILE.relative_to(REPO_ROOT).as_posix()))
        return 0

    baseline = load_baseline()
    current: Counter = Counter(error.key for error in errors)
    locate: Dict[Key, List[TypeIssue]] = defaultdict(list)
    for error in errors:
        locate[error.key].append(error)

    new = current - baseline
    stale = baseline - current
    files = len({error.path for error in errors})
    print("mypy: %d 个类型错误 / %d 个文件 (基线 %d 条)" % (len(errors), files, sum(baseline.values())))

    if args.top:
        per_file = Counter(error.path for error in errors)
        print("错误最多的文件:")
        for path, count in per_file.most_common(args.top):
            print("  %3d  %s" % (count, path))

    failed = False
    if new:
        failed = True
        print("\n新增的类型错误 (不在基线里) %d 条:" % sum(new.values()))
        print("\n".join(describe(new, locate)))
        print("修掉它们, 或者确认无法修复后运行 python backend/scripts/typecheck.py --update")
    if stale:
        failed = True
        print("\n基线里已经修掉的条目 %d 个 (干得好), 请更新基线:" % sum(stale.values()))
        print("\n".join(describe(stale, locate)))
        print("运行 python backend/scripts/typecheck.py --update 并提交 %s" % BASELINE_FILE.name)
    if not failed:
        print("没有新增的类型错误。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
