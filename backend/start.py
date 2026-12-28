"""本地开发启动脚本

    python start.py                 # http://127.0.0.1:8000, 改代码自动重载
    python start.py --port 9000
    python start.py --no-reload

用「当前解释器」运行 —— 先激活装了 backend/requirements-dev.txt 的虚拟环境。
它等价于在 backend/ 下执行 `python -m uvicorn app.main:app --reload --port 8000`，
只是不依赖当前工作目录: 从仓库根目录执行也能找到 app 包和 backend/.env。

只监听 127.0.0.1。要对外服务请按 docs/operations.md 里的方式部署 (uvicorn / gunicorn + compose)。
"""

from __future__ import annotations

import argparse
import os
import sys

from pathlib import Path


BACKEND_DIR = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RAG-PY 本地开发服务器")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址 (默认只监听本机)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-reload", action="store_true", help="关闭改代码自动重载")
    args = parser.parse_args(argv)

    # uvicorn 以「导入字符串」方式启动, 重载器会在子进程里重新导入 app.main: 子进程要能找到 app 包和 .env
    os.chdir(BACKEND_DIR)
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    os.environ.setdefault("PYTHONPATH", str(BACKEND_DIR))

    import uvicorn

    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=not args.no_reload, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
