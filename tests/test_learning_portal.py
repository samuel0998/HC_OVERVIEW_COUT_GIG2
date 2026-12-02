"""Learning Portal: regras puras (aptidao, inscricao, ramp up) e fumaca das telas/APIs."""
import io
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from models import db
from models.hc_gig2 import HCGig2
from models.lc_atual import LCAtual
from models.learning import (
    LPConclusao,
    LPRequisitoProcesso,
    LPSessao,
    LPTreinamento,
    avaliar_aptidao,
    lc_por_horas,
    projetar_rampup,
    semanas_para_meta,
    validar_inscricao,
)
from models.ticket import Ticket
from routes.auth import auth_bp
from routes.hc import _lc_por_horas, hc_bp
from routes.learning import is_learning_portal_host, learning_bp

USER = SimpleNamespace(
    login="analista.lp", is_authenticated=True, is_learning=True, is_admin=False,
    can_dashboard=True, can_edit=True,
)


class LearningPortalTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__, template_folder="../templates", static_folder="../static")
        app.config.update(
            TESTING=True, LOGIN_DISABLED=True, SECRET_KEY="t",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            FC_DATABASES={"GIG2": {"label": "GIG2", "logo": "lion_logo.png"}}, DEFAULT_FC="GIG2",
            LEARNING_PORTAL_HOSTS=("learningportal.software.hcoverviewcout.online",),
        )
        db.init_app(app)
        for bp in (hc_bp, auth_bp, learning_bp):
            app.register_blueprint(bp)
        app.context_processor(lambda: {"current_user": USER, "active_fc": "GIG2", "fc_options": app.config["FC_DATABASES"]})
        self.app = app
        self.ctx = app.app_context(); self.ctx.push()
        self.addCleanup(self.ctx.pop)
        self.addCleanup(db.session.remove)
        db.metadatas[None].create_all(bind=db.engine)
        Ticket.__table__.create(db.engine, checkfirst=True)
        p = patch("routes.learning.current_user", USER); p.start(); self.addCleanup(p.stop)
        self.client = app.test_client()
        self.hoje = date.today()

        self.d1 = LPTreinamento(codigo="ER-D1", nome="Each Receive Day 1", processo="Each Receive")
        self.d2 = LPTreinamento(codigo="ER-D2", nome="Each Receive Day 2", processo="Each Receive")
        db.session.add_all([self.d1, self.d2]); db.session.flush()
        db.session.add_all([
            LPRequisitoProcesso(processo="Each Receive", treinamento_id=self.d1.id, ordem=1),
            LPRequisitoProcesso(processo="Each Receive", treinamento_id=self.d2.id, ordem=2, intervalo_min_dias=1),
            HCGig2(nome_completo="Ana Souza", login="anasouz", cargo="AA", area="INBOUND", turno="BLUE DAY"),
            HCGig2(nome_completo="Bruno Lima", login="brlima", cargo="AA", area="INBOUND", turno="RED DAY"),
            LCAtual(login="anasouz", process_name="Each Receive", lc_level="LC2", horas_processo=50),
        ])
        db.session.commit()

    # ---------- regras ----------
    def test_faixas_lc_iguais_ao_hc(self):
        for h in (0, 40, 40.1, 80, 120, 160, 400, 400.5):
            self.assertEqual(lc_por_horas(h), _lc_por_horas(h))

    def test_aptidao_exige_trilha_completa(self):
        self.assertFalse(avaliar_aptidao("anasouz", "Each Receive")["apto"])
        for t in (self.d1, self.d2):
            db.session.add(LPConclusao(login="anasouz", treinamento_id=t.id, data_conclusao=self.hoje))
        db.session.commit()
        av = avaliar_aptidao("anasouz", "each receive")
        self.assertTrue(av["apto"])
        self.assertEqual((av["concluidos"], av["total"]), (2, 2))

    def test_inscricao_bloqueia_day2_sem_day1_e_respeita_intervalo(self):
        s = LPSessao(tipo="TREINAMENTO", titulo="ER D2", treinamento_id=self.d2.id, data=self.hoje, capacidade=5)
        db.session.add(s); db.session.commit()
        self.assertFalse(validar_inscricao(s, "anasouz")["ok"])
        db.session.add(LPConclusao(login="anasouz", treinamento_id=self.d1.id, data_conclusao=self.hoje))
        db.session.commit()
        r = validar_inscricao(s, "anasouz")
        self.assertFalse(r["ok"])
        self.assertIn("dia(s)", " ".join(r["bloqueios"]))
        s.data = self.hoje + timedelta(days=1)
        self.assertTrue(validar_inscricao(s, "anasouz")["ok"])

    def test_rampup_precisa_passar_do_limite(self):
        self.assertEqual(semanas_para_meta(0, 20, 40), 3)  # 40 h ainda e LC1
        pr = projetar_rampup(0, 20, "LC2", self.hoje - timedelta(weeks=2), hoje=self.hoje, horas_atual=10)
        self.assertEqual(pr["ritmo"], "atrasado")
        self.assertIsNotNone(pr["horas_semana_ajustada"])

    # ---------- telas e APIs ----------
    def test_paginas_renderizam(self):
        for path in ("/learning/onboarding", "/learning/training", "/learning/rampup", "/learning/tickets", "/learning/creation"):
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 200, r.data[:300])
                self.assertIn(b"Learning Portal", r.data)

    def test_fluxo_sessao_inscricao_conclusao(self):
        r = self.client.post("/learning/api/sessoes", json={
            "tipo": "TREINAMENTO", "titulo": "ER D1", "treinamento_id": self.d1.id,
            "data": self.hoje.isoformat(), "capacidade": 2,
        })
        self.assertEqual(r.status_code, 201)
        sid = r.get_json()["item"]["id"]
        r = self.client.post(f"/learning/api/sessoes/{sid}/participantes", json={"login": "anasouz"})
        self.assertEqual(r.status_code, 201)
        pid = r.get_json()["item"]["participantes"][0]["id"]
        self.client.put(f"/learning/api/sessoes/{sid}/participantes/{pid}", json={"presenca": "Presente"})
        r = self.client.post(f"/learning/api/sessoes/{sid}/concluir")
        self.assertEqual(r.get_json()["conclusoes_geradas"], 1)
        mes = self.client.get(f"/learning/api/sessoes?tipo=TREINAMENTO&ano={self.hoje.year}&mes={self.hoje.month}").get_json()
        self.assertEqual(mes["resumo"]["total_sessoes"], 1)

    def test_rampup_e_validador(self):
        r = self.client.post("/learning/api/rampup/planos", json={
            "login": "anasouz", "processo": "Each Receive", "nivel_alvo": "LC3", "horas_semana": 20,
        })
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.get_json()["item"]["horas_inicio"], 50.0)
        d = self.client.get("/learning/api/rampup").get_json()
        self.assertEqual(d["resumo"]["total_curvas"], 1)
        v = self.client.get("/learning/api/validador?processo=Each Receive").get_json()
        self.assertEqual(v["resumo"]["total"], 2)
        self.assertEqual(v["resumo"]["aptos"], 0)

    def test_importacao_em_massa(self):
        csv = "codigo;nome;processo;carga_horas\nPK-1;Pick Day 1;Pick;4\nER-D1;Each Receive Day 1;Each Receive;5\n"
        r = self.client.post("/learning/api/treinamentos/importar",
                             data={"arquivo": (io.BytesIO(csv.encode()), "t.csv")}, content_type="multipart/form-data")
        self.assertEqual((r.get_json()["criados"], r.get_json()["atualizados"]), (1, 1))

    def test_tickets_sem_tabela_nao_quebram(self):
        r = self.client.get("/learning/api/tickets")
        self.assertEqual(r.status_code, 200)

    def test_ticket_validado_sem_premise_id_nao_quebra_paginas(self):
        # Producao (CNF2): ticket validado fica com premise_id NULL e o ORM devolvia None,
        # derrubando todas as telas com AttributeError no contador do menu.
        from sqlalchemy.schema import CreateTable
        ddl = str(CreateTable(Ticket.__table__).compile(db.engine))
        ddl = ddl.replace("premise_id INTEGER NOT NULL", "premise_id INTEGER")
        ddl = ddl.replace(", \n\tPRIMARY KEY (premise_id)", "").replace(",\n\tPRIMARY KEY (premise_id)", "")
        with db.engine.begin() as cx:
            cx.exec_driver_sql("DROP TABLE tickets")
            cx.exec_driver_sql(ddl)
            cx.exec_driver_sql("INSERT INTO tickets (premise_id, id, premise_type) VALUES (NULL, 900, 'ON')")
            cx.exec_driver_sql("INSERT INTO tickets (premise_id, id, premise_type) VALUES (7, 901, 'ON')")
        db.session.expire_all()
        r = self.client.get("/learning/onboarding")
        self.assertEqual(r.status_code, 200)
        dados = self.client.get("/learning/api/tickets?todos=1").get_json()
        self.assertEqual([t["ticket_id"] for t in dados["tickets"]], [901])

    def test_host_do_subdominio(self):
        with self.app.test_request_context("/", base_url="https://LearningPortal.software.hcoverviewcout.online"):
            self.assertTrue(is_learning_portal_host())
        with self.app.test_request_context("/", base_url="https://hcoverviewcout.online"):
            self.assertFalse(is_learning_portal_host())


if __name__ == "__main__":
    unittest.main()
