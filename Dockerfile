# Build proprio (BuildKit) em vez do Railpack, que travava na importacao do
# cache. Mesmo runtime de antes: Python 3.13 + gunicorn app:app.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Workers, threads, preload e timer: ver gunicorn.conf.py. Varios processos para
# o login do Maestro/Assumptions (/api/central, espera 3 s) nunca ficar preso
# atras de um trabalho pesado no mesmo processo. Ajustavel no Railway por
# HC_WORKERS / GUNICORN_THREADS.
CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:app"]
