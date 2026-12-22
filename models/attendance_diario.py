"""Controle de HC diário: attendance gravado no fechamento de cada turno.

Uma linha por FC + dia do turno + turno + setor. A linha com setor = 'TOTAL'
é o attendance operacional do turno inteiro (mesma conta do Dashboard). Fica no
banco central (bind GIG2) para ferramentas externas lerem (DBR de reporte).
"""
from datetime import datetime

from models import db


class HCAttendanceTurno(db.Model):
    __bind_key__ = "GIG2"
    __tablename__ = "hc_attendance_turno"
    __table_args__ = (
        db.UniqueConstraint("fc", "data_turno", "turno", "setor", name="uq_hc_attendance_turno"),
        {"extend_existing": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    fc = db.Column(db.String(20), nullable=False, index=True)
    data_turno = db.Column(db.Date, nullable=False, index=True)       # dia em que o turno começou
    turno = db.Column(db.String(30), nullable=False, index=True)       # BLUE DAY, RED NIGHT...
    setor = db.Column(db.String(50), nullable=False)                   # 'TOTAL' = turno inteiro
    inicio_turno = db.Column(db.DateTime, nullable=True)               # hora local (SP)
    fim_turno = db.Column(db.DateTime, nullable=True)                  # hora local (SP)
    escalados = db.Column(db.Integer, nullable=False, default=0)       # AA/PIT operacionais + Ausência
    presentes = db.Column(db.Integer, nullable=False, default=0)
    faltas = db.Column(db.Integer, nullable=False, default=0)          # Ausência + falta pelo login
    ausencias = db.Column(db.Integer, nullable=False, default=0)
    a_confirmar = db.Column(db.Integer, nullable=False, default=0)
    attendance = db.Column(db.Float, nullable=True)                    # % presentes / escalados
    attendance_confirmado = db.Column(db.Float, nullable=True)         # % (escalados - faltas) / escalados
    aa_presentes = db.Column(db.Integer, nullable=False, default=0)
    pit_presentes = db.Column(db.Integer, nullable=False, default=0)
    ls_entrou = db.Column(db.Integer, nullable=False, default=0)       # LS recebido no setor
    ls_saiu = db.Column(db.Integer, nullable=False, default=0)         # LS emprestado pelo setor
    he = db.Column(db.Integer, nullable=False, default=0)              # VTE (HE) confirmado no setor
    sinergia = db.Column(db.Integer, nullable=False, default=0)        # ls_entrou + he
    vto = db.Column(db.Integer, nullable=False, default=0)
    efetivo = db.Column(db.Integer, nullable=False, default=0)         # no setor ao fechar
    origem = db.Column(db.String(20), nullable=False, default="automatico")  # automatico (final, no fechamento) | parcial (a cada 4 h de turno) | manual
    fonte_fclm = db.Column(db.String(120), nullable=True)
    gravado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    gravado_por = db.Column(db.String(100), nullable=True)

    def to_dict(self):
        d = {c.name: getattr(self, c.name) for c in self.__table__.columns}
        for k in ("data_turno",):
            d[k] = d[k].isoformat() if d[k] else None
        for k in ("inicio_turno", "fim_turno", "gravado_em"):
            d[k] = d[k].strftime("%Y-%m-%d %H:%M:%S") if d[k] else None
        return d


class HCAttendancePessoa(db.Model):
    """Quem era cada pessoa no turno: uma linha por colaborador por fc + dia + turno.
    Gravada junto com HCAttendanceTurno (mesma origem e momento)."""
    __bind_key__ = "GIG2"
    __tablename__ = "hc_attendance_pessoa"
    __table_args__ = (
        db.Index("ix_hc_attendance_pessoa_turno", "fc", "data_turno", "turno"),
        {"extend_existing": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    fc = db.Column(db.String(20), nullable=False, index=True)
    data_turno = db.Column(db.Date, nullable=False, index=True)
    turno = db.Column(db.String(30), nullable=False)
    hc_id = db.Column(db.Integer, nullable=True)
    login = db.Column(db.String(50), nullable=True, index=True)
    nome = db.Column(db.String(150), nullable=True)
    cargo = db.Column(db.String(10), nullable=True)                    # AA | PIT
    setor = db.Column(db.String(50), nullable=True)                    # setor onde conta (destino no LS/HE)
    situacao = db.Column(db.String(30), nullable=False)                # presente | presente · já saiu | falta pelo login | Ausência aplicada | a confirmar | HE | LS
    presente = db.Column(db.Boolean, nullable=False, default=False)    # esteve no FC no turno
    setor_origem = db.Column(db.String(50), nullable=True)             # LS/HE: de onde veio
    turno_origem = db.Column(db.String(30), nullable=True)             # HE: turno de origem
    origem = db.Column(db.String(20), nullable=False, default="automatico")
    gravado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        d = {c.name: getattr(self, c.name) for c in self.__table__.columns}
        d["data_turno"] = d["data_turno"].isoformat() if d["data_turno"] else None
        d["gravado_em"] = d["gravado_em"].strftime("%Y-%m-%d %H:%M:%S") if d["gravado_em"] else None
        return d
