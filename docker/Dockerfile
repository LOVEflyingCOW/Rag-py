# syntax=docker/dockerfile:1

# ============================================================
#  Dockerfile — RAG-PY 后端镜像 (API 和 Celery Worker 共用)
#
# 阶段:
#   deps     运行时依赖, 装在独立的 venv (/opt/venv) 里
#   deps-ml  deps + 可选的本地模型依赖 (INSTALL_ML=1)
#   base     python-slim + venv + 非 root 用户 (没有应用代码)
#   api      base + 应用代码, 默认启动 uvicorn
#   worker   内容和 api 相同, 默认启动 celery worker (beat 在 compose 里用 command 指定)
#
# 构建参数:
#   PYTHON_VERSION=3.11   基础镜像的 Python 版本
#   INSTALL_ML=0          1 = 额外安装本地模型依赖 (sentence-transformers + CPU 版 torch)。
#                         不装也能完整运行: embedding 走远程 API 或内置的字面哈希实现 (没有语义),
#                         重排器在没有模型时自动降级。EMBEDDING_PROVIDER=local_model 需要装。装了镜像会大 1 GB 以上, 所以只在确实
#                         要在本进程里加载模型的镜像上用; CI 的体积检查针对不装的情况。
#
# 依赖用的是 requirements-linux.txt (为 linux/x86_64 + Python 3.11 编译的锁定文件),
# 且只接受预编译 wheel: 构建可复现, 镜像里也不需要编译工具。
#
# 构建 (在仓库根目录; 构建上下文是 backend/):
#   docker build -f docker/Dockerfile --target api    backend -t rag-py-backend:api
#   docker build -f docker/Dockerfile --target worker backend -t rag-py-backend:worker
# ============================================================

ARG PYTHON_VERSION=3.11

# ---- 依赖层 ----
FROM python:${PYTHON_VERSION}-slim AS deps

ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PATH="/opt/venv/bin:$PATH"

RUN python -m venv /opt/venv
COPY requirements-linux.txt /tmp/requirements.txt
# --only-binary: 任何一个包没有预编译 wheel 就让构建失败, 而不是在镜像里现场编译
# --no-compile: 不在镜像里预编译 .pyc (省 40 多 MB; 换来的是进程启动时现场编译, 可忽略)
# --mount=type=cache: wheel 留在构建缓存里, 重建依赖层时不用重新下载
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --only-binary=:all: --no-compile -r /tmp/requirements.txt

# ---- 可选: 本地模型依赖 ----
FROM deps AS deps-ml

ARG INSTALL_ML=0
# torch 走 PyTorch 自己的 CPU 索引 (PyPI 上的 linux 包带 CUDA, 好几个 GB);
# sentence-transformers 的其余依赖 (transformers / tokenizers / ...) 走默认索引。
# 最后把 pip / setuptools 卸掉: 它们只在安装时用得到, 运行时用不到 (省 20 多 MB)。
RUN --mount=type=cache,target=/root/.cache/pip \
    if [ "$INSTALL_ML" = "1" ]; then \
        pip install torch --index-url https://download.pytorch.org/whl/cpu \
        && pip install "sentence-transformers>=2.7"; \
    fi \
    && pip uninstall -y pip setuptools

# ---- 运行时基座 ----
FROM python:${PYTHON_VERSION}-slim AS base

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPATH=/app
ENV PATH="/opt/venv/bin:$PATH"

# 非 root 运行。固定 uid/gid, 挂载卷时的归属才可预期
RUN groupadd --gid 10001 rag \
    && useradd --uid 10001 --gid rag --home-dir /app --shell /usr/sbin/nologin rag

WORKDIR /app
COPY --from=deps-ml /opt/venv /opt/venv

# ---- API ----
FROM base AS api

# 上传文件 / SQLite 开发库 / 日志都写在 /app/data 下; 挂载卷时请挂到这里。
# /app/.cache 是 huggingface 的模型缓存 (本地 embedding / 重排模型下载到这里), 同样可以挂卷持久化
RUN mkdir -p /app/data /app/.cache && chown rag:rag /app/data /app/.cache

COPY --chown=rag:rag . .

USER rag

EXPOSE 8000

# 存活探针只看进程本身 (不依赖数据库 / Redis), 就绪探针是 /health/readiness
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/liveness', timeout=4).status == 200 else 1)"]

# 单进程。要横向扩容就加副本 (或设置 WEB_CONCURRENCY 开多进程 —— 那样必须配置 Redis,
# 否则限流窗口和令牌黑名单是各进程各一份)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# ---- Celery Worker ----
FROM api AS worker

# 和 api 完全相同的内容, 只是默认命令不同; 具体队列 / 并发在 compose 或部署配置里给
CMD ["celery", "-A", "app.core.celery_app", "worker", "--loglevel=info", "--concurrency=2"]
