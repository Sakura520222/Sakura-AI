# Sakura AI Dockerfile — multi-stage production build
ARG SAKURA_BUILD_CHANNEL=source
ARG SAKURA_BUILD_VERSION=unknown
ARG SAKURA_BUILD_REVISION=unknown
ARG SAKURA_BUILD_CREATED=1970-01-01T00:00:00Z

# Build the WebUI once; the runtime serves the built assets from Python.
FROM node:26-bookworm-slim AS web-builder
ARG SAKURA_BUILD_VERSION=unknown
ARG SAKURA_BUILD_REVISION=unknown
ARG SAKURA_WEBUI_PREBUILT=0
WORKDIR /web
COPY web ./
COPY backend/__init__.py /backend/__init__.py
RUN if [ "$SAKURA_WEBUI_PREBUILT" = "1" ]; then \
      node scripts/write-build-meta.mjs --verify; \
    else \
      npm ci && npm run build; \
    fi

FROM node:26-bookworm-slim AS platform-runtime-builder
WORKDIR /pi
COPY backend/runtime/pi/package.json backend/runtime/pi/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
    && find node_modules -type f \( -name '*.map' -o -name '*.d.ts' -o -name '*.d.mts' -o -name '*.d.cts' \) -delete

# Stage 1: builder — Python 依赖构建（含编译头文件）
FROM python:3.14-trixie AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Python wheel 构建所需开发包（libjpeg/zlib 用于 Pillow/qrcode，libmariadb 用于 asyncmy）
RUN apt-get update && apt-get install --no-install-recommends -y \
    gcc \
    g++ \
    git \
    curl \
    ca-certificates \
    libmariadb-dev \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# Repository QA commands run in the Agent runner. The Web process uses the
# same runtime dependencies without shipping either toolchain or pip.
RUN grep -Ev '^(pytest|ruff)[<>=!~]' requirements.txt > /tmp/runtime-requirements.txt \
    && python -m venv --without-pip /opt/venv \
    && python -m pip --python /opt/venv install --no-compile -r /tmp/runtime-requirements.txt
COPY updater ./updater
RUN python -m pip --python /opt/venv install --no-deps --no-compile ./updater
COPY --from=platform-runtime-builder /usr/local/bin/node /opt/pi-node
RUN strip --strip-debug /opt/pi-node \
    && find /opt/venv -type f \( -name '*.so' -o -name '*.so.*' \) -exec sh -ec \
        'for library do if readelf -h "$library" >/dev/null 2>&1; then strip --strip-debug "$library"; fi; done' sh {} +

# Stage 2: runtime — 只保留运行所需
FROM python:3.14-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f AS runtime

ARG SAKURA_BUILD_CHANNEL=source
ARG SAKURA_BUILD_VERSION=unknown
ARG SAKURA_BUILD_REVISION=unknown
ARG SAKURA_BUILD_CREATED=1970-01-01T00:00:00Z

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/opt/venv/bin:${PATH}" \
    SAKURA_BUILD_CHANNEL=${SAKURA_BUILD_CHANNEL} \
    SAKURA_BUILD_VERSION=${SAKURA_BUILD_VERSION} \
    SAKURA_BUILD_REVISION=${SAKURA_BUILD_REVISION} \
    SAKURA_BUILD_CREATED=${SAKURA_BUILD_CREATED}

LABEL org.opencontainers.image.source="https://github.com/Sakura520222/Sakura-AI" \
      org.opencontainers.image.revision="${SAKURA_BUILD_REVISION}" \
      org.opencontainers.image.version="${SAKURA_BUILD_VERSION}" \
      org.opencontainers.image.created="${SAKURA_BUILD_CREATED}" \
      com.sakura-ai.build.channel="${SAKURA_BUILD_CHANNEL}" \
      com.sakura-ai.component="web"

# git 用于 TrustedGitRunner，curl 用于探活，Node 只运行受限的 Pi 编排进程。
# Agent 编译
# 工具链已迁移至独立的 sakura-ai-agent-runner 镜像（docker/Dockerfile.agent-sandbox）
RUN apt-get update && apt-get install --no-install-recommends -y \
    git \
    curl \
    ca-certificates \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/pi-node /usr/local/bin/node
RUN node --version

# ── 应用代码（显式 COPY，不用 COPY . .）──
WORKDIR /app
COPY backend ./backend
COPY sandboxer/src/sakura_ai_sandboxer/claude_enrollment.py \
     sandboxer/src/sakura_ai_sandboxer/codex_approvals.py \
     sandboxer/src/sakura_ai_sandboxer/codex_enrollment.py \
     sandboxer/src/sakura_ai_sandboxer/codex_tool_policy.py \
     sandboxer/src/sakura_ai_sandboxer/codex_workspace_wire.py \
     sandboxer/src/sakura_ai_sandboxer/image_reference.py \
     sandboxer/src/sakura_ai_sandboxer/opencode_enrollment.py \
     sandboxer/src/sakura_ai_sandboxer/opencode_profile.py ./sandboxer/src/sakura_ai_sandboxer/
COPY --from=platform-runtime-builder /pi/node_modules ./backend/runtime/pi/node_modules
COPY --from=web-builder /web/dist ./web/dist
COPY scripts ./scripts
COPY res ./res
COPY requirements.txt .

# 运行时目录（Agent 工作区 / Skills 由 compose 卷挂载，此处仅为默认目录）
RUN mkdir -p logs workplace Skills data/chroma config \
    && chmod 0755 /app/scripts/docker-entrypoint.sh

# 暴露端口
EXPOSE 8000

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# 启动命令；即使第三方或未知长连接未主动退出，也限制优雅停机等待时间。
# 容器内必须绑定 0.0.0.0：端口发布经 DNAT/docker-proxy 到容器网络接口，
# 绑定回环会让发布端口静默失效（HEALTHCHECK 走 localhost 仍通过）。容器
# 内 0.0.0.0 不会直接对外——宿主暴露面由 compose 的 ports 映射控制，默认
# 仅发布到 127.0.0.1（SAKURA_HOST_BIND 可改）；host 网络的开发 Compose 用
# command 覆盖为 127.0.0.1。
ENTRYPOINT ["/app/scripts/docker-entrypoint.sh"]
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "15"]
