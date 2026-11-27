FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
COPY bench ./bench
EXPOSE 8000
# Keep-alive longer than nginx's upstream keepalive_timeout (60 s, proxy/nginx.conf),
# so nginx, not uvicorn, closes idle connections: no request is ever sent on a
# connection the server is closing (load test A, LOADTEST.md §8.10).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", \
     "--timeout-keep-alive", "75"]

# Test image: same code plus dev dependencies and the test suite.
FROM base AS test
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY pyproject.toml .
COPY tests ./tests
CMD ["pytest"]
