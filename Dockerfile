FROM python:3.12-alpine
WORKDIR /app
COPY nyxsynth_mcp.py pyproject.toml README.md LICENSE ./
RUN adduser -D -H mcpuser
USER mcpuser
ENTRYPOINT ["python3", "/app/nyxsynth_mcp.py"]
