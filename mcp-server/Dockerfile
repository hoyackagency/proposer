# syntax=docker/dockerfile:1
# The Proposer MCP server over streamable HTTP. A non-editable install from a scratch build directory that is deleted
# afterwards, so the running code is the installed package and its package data (library_notes.yaml, docs/*.md) must
# ship inside site-packages.
FROM python:3.12-slim
RUN useradd --system --create-home --uid 10001 mcp
WORKDIR /build
COPY pyproject.toml ./
COPY proposer_mcp ./proposer_mcp
RUN pip install --no-cache-dir . && cd / && rm -rf /build
WORKDIR /app
# Last so a new commit does not bust the pip layer.
ARG GIT_COMMIT=unknown
ENV PROPOSER_MCP_GIT_COMMIT=$GIT_COMMIT
USER mcp
EXPOSE 8810
CMD ["proposer-mcp-http"]
