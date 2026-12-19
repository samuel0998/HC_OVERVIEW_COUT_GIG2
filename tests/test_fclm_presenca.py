"""Integração FCLM (Tampermonkey) -> auditoria de presença no Tree.

A auditoria é só leitura: faltas e LS detectados aparecem no Tree, mas o
status real do HC nunca muda por causa do FCLM.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from models import db
from models.central_auth import Aplicacao, ChaveAplicacao, calcular_hash_segredo
from datetime import datetime
from models.fclm_presenca import FCLMDerrubado, FCLMPresencaSnapshot, FCLMVerificacaoTurno, auditar_presenca, classificar_fora_do_turno, tokens_nome
from models.hc_gig2 import HCGig2
from routes.fclm_presenca import fclm_bp

SEGREDO = "segredo-fclm-teste"


def _hc(i, nome, area, turno="BLUE DAY", status="OPERACIONAL", login=None):
    return SimpleNamespace(id=i, nome_completo=nome, area=area, turno=turno, status=status, login=login, cargo="Associado")


class AuditoriaRegraTest(unittest.TestCase):
    def test_nome_fclm_sobrenome_virgula_casa_com_nome_do_hc(self):
        self.assertEqual(tokens_nome("SILVA,João Pedro"), tokens_nome("Joao Pedro da Silva"))

    def test_faltas_ls_detectado_e_sem_hc(self):
        hc = [
            _hc(1, "Joao Pedro da Silva", "INBOUND"),
            _hc(2, "Maria Souza", "OUTBOUND"),
            _hc(3, "Carlos Lima", "OUTBOUND"),            # falta
            _hc(4, "Ana Costa", "INBOUND", turno="RED DAY"),  # outro turno, não é falta
            _hc(5, "Bruno Alves", "OUTBOUND", status="Ausência"),  # já ausente: não conta como falta
        ]
        fclm = [
            {"nome": "SILVA,Joao Pedro", "setor": "Outbound", "processo": "Pick", "funcao": "Pick Multis"},  # LS IN -> OUT
            {"nome": "SOUZA,Maria", "setor": "Outbound", "processo": "Pack Singles"},
            {"nome": "COSTA,Ana", "setor": "Inbound", "processo": "Stow to Prime"},
            {"nome": "NINGUEM,Fulano", "setor": "Inbound", "processo": "Each-Receive"},
        ]
        r = auditar_presenca(hc, fclm, "BLUE DAY")
        self.assertEqual([f["id"] for f in r["faltas"]], [3])
        self.assertEqual([p["id"] for p in r["ls_detectados"]], [1])
        self.assertEqual(r["ls_detectados"][0]["area_origem"], "INBOUND")
        self.assertEqual(r["ls_detectados"][0]["area_fclm"], "OUTBOUND")
        self.assertFalse(r["por_id"][2]["ls_detectado"])
        self.assertEqual([p["id"] for p in r["outro_turno"]], [4])
        self.assertEqual([p["nome"] for p in r["fclm_sem_hc"]], ["NINGUEM,Fulano"])
        self.assertNotIn(5, r["por_id"])

    def test_overlay_leva_dados_da_ficha(self):
        hc = [_hc(1, "Joao Silva", "INBOUND", login="jsilva")]
        fclm = [{"nome": "SILVA,Joao", "login": "jsilva", "fclm_id": "123", "gestor": "Maria",
                 "setor": "Inbound", "processo": "Stow to Prime", "funcao": "Stow", "uph": 80.5, "horas": 0.5}]
        o = auditar_presenca(hc, fclm, "BLUE DAY")["por_id"][1]
        self.assertEqual((o["fclm_id"], o["gestor"], o["horas"], o["nome_fclm"]), ("123", "Maria", 0.5, "SILVA,Joao"))

    def test_nome_diferente_casa_pelo_id_do_fclm_da_verificacao(self):
        hc = [_hc(1, "Charlene Raposos Coelho", "INBOUND", login="charlrap")]
        fclm = [{"nome": "COELHO RAPOSOS,CHARLENE MARIA X", "fclm_id": "205483071", "gestor": "Debora",
                 "setor": "Inbound", "processo": "Each-Receive", "uph": 50.0, "horas": 1.0}]
        verif = [{"hc_id": 1, "login": "charlrap", "fclm_id": "205483071", "presente": True,
                  "setor": "Inbound", "processo": "Each-Receive"}]
        sem = auditar_presenca(hc, [dict(fclm[0], nome="FULANO,OUTRO NOME")], "BLUE DAY")
        self.assertEqual(len(sem["fclm_sem_hc"]), 1)
        r = auditar_presenca(hc, [dict(fclm[0], nome="FULANO,OUTRO NOME")], "BLUE DAY", verificacao=verif)
        self.assertEqual(r["fclm_sem_hc"], [])
        o = r["por_id"][1]
        self.assertEqual((o["fonte"], o["gestor"], o["uph"]), ("login", "Debora", 50.0))

    def test_escala_dezembro_2026(self):
        from models.fclm_presenca import escala_do_dia
        from datetime import date
        esperado = "BBRRBBRRRBBBRRBBRRRBBBRRBBRRRBB"  # 01..31/12/2026 (print do RH)
        self.assertEqual("".join(escala_do_dia(date(2026, 12, d))[0] for d in range(1, 32)), esperado)

    def test_fim_do_turno_anterior_x_he(self):
        h = {"RED NIGHT": (19, 0), "RED DAY": (7, 0), "BLUE NIGHT": (19, 0)}  # cadastrado como início
        # 15/12 é BLUE; a noite de 14 (RED) vai até 07:00 de 15.
        self.assertEqual(classificar_fora_do_turno("RED NIGHT", datetime(2026, 12, 15, 6, 50), h)[:2], ("turno_anterior", "07:00"))
        self.assertEqual(classificar_fora_do_turno("RED NIGHT", datetime(2026, 12, 15, 7, 25), h)[0], "turno_anterior")
        self.assertEqual(classificar_fora_do_turno("RED NIGHT", datetime(2026, 12, 15, 10, 53), h)[0], "he")
        # RED DAY trabalhando num dia BLUE = folga = HE, mesmo dentro do horário.
        s, _, motivo = classificar_fora_do_turno("RED DAY", datetime(2026, 12, 15, 11, 0), h)
        self.assertEqual(s, "he"); self.assertIn("folga", motivo)
        # BLUE NIGHT chegando 18:45 de 15 (BLUE) = começando o próprio turno.
        self.assertEqual(classificar_fora_do_turno("BLUE NIGHT", datetime(2026, 12, 15, 18, 45), h)[0], "turno_anterior")
        # padrão do sistema guarda o FIM (NIGHT 08:00 -> início 20:00); 15/12 é BLUE.
        self.assertEqual(classificar_fora_do_turno("BLUE NIGHT", datetime(2026, 12, 16, 7, 50), {"BLUE NIGHT": (8, 0)})[:2], ("turno_anterior", "08:00"))

    def test_outro_turno_separa_he_e_turno_anterior_pela_verificacao(self):
        hc = [_hc(1, "Ana Noite", "OUTBOUND", turno="RED NIGHT", login="anoite"),
              _hc(2, "Bia Noite", "OUTBOUND", turno="RED NIGHT", login="bnoite")]
        verif = [{"hc_id": 1, "login": "anoite", "presente": True, "setor": "Outbound", "ultimo_fim": "12/15-06:58:00", "mapeamento": True},
                 {"hc_id": 2, "login": "bnoite", "presente": True, "setor": "Outbound", "processo": "Pick", "ultimo_fim": "", "mapeamento": True}]
        r = auditar_presenca(hc, [], "BLUE DAY", verificacao=verif, horarios={"RED NIGHT": (19, 0)},
                             momento_verificacao=datetime(2026, 12, 15, 11, 28))
        self.assertEqual([x["login"] for x in r["turno_anterior"]], ["anoite"])
        self.assertEqual([x["login"] for x in r["he"]], ["bnoite"])
        self.assertTrue(r["por_id"][2]["he"])

    def test_noite_anterior_encerrada_nao_e_he_do_day(self):
        """Caso pedrowpa (19/12/2026): BLUE NIGHT trabalhou a noite de 18/12 (dia
        RED) até 05:37 e bateu a saída. Na auditoria do RED DAY das 07:00 isso
        não é HE deste turno. Quem ainda está no relógio continua sendo HE."""
        hc = [_hc(1, "Pedro Noite", "OUTBOUND", turno="BLUE NIGHT", login="pedrowpa"),
              _hc(2, "Caio Ficou", "OUTBOUND", turno="BLUE NIGHT", login="caio")]
        base = {"presente": True, "setor": "Outbound", "processo": "Ship Dock Support", "mapeamento": True}
        verif = [dict(base, hc_id=1, login="pedrowpa", ultimo_fim="12/19-05:37:38", no_relogio=False),
                 dict(base, hc_id=2, login="caio", ultimo_fim="12/19-05:37:38", no_relogio=True)]
        r = auditar_presenca(hc, [], "RED DAY", verificacao=verif,
                             horarios={"RED DAY": (7, 0), "BLUE NIGHT": (19, 0)},
                             momento_verificacao=datetime(2026, 12, 19, 8, 41))
        self.assertEqual([x["login"] for x in r["he"]], ["caio"])
        self.assertEqual([x["login"] for x in r["turno_anterior"]], ["pedrowpa"])
        self.assertFalse(r["por_id"][1]["he"])

    def test_derrubado_do_proprio_turno_vai_para_pendurados(self):
        """Caso cabralym (19/12/2026): RED DAY, em Time Off Task desde 06:57 sem
        bipe. Derrubado pela ficha: continua presente, mas fica como pendurado."""
        hc = [_hc(1, "Miguel Cabral", "INBOUND", turno="RED DAY", login="cabralym")]
        verif = [{"hc_id": 1, "login": "cabralym", "presente": True, "setor": "Indireto / Suporte",
                  "processo": "Time Off Task", "ultimo_fim": "", "no_relogio": True}]
        r = auditar_presenca(hc, [], "RED DAY", verificacao=verif,
                             derrubados={1: {"derrubado_id": 7, "motivo_derrubada": "pendurado em Time Off Task", "tratado": False}})
        self.assertEqual([x["login"] for x in r["pendurados"]], ["cabralym"])
        self.assertTrue(r["por_id"][1]["pendurado"])
        self.assertTrue(r["por_id"][1]["presente"])
        self.assertEqual(r["faltas"], [])

    def test_sobrenome_cortado_pelo_fclm_casa(self):
        hc = [_hc(1, "Jessica Fernanda Duarte dos Santos", "INBOUND", turno="RED DAY", login="wfernaje"),
              _hc(2, "Jessica Fernanda Duarte Sampaio", "OUTBOUND", turno="RED DAY", login="jsampaio")]
        fclm = [{"nome": "FERNANDA DUARTE DOS SA,JESSICA", "setor": "Inbound", "processo": "Each-Receive"}]
        r = auditar_presenca(hc, fclm, "RED DAY")
        # "SA" é começo de SANTOS e de SAMPAIO: empate, ninguém casa (não chuta).
        self.assertEqual(len(r["fclm_sem_hc"]), 1)
        r = auditar_presenca(hc[:1], fclm, "RED DAY")
        self.assertEqual(r["fclm_sem_hc"], [])
        self.assertTrue(r["por_id"][1]["presente"])

    def test_corte_so_vale_para_uma_palavra(self):
        hc = [_hc(1, "Marcos Antonio Silva", "INBOUND", login="masilva")]
        fclm = [{"nome": "SI,MA ANTONIO", "setor": "Inbound"}]
        r = auditar_presenca(hc, fclm, "BLUE DAY")
        self.assertEqual(len(r["fclm_sem_hc"]), 1)

    def test_tratados_saem_do_relatorio(self):
        """VTE confirmado sai da HE; LS aplicado sai do LS detectado; Time Off
        Task não é produção."""
        hc = [_hc(1, "Vera Te", "OUTBOUND", turno="RED NIGHT", status="VTE", login="vte1"),
              _hc(2, "Hugo He", "OUTBOUND", turno="RED NIGHT", login="he1"),
              _hc(3, "Tito Off", "OUTBOUND", turno="RED NIGHT", login="off1"),
              _hc(4, "Lia Esse", "INBOUND", status="LS", login="ls1"),
              _hc(5, "Leo Esse", "INBOUND", login="ls2")]
        base = {"presente": True, "setor": "Outbound", "ultimo_fim": "", "mapeamento": True, "processo": "Pick"}
        verif = [dict(base, hc_id=1, login="vte1"), dict(base, hc_id=2, login="he1"),
                 dict(base, hc_id=3, login="off1", processo="Time Off Task", setor="Indireto / Suporte"),
                 dict(base, hc_id=4, login="ls1", mapeamento=False), dict(base, hc_id=5, login="ls2", mapeamento=False)]
        r = auditar_presenca(hc, [], "BLUE DAY", verificacao=verif, horarios={"RED NIGHT": (19, 0)},
                             momento_verificacao=datetime(2026, 12, 15, 11, 28))
        self.assertEqual([x["login"] for x in r["he"]], ["he1"])
        self.assertEqual([x["login"] for x in r["sem_producao"]], ["off1"])
        self.assertEqual([x["login"] for x in r["ls_detectados"]], ["ls2"])
        self.assertEqual(r["tratados"], {"ls": 1, "he": 1})

    def test_he_exige_producao_no_dia(self):
        """Sem processo lançado (só Time on Task), processo Time on Task ou
        nenhum bipe hoje: fica fora da HE (e sem VTE). bipes_hoje None = não
        consultado, não pesa."""
        hc = [_hc(1, "Sem Funcao", "OUTBOUND", turno="RED NIGHT", login="semfun"),
              _hc(2, "Sem Bipe", "OUTBOUND", turno="RED NIGHT", login="sembipe"),
              _hc(3, "Com Bipe", "OUTBOUND", turno="RED NIGHT", login="combipe"),
              _hc(4, "Nao Consultado", "OUTBOUND", turno="RED NIGHT", login="naocons"),
              _hc(5, "So Tot", "OUTBOUND", turno="RED NIGHT", login="sotot")]
        base = {"presente": True, "setor": "Outbound", "ultimo_fim": "", "mapeamento": True}
        verif = [dict(base, hc_id=1, login="semfun", processo=""),
                 dict(base, hc_id=2, login="sembipe", processo="Pick", bipes_hoje=0),
                 dict(base, hc_id=3, login="combipe", processo="Pick", bipes_hoje=12),
                 dict(base, hc_id=4, login="naocons", processo="Pick", bipes_hoje=None),
                 dict(base, hc_id=5, login="sotot", processo="Time On Task")]
        r = auditar_presenca(hc, [], "BLUE DAY", verificacao=verif, horarios={"RED NIGHT": (19, 0)},
                             momento_verificacao=datetime(2026, 12, 15, 11, 28))
        self.assertEqual(sorted(x["login"] for x in r["he"]), ["combipe", "naocons"])
        self.assertEqual(sorted(x["login"] for x in r["sem_producao"]), ["sembipe", "semfun", "sotot"])
        self.assertFalse(r["por_id"][2]["he"])
        self.assertEqual(r["por_id"][2]["motivo_turno"], "nenhum bipe hoje")

    def test_retrato_sem_lancamento_nao_vira_he(self):
        hc = [_hc(1, "Maria Noite", "OUTBOUND", turno="RED NIGHT")]
        fclm = [{"nome": "NOITE,Maria", "setor": "Sem lançamento", "processo": "(sem função lançada na janela)"}]
        r = auditar_presenca(hc, fclm, "BLUE DAY", horarios={"RED NIGHT": (19, 0)},
                             momento_retrato=datetime(2026, 12, 15, 11, 28))
        self.assertEqual(r["he"], [])
        self.assertEqual([x["nome_completo"] for x in r["sem_producao"]], ["Maria Noite"])

    def test_nome_com_erro_de_digitacao_do_fclm(self):
        hc = [_hc(1, "Arthur Filipe Da Silva Pereira", "INBOUND", login="filipeaj"),
              _hc(2, "Charlene Coelho Raposo", "C-RET", turno="ADM", login="ccoelhor"),
              _hc(3, "Arthur Silva", "INBOUND", login="asilva")]
        fclm = [{"nome": "FILIPE DA SILVA PREIRA,ARTHUR", "setor": "Inbound"},
                {"nome": "COELHO RAPOSOS,CHARLENE", "setor": "C-RET"}]
        r = auditar_presenca(hc, fclm, "BLUE DAY")
        self.assertEqual(r["fclm_sem_hc"], [])
        self.assertTrue(r["por_id"][1]["presente"])

    def test_id_repetido_em_varios_logins_e_ignorado(self):
        hc = [_hc(1, "Joao Silva", "INBOUND", login="jsilva"), _hc(2, "Maria Souza", "INBOUND", login="msouza")]
        verif = [{"hc_id": 1, "login": "jsilva", "fclm_id": "777", "presente": True},
                 {"hc_id": 2, "login": "msouza", "fclm_id": "777", "presente": True}]
        r = auditar_presenca(hc, [{"nome": "OUTRO,Nome", "fclm_id": "777", "setor": "Inbound"}], "BLUE DAY", verificacao=verif)
        self.assertEqual(r["casados_por_login"], 0)

    def test_login_primeiro_e_nome_so_para_quem_sobrou(self):
        hc = [_hc(1, "Joao Silva", "INBOUND", login="jsilva"), _hc(2, "Maria Souza", "INBOUND", login="msouza")]
        verif = [{"hc_id": 1, "login": "jsilva", "fclm_id": "111", "presente": True, "setor": "Inbound"}]
        # "SILVA,Joao" com outro ID não pode tomar o Joao, que já casou pelo ID 111.
        fclm = [{"nome": "SILVA,Joao", "fclm_id": "555", "setor": "Inbound"},
                {"nome": "Joao Pedro", "fclm_id": "111", "setor": "Inbound"},
                {"nome": "SOUZA,Maria", "fclm_id": "999", "setor": "Inbound"}]
        r = auditar_presenca(hc, fclm, "BLUE DAY", verificacao=verif)
        self.assertEqual((r["casados_por_login"], r["casados_por_nome"]), (1, 1))
        self.assertEqual([p["fclm_id"] for p in r["fclm_sem_hc"]], ["555"])
        self.assertEqual(r["por_id"][2]["fonte"], "nome")

    def test_ls_registrado_no_destino_nao_e_sinalizado(self):
        # Em LS o HC guarda a área de DESTINO em `area`.
        hc = [_hc(1, "Joao Silva", "OUTBOUND", status="LS")]
        r = auditar_presenca(hc, [{"nome": "SILVA,Joao", "setor": "Outbound"}], "BLUE DAY")
        self.assertEqual(r["ls_detectados"], [])
        self.assertTrue(r["por_id"][1]["ls_registrado"])

    def test_indireto_e_area_fora_do_mapa_nao_viram_ls(self):
        hc = [_hc(1, "Joao Silva", "INBOUND"), _hc(2, "Maria Souza", "ICQA")]
        fclm = [{"nome": "SILVA,Joao", "setor": "Indireto / Suporte"}, {"nome": "SOUZA,Maria", "setor": "Outbound"}]
        r = auditar_presenca(hc, fclm, "BLUE DAY")
        self.assertEqual(r["ls_detectados"], [])

    def test_nome_ambiguo_nao_casa_e_login_tem_prioridade(self):
        hc = [_hc(1, "Joao Silva Santos", "INBOUND"), _hc(2, "Joao Silva Costa", "INBOUND", login="jcosta")]
        r = auditar_presenca(hc, [{"nome": "SILVA,Joao", "setor": "Inbound"}], "BLUE DAY")
        self.assertEqual(r["casados"], 0)
        r = auditar_presenca(hc, [{"nome": "SILVA,Joao", "login": "JCOSTA", "setor": "Inbound"}], "BLUE DAY")
        self.assertEqual(r["casados"], 1)
        self.assertTrue(r["por_id"][2]["presente"])


class AuditoriaEndpointTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(
            TESTING=True, LOGIN_DISABLED=True, SECRET_KEY="t", DEFAULT_FC="GIG2",
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            SQLALCHEMY_BINDS={"GIG2": "sqlite:///:memory:"},
            FC_DATABASES={"GIG2": {"label": "GIG2"}, "CNF2": {"label": "CNF2"}},
        )
        db.init_app(app)
        app.register_blueprint(fclm_bp)
        self.ctx = app.app_context(); self.ctx.push()
        self.addCleanup(self.ctx.pop)
        self.addCleanup(db.session.remove)
        for model in (Aplicacao, ChaveAplicacao, FCLMPresencaSnapshot, FCLMVerificacaoTurno, FCLMDerrubado, HCGig2):
            model.__table__.create(bind=db.engines["GIG2"])
        app_fclm = Aplicacao(slug="fclm-presenca", nome="FCLM Presença")
        outra = Aplicacao(slug="outra-app", nome="Outra")
        db.session.add_all([app_fclm, outra]); db.session.flush()
        db.session.add_all([
            ChaveAplicacao(aplicacao_id=app_fclm.id, nome="tampermonkey", prefixo="seg", hash_segredo=calcular_hash_segredo(SEGREDO)),
            ChaveAplicacao(aplicacao_id=outra.id, nome="x", prefixo="out", hash_segredo=calcular_hash_segredo("outra")),
        ])
        db.session.add_all([
            HCGig2(nome_completo="Joao Pedro da Silva", cargo="Associado", area="INBOUND", turno="BLUE DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Carlos Lima", cargo="Associado", area="OUTBOUND", turno="BLUE DAY", status="OPERACIONAL"),
        ])
        db.session.commit()
        self.user = SimpleNamespace(is_authenticated=True, can_lc_tree=True, login="lead1")
        p = patch("routes.fclm_presenca.current_user", self.user); p.start(); self.addCleanup(p.stop)
        self.client = app.test_client()

    def _enviar(self, segredo=SEGREDO, fc="GIG2"):
        return self.client.post("/api/fclm/presenca", headers={"Authorization": f"Bearer {segredo}"}, json={
            "fc": fc, "warehouse": "GIG2", "janela": "10:00-10:30",
            "pessoas": [{"fclm_id": "123", "nome": "SILVA,Joao Pedro", "setor": "Outbound", "processo": "Pick", "uph": 90.5}],
        })

    def test_recebe_retrato_e_tree_mostra_falta_e_ls_sem_alterar_status(self):
        r = self._enviar()
        self.assertEqual(r.status_code, 201, r.get_json())
        dados = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertTrue(dados["disponivel"])
        self.assertEqual([f["nome_completo"] for f in dados["faltas"]], ["Carlos Lima"])
        self.assertEqual([p["nome_completo"] for p in dados["ls_detectados"]], ["Joao Pedro da Silva"])
        # Só auditoria: ninguém muda de status ou de área.
        self.assertEqual({c.status for c in HCGig2.query.all()}, {"OPERACIONAL"})
        self.assertEqual(HCGig2.query.filter_by(nome_completo="Joao Pedro da Silva").one().area, "INBOUND")

    def test_sem_chave_aceita_por_padrao(self):
        r = self.client.post("/api/fclm/presenca", json={"fc": "GIG2", "pessoas": [{"nome": "SILVA,Joao Pedro", "setor": "Inbound"}]})
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(FCLMPresencaSnapshot.query.one().enviado_por, "tampermonkey (sem chave)")
        # Chave errada salva no Tampermonkey não atrapalha quando a chave não é exigida.
        self.assertEqual(self._enviar(segredo="errada").status_code, 201)

    def test_com_chave_exigida_recusa_chave_de_outra_aplicacao_ou_invalida(self):
        self.client.application.config["FCLM_EXIGE_CHAVE"] = True
        self.assertEqual(self._enviar(segredo="outra").status_code, 401)
        self.assertEqual(self._enviar(segredo="errada").status_code, 401)
        self.assertEqual(self.client.post("/api/fclm/presenca", json={"fc": "GIG2", "pessoas": []}).status_code, 401)
        self.assertEqual(FCLMPresencaSnapshot.query.count(), 0)
        self.assertEqual(self._enviar().status_code, 201)

    def test_envio_grande_demais_e_recusado(self):
        with patch("routes.fclm_presenca.MAX_PESSOAS_POR_ENVIO", 1):
            r = self.client.post("/api/fclm/presenca", json={"fc": "GIG2", "pessoas": [{"nome": "A B"}, {"nome": "C D"}]})
        self.assertEqual(r.status_code, 413)

    def test_fc_desconhecida_e_recusada(self):
        self.assertEqual(self._enviar(fc="XPTO").status_code, 400)

    def test_sem_retrato_avisa_indisponivel(self):
        dados = self.client.get("/api/hc/tree/auditoria-fclm?turno=BLUE DAY").get_json()
        self.assertFalse(dados["disponivel"])

    # ── Verificação login a login do turno ──────────────────────────

    def _add_turno(self):
        db.session.add_all([
            HCGig2(nome_completo="Ana Red", login="anared", cargo="Associado", area="OUTBOUND", turno="RED DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Beto Red", login="betored", cargo="Associado", area="INBOUND", turno="RED DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Caio Red", login="caiored", cargo="Associado", area="INBOUND", turno="RED DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Sem Login Red", cargo="Associado", area="INBOUND", turno="RED DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Dani Adm", login="daniadm", cargo="Associado", area="ADM", turno="ADM", status="OPERACIONAL"),
            HCGig2(nome_completo="Edu Ferias", login="eduferias", cargo="Associado", area="INBOUND", turno="RED DAY", status="Férias"),
            HCGig2(nome_completo="Fabi Pit", login="fabipit", cargo="PIT", area="OUTBOUND", turno="RED DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Gil Pa", login="gilpa", cargo="PA", area="OUTBOUND", turno="RED DAY", status="OPERACIONAL"),
            HCGig2(nome_completo="Hugo Treino", login="hugotreino", cargo="Associado", area="INBOUND", turno="RED DAY", status="Treinamento"),
        ])
        db.session.commit()
        return {c.login: c.id for c in HCGig2.query.all() if c.login}

    def test_turno_atual_com_turno_escolhido_lista_logins_do_turno(self):
        self._add_turno()
        dados = self.client.get("/api/fclm/turno-atual?fc=GIG2&turno=RED DAY").get_json()
        self.assertEqual(dados["turno"], "RED DAY")
        # Só AA (Associado) e PIT OPERACIONAIS do turno exato: fora ADM, PA, Treinamento e Férias.
        self.assertEqual(sorted(c["login"] for c in dados["colaboradores"]), ["anared", "betored", "caiored", "fabipit"])
        self.assertEqual(dados["sem_login"], ["Sem Login Red"])

    def test_turno_atual_descobre_pelo_retrato_ou_pede_para_escolher(self):
        self._add_turno()
        self.assertEqual(self.client.get("/api/fclm/turno-atual?fc=GIG2").status_code, 409)
        self.client.post("/api/fclm/presenca", json={"fc": "GIG2", "pessoas": [
            {"nome": "RED,Ana", "setor": "Outbound"}, {"nome": "RED,Beto", "setor": "Inbound"},
            {"nome": "SILVA,Joao Pedro", "setor": "Inbound"},
        ]})
        dados = self.client.get("/api/fclm/turno-atual?fc=GIG2").get_json()
        self.assertEqual(dados["turno"], "RED DAY")

    def test_sem_login_no_hc_lista_vem_so_com_id_e_login(self):
        self._add_turno()
        self.user.is_authenticated = False
        dados = self.client.get("/api/fclm/turno-atual?fc=GIG2&turno=RED DAY").get_json()
        self.assertEqual(dados["acesso"], "anonimo")
        self.assertTrue(dados["colaboradores"])
        self.assertEqual({tuple(sorted(c)) for c in dados["colaboradores"]}, {("hc_id", "login")})
        self.assertEqual(dados["sem_login"], 1)
        # e a verificação sem login também é aceita
        r = self.client.post("/api/fclm/verificacao", json={"fc": "GIG2", "turno": "RED DAY", "resultados": []})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(FCLMVerificacaoTurno.query.one().enviado_por, "tampermonkey (sem login)")

    def test_fclm_exige_chave_fecha_acesso_sem_login(self):
        self.user.is_authenticated = False
        self.client.application.config["FCLM_EXIGE_CHAVE"] = True
        self.assertEqual(self.client.get("/api/fclm/turno-atual?fc=GIG2&turno=RED DAY").status_code, 401)
        self.assertEqual(self.client.post("/api/fclm/verificacao", json={"fc": "GIG2", "turno": "RED DAY", "resultados": []}).status_code, 401)

    def test_verificacao_por_login_vale_mais_que_o_nome(self):
        ids = self._add_turno()
        r = self.client.post("/api/fclm/verificacao", json={"fc": "GIG2", "turno": "RED DAY", "resultados": [
            {"hc_id": ids["anared"], "login": "anared", "presente": True, "setor": "Inbound", "processo": "Stow to Prime"},
            {"hc_id": ids["betored"], "login": "betored", "presente": False},
            {"hc_id": ids["caiored"], "login": "caiored", "presente": False, "erro": "NetworkError"},
        ]})
        self.assertEqual(r.status_code, 201, r.get_json())
        dados = self.client.get("/api/hc/tree/auditoria-fclm?turno=RED DAY").get_json()
        self.assertTrue(dados["disponivel"])  # só a verificação já basta
        faltas = {f["nome_completo"]: f["fonte"] for f in dados["faltas"]}
        # Ana tem atividade pelo login (não é falta mesmo sem retrato); Beto é falta confirmada;
        # Caio deu erro na consulta e cai no nome (sem retrato = falta só pelo nome).
        self.assertNotIn("Ana Red", faltas)
        self.assertEqual(faltas["Beto Red"], "login")
        self.assertEqual(faltas["Caio Red"], "nome")
        # Ana é de OUTBOUND e o FCLM mostra Inbound: LS detectado.
        self.assertEqual([p["nome_completo"] for p in dados["ls_detectados"]], ["Ana Red"])
        self.assertEqual(dados["verificacao"]["presentes"], 1)
        self.assertEqual(dados["verificacao"]["erros"], 1)
        self.assertEqual({c.status for c in HCGig2.query.filter_by(turno="RED DAY").all()}, {"OPERACIONAL", "Férias", "Treinamento"})

    def test_verificacao_recusa_turno_invalido(self):
        r = self.client.post("/api/fclm/verificacao", json={"fc": "GIG2", "turno": "XPTO", "resultados": []})
        self.assertEqual(r.status_code, 400)

    def test_guarda_so_os_ultimos_retratos(self):
        with patch("routes.fclm_presenca.SNAPSHOTS_GUARDADOS_POR_FC", 2):
            for _ in range(4):
                self._enviar()
        self.assertEqual(FCLMPresencaSnapshot.query.count(), 2)


if __name__ == "__main__":
    unittest.main()
