FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DEFAULT_MODEL=qwen3:8b SRC_DIR=/app/src
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
# Shell + state are baked in. logic.py and prompts/ are also baked as a fallback,
# but the repo folder can be mounted over /app/src so they hot-reload.
COPY server.py state.py ./
COPY logic.py ./src/
COPY prompts ./src/prompts
RUN useradd -m mcp
USER mcp
ENTRYPOINT ["python", "server.py"]
