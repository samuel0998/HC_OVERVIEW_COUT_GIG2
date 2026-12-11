import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from flask import Flask

from models import db
from models.hc_gig2 import HCGig2
from models.registro_atividade import RegistroAtividade
from routes.hc import hc_bp

COLUNAS = ["AGENCIA", "EMPLOYEE ID", "NOME", "NOME SOCIAL", "CPF", "TELEFONE", "LOGIN",
           "CARGO ID LOGISTICS", "CARGO AMAZON", "ADMISSAO", "ESCALA REV04",
           "AREA QUE ATUA REV04", "GESTOR", "GENERO", "TEMPO DE CASA", "NACIONALIDADE",
           "DATA DE NASCIMENTO", "STATUS"]


def _linha(**v):
    base = {c: "" for c in COLUNAS}
    base.update({"STATUS": "ATIVO"})
    for k, val in v.items():
        base[k.replace("_", " ").upper()] = val
    return base


class ImportRHAtivosTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, LOGIN_DISABLED=True, SECRET_KEY="t",
                          SQLALCHEMY_DATABASE_URI="sqlite:///:memory:")
        db.init_app(app)
        app.register_blueprint(hc_bp)
        self.context = app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        self.addCleanup(db.session.remove)
        HCGig2.__table__.create(db.engine)
        RegistroAtividade.__table__.create(db.engine)
        self.client = app.test_client()
        for alvo, valor in (
            ("routes.hc.current_user", SimpleNamespace(is_authenticated=True, can_edit=True,
                                                       can_edit_dados_cadastrais=True, can_delete=True, login="t", nome="T")),
            ("routes.hc.get_current_fc", lambda: "CWB1"),
        ):
            p = patch(alvo, valor)
            p.start()
            self.addCleanup(p.stop)

    def _xlsx(self, linhas):
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as w:
            pd.DataFrame([{"x": 1}]).to_excel(w, sheet_name="DASHBOARD", index=False)
            pd.DataFrame(linhas, columns=COLUNAS).to_excel(w, sheet_name="ATIVOS", index=False)
            pd.DataFrame([{"NOME": "X", "LOGIN": "x"}]).to_excel(w, sheet_name="DESLIGADOS REV 02", index=False)
        buf.seek(0)
        return buf

    def _post(self, linhas, simular=False):
        return self.client.post("/api/hc/import-rh-ativos", data={
            "arquivo": (self._xlsx(linhas), "GESTAO DE HEADCOUNT - RH.xlsx"),
            "simular": "1" if simular else "0",
        }, content_type="multipart/form-data")

    def _seed(self):
        db.session.add_all([
            HCGig2(nome_completo="Wagner G", login="wagnerg", cargo="PIT", area="INBOUND",
                   turno="BLUE DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Em LS", login="emls", cargo="Associado", area="ICQA",
                   turno="RED DAY", status="LS"),
            HCGig2(nome_completo="Fora Do RH", login="forarh", cargo="Associado", status="OPERACIONAL"),
        ])
        db.session.commit()

    def _linhas(self):
        return [
            _linha(agencia="IDL", nome="WAGNER GUIMARAES DOS SANTOS", login="WagnerG",
                   cargo_amazon="FC ASSOCIATE I ", escala_rev04="RED NIGHT", area_que_atua_rev04="OUTBOUND"),
            _linha(agencia="JABUR", nome="EM LS", login="emls", cargo_amazon="AA",
                   escala_rev04="BLUE DAY", area_que_atua_rev04="OUTBOUND"),
            _linha(agencia="4TRH", nome="WILIANE MORAES MARCOS", nome_social="WILI MARCOS",
                   login="wilmarc", cargo_amazon="PIT", escala_rev04="BLUE NIGHT",
                   area_que_atua_rev04="INBOUND", cpf="000.000.000-00"),
        ]

    def test_simulacao_nao_grava(self):
        self._seed()
        r = self._post(self._linhas(), simular=True)
        self.assertEqual(r.status_code, 200, r.get_json())
        d = r.get_json()
        self.assertEqual((d["inseridos"], d["atualizados"], d["total_fora_da_planilha"]), (1, 2, 1))
        self.assertIsNone(HCGig2.query.filter_by(login="wilmarc").first())
        self.assertEqual(HCGig2.query.filter_by(login="wagnerg").first().cargo, "PIT")

    def test_grava_atualiza_e_preserva(self):
        self._seed()
        r = self._post(self._linhas())
        self.assertEqual(r.status_code, 200, r.get_json())
        w = HCGig2.query.filter_by(login="wagnerg").first()
        self.assertEqual((w.nome_completo, w.cargo, w.area, w.turno, w.agencia, w.status),
                         ("WAGNER GUIMARAES DOS SANTOS", "Associado", "OUTBOUND", "RED NIGHT", "IDL", "OPERACIONAL"))
        ls = HCGig2.query.filter_by(login="emls").first()
        self.assertEqual((ls.area, ls.turno, ls.status, ls.agencia), ("ICQA", "RED DAY", "LS", "JABUR"))
        novo = HCGig2.query.filter_by(login="wilmarc").first()
        self.assertEqual((novo.nome_completo, novo.cargo, novo.status), ("WILI MARCOS", "PIT", "OPERACIONAL"))
        self.assertIsNotNone(HCGig2.query.filter_by(login="forarh").first())
        self.assertGreaterEqual(RegistroAtividade.query.count(), 3)

    def test_remover_ausentes(self):
        self._seed()
        db.session.add(HCGig2(nome_completo="Ja Desligado", login="desl", cargo="PIT", status="Desligado"))
        db.session.commit()
        r = self.client.post("/api/hc/import-rh-ativos", data={
            "arquivo": (self._xlsx(self._linhas()), "rh.xlsx"), "simular": "0", "remover_ausentes": "1",
        }, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["removidos"], 1)
        self.assertIsNone(HCGig2.query.filter_by(login="forarh").first())
        self.assertIsNotNone(HCGig2.query.filter_by(login="desl").first())
        self.assertEqual(HCGig2.query.count(), 4)

    def test_import_antigo_recusa_planilha_rh(self):
        self._seed()
        r = self.client.post("/api/hc/import-csv", data={
            "arquivo": (self._xlsx(self._linhas()), "rh.xlsx"),
        }, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertIn("ATIVOS", r.get_json()["erro"])
        self.assertEqual(HCGig2.query.count(), 3)

    def test_bloqueado_fora_do_cwb1(self):
        with patch("routes.hc.get_current_fc", lambda: "GIG2"):
            r = self._post(self._linhas())
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
