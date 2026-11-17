import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from models import db
from models.hc_gig2 import HCGig2
from models.operadores import Operadores
from routes.hc import hc_bp


class LC5SoStatusTest(unittest.TestCase):
    """LC5 só troca o STATUS na edição do LIST: nome, login, cargo, área,
    turno e agência enviados no payload são ignorados, e as importações de
    planilha (base e agências) ficam bloqueadas."""

    def setUp(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, LOGIN_DISABLED=True, SQLALCHEMY_DATABASE_URI="sqlite:///:memory:")
        db.init_app(app)
        app.register_blueprint(hc_bp)
        self.context = app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        self.addCleanup(db.session.remove)
        HCGig2.__table__.create(db.engine)
        self.client = app.test_client()
        user = patch("routes.hc.current_user", SimpleNamespace(
            is_authenticated=True, login="lc5", nome="LC5",
            can_edit=True, can_edit_dados_cadastrais=False,
        ))
        user.start()
        self.addCleanup(user.stop)
        history = patch("routes.hc._registrar")
        history.start()
        self.addCleanup(history.stop)

    def test_propriedade_do_nivel(self):
        lc5 = Operadores(login="a", permission_hcview=True, permission_level_hcview="LC5")
        lc3 = Operadores(login="b", permission_hcview=True, permission_level_hcview="LC3")
        expert = Operadores(login="c", permission_hcview=True, permission_level_hcview="EXPERT")
        self.assertTrue(lc5.can_edit)
        self.assertFalse(lc5.can_edit_dados_cadastrais)
        self.assertTrue(lc3.can_edit_dados_cadastrais)
        self.assertTrue(expert.can_edit_dados_cadastrais)

    def test_edicao_ignora_campos_cadastrais_e_aplica_status(self):
        c = HCGig2(nome_completo="Fulano", login="fulano", cargo="Associado", area="INBOUND",
                   turno="BLUE DAY", agencia="AG1", status="OPERACIONAL")
        db.session.add(c)
        db.session.commit()

        res = self.client.put(f"/api/hc/{c.id}", json={
            "nome_completo": "Outro Nome", "login": "outro", "cargo": "PIT",
            "area": "OUTBOUND", "turno": "RED NIGHT", "agencia": "AG2",
            "status": "Treinamento",
        })
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.refresh(c)
        self.assertEqual(
            (c.nome_completo, c.login, c.cargo, c.area, c.turno, c.agencia),
            ("Fulano", "fulano", "Associado", "INBOUND", "BLUE DAY", "AG1"),
        )
        self.assertEqual(c.status, "Treinamento")

    def test_importacoes_bloqueadas(self):
        for rota in ("/api/hc/import-csv", "/api/hc/import-agencias"):
            res = self.client.post(rota, data={"arquivo": (io.BytesIO(b"a,b\n"), "x.csv")},
                                   content_type="multipart/form-data")
            self.assertEqual(res.status_code, 403, rota)


if __name__ == "__main__":
    unittest.main()
