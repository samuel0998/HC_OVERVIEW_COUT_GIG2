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
