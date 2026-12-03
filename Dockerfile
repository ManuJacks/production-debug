# Minimal image that runs only the MCP server over stdio.
#
#   docker build -t production-debug-mcp .
#   docker run -i --rm production-debug-mcp
#
# This is for MCP clients and automated MCP sandboxes that build from the
# repository root. The full diagnostic toolkit image is docker/Dockerfile
# (published as ghcr.io/manujacks/production-debug; run it with the `mcp`
# argument for the same server).
FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.title="production-debug-mcp" \
      org.opencontainers.image.description="Read-only Kubernetes and Linux incident diagnostics MCP server (stdio)." \
      org.opencontainers.image.source="https://github.com/ManuJacks/production-debug" \
      org.opencontainers.image.licenses="MIT" \
      io.modelcontextprotocol.server.name="io.github.manujacks/production-debug"

# Binaries some tools call. Tools whose binary or access is missing (for
# example kubectl, or tcpdump which needs capture privileges) return a
# clean error instead of failing the server.
RUN apt-get update \
    && apt-get install -y --no-install-recommends dnsutils openssl curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY production_debug/ production_debug/
COPY mcp/ mcp/
RUN pip install --no-cache-dir . && rm -rf /src

USER 10001
WORKDIR /tmp
ENTRYPOINT ["production-debug-mcp"]
