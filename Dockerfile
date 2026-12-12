# AlertTriage 服务镜像。用法见 README 的 "Running with Docker Compose"。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 非 root 用户运行；/data 放数据库和通知输出，由 compose 挂成命名卷
RUN useradd --create-home --uid 1000 app && mkdir /data && chown app:app /data
WORKDIR /app

# 先装依赖再复制测试和规则：只改测试或规则时，依赖这一层可以复用缓存
COPY pyproject.toml README.md constraints.txt ./
COPY src ./src
# 带开发依赖：容器里可以直接跑 pytest 和 generators report（report 需要 httpx）。
# 版本按 constraints.txt 锁定，和 CI、本地测试过的一致
RUN pip install -c constraints.txt ".[dev]"

COPY --chown=app:app rules ./rules
COPY --chown=app:app tests ./tests
COPY --chown=app:app logging.json ./
RUN chown app:app /app

USER app
ENV ALERT_TRIAGE_DB=/data/alert_triage.db \
    ALERT_TRIAGE_NOTIFICATIONS=/data/notifications.jsonl
EXPOSE 8000

CMD ["uvicorn", "alert_triage.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--log-config", "logging.json"]
