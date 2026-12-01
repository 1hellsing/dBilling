# syntax=docker/dockerfile:1

FROM python:3.13-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Спочатку лише залежності — цей шар кешується, поки не змінився uv.lock.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

# Тести на сервері (з PostgreSQL): docker compose -f docker-compose.test.yml run --rm tests
FROM build AS test
RUN uv sync --locked --no-editable
COPY tests ./tests
ENV PATH=/app/.venv/bin:$PATH
CMD ["pytest", "-q"]

FROM python:3.13-slim-trixie
RUN groupadd --system dbilling \
 && useradd --system --gid dbilling --home-dir /app --shell /usr/sbin/nologin dbilling
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER dbilling
EXPOSE 8000
CMD ["dbilling", "web"]
