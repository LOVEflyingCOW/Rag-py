"""提交前检查 (git pre-commit 钩子的实际逻辑; 只用标准库)

    python backend/scripts/git_hooks/pre_commit.py

做两件事, 任何一件不通过提交就会被拦下:
  1. lint: 对「本次暂存」的 Python 文件跑 ruff check 和 ruff format --check (配置是仓库根目录的 pyproject.toml)
  2. 密钥扫描: 检查暂存内容里有没有本地配置文件 (.env)、私钥文件, 或者长得像密钥 / 令牌的字符串

只看暂存区 (git index) 里的内容, 而不是工作目录 —— 提交进去的正是暂存区的那一份。
启用方式 (仓库根目录执行一次):
    git config core.hooksPath .githooks
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence


REPO_ROOT = Path(__file__).resolve().parents[3]


class HookError(Exception):
    """钩子自己跑不起来 (找不到 ruff、git 出错) —— 和「检查没通过」区分开"""


@dataclass(frozen=True)
class Finding:
    path: str
    reason: str

    def __str__(self) -> str:
        return "%s: %s" % (self.path, self.reason)


# ============================================================
#  暂存区
# ============================================================


def staged_files() -> List[str]:
    """本次暂存的新增 / 修改 / 重命名文件 (相对仓库根目录, 正斜杠)"""
    try:
        out = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise HookError("读不到暂存区 (%s): 请确认当前目录在 git 仓库里" % exc) from exc
    return [part.replace("\\", "/") for part in out.decode("utf-8", errors="replace").split("\0") if part]


def staged_content(path: str) -> Optional[bytes]:
    """暂存区里这个文件的内容 (没有 / 读不到时返回 None)"""
    try:
        proc = subprocess.run(["git", "show", ":%s" % path], cwd=str(REPO_ROOT), capture_output=True, check=False)
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None


# ============================================================
#  1. lint
# ============================================================


def find_ruff() -> Optional[str]:
    """找到 ruff 可执行文件: PATH 上、当前解释器旁边、常见的新虚拟环境目录"""
    found = shutil.which("ruff")
    if found:
        return found
    candidates = [
        Path(sys.executable).parent / ("ruff.exe" if sys.platform == "win32" else "ruff"),
        REPO_ROOT / ".venv" / ("Scripts/ruff.exe" if sys.platform == "win32" else "bin/ruff"),
        REPO_ROOT / "venv" / ("Scripts/ruff.exe" if sys.platform == "win32" else "bin/ruff"),
        REPO_ROOT / "backend" / ".venv" / ("Scripts/ruff.exe" if sys.platform == "win32" else "bin/ruff"),
    ]
    return str(next((path for path in candidates if path.is_file()), None))


def lint(py_files: Sequence[str]) -> List[str]:
    """ruff check + ruff format --check, 返回问题列表 (空列表 = 通过)"""
    if not py_files:
        return []
    ruff = find_ruff()
    if ruff is None:
        raise HookError("找不到 ruff。先安装开发依赖: pip install -r backend/requirements-dev.txt")
    problems: List[str] = []
    for args in (["check"], ["format", "--check"]):
        try:
            proc = subprocess.run(
                [ruff, *args, "--config", "pyproject.toml", "--output-format", "concise", *py_files],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise HookError("ruff 运行失败: %s" % exc) from exc
        if proc.returncode != 0:
            output = (proc.stdout + proc.stderr).strip()
            problems.append(output or "ruff %s 没有通过" % " ".join(args))
    return problems


# ============================================================
#  2. 密钥扫描
# ============================================================

# 文件名: 本地配置 / 私钥 (模板文件 *.example / *.sample / *.template 不算)
_ENV_FILE_RE = re.compile(r"(^|/)\.env(\.[^/]*)?$")
_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")
_PRIVATE_KEY_FILE_RE = re.compile(r"\.(pem|key|p12|pfx|keystore|jks)$|(^|/)id_(rsa|dsa|ec|ed25519)(\.pub)?$", re.I)

# 内容: 长得像密钥 / 令牌的字符串
_SECRET_PATTERNS = [
    ("PEM 私钥", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "AWS Secret Key",
        re.compile(r"\b(?:aws_secret_access_key|AWS_SECRET_ACCESS_KEY)\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40}\b"),
    ),
    ("OpenAI 风格的 API Key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("GitHub Token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Stripe Key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}\b")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Telegram Bot Token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("本项目签发的 webhook 令牌", re.compile(r"\bwhk_[A-Za-z0-9_-]{16,}\b")),
]

# 明确是测试数据的文件: 里面的假密钥不算 (测试就是要构造这些字符串)
_TEST_PATH_RE = re.compile(r"(^|/)(tests?|testdata|fixtures)(/|$)")


def scan_file(path: str, content: bytes) -> List[Finding]:
    findings: List[Finding] = []
    name = path.rsplit("/", 1)[-1]
    is_template = name.endswith(_TEMPLATE_SUFFIXES)
    if _ENV_FILE_RE.search(path) and not is_template:
        findings.append(Finding(path, "本地配置文件 (.env) 不要提交 —— 模板请写成 .env.example"))
    if _PRIVATE_KEY_FILE_RE.search(path) and not name.endswith(".pub"):
        findings.append(Finding(path, "像是私钥文件, 不要提交"))
    if b"\0" in content[:8192]:
        return findings  # 二进制文件不扫内容
    text = content.decode("utf-8", errors="replace")
    if _TEST_PATH_RE.search(path):
        return findings
    for label, pattern in _SECRET_PATTERNS:
        match = pattern.search(text)
        if match:
            findings.append(Finding(path, "内容里有%s (开头: %s…)" % (label, match.group(0)[:12])))
    return findings


def scan(paths: Iterable[str]) -> List[Finding]:
    findings: List[Finding] = []
    for path in paths:
        content = staged_content(path)
        if content is not None:
            findings.extend(scan_file(path, content))
    return findings


# ============================================================
#  入口
# ============================================================


def main(argv: Optional[List[str]] = None) -> int:
    try:
        paths = staged_files()
        py_files = [path for path in paths if path.endswith(".py") and staged_content(path) is not None]
        lint_problems = lint(py_files)
        secret_findings = scan(paths)
    except HookError as exc:
        print("pre-commit 钩子没有跑成: %s" % exc, file=sys.stderr)
        return 1

    failed = False
    if lint_problems:
        failed = True
        print("lint 没有通过 (修复后重新 git add 再提交):", file=sys.stderr)
        for problem in lint_problems:
            print(problem, file=sys.stderr)
    if secret_findings:
        failed = True
        print("暂存区里有像是密钥的内容, 拒绝提交:", file=sys.stderr)
        for finding in secret_findings:
            print("  " + str(finding), file=sys.stderr)
        print("  如果是误报: git restore --staged <文件>; 真的密钥请立刻作废并换新的", file=sys.stderr)
    if not failed:
        print("pre-commit: %d 个文件, lint 和密钥扫描都通过" % len(paths))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
