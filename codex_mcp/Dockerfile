FROM node:22-bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates ripgrep bubblewrap \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global @openai/codex@0.174.0
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
COPY server.py runner.py mcp_server.py login.py ./
COPY web/ ./web/
EXPOSE 8099
CMD ["/opt/venv/bin/python", "/app/server.py"]
