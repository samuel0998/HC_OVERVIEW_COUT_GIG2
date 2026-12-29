"""Configuracao do gunicorn (Railway).

Por que varios processos: o login do Maestro/Assumptions (/api/central/*)
espera so' 3 s pela HC Overview. Com 1 processo so', qualquer trabalho pesado
(auditoria FCLM com 369 logins, import de planilha, Tree/Dashboard) disputava
a mesma CPU (GIL) e o login caia em "nao respondeu dentro do prazo". Com
HC_WORKERS processos, um processo ocupado nao segura os outros: o login cai
num processo livre.

preload_app: o app (e as migracoes do app.py) sobe UMA vez no processo mestre
e os workers nascem dele por fork. Cada worker descarta as conexoes de banco
herdadas e liga o proprio timer do attendance (o advisory lock no Postgres
garante que so' um grava por vez).
"""
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = int(os.environ.get("HC_WORKERS", "3"))
worker_class = "gthread"
threads = int(os.environ.get("GUNICORN_THREADS", "4"))
timeout = 120          # imports de planilha maiores passam dos 30 s padrao
graceful_timeout = 30
keepalive = 5
preload_app = True

# O timer do attendance nao pode nascer no mestre (thread nao atravessa o fork).
os.environ["HC_TIMER_ADIADO"] = "1"


def post_fork(server, worker):
    os.environ.pop("HC_TIMER_ADIADO", None)
    app = server.app.wsgi()
    from models import db
    from routes.fclm_presenca import iniciar_timer_attendance
    with app.app_context():
        for engine in db.engines.values():
            engine.dispose(close=False)  # conexoes herdadas do mestre ficam com ele
    iniciar_timer_attendance(app)
