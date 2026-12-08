ARG KUBECTL_VERSION=v1.35.0
FROM registry.k8s.io/kubectl:${KUBECTL_VERSION} AS kubectl

FROM python:3.11-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple

WORKDIR /app

RUN pip install --no-cache-dir -i "$PIP_INDEX_URL" uv

COPY pyproject.toml uv.lock ./
COPY src ./src

# 将锁文件中的 wheel 地址映射到清华镜像，再安装剩余依赖；Codex CLI 大 wheel 单独走腾讯镜像。
RUN uv venv \
    && sed -i 's|https://files.pythonhosted.org/|https://mirrors.cloud.tencent.com/pypi/|' uv.lock \
    && uv sync --system-certs --frozen --no-dev --no-install-project --no-install-package openai-codex-cli-bin \
    && uv pip install --python .venv/bin/python \
    https://mirrors.cloud.tencent.com/pypi/packages/df/2a/6d0d45906683f70ed104f0577d31f03d2889daedb6759672290f11d053ec/openai_codex_cli_bin-0.172.0-py3-none-manylinux_2_17_x86_64.whl \
    && .venv/bin/python -c "from codex_cli_bin import bundled_codex_path; print(bundled_codex_path())"

FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    SERVICE_NAME="coding-agent-service" \
    CODEX_HOME="/var/service/coding-agent-service/share/.codex" \
    PROJECTS_ROOT="/var/service/coding-agent-service/share/projects" \
    WORKSPACE_ROOT="/var/service/coding-agent-service/share/work"

# Use Tsinghua's Debian mirrors before installing system packages.
RUN sed -i \
    -e 's|http://deb.debian.org/debian|https://mirrors.tuna.tsinghua.edu.cn/debian|g' \
    -e 's|http://security.debian.org/debian-security|https://mirrors.tuna.tsinghua.edu.cn/debian-security|g' \
    /etc/apt/sources.list.d/debian.sources

RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ca-certificates curl git maven default-jdk-headless openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY --from=builder /app/.venv /app/.venv
COPY src ./src
COPY api ./api
COPY maven-settings.xml /etc/maven/settings.xml

RUN mkdir -p /var/service/coding-agent-service/share/projects \
    /var/service/coding-agent-service/share/work

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "coding_agent_service.server:app", "--app-dir", "/app/src", "--host", "0.0.0.0", "--port", "8000"]
