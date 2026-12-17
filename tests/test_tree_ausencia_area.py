"""Bug de 17/12/2026: o botão Ausência do Tree mandava só o status e o PUT
apagava setor e escala. E: tudo o que o Tree altera entra no histórico como
"Automação Tree"."""
import json
from datetime import datetime

from models import db
from models.hc_gig2 import HCGig2
from models.registro_atividade import RegistroAtividade
from routes.hc import reparar_area_turno_apagados
from tests.test_tree import TreeTestBase


class AusenciaNaoApagaSetorTest(TreeTestBase):
    def test_put_so_com_status_mantem_area_e_turno(self):
        c = self._colaborador(nome_completo="Alex Junio", login="juniomoa", cargo="Associado",
                              area="OUTBOUND", turno="RED DAY")
        with self._como():
            r = self.client.put(f"/api/hc/{c.id}", json={"status": "Ausência"},
                                headers={"X-HC-Origem": "tree"})
        self.assertEqual(r.status_code, 200, r.get_json())
        c = db.session.get(HCGig2, c.id)
        self.assertEqual((c.status, c.area, c.turno), ("Ausência", "OUTBOUND", "RED DAY"))

    def test_formulario_que_manda_area_vazia_ainda_limpa(self):
        c = self._colaborador(nome_completo="Bia", login="bia", cargo="Associado", area="INBOUND", turno="RED DAY")
        with self._como():
            self.client.put(f"/api/hc/{c.id}", json={"status": "OPERACIONAL", "area": "", "turno": "RED DAY"})
        self.assertIsNone(db.session.get(HCGig2, c.id).area)

    def test_historico_marca_automacao_tree(self):
        c = self._colaborador(nome_completo="Caio", login="caio", cargo="Associado", area="INBOUND", turno="RED DAY")
        with self._como():
            self.client.put(f"/api/hc/{c.id}", json={"status": "Ausência"}, headers={"X-HC-Origem": "tree"})
            self.client.put(f"/api/hc/{c.id}", json={"status": "OPERACIONAL"})  # pelo LIST
        regs = RegistroAtividade.query.order_by(RegistroAtividade.id).all()
        self.assertEqual(regs[0].usuario_nome, "Automação Tree · Testador")
        self.assertEqual(regs[0].usuario_login, "tester")
        self.assertTrue(regs[0].descricao.startswith("Automação Tree:"))
        self.assertEqual(regs[1].usuario_nome, "Testador")

    def test_reparo_restaura_pelo_historico(self):
        c = self._colaborador(nome_completo="Gleberson", login="pglebers", cargo="PIT", area=None, turno=None,
                              status="Ausência")
        db.session.add(RegistroAtividade(
            tipo="edicao_status", operador_id=c.id, operador_login="pglebers", operador_nome="Gleberson",
            usuario_login="tester", usuario_nome="Testador", descricao="Colaborador atualizado",
            dados_anteriores=json.dumps({"area": "OUTBOUND", "turno": "RED DAY", "status": "OPERACIONAL"}),
            dados_novos=json.dumps({"area": "", "turno": "", "status": "Ausência"}),
            timestamp=datetime(2026, 12, 17, 10, 0),
        ))
        db.session.commit()
        self.assertEqual(reparar_area_turno_apagados(), 1)
        c = db.session.get(HCGig2, c.id)
        self.assertEqual((c.area, c.turno, c.status), ("OUTBOUND", "RED DAY", "Ausência"))
        self.assertEqual(reparar_area_turno_apagados(), 0)  # idempotente
