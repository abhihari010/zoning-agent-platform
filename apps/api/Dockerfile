FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml constraints.txt ./
COPY alembic ./alembic
COPY alembic.ini ./
COPY app ./app

RUN pip install --upgrade pip && pip install -c constraints.txt ".[monitoring]"

RUN useradd --create-home app && chown -R app /app
USER app

ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
