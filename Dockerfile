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

# O Railway injeta $PORT; 8000 so' para rodar local.
# --timeout 120: imports de planilha maiores passavam dos 30s padrao e o
# worker era morto no meio (a tela ficava sem resposta).
# gthread + 8 threads: o padrao (1 worker sync) atendia UMA requisicao por vez;
# um import de planilha ou a auditoria do FCLM travava o site todo e o login do
# Maestro/Assumptions (que esperam 3 s pela /api/central) caia por timeout.
# 1 processo so' (WEB_CONCURRENCY=1): as migracoes do app.py rodam uma vez e a
# memoria nao dobra. Ajustavel no Railway por GUNICORN_THREADS/WEB_CONCURRENCY.
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT:-8000} --timeout 120 --worker-class gthread --workers ${WEB_CONCURRENCY:-1} --threads ${GUNICORN_THREADS:-8} app:app"]
