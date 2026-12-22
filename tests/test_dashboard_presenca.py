"""Indicadores de presença do Dashboard (dados validados do Tree)."""
import unittest
from types import SimpleNamespace

import json
from unittest.mock import patch

from flask import Flask

from models import db
from models.attendance_diario import HCAttendancePessoa, HCAttendanceTurno
from models.fclm_presenca import FCLMDerrubado, FCLMPresencaSnapshot, FCLMVerificacaoTurno, indicadores_presenca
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
        for model in (FCLMPresencaSnapshot, FCLMVerificacaoTurno, FCLMDerrubado, HCAttendanceTurno, HCAttendancePessoa, HCGig2, HCTurnoConfig):
            model.__table__.create(bind=db.engines["GIG2"])
        p = patch("routes.fclm_presenca.current_user", SimpleNamespace(is_authenticated=True, can_dashboard=True, can_lc_tree=True, can_edit=True, nome="Teste", login="teste"))
        p.start(); self.addCleanup(p.stop)
        self.client = app.test_client()

    def _colaborador(self, **kw):
        kw.setdefault("status", "OPERACIONAL")
        db.session.add(HCGig2(**kw)); db.session.commit()

    def test_derrubar_pendurado_tira_de_he_e_vai_para_tratar(self):
        from datetime import datetime as dt
        self._colaborador(nome_completo="Noite Pendurada", login="np", cargo="Associado", area="OUTBOUND", turno="RED NIGHT")
        db.session.add(FCLMVerificacaoTurno(fc="GIG2", turno="BLUE DAY", total=1, coletado_em=dt.utcnow(), resultados_json=json.dumps([
            {"hc_id": 1, "login": "np", "presente": True, "setor": "Indireto / Suporte", "processo": "Time Off Task",
             "ultimo_fim": "", "no_relogio": True, "mapeamento": True}])))
        db.session.commit()
        d = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertEqual([x["login"] for x in d["outro_turno"]], ["np"])
        self.assertEqual(d["pendurados"], [])
        r = self.client.post("/api/hc/tree/auditoria-fclm/derrubar", json={"turno": "BLUE DAY", "ids": [1]})
        self.assertEqual(r.status_code, 200)
        d = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertEqual((d["sem_producao"], d["he"], d["turno_anterior"]), ([], [], []))
        self.assertEqual([x["login"] for x in d["pendurados"]], ["np"])
        self.assertTrue(d["por_id"]["1"]["pendurado"])
        self.assertEqual(d["pendurados"][0]["derrubado_por"], "Teste (teste)")
        did = d["pendurados"][0]["derrubado_id"]
        self.client.post(f"/api/hc/tree/auditoria-fclm/derrubados/{did}")
        d = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertTrue(d["pendurados"][0]["tratado"])
        self.client.delete(f"/api/hc/tree/auditoria-fclm/derrubados/{did}")
        d = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertEqual(len(d["pendurados"]), 0)
        self.assertFalse(d["por_id"]["1"].get("pendurado"))

    def test_quem_bateu_a_saida_nao_esta_no_setor_agora(self):
        from datetime import datetime as dt
        self._colaborador(nome_completo="Fica", login="fica", cargo="Associado", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="Foi", login="foi", cargo="Associado", area="INBOUND", turno="BLUE DAY")
        base = {"presente": True, "setor": "Inbound", "processo": "Stow", "ultimo_fim": "12/19-10:00:00"}
        db.session.add(FCLMVerificacaoTurno(fc="GIG2", turno="BLUE DAY", total=2, coletado_em=dt.utcnow(), resultados_json=json.dumps([
            dict(base, hc_id=1, login="fica", no_relogio=True), dict(base, hc_id=2, login="foi", no_relogio=False)])))
        db.session.commit()
        d = self.client.get("/api/hc/dashboard/presenca?turno=BLUE DAY").get_json()
        s = d["setores"][0]
        self.assertEqual((s["presentes"], s["saiu"], s["efetivo"]), (2, 1, 1))
        a = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertTrue(a["por_id"]["2"]["saiu"])
        self.assertNotIn("saiu", a["por_id"]["1"])

    def test_janela_do_turno_encerrado_respeita_escala(self):
        from datetime import datetime as dt
        from routes.fclm_presenca import janela_turno
        h = {"RED DAY": (7, 0), "BLUE NIGHT": (19, 0)}
        # 19/12/2026 é dia RED (ciclo RRBBRRRBBB a partir de 03/12).
        ini, fim = janela_turno("RED DAY", h, dt(2026, 12, 19, 19, 30))
        self.assertEqual((ini, fim), (dt(2026, 12, 19, 7, 0), dt(2026, 12, 19, 19, 0)))
        self.assertIsNone(janela_turno("BLUE NIGHT", h, dt(2026, 12, 20, 7, 30)))  # 19/12 RED: BLUE NIGHT folgou
        self.assertIsNone(janela_turno("RED DAY", {}, dt(2026, 12, 19, 19, 30)))

    def test_grava_attendance_total_e_por_setor_uma_vez(self):
        from datetime import datetime as dt, timedelta as td
        from routes.fclm_presenca import gravar_attendance_turno, gravar_attendance_turnos_encerrados, _ATTENDANCE_FEITO
        self._colaborador(nome_completo="A1", login="a1", cargo="Associado", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="A2", login="a2", cargo="PIT", area="INBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="A3", login="a3", cargo="Associado", area="OUTBOUND", turno="BLUE DAY")
        self._colaborador(nome_completo="Ls", login="ls", cargo="Associado", area="OUTBOUND", turno="BLUE DAY",
                          status="LS", ls_area_origem="INBOUND")
        self._colaborador(nome_completo="He", login="he", cargo="Associado", area="OUTBOUND", turno="BLUE DAY", status="VTE")
        base = {"presente": True, "setor": "Inbound", "processo": "Stow", "ultimo_fim": "", "no_relogio": True}
        db.session.add(FCLMVerificacaoTurno(fc="GIG2", turno="BLUE DAY", total=3, coletado_em=dt.utcnow(), resultados_json=json.dumps([
            dict(base, hc_id=1, login="a1"), dict(base, hc_id=2, login="a2"),
            {"hc_id": 3, "login": "a3", "presente": False}])))
        db.session.commit()
        ini = dt(2026, 12, 21, 7, 0)
        n = gravar_attendance_turno("GIG2", "BLUE DAY", ini, ini + td(hours=12))
        self.assertEqual(n, 3)  # TOTAL + INBOUND + OUTBOUND
        rows = {r.setor: r for r in HCAttendanceTurno.query.all()}
        t = rows["TOTAL"]
        self.assertEqual((t.escalados, t.presentes, t.faltas, t.attendance), (3, 2, 1, 66.7))
        self.assertEqual((t.ls_entrou, t.he, t.sinergia), (1, 1, 2))
        self.assertEqual((rows["OUTBOUND"].ls_entrou, rows["OUTBOUND"].he, rows["OUTBOUND"].sinergia), (1, 1, 2))
        self.assertEqual(rows["INBOUND"].ls_saiu, 1)
        self.assertEqual(rows["INBOUND"].attendance, 100.0)
        # Regravar substitui (não duplica)
        gravar_attendance_turno("GIG2", "BLUE DAY", ini, ini + td(hours=12), origem="manual")
        self.assertEqual(HCAttendanceTurno.query.count(), 3)
        self.assertEqual(HCAttendancePessoa.query.count(), 5)  # 3 escalados + LS + HE
        d = self.client.get("/api/hc/attendance-diario?de=2026-12-21&turno=BLUE DAY").get_json()
        self.assertEqual(d["total"], 3)
        self.assertEqual({l["setor"] for l in d["linhas"]}, {"TOTAL", "INBOUND", "OUTBOUND"})

    def test_parcial_a_cada_4h_e_final_no_fechamento(self):
        from datetime import datetime as dt
        from routes.fclm_presenca import gravar_attendance_pendente, _ATTENDANCE_FEITO
        _ATTENDANCE_FEITO.clear()
        db.session.add(HCTurnoConfig(turno="BLUE DAY", hora_reset="07:00")); db.session.commit()
        self._colaborador(nome_completo="A1", login="a1", cargo="Associado", area="INBOUND", turno="BLUE DAY")
        db.session.add(FCLMVerificacaoTurno(fc="GIG2", turno="BLUE DAY", total=1, coletado_em=dt.utcnow(), resultados_json=json.dumps([
            {"hc_id": 1, "login": "a1", "presente": True, "setor": "Inbound", "processo": "Stow", "ultimo_fim": "", "no_relogio": True}])))
        db.session.commit()
        total = lambda: HCAttendanceTurno.query.filter_by(setor="TOTAL").one_or_none()
        # 21/12/2026 é dia BLUE. Com 2 h de turno ainda não grava.
        self.assertEqual(gravar_attendance_pendente(dt(2026, 12, 21, 9, 0)), 0)
        self.assertIsNone(total())
        # 4 h de turno: parcial.
        self.assertEqual(gravar_attendance_pendente(dt(2026, 12, 21, 11, 5)), 1)
        self.assertEqual(total().origem, "parcial")
        self.assertEqual(gravar_attendance_pendente(dt(2026, 12, 21, 11, 30)), 0)  # mesmo marco: não regrava
        r = total(); r.gravado_em = dt(2026, 12, 21, 14, 5); db.session.commit()  # gravado às 11:05 (SP)
        # 8 h de turno: regrava a parcial (substitui, não duplica).
        self.assertEqual(gravar_attendance_pendente(dt(2026, 12, 21, 15, 10)), 1)
        self.assertEqual(HCAttendanceTurno.query.filter_by(setor="TOTAL").count(), 1)
        # Fechou às 19:00: gravação final.
        self.assertEqual(gravar_attendance_pendente(dt(2026, 12, 21, 19, 20)), 1)
        self.assertEqual(total().origem, "automatico")
        self.assertEqual(gravar_attendance_pendente(dt(2026, 12, 21, 21, 0)), 0)  # final não é regravada

    def test_timer_roda_uma_passada_por_fc_sem_erro(self):
        from routes.fclm_presenca import _rodar_attendance_todos_fcs, iniciar_timer_attendance
        _rodar_attendance_todos_fcs(self.client.application)  # sem dados: não grava nem quebra
        self.assertEqual(HCAttendanceTurno.query.count(), 0)
        self.assertIsNone(iniciar_timer_attendance(self.client.application))  # desligado em testes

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


class FiltroLSDoQuadroTest(TreeTestBase):
    """Exemplo do usuário: OUTBOUND tem 30, emprestou 2 -> sem o filtro LS
    continua 30; com LS ligado vira 28 (e soma quem chegou emprestado)."""

    def setUp(self):
        super().setUp()
        from datetime import date, timedelta
        from models.lc_atual import LCAtual
        LCAtual.__table__.create(db.engine)
        volta = date.today() + timedelta(days=3)
        for i in range(3):
            self._colaborador(nome_completo=f"Out{i}", login=f"out{i}", cargo="Associado", area="OUTBOUND", turno="RED DAY")
        # OUTBOUND emprestou 1 para o INBOUND
        self._colaborador(nome_completo="Saiu", login="saiu", cargo="Associado", area="INBOUND", turno="RED DAY",
                          status="LS", ls_area_origem="OUTBOUND", ls_turno_origem="RED DAY", ls_retorno_data=volta)
        # INBOUND emprestou 2 para o OUTBOUND
        for i in range(2):
            self._colaborador(nome_completo=f"Veio{i}", login=f"veio{i}", cargo="PIT", area="OUTBOUND", turno="RED DAY",
                              status="LS", ls_area_origem="INBOUND", ls_turno_origem="RED DAY", ls_retorno_data=volta)

    def _outbound(self, status):
        with self._como():
            d = self.client.get(f"/api/hc/dashboard?area=OUTBOUND&status={status}").get_json()
        return d

    def test_sem_ls_e_o_quadro_de_origem(self):
        d = self._outbound("OPERACIONAL")
        self.assertEqual(d["cards"]["hc_total"], 4)  # 3 da casa + o emprestado volta a contar
        self.assertEqual(d["visao_ls"], "origem")

    def test_com_ls_e_o_quadro_real(self):
        d = self._outbound("OPERACIONAL,LS")
        self.assertEqual(d["cards"]["hc_total"], 5)  # 4 - 1 que saiu + 2 que vieram
        self.assertEqual(d["status"]["LS"], 2)
        self.assertEqual(d["visao_ls"], "real")

    def test_so_ls_mostra_quem_esta_emprestado_no_setor(self):
        self.assertEqual(self._outbound("LS")["cards"]["hc_total"], 2)

    def test_quadro_ao_vivo(self):
        self._colaborador(nome_completo="He", login="he1", cargo="Associado", area="OUTBOUND", turno="RED DAY", status="VTE")
        self._colaborador(nome_completo="Fac", login="fac", cargo="Associado", area="FACILITIES", turno="RED DAY")
        with self._como():
            d = self.client.get("/api/hc/dashboard/quadro-ao-vivo?turno=RED DAY").get_json()
        s = {x["setor"]: x for x in d["setores"]}
        self.assertNotIn("FACILITIES", s)
        self.assertEqual((s["OUTBOUND"]["operacional"], s["OUTBOUND"]["ls"], s["OUTBOUND"]["vte"],
                          s["OUTBOUND"]["ls_saiu"], s["OUTBOUND"]["total"]), (3, 2, 1, 1, 6))
        self.assertEqual((s["INBOUND"]["ls"], s["INBOUND"]["ls_saiu"]), (1, 2))


class AttendanceDiarioPorChaveTest(unittest.TestCase):
    """Ferramentas externas (Assumptions/DBR) leem o attendance com a chave de aplicação, sem login."""

    def setUp(self):
        from models.central_auth import AcessoAplicacao, Aplicacao, AuditoriaCentral, ChaveAplicacao
        from models.operadores import Operadores
        app = Flask(__name__)
        app.config.update(
            TESTING=True, SECRET_KEY="t", DEFAULT_FC="GIG2",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_BINDS={"GIG2": "sqlite:///:memory:"},
        )
        db.init_app(app)
        app.register_blueprint(fclm_bp)
        self.ctx = app.app_context(); self.ctx.push()
        self.addCleanup(self.ctx.pop)
        self.addCleanup(db.session.remove)
        for model in (Operadores, Aplicacao, ChaveAplicacao, AcessoAplicacao, AuditoriaCentral, HCAttendanceTurno, HCAttendancePessoa):
            model.__table__.create(bind=db.engines["GIG2"])
        self.aplicacao = Aplicacao(slug="assumptions", nome="Assumptions", ativa=True)
        db.session.add(self.aplicacao); db.session.commit()
        chave, self.segredo = ChaveAplicacao.gerar(self.aplicacao.id, "teste", "admin1")
        db.session.add(chave)
        from datetime import date
        for fc in ("GIG2", "CNF2"):
            db.session.add(HCAttendanceTurno(fc=fc, data_turno=date(2026, 12, 20), turno="RED DAY", setor="TOTAL",
                                             escalados=100, presentes=85))
        db.session.commit()
        p = patch("routes.fclm_presenca.current_user", SimpleNamespace(is_authenticated=False))
        p.start(); self.addCleanup(p.stop)
        self.client = app.test_client()

    def _get(self, url, segredo=None):
        headers = {"Authorization": f"Bearer {segredo}"} if segredo else {}
        return self.client.get(url, headers=headers)

    def test_chave_valida_le_o_fc_pedido(self):
        r = self._get("/api/hc/attendance-diario?fc=CNF2&de=2026-12-15&ate=2026-12-22", self.segredo)
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["total"], 1)
        self.assertEqual((d["linhas"][0]["fc"], d["linhas"][0]["presentes"]), ("CNF2", 85))

    def test_sem_login_e_sem_chave_recusa(self):
        self.assertEqual(self._get("/api/hc/attendance-diario?fc=CNF2").status_code, 401)

    def test_chave_invalida_ou_app_inativa_recusa(self):
        self.assertEqual(self._get("/api/hc/attendance-diario?fc=CNF2", "errada").status_code, 401)
        self.aplicacao.ativa = False; db.session.commit()
        self.assertEqual(self._get("/api/hc/attendance-diario?fc=CNF2", self.segredo).status_code, 401)

    def test_chave_exige_fc(self):
        self.assertEqual(self._get("/api/hc/attendance-diario", self.segredo).status_code, 400)


class AttendanceRetroativoTest(unittest.TestCase):
    """Turnos passados: mesmas regras (sem batida e sem processo = falta), HC como era na data."""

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
        for model in (FCLMPresencaSnapshot, FCLMVerificacaoTurno, FCLMDerrubado, HCAttendanceTurno, HCAttendancePessoa, HCGig2, HCTurnoConfig):
            model.__table__.create(bind=db.engines["GIG2"])
        p = patch("routes.fclm_presenca.current_user", SimpleNamespace(is_authenticated=True, can_dashboard=True, can_lc_tree=True, can_edit=True, nome="Teste", login="teste"))
        p.start(); self.addCleanup(p.stop)
        self.client = app.test_client()
        from datetime import datetime as dt
        db.session.add(HCTurnoConfig(turno="BLUE DAY", hora_reset="07:00"))
        antigo = dt(2026, 11, 1)
        pessoas = [
            dict(nome_completo="Joao Presente", login="jp", cargo="Associado", area="INBOUND", turno="BLUE DAY"),
            dict(nome_completo="Maria Faltou", login="mf", cargo="Associado", area="INBOUND", turno="BLUE DAY"),
            dict(nome_completo="Pedro Pit", login="pp", cargo="PIT", area="OUTBOUND", turno="BLUE DAY",
                 status="LS", ls_area_origem="OUTBOUND", ls_turno_origem="BLUE DAY"),  # LS hoje: no passado era operacional
            dict(nome_completo="Ana Saiu", login="as", cargo="Associado", area="OUTBOUND", turno="BLUE DAY",
                 status="Desligado", data_desligamento=dt(2026, 12, 20).date()),  # ainda ativa em 15/12
            dict(nome_completo="Novo Contratado", login="nc", cargo="Associado", area="INBOUND", turno="BLUE DAY",
                 created_at=dt(2026, 12, 18)),  # entrou depois de 15/12
            dict(nome_completo="Rita Red", login="rr", cargo="Associado", area="OUTBOUND", turno="RED NIGHT"),
        ]
        for kw in pessoas:
            kw.setdefault("status", "OPERACIONAL"); kw.setdefault("created_at", antigo)
            db.session.add(HCGig2(**kw))
        db.session.commit()
        self.ids = {c.login: c.id for c in HCGig2.query.all()}

    def test_lista_do_dia_e_folga_pela_escala(self):
        # 15/12/2026 é dia BLUE (ciclo RRBBRRRBBB a partir de 03/12).
        d = self.client.get("/api/fclm/attendance-retroativo/lista?fc=GIG2&turno=BLUE DAY&data=2026-12-15").get_json()
        self.assertFalse(d["folga"])
        self.assertEqual((d["inicio"], d["fim"]), ("2026-12-15T07:00", "2026-12-15T19:00"))
        self.assertEqual({c["login"] for c in d["colaboradores"]}, {"jp", "mf", "pp", "as"})
        d = self.client.get("/api/fclm/attendance-retroativo/lista?fc=GIG2&turno=BLUE DAY&data=2026-12-13").get_json()
        self.assertTrue(d["folga"])  # 13/12 é RED

    def test_calcula_falta_pelo_login_he_e_grava(self):
        url = "/api/fclm/attendance-retroativo"
        tot = [
            {"fclm_id": "11", "nome": "PRESENTE,JOAO", "login": "", "horas_tot": 9, "horas_total": 11},
            {"fclm_id": "33", "nome": "Ana Saiu", "login": "as", "horas_tot": 8, "horas_total": 10},
            {"fclm_id": "44", "nome": "Rita Red", "login": "rr", "horas_tot": 6, "horas_total": 7},  # RED NIGHT em dia BLUE = HE
        ]
        corpo = {"fc": "GIG2", "turno": "BLUE DAY", "data": "2026-12-15", "tot": tot}
        pend = self.client.post(url, json=corpo).get_json()["pendentes"]
        self.assertEqual({p["login"] for p in pend}, {"mf", "pp"})
        verif = [{"hc_id": self.ids["mf"], "login": "mf", "presente": False},
                 {"hc_id": self.ids["pp"], "login": "pp", "presente": True}]
        r = self.client.post(url, json={**corpo, "verificacao": verif, "gravar": True})
        self.assertEqual(r.status_code, 200, r.get_json())
        t = HCAttendanceTurno.query.filter_by(setor="TOTAL").one()
        self.assertEqual((t.escalados, t.presentes, t.faltas, t.he, t.origem), (4, 3, 1, 1, "retroativo"))
        self.assertEqual(t.attendance, 75.0)
        out = HCAttendanceTurno.query.filter_by(setor="OUTBOUND").one()
        self.assertEqual((out.escalados, out.presentes, out.he, out.sinergia), (2, 2, 1, 1))
        sit = {p.login: (p.situacao, p.presente, p.setor) for p in HCAttendancePessoa.query.all()}
        self.assertEqual(sit, {
            "jp": ("presente", True, "INBOUND"), "mf": ("falta pelo login", False, "INBOUND"),
            "pp": ("presente", True, "OUTBOUND"), "as": ("presente", True, "OUTBOUND"),
            "rr": ("HE", True, "OUTBOUND")})
        d = self.client.get("/api/hc/attendance-diario/pessoas?de=2026-12-15&situacao=falta pelo login").get_json()
        self.assertEqual([l["login"] for l in d["linhas"]], ["mf"])
        # Gravação do fechamento não é sobrescrita pelo retroativo (só com forcar).
        t.origem = "automatico"; db.session.commit()
        d = self.client.post(url, json={**corpo, "verificacao": verif, "gravar": True}).get_json()
        self.assertTrue(d["mantido"])
        self.assertEqual(HCAttendanceTurno.query.filter_by(setor="TOTAL").one().origem, "automatico")
