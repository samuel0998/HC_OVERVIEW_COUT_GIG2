import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from flask import Flask

from models import db
from models.hc_gig2 import HCGig2
from models.registro_atividade import RegistroAtividade
from models.ticket import Ticket
from models.turno_config import HCTurnoConfig
from routes.hc import hc_bp

SP = ZoneInfo("America/Sao_Paulo")


class DesarquivamentoProgramadoTest(unittest.TestCase):
    """Planning programa dia/hora pro ticket voltar sozinho a ficar ativo pro
    shift, sem precisar desarquivar manualmente (ver
    routes.hc.programar_desarquivamento_ticket / _processar_desarquivamentos_programados)."""

    def setUp(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, LOGIN_DISABLED=True, SQLALCHEMY_DATABASE_URI="sqlite:///:memory:")
        db.init_app(app)
        app.register_blueprint(hc_bp)
        self.context = app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        self.addCleanup(db.session.remove)
        Ticket.__table__.create(db.engine)
        RegistroAtividade.__table__.create(db.engine)
        HCGig2.__table__.create(db.engine)
        HCTurnoConfig.__table__.create(db.engine)
        self.client = app.test_client()
        self.planning = SimpleNamespace(
            is_authenticated=True, login="planner1", nome="Planner", can_edit=True, can_edit_dados_cadastrais=True,
            is_admin=True, is_hard_expert=True,
        )
        self.user = patch("routes.hc.current_user", self.planning)
        self.user.start()
        self.addCleanup(self.user.stop)

    def _criar_ticket_arquivado(self, premise_id=7001, **extra):
        campos = dict(
            premise_id=premise_id,
            premise_type="LS",
            premise_name="Labor Share (LS)",
            setor="OUTBOUND",
            cargo="Associado",
            _amount=1,
            work_date=date.today(),
            source_responsible_login="shiftlead1",
            created_at=datetime.utcnow() - timedelta(days=1),
            hcview_arquivado=True,
            hcview_arquivado_por="planner1",
            hcview_arquivado_em=datetime.utcnow() - timedelta(hours=1),
        )
        campos.update(extra)
        ticket = Ticket(**campos)
        db.session.add(ticket)
        db.session.commit()
        return ticket

    def test_programa_desarquivamento_futuro(self):
        ticket = self._criar_ticket_arquivado()
        em_sp = datetime.now(SP) + timedelta(hours=3)
        response = self.client.post(f"/api/hc/tickets/{ticket.premise_id}/programar-desarquivamento", json={
            "em": em_sp.strftime("%Y-%m-%dT%H:%M"),
        })
        self.assertEqual(response.status_code, 200, response.get_json())

        db.session.refresh(ticket)
        self.assertIsNotNone(ticket.hcview_desarquivar_em)
        self.assertEqual(ticket.hcview_desarquivar_agendado_por, "planner1")
        # Grava em UTC; reconvertendo pra SP bate com o horário pedido (minuto a minuto).
        de_volta_sp = ticket.hcview_desarquivar_em.replace(tzinfo=ZoneInfo("UTC")).astimezone(SP)
        self.assertEqual(de_volta_sp.strftime("%Y-%m-%d %H:%M"), em_sp.strftime("%Y-%m-%d %H:%M"))

    def test_rejeita_data_no_passado(self):
        ticket = self._criar_ticket_arquivado()
        passado = (datetime.now(SP) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        response = self.client.post(f"/api/hc/tickets/{ticket.premise_id}/programar-desarquivamento", json={"em": passado})
        self.assertEqual(response.status_code, 400)

    def test_rejeita_quando_ticket_nao_esta_arquivado(self):
        ticket = self._criar_ticket_arquivado(premise_id=7002, hcview_arquivado=False, hcview_arquivado_por=None, hcview_arquivado_em=None)
        futuro = (datetime.now(SP) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        response = self.client.post(f"/api/hc/tickets/{ticket.premise_id}/programar-desarquivamento", json={"em": futuro})
        self.assertEqual(response.status_code, 400)

    def test_exige_hard_expert(self):
        with patch("routes.hc.current_user", SimpleNamespace(
            is_authenticated=True, login="x", nome="X", can_edit=True, can_edit_dados_cadastrais=True, is_admin=False, is_hard_expert=False,
        )):
            ticket = self._criar_ticket_arquivado(premise_id=7003)
            futuro = (datetime.now(SP) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
            response = self.client.post(f"/api/hc/tickets/{ticket.premise_id}/programar-desarquivamento", json={"em": futuro})
        self.assertEqual(response.status_code, 403)

    def test_cancelar_agendamento(self):
        ticket = self._criar_ticket_arquivado(
            premise_id=7004,
            hcview_desarquivar_em=datetime.utcnow() + timedelta(hours=2),
            hcview_desarquivar_agendado_por="planner1",
        )
        response = self.client.post(f"/api/hc/tickets/{ticket.premise_id}/programar-desarquivamento", json={"em": ""})
        self.assertEqual(response.status_code, 200)
        db.session.refresh(ticket)
        self.assertIsNone(ticket.hcview_desarquivar_em)
        self.assertIsNone(ticket.hcview_desarquivar_agendado_por)

    def test_auto_desarquiva_quando_horario_chega(self):
        ticket = self._criar_ticket_arquivado(
            premise_id=7005,
            hcview_desarquivar_em=datetime.utcnow() - timedelta(minutes=1),
            hcview_desarquivar_agendado_por="planner1",
        )
        response = self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        self.assertEqual(response.status_code, 200)

        db.session.refresh(ticket)
        self.assertFalse(ticket.hcview_arquivado)
        self.assertIsNone(ticket.hcview_arquivado_por)
        self.assertIsNone(ticket.hcview_desarquivar_em)
        self.assertIsNone(ticket.hcview_desarquivar_agendado_por)

        # E já aparece na listagem de tickets ativos (não arquivados).
        ativos = self.client.get("/api/hc/tickets-pendentes").get_json()
        ids_ativos = [t["premise_id"] for t in ativos["tickets"]]
        self.assertIn(ticket.premise_id, ids_ativos)

    def test_nao_desarquiva_antes_do_horario(self):
        ticket = self._criar_ticket_arquivado(
            premise_id=7006,
            hcview_desarquivar_em=datetime.utcnow() + timedelta(hours=5),
            hcview_desarquivar_agendado_por="planner1",
        )
        self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        db.session.refresh(ticket)
        self.assertTrue(ticket.hcview_arquivado)
        self.assertIsNotNone(ticket.hcview_desarquivar_em)

    def test_ticket_id_real_aparece_na_listagem(self):
        """tickets.id (SERIAL da tabela, diferente de premise_id) precisa
        aparecer no relatório - é o número que vai pra hc_gig2.ls_ticket_id."""
        ticket = self._criar_ticket_arquivado(premise_id=7008, id=55042)
        response = self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        self.assertEqual(response.status_code, 200)
        item = next(t for t in response.get_json()["tickets"] if t["premise_id"] == 7008)
        self.assertEqual(item["ticket_id"], 55042)

    def test_ticket_sem_id_mapeado_mostra_null(self):
        ticket = self._criar_ticket_arquivado(premise_id=7009)
        response = self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        item = next(t for t in response.get_json()["tickets"] if t["premise_id"] == 7009)
        self.assertIsNone(item["ticket_id"])

    def test_sugestao_desarquivamento_e_1h_antes_da_entrada_do_turno(self):
        """Pedido: sugestão padrão = 1h antes do horário de entrada do turno
        (Configuração de Shifts), no dia em que o prazo termina."""
        db.session.add(HCTurnoConfig(turno="BLUE NIGHT", hora_reset="20:00"))
        db.session.commit()

        ticket = self._criar_ticket_arquivado(
            premise_id=7010, premise_type="LS",
            setor="OUTBOUND", escala="BLUE", turno="NIGHT",
            work_date=date(2026, 11, 10),
        )
        response = self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        item = next(t for t in response.get_json()["tickets"] if t["premise_id"] == 7010)
        # LS: prazo = work_date. Entrada do turno BLUE NIGHT = 20:00 -> sugestão = 19:00.
        self.assertEqual(item["desarquivar_sugestao"], "2026-11-10T19:00")

    def test_sugestao_usa_dia_da_solicitacao_e_nao_o_prazo(self):
        """Fora de LS/LT o prazo vem antes da data solicitada; a sugestão tem
        que ficar no dia da solicitação, 1h antes da entrada do turno."""
        db.session.add(HCTurnoConfig(turno="BLUE NIGHT", hora_reset="19:00"))
        db.session.commit()
        self._criar_ticket_arquivado(
            premise_id=7012, premise_type="ON",
            setor="OUTBOUND", escala="BLUE", turno="NIGHT",
            work_date=date(2026, 12, 4),
        )
        response = self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        item = next(t for t in response.get_json()["tickets"] if t["premise_id"] == 7012)
        self.assertNotEqual(item["prazo"], "2026-12-04")  # garante que o caso cobre prazo != data solicitada
        self.assertEqual(item["desarquivar_sugestao"], "2026-12-04T18:00")

    def test_sugestao_fica_nula_sem_turno_reconhecivel(self):
        ticket = self._criar_ticket_arquivado(premise_id=7011, setor="OUTBOUND", escala="", turno="")
        response = self.client.get("/api/hc/tickets-pendentes?arquivados=1")
        item = next(t for t in response.get_json()["tickets"] if t["premise_id"] == 7011)
        self.assertIsNone(item["desarquivar_sugestao"])

    def test_arquivar_de_novo_limpa_agendamento_antigo(self):
        ticket = self._criar_ticket_arquivado(
            premise_id=7007,
            hcview_arquivado=False, hcview_arquivado_por=None, hcview_arquivado_em=None,
            hcview_desarquivar_em=datetime.utcnow() + timedelta(hours=5),
            hcview_desarquivar_agendado_por="planner1",
        )
        response = self.client.post(f"/api/hc/tickets/{ticket.premise_id}/arquivar", json={"arquivar": True})
        self.assertEqual(response.status_code, 200)
        db.session.refresh(ticket)
        self.assertTrue(ticket.hcview_arquivado)
        self.assertIsNone(ticket.hcview_desarquivar_em)
        self.assertIsNone(ticket.hcview_desarquivar_agendado_por)


    # ── Botoes "Arquivar todas" / "Programar todas" ─────────────────

    def test_arquivar_todas_arquiva_so_os_ativos_informados(self):
        a = self._criar_ticket_arquivado(8001, hcview_arquivado=False, hcview_arquivado_por=None, hcview_arquivado_em=None)
        b = self._criar_ticket_arquivado(8002, hcview_arquivado=False, hcview_arquivado_por=None, hcview_arquivado_em=None)
        fora = self._criar_ticket_arquivado(8003, hcview_arquivado=False, hcview_arquivado_por=None, hcview_arquivado_em=None)
        r = self.client.post("/api/hc/tickets/arquivar-em-massa", json={"premise_ids": [8001, 8002, "x"]})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["arquivados"], 2)
        for t in (a, b, fora):
            db.session.refresh(t)
        self.assertTrue(a.hcview_arquivado and b.hcview_arquivado)
        self.assertEqual(a.hcview_arquivado_por, "planner1")
        self.assertFalse(fora.hcview_arquivado)

    def test_programar_todas_usa_a_data_de_cada_ticket(self):
        t1 = self._criar_ticket_arquivado(8101)
        t2 = self._criar_ticket_arquivado(8102)
        t3 = self._criar_ticket_arquivado(8103)
        em1 = datetime.now(SP) + timedelta(hours=2)
        em2 = datetime.now(SP) + timedelta(days=1)
        r = self.client.post("/api/hc/tickets/programar-desarquivamento-em-massa", json={"itens": [
            {"premise_id": 8101, "em": em1.strftime("%Y-%m-%dT%H:%M")},
            {"premise_id": 8102, "em": em2.strftime("%Y-%m-%dT%H:%M")},
            {"premise_id": 8103, "em": ""},
        ]})
        self.assertEqual(r.status_code, 200, r.get_json())
        dados = r.get_json()
        self.assertEqual(dados["programados"], 2)
        self.assertEqual([e["premise_id"] for e in dados["erros"]], [8103])
        for t in (t1, t2, t3):
            db.session.refresh(t)
        to_sp = lambda d: d.replace(tzinfo=ZoneInfo("UTC")).astimezone(SP).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(to_sp(t1.hcview_desarquivar_em), em1.strftime("%Y-%m-%d %H:%M"))
        self.assertEqual(to_sp(t2.hcview_desarquivar_em), em2.strftime("%Y-%m-%d %H:%M"))
        self.assertIsNone(t3.hcview_desarquivar_em)

    def test_programar_todas_ignora_passado_e_nao_arquivado(self):
        self._criar_ticket_arquivado(8201)
        self._criar_ticket_arquivado(8202, hcview_arquivado=False)
        passado = (datetime.now(SP) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        futuro = (datetime.now(SP) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        r = self.client.post("/api/hc/tickets/programar-desarquivamento-em-massa", json={"itens": [
            {"premise_id": 8201, "em": passado}, {"premise_id": 8202, "em": futuro},
        ]})
        self.assertEqual(r.get_json()["programados"], 0)
        self.assertEqual(len(r.get_json()["erros"]), 2)

    def test_acoes_em_massa_exigem_hard_expert(self):
        self.planning.is_hard_expert = False
        self.assertEqual(self.client.post("/api/hc/tickets/arquivar-em-massa", json={"premise_ids": [1]}).status_code, 403)
        self.assertEqual(self.client.post("/api/hc/tickets/programar-desarquivamento-em-massa",
                                          json={"itens": [{"premise_id": 1, "em": "2099-01-01T05:00"}]}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
