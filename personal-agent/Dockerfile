FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./

# 装依赖走哪个 PyPI 源。默认官方源；国内网络直连 pypi.org 会被重置
# （SSL: UNEXPECTED_EOF_WHILE_READING），在 .env 里改成清华/阿里镜像即可，
# 改完 docker compose build 一次，不需要动这个文件。
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt

# uv（提供 uvx）：mcp_servers.json 里可以直接写 command=uvx 跑现成的 Python MCP 服务器，
# 不用为了接一个社区服务器去改镜像。单独一层，改 requirements 时不影响这层缓存。
RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" uv

COPY app ./app
COPY static ./static
# 示例 MCP 服务器（mcp/example_server.py）。配置在仓库根目录的 mcp_servers.json，
# 由 docker-compose 挂到 /data/mcp/mcp_servers.json。
COPY mcp ./mcp

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
