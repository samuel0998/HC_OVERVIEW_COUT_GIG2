"""Migracoes do boot nao podem travar o login do Maestro durante o deploy."""
import unittest

from models.migracao import _ConexaoMigracao


class _Clausula:
    def __init__(self, text):
        self.text = text


class _ConnFake:
    """Finge o information_schema de uma tabela hc_gig2 ja migrada."""

    def __init__(self):
        self.executados = []
        self.colunas = [
            # column_name, is_nullable, column_default, character_maximum_length
            ("login", "YES", None, 50),
            ("presente_fc", "NO", "true", None),
            ("pit_trainee", "NO", "false", None),
            ("causa_afastamento", "YES", None, 500),
            ("agencia", "YES", None, 100),
        ]

    def execute(self, clausula, params=None):
        sql = getattr(clausula, "text", str(clausula))
        if "information_schema.columns" in sql:
            linhas = self.colunas

            class R:
                def fetchall(self_inner):
                    return linhas
            return R()
        self.executados.append(sql)
        return "executado"


class MigracaoPulaDDLAplicadoTest(unittest.TestCase):
    def setUp(self):
        self.fake = _ConnFake()
        self.conn = _ConexaoMigracao(self.fake)

    def run_sql(self, sql):
        return self.conn.execute(_Clausula(sql))

    def test_ddl_ja_aplicado_nao_vai_ao_banco(self):
        for sql in (
            "ALTER TABLE hc_gig2 ADD COLUMN IF NOT EXISTS agencia VARCHAR(100)",
            "ALTER TABLE hc_gig2 ALTER COLUMN login DROP NOT NULL",
            "ALTER TABLE hc_gig2 ALTER COLUMN presente_fc SET NOT NULL",
            "ALTER TABLE hc_gig2 ALTER COLUMN presente_fc SET DEFAULT TRUE",
            "ALTER TABLE hc_gig2 ALTER COLUMN pit_trainee SET DEFAULT FALSE",
            "ALTER TABLE hc_gig2 ALTER COLUMN causa_afastamento TYPE VARCHAR(500)",
        ):
            self.run_sql(sql)
        self.assertEqual(self.fake.executados, [])
        self.assertEqual(self.conn.pulados, 6)

    def test_ddl_que_falta_e_executado(self):
        self.run_sql("ALTER TABLE hc_gig2 ADD COLUMN IF NOT EXISTS coluna_nova DATE")
        self.run_sql("ALTER TABLE hc_gig2 ALTER COLUMN agencia SET NOT NULL")
        self.run_sql("ALTER TABLE hc_gig2 ALTER COLUMN causa_afastamento TYPE VARCHAR(800)")
        self.assertEqual(len(self.fake.executados), 3)

    def test_comandos_que_nao_sao_ddl_passam_direto(self):
        self.run_sql("UPDATE hc_gig2 SET cargo = 'Associado' WHERE UPPER(TRIM(cargo)) = 'AA'")
        self.assertEqual(len(self.fake.executados), 1)


if __name__ == "__main__":
    unittest.main()
