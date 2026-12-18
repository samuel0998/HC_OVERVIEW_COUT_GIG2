"""Migracoes de boot que nao travam o site durante o deploy."""
import os
import re
from contextlib import contextmanager

from models import db


# ── Migracoes sem travar o site no deploy ───────────────────────────────
# No deploy o container NOVO roda estas migracoes enquanto o ANTIGO ainda
# atende o login do Maestro/Assumptions (que espera so' 3 s). No Postgres,
# "ALTER TABLE ... ADD COLUMN IF NOT EXISTS" pede lock EXCLUSIVO mesmo quando
# a coluna ja existe; se o container antigo tem uma transacao aberta, o ALTER
# fica na fila esperando e TODA leitura da tabela (operadores, hc_gig2) entra
# na fila atras dele -> "A HC Overview nao respondeu dentro do prazo".
# Por isso: (1) DDL que ja esta aplicado nem e' enviado ao banco, e
# (2) o que precisar rodar desiste em 3 s em vez de segurar a fila.
_RE_ADD = re.compile(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", re.I)
_RE_NULL = re.compile(r"ALTER TABLE (\w+) ALTER COLUMN (\w+) (DROP|SET) NOT NULL", re.I)
_RE_DEFAULT = re.compile(r"ALTER TABLE (\w+) ALTER COLUMN (\w+) SET DEFAULT (\w+)", re.I)
_RE_TIPO = re.compile(r"ALTER TABLE (\w+) ALTER COLUMN (\w+) TYPE VARCHAR\((\d+)\)", re.I)
MIGRACAO_LOCK_TIMEOUT = os.getenv("MIGRACAO_LOCK_TIMEOUT", "3s")


class _ConexaoMigracao:
    """Embrulha a conexao da migracao e pula o DDL que ja esta no banco."""

    def __init__(self, conn):
        self._conn = conn
        self._colunas = {}
        self.pulados = 0

    def __getattr__(self, nome):
        return getattr(self._conn, nome)

    def _info(self, tabela):
        if tabela not in self._colunas:
            linhas = self._conn.execute(db.text(
                "SELECT column_name, is_nullable, column_default, character_maximum_length "
                "FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = :t"
            ), {"t": tabela}).fetchall()
            self._colunas[tabela] = {l[0]: l for l in linhas}
        return self._colunas[tabela]

    def _ja_aplicado(self, sql):
        m = _RE_ADD.search(sql)
        if m:
            return m.group(2).lower() in self._info(m.group(1))
        m = _RE_NULL.search(sql)
        if m:
            col = self._info(m.group(1)).get(m.group(2).lower())
            return col is not None and col[1] == ("YES" if m.group(3).upper() == "DROP" else "NO")
        m = _RE_DEFAULT.search(sql)
        if m:
            col = self._info(m.group(1)).get(m.group(2).lower())
            return col is not None and (col[2] or "").lower() == m.group(3).lower()
        m = _RE_TIPO.search(sql)
        if m:
            col = self._info(m.group(1)).get(m.group(2).lower())
            return col is not None and col[3] == int(m.group(3))
        return False

    def execute(self, clausula, *args, **kwargs):
        sql = getattr(clausula, "text", str(clausula))
        if sql.lstrip().upper().startswith("ALTER TABLE"):
            if self._ja_aplicado(sql):
                self.pulados += 1
                return None
            self._colunas.clear()  # estrutura mudou: rele na proxima checagem
        return self._conn.execute(clausula, *args, **kwargs)


@contextmanager
def migracao(engine):
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(db.text(f"SET LOCAL lock_timeout = '{MIGRACAO_LOCK_TIMEOUT}'"))
        yield _ConexaoMigracao(conn)
