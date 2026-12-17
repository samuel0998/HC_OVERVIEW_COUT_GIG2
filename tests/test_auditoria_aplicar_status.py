"""Auditoria FCLM no Tree: aplicar VTO (falta) e VTE (HE confirmada) pelo
POST /api/hc/<id>/auditoria-fclm/aplicar - 12h e volta sozinho."""
from datetime import timedelta

from models import db
from models.hc_gig2 import HCGig2
from models.registro_atividade import RegistroAtividade
from tests.test_tree import TreeTestBase


class AuditoriaAplicarStatusTest(TreeTestBase):
    def _aplicar(self, hc_id, **corpo):
        with self._como():
            return self.client.post(f"/api/hc/{hc_id}/auditoria-fclm/aplicar", json=corpo)

    def test_vto_por_12h(self):
        c = self._colaborador(nome_completo="Ana", login="ana", area="INBOUND", turno="BLUE DAY", cargo="AA")
        r = self._aplicar(c.id, acao="VTO")
        self.assertEqual(r.status_code, 200, r.get_json())
        c = db.session.get(HCGig2, c.id)
        self.assertEqual(c.status, "VTO")
        self.assertEqual(c.status_temporario_fim - c.status_temporario_inicio, timedelta(hours=12))
        self.assertEqual(RegistroAtividade.query.count(), 1)

    def test_vte_move_para_setor_e_turno_e_guarda_origem(self):
        c = self._colaborador(nome_completo="Arthur", login="filipeaj", area="INBOUND", turno="RED NIGHT", cargo="AA")
        r = self._aplicar(c.id, acao="VTE", area="Outbound", turno="BLUE DAY")
        self.assertEqual(r.status_code, 200, r.get_json())
        c = db.session.get(HCGig2, c.id)
        self.assertEqual((c.status, c.area, c.turno), ("VTE", "OUTBOUND", "BLUE DAY"))
        self.assertEqual((c.vte_area_origem, c.vte_turno_origem), ("INBOUND", "RED NIGHT"))

    def test_vte_sem_turno_e_recusado(self):
        c = self._colaborador(nome_completo="Bia", login="bia", area="INBOUND", turno="RED DAY", cargo="AA")
        self.assertEqual(self._aplicar(c.id, acao="VTE", area="INBOUND").status_code, 422)

    def test_recusa_quem_esta_de_ls_ou_ferias(self):
        c = self._colaborador(nome_completo="Caio", login="caio", area="INBOUND", turno="BLUE DAY", cargo="AA", status="Férias")
        self.assertEqual(self._aplicar(c.id, acao="VTO").status_code, 409)

    def test_sem_permissao(self):
        c = self._colaborador(nome_completo="Davi", login="davi", area="INBOUND", turno="BLUE DAY", cargo="AA")
        with self._como(can_edit=False):
            r = self.client.post(f"/api/hc/{c.id}/auditoria-fclm/aplicar", json={"acao": "VTO"})
        self.assertEqual(r.status_code, 403)


class VteEmCimaDeLsTest(TreeTestBase):
    """Pedido do usuário: no mesmo dia a pessoa pode estar emprestada (LS) e em
    HE (VTE). Os dois status ficam lado a lado e cada um volta na sua hora."""

    def _em_ls(self):
        from datetime import date
        return self._colaborador(
            nome_completo="Pedro Henrique", login="lpedhenr", cargo="PIT", status="LS",
            area="TRANSFER OUT", turno="BLUE DAY",
            ls_area_origem="OUTBOUND", ls_turno_origem="BLUE DAY", ls_retorno_data=date(2099, 1, 1),
        )

    def _aplicar(self, hc_id, **corpo):
        with self._como():
            return self.client.post(f"/api/hc/{hc_id}/auditoria-fclm/aplicar", json=corpo)

    def test_vte_entra_em_cima_do_ls_e_mostra_os_dois(self):
        c = self._em_ls()
        r = self._aplicar(c.id, acao="VTE", area="TRANSFER OUT", turno="RED DAY")
        self.assertEqual(r.status_code, 200, r.get_json())
        c = db.session.get(HCGig2, c.id)
        self.assertEqual((c.status, c.turno), ("VTE", "RED DAY"))
        self.assertEqual(c.ls_area_origem, "OUTBOUND")  # LS guardado por baixo
        self.assertEqual(c.to_dict()["status_extra"], "LS")
        self.assertIn("continua em LS", r.get_json()["mensagem"])

    def test_fim_do_vte_volta_para_o_ls(self):
        c = self._em_ls()
        self._aplicar(c.id, acao="VTE", area="TRANSFER OUT", turno="RED DAY")
        c = db.session.get(HCGig2, c.id)
        c.aplicar_status_por_data(agora=c.status_temporario_fim + timedelta(minutes=1))
        self.assertEqual((c.status, c.area, c.turno), ("LS", "TRANSFER OUT", "BLUE DAY"))
        self.assertEqual(c.ls_area_origem, "OUTBOUND")

    def test_ls_vence_durante_o_vte_e_o_fim_do_vte_vai_para_a_origem(self):
        from datetime import date
        c = self._em_ls()
        self._aplicar(c.id, acao="VTE", area="TRANSFER OUT", turno="RED DAY")
        c = db.session.get(HCGig2, c.id)
        c.ls_retorno_data = date(2000, 1, 1)  # LS já venceu
        c.aplicar_status_por_data(agora=c.status_temporario_inicio + timedelta(hours=1))
        self.assertEqual((c.status, c.turno), ("VTE", "RED DAY"))  # VTE segue
        self.assertIsNone(c.ls_area_origem)
        c.aplicar_status_por_data(agora=c.status_temporario_fim + timedelta(minutes=1))
        self.assertEqual((c.status, c.area, c.turno), ("OPERACIONAL", "OUTBOUND", "BLUE DAY"))

    def test_retornar_ls_durante_o_vte_mantem_o_vte(self):
        c = self._em_ls()
        self._aplicar(c.id, acao="VTE", area="TRANSFER OUT", turno="RED DAY")
        with self._como():
            r = self.client.post(f"/api/hc/{c.id}/retornar-ls")
        self.assertEqual(r.status_code, 200, r.get_json())
        c = db.session.get(HCGig2, c.id)
        self.assertEqual(c.status, "VTE")
        self.assertEqual((c.vte_area_origem, c.vte_turno_origem), ("OUTBOUND", "BLUE DAY"))
        self.assertEqual(c.to_dict()["status_extra"], "")

    def test_vto_em_ls_continua_bloqueado(self):
        c = self._em_ls()
        self.assertEqual(self._aplicar(c.id, acao="VTO").status_code, 409)

    def test_vte_aparece_na_arvore(self):
        c = self._em_ls()
        self._aplicar(c.id, acao="VTE", area="TRANSFER OUT", turno="RED DAY")
        with self._como():
            data = self.client.get("/api/hc/tree?turno=RED DAY").get_json()
        nomes = {i["nome_completo"]: i for i in data["areas"].get("TRANSFER OUT", [])}
        self.assertEqual(nomes["Pedro Henrique"]["status_extra"], "LS")
