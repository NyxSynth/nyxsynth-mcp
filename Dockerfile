FROM python:3.12-alpine
LABEL io.modelcontextprotocol.server.name="io.github.NyxSynth/nyxsynth-mcp"
LABEL org.opencontainers.image.source="https://github.com/NyxSynth/nyxsynth-mcp"
LABEL org.opencontainers.image.description="Zero-dependency Python 3.12 MCP server and HTTP 402 SDK with AI agent spend caps and kill-switch"
LABEL org.opencontainers.image.licenses="MIT"
WORKDIR /app
COPY nyxsynth_mcp.py pyproject.toml README.md LICENSE server.json ./
COPY sdk/ ./sdk/
COPY examples/ ./examples/
RUN adduser -D -H mcpuser
USER mcpuser
ENTRYPOINT ["python3", "/app/nyxsynth_mcp.py"]
