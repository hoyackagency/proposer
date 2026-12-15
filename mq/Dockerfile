FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ollama_mq ./ollama_mq
COPY classes.yaml .
ENV OLLAMA_MQ_CONFIG=/app/classes.yaml PYTHONUNBUFFERED=1
EXPOSE 11435
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:11435/mq/health',timeout=4)"
# One process, one event loop: the queue lives in memory and must not be split across workers.
CMD ["uvicorn", "ollama_mq.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "11435", "--workers", "1", "--timeout-keep-alive", "75", "--no-access-log"]
