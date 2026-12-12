FROM python:3.12-slim AS build

ENV POETRY_VERSION=2.5.3 \
    POETRY_VIRTUALENVS_CREATE=false \
    VIRTUAL_ENV=/opt/venv

RUN pip install --no-cache-dir "pip==26.3.1" "poetry==$POETRY_VERSION" \
    && python -m venv --without-pip "$VIRTUAL_ENV"

WORKDIR /app
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root --no-interaction

COPY README.md ./
COPY src ./src
RUN poetry install --only main --no-interaction

FROM python:3.12-slim

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

RUN python -m pip uninstall --yes pip

COPY --from=build /opt/venv /opt/venv
COPY --from=build /app/src /app/src

ENTRYPOINT ["jfo"]
