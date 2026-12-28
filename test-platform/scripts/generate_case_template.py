#!/usr/bin/env python3
"""
Test Platform - 测试用例脚手架生成器

用法 (仓库根目录):
    python test-platform/scripts/generate_case_template.py --module kb_service --type unit
    python test-platform/scripts/generate_case_template.py --module chat_api --type api
    python test-platform/scripts/generate_case_template.py --module rag_flow --type integration

做的事: 把 test-platform/templates/test_<type>_template.py 复制成 backend/tests/<type>/test_<module>.py,
并把模板里的占位名字 (Xxx / xxx) 换成 --module 对应的名字。模板本身就是一份可读的用例,
里面的 TODO 注释指出要改哪里; 改完把不相关的用例删掉。
"""

import argparse
import re

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "test-platform" / "templates"


def render(template: str, module: str) -> str:
    """把模板里的占位名字换成模块名: Xxx -> 模块的类名写法, xxx -> 模块名"""
    camel = "".join(part.capitalize() or "_" for part in re.split(r"[^0-9a-zA-Z]+", module))
    text = template.replace("Xxx", camel).replace("xxx", module)
    # 模板里的类名自带后缀 (TestXxxApi / TestXxxFlow): 模块名本身以同样后缀结尾时别重复成 TestXxxApiApi
    for suffix in ("Api", "Flow", "Strategy"):
        text = text.replace(suffix + suffix, suffix)
    first_line_end = text.find("\n")
    return text[:first_line_end] + " (由 generate_case_template.py 生成, 改完删掉本行)" + text[first_line_end:]


def main():
    ap = argparse.ArgumentParser(description="从模板生成测试文件骨架")
    ap.add_argument("--module", required=True, help="模块名, 如 kb_service / chat_api (只允许字母、数字、下划线)")
    ap.add_argument("--type", required=True, choices=["unit", "api", "integration"])
    ap.add_argument("--force", action="store_true", help="目标文件已存在时覆盖")
    args = ap.parse_args()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", args.module):
        ap.error("--module 只允许字母、数字、下划线, 且以字母开头")

    template = TEMPLATES / ("test_%s_template.py" % args.type)
    out = ROOT / "backend" / "tests" / args.type / ("test_%s.py" % args.module)
    if out.exists() and not args.force:
        print("[SKIP] 已存在: %s (要覆盖加 --force)" % out.relative_to(ROOT))
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(template.read_text(encoding="utf-8"), args.module), encoding="utf-8", newline="\n")
    print("[OK]   生成: %s" % out.relative_to(ROOT))


if __name__ == "__main__":
    main()
