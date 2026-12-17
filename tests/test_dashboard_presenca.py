"""Indicadores de presença do Dashboard (dados validados do Tree)."""
import unittest
from types import SimpleNamespace

import json
from unittest.mock import patch

from flask import Flask

from models import db
from models.fclm_presenca import FCLMPresencaSnapshot, FCLMVerificacaoTurno, indicadores_presenca
from models.hc_gig2 import HCGig2
from models.turno_config import HCTurnoConfig
from routes.fclm_presenca import fclm_bp
from tests.test_tree import TreeTestBase


def _hc(i, area, status="OPERACIONAL", cargo="Associado", turno="BLUE DAY", **extra):
    base = dict(id=i, nome_completo=f"Pessoa {i}", login=f"p{i}", area=area, turno=turno, status=status,
                cargo=cargo, ls_area_origem=None, vte_area_origem=None, vte_turno_origem=None, status_agendado=None)
    base.update(extra)
    return SimpleNamespace(**base)


class IndicadoresPresencaTest(unittest.TestCase):
    def setUp(self):
        self.hc = [
            _hc(1, "INBOUND"),                                   # presente
            _hc(2, "INBOUND", cargo="PIT"),                      # presente (PIT)
            _hc(3, "INBOUND"),                                   # falta pelo login
            _hc(4, "INBOUND"),                                   # falta só pelo nome
            _hc(5, "INBOUND", status="Ausência"),                # ausência aplicada
            _hc(6, "INBOUND", status="VTO"),                     # fora da conta
            _hc(7, "OUTBOUND", status="LS", ls_area_origem="INBOUND"),  # emprestado IN -> OUT
            _hc(8, "OUTBOUND", status="VTE", vte_area_origem="OUTBOUND", vte_turno_origem="RED DAY"),  # HE
            _hc(9, "OUTBOUND"),                                  # presente
            _hc(10, "OUTBOUND", turno="RED DAY"),               # outro turno: fora
            _hc(11, "OUTBOUND", cargo="Analista"),               # outro cargo: fora
            _hc(12, "INBOUND", status="Férias"),                 # não poderia vir: fora
            _hc(13, "OUTBOUND", status="Licença"),               # não poderia vir: fora
        ]
        self.auditoria = {
            "por_id": {1: {"presente": True}, 2: {"presente": True}, 7: {"presente": True},
                       8: {"presente": True}, 9: {"presente": True},
                       3: {"presente": False, "fonte": "login"}, 4: {"presente": False, "fonte": "nome"}},
            "faltas": [{"id": 3, "fonte": "login"}, {"id": 4, "fonte": "nome"}],
        }
        self.r = indicadores_presenca(self.hc, self.auditoria, "BLUE DAY")

    def test_escalados_sao_operacionais_mais_ausencia(self):
        t = self.r["turno_total"]
        # operacionais 1,2,3,4,9 + Ausência 5 = 6; presentes 1,2,9; faltas 3 (login) e 5 (Ausência)
        self.assertEqual((t["escalados"], t["presentes"], t["faltas"], t["a_confirmar"]), (6, 3, 2, 1))
        self.assertEqual(t["attendance"], 50.0)
        self.assertEqual(t["he"], 1)
        self.assertEqual(t["fora"], {"VTO": 1, "LS": 1, "Férias": 1, "Licença": 1})

    def test_no_setor_agora_soma_ls_e_he(self):
        s = {x["setor"]: x for x in self.r["setores"]}
        self.assertEqual((s["INBOUND"]["escalados"], s["INBOUND"]["presentes"], s["INBOUND"]["ls_saiu"]), (5, 2, 1))
        self.assertEqual((s["OUTBOUND"]["ls_entrou"], s["OUTBOUND"]["he"]), (1, 1))
        self.assertEqual(s["OUTBOUND"]["efetivo"], 3)  # 1 operacional + 1 LS que chegou + 1 HE
        self.assertEqual(s["INBOUND"]["efetivo"], 2)

    def test_presentes_por_cargo_he_e_ls(self):
        p = self.r["presentes"]
        self.assertEqual((p["AA"], p["PIT"], p["total"], p["he_aa"]), (2, 1, 3, 1))
        self.assertEqual(self.r["ls"]["por_destino"], [{"setor": "OUTBOUND", "total": 1, "origens": {"INBOUND": 1}}])
        self.assertEqual(self.r["he"]["por_setor"], {"OUTBOUND": 1})
        self.assertEqual([f["id"] for f in self.r["faltas"]], [3, 5])
        self.assertEqual([f["id"] for f in self.r["a_confirmar"]], [4])


class RotaPresencaTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(
            TESTING=True, LOGIN_DISABLED=True, SECRET_KEY="t", DEFAULT_FC="GIG2",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_BINDS={"GIG2": "sqlite:///:memory:"},
            FC_DATABASES={"GIG2": {"label": "GIG2"}},
        )
        db.init_app(app)
        app.register_blueprint(fclm_bp)
        self.ctx = app.app_context(); self.ctx.push()
        self.addCleanup(self.ctx.pop)
        self.addCleanup(db.session.remove)
        for model in (FCLMPresencaSnapshot, FCLMVerificacaoTurno, HCGig2, HCTurnoConfig):
            model.__table__.create(bind=db.engines["GIG2"])
        p = patch("routes.fclm_presenca.current_user", SimpleNamespace(is_authenticated=True, can_dashboard=True, can_lc_tree=True))
        p.start(); self.addCleanup(p.stop)
        self.client = app.test_client()

    def _colaborador(self, **kw):
        kw.setdefault("status", "OPERACIONAL")
        db.session.add(HCGig2(**kw)); db.session.commit()

    def test_com_retrato_calcula_attendance(self):
        self._colaborador(nome_completo="Joao Pedro da Silva", login="jps", cargo="Associado", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="Carlos Lima", login="cl", cargo="PIT", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="Ana Costa", login="ac", cargo="Associado", area="OUTBOUND", turno="BLUE DAY",
                          status="LS", ls_area_origem="INBOUND")
        db.session.add(FCLMPresencaSnapshot(fc="GIG2", total=2, pessoas_json=json.dumps([
            {"nome": "SILVA,Joao Pedro", "setor": "Inbound", "processo": "Stow"},
            {"nome": "COSTA,Ana", "setor": "Outbound", "processo": "Pick"},
        ])))
        db.session.commit()
        d = self.client.get("/api/hc/dashboard/presenca?turno=BLUE DAY").get_json()
        self.assertTrue(d["disponivel"])
        t = d["turno_total"]
        self.assertEqual((t["escalados"], t["presentes"], t["a_confirmar"]), (2, 1, 1))
        self.assertEqual(t["fora"], {"LS": 1})
        self.assertEqual(d["presentes"]["AA"], 1)
        self.assertEqual(d["ls"]["por_destino"][0]["setor"], "OUTBOUND")

    def test_sem_retrato_responde_sem_dados(self):
        r = self.client.get("/api/hc/dashboard/presenca?turno=RED DAY")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:300])
        d = r.get_json()
        self.assertEqual((d["disponivel"], d["turno"]), (False, "RED DAY"))
        self.assertIn("BLUE NIGHT", d["turnos"])



class PaginaDashboardTest(TreeTestBase):
    def test_pagina_do_dashboard_tem_a_presenca(self):
        with self._como():
            html = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn("Presença do turno", html)


class DashboardSoAAePITTest(TreeTestBase):
    def test_analista_fica_fora_do_dashboard(self):
        from models.lc_atual import LCAtual
        LCAtual.__table__.create(db.engine)
        self._colaborador(nome_completo="Aa", login="aa1", cargo="Associado", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="Pit", login="pit1", cargo="PIT", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="Ana", login="an1", cargo="Analista", area="INBOUND", turno="BLUE DAY")
        with self._como():
            d = self.client.get("/api/hc/dashboard").get_json()
        self.assertEqual((d["cards"]["hc_total"], d["cards"]["hc_operacional"]), (2, 2))
        self.assertNotIn("Analista", d["por_cargo"])
        self.assertEqual(d["filtros_disponiveis"]["cargos"], ["Associado", "PIT"])
        self.assertEqual(d["operacional_por_turno"]["BLUE DAY"], {"Associado": 1, "PIT": 1})


class AusenciaSemDataTest(unittest.TestCase):
    def test_grava_a_data_para_a_ausencia_expirar(self):
        from datetime import date
        c = HCGig2(nome_completo="X", cargo="Associado", status="Ausência", data_inicio_ausencia=None)
        self.assertTrue(c.aplicar_status_por_data(hoje=date(2026, 12, 17)))
        self.assertEqual(c.data_inicio_ausencia, date(2026, 12, 17))
        c.aplicar_status_por_data(hoje=date(2026, 12, 18))
        self.assertEqual(c.status, "OPERACIONAL")


class PessoasPorSetorTest(IndicadoresPresencaTest):
    def test_setor_lista_quem_e_escalado(self):
        s = {x["setor"]: x for x in self.r["setores"]}
        sit = [(p["nome_completo"], p["situacao"]) for p in s["INBOUND"]["pessoas"]]
        self.assertEqual(sit[0], ("Pessoa 5", "Ausência aplicada"))
        self.assertEqual(len(sit), s["INBOUND"]["escalados"])
        self.assertEqual(s["INBOUND"]["ausencias"], 1)
