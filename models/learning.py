"""Learning Portal - subsistema de Learning em cima do HC Overview.

Tabelas proprias (prefixo lp_) que vivem na base de CADA FC, como as demais
tabelas operacionais: _create_operational_tables_for_fc (app.py) cria todas as
tabelas do metadata padrao, entao basta importar este modulo no boot.

O que fica aqui:
  - catalogo de treinamentos (LPTreinamento) e o validador de processo
    (LPRequisitoProcesso: "para ser apto em Each Receive precisa de Day 1 + Day 2");
  - conclusoes de treinamento por login (LPConclusao);
  - agenda de onboarding e de treinamento (LPSessao + LPParticipante);
  - planos de ramp up da curva de aprendizado (LPRampupPlano);
  - acompanhamento dos tickets do Maestro pelo time de Learning
    (LPTicketAcompanhamento) - a tabela 'tickets' e externa e nunca e alterada.
  - as regras puras: faixas de LC, aptidao, inscricao em sessao e projecao de ramp up.
"""
import math
from datetime import date, datetime, timedelta

from sqlalchemy import func

from models import db

# ── Curva de aprendizado ─────────────────────────────────────────────
# Mesmas faixas oficiais de routes.hc._lc_por_horas (teste garante a paridade).
LC_FAIXAS = (
    ("LC1", 40.0),
    ("LC2", 80.0),
    ("LC3", 120.0),
    ("LC4", 160.0),
    ("LC5", 400.0),
    ("LC6(VET)", None),
)
LC_NIVEIS = tuple(nivel for nivel, _ in LC_FAIXAS)

SESSAO_TIPOS = ("ONBOARDING", "TREINAMENTO")
SESSAO_STATUS = ("Planejada", "Confirmada", "Realizada", "Cancelada")
PRESENCAS = ("Pendente", "Presente", "Falta")
RESULTADOS = ("Aprovado", "Reprovado")
CATEGORIAS_TREINAMENTO = ("Onboarding", "Processo", "Segurança", "Sistema", "Reciclagem")
MODALIDADES = ("Presencial", "On the job", "Online")
TICKET_STATUS = ("Novo", "Em planejamento", "Agendado", "Concluído", "Recusado")
RAMPUP_STATUS = ("Ativo", "Pausado", "Concluído")


def lc_por_horas(horas):
    horas = float(horas or 0)
    for nivel, limite in LC_FAIXAS:
        if limite is None or horas <= limite:
            return nivel
    return LC_NIVEIS[-1]


def horas_minimas_nivel(nivel):
    """Horas a partir das quais o AA entra no nivel (LC2 = passou de 40 h)."""
    anterior = 0.0
    for atual, limite in LC_FAIXAS:
        if atual == nivel:
            return anterior
        anterior = limite
    raise ValueError(f"Nivel de LC invalido: {nivel}")


def normalizar_nivel(nivel):
    texto = (nivel or "").strip().upper().replace(" ", "")
    for candidato in LC_NIVEIS:
        if texto == candidato.upper() or (texto.startswith("LC6") and candidato.startswith("LC6")):
            return candidato
    return ""


def _chave_processo(processo):
    return " ".join((processo or "").strip().lower().split())


def _parse_hora(texto):
    try:
        hora, minuto = [int(p) for p in str(texto).split(":", 1)]
        return hora * 60 + minuto
    except (TypeError, ValueError):
        return None


def _iso(valor):
    if not valor:
        return None
    if isinstance(valor, datetime):
        return valor.strftime("%Y-%m-%d %H:%M")
    return valor.strftime("%Y-%m-%d")


# ── Modelos ──────────────────────────────────────────────────────────

class LPTreinamento(db.Model):
    __tablename__ = "lp_treinamentos"

    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(40), nullable=True, index=True)
    nome = db.Column(db.String(150), nullable=False)
    processo = db.Column(db.String(100), nullable=True, index=True)
    categoria = db.Column(db.String(40), nullable=False, default="Processo")
    modalidade = db.Column(db.String(40), nullable=False, default="Presencial")
    carga_horas = db.Column(db.Float, nullable=True)
    validade_dias = db.Column(db.Integer, nullable=True)
    capacidade_padrao = db.Column(db.Integer, nullable=True)
    descricao = db.Column(db.Text, nullable=True)
    ativo = db.Column(db.Boolean, nullable=False, default=True)
    criado_por = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "codigo": self.codigo or "",
            "nome": self.nome,
            "processo": self.processo or "",
            "categoria": self.categoria or "",
            "modalidade": self.modalidade or "",
            "carga_horas": self.carga_horas,
            "validade_dias": self.validade_dias,
            "capacidade_padrao": self.capacidade_padrao,
            "descricao": self.descricao or "",
            "ativo": bool(self.ativo),
            "criado_por": self.criado_por or "",
            "created_at": _iso(self.created_at),
        }


class LPRequisitoProcesso(db.Model):
    """Validador: treinamentos exigidos (em ordem) para o AA ficar apto no processo."""

    __tablename__ = "lp_requisitos_processo"
    __table_args__ = (db.UniqueConstraint("processo", "treinamento_id", name="uq_lp_requisito_processo"),)

    id = db.Column(db.Integer, primary_key=True)
    processo = db.Column(db.String(100), nullable=False, index=True)
    treinamento_id = db.Column(db.Integer, db.ForeignKey("lp_treinamentos.id"), nullable=False, index=True)
    ordem = db.Column(db.Integer, nullable=False, default=1)
    # Regra de treinamento: dias minimos depois de concluir o requisito anterior.
    intervalo_min_dias = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    treinamento = db.relationship("LPTreinamento", lazy="joined")

    def to_dict(self):
        return {
            "id": self.id,
            "processo": self.processo,
            "treinamento_id": self.treinamento_id,
            "treinamento": self.treinamento.nome if self.treinamento else "",
            "codigo": (self.treinamento.codigo if self.treinamento else "") or "",
            "carga_horas": self.treinamento.carga_horas if self.treinamento else None,
            "ordem": self.ordem,
            "intervalo_min_dias": self.intervalo_min_dias or 0,
        }


class LPConclusao(db.Model):
    __tablename__ = "lp_conclusoes"

    id = db.Column(db.Integer, primary_key=True)
    login = db.Column(db.String(50), nullable=False, index=True)
    nome = db.Column(db.String(150), nullable=True)
    treinamento_id = db.Column(db.Integer, db.ForeignKey("lp_treinamentos.id"), nullable=False, index=True)
    data_conclusao = db.Column(db.Date, nullable=False)
    resultado = db.Column(db.String(20), nullable=False, default="Aprovado")
    nota = db.Column(db.Float, nullable=True)
    instrutor = db.Column(db.String(150), nullable=True)
    sessao_id = db.Column(db.Integer, nullable=True, index=True)
    origem = db.Column(db.String(20), nullable=False, default="Manual")
    registrado_por = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    treinamento = db.relationship("LPTreinamento", lazy="joined")

    def vence_em(self):
        dias = self.treinamento.validade_dias if self.treinamento else None
        if not dias:
            return None
        return self.data_conclusao + timedelta(days=dias)

    def valida_em(self, hoje):
        if self.resultado != "Aprovado":
            return False
        vencimento = self.vence_em()
        return vencimento is None or vencimento >= hoje

    def to_dict(self):
        vencimento = self.vence_em()
        return {
            "id": self.id,
            "login": self.login,
            "nome": self.nome or "",
            "treinamento_id": self.treinamento_id,
            "treinamento": self.treinamento.nome if self.treinamento else "",
            "data_conclusao": _iso(self.data_conclusao),
            "vence_em": _iso(vencimento),
            "resultado": self.resultado,
            "nota": self.nota,
            "instrutor": self.instrutor or "",
            "sessao_id": self.sessao_id,
            "origem": self.origem,
        }


class LPSessao(db.Model):
    __tablename__ = "lp_sessoes"

    id = db.Column(db.Integer, primary_key=True)
    tipo = db.Column(db.String(20), nullable=False, index=True)
    titulo = db.Column(db.String(150), nullable=False)
    treinamento_id = db.Column(db.Integer, db.ForeignKey("lp_treinamentos.id"), nullable=True, index=True)
    processo = db.Column(db.String(100), nullable=True)
    data = db.Column(db.Date, nullable=False, index=True)
    hora_inicio = db.Column(db.String(5), nullable=True)
    hora_fim = db.Column(db.String(5), nullable=True)
    turno = db.Column(db.String(50), nullable=True)
    area = db.Column(db.String(50), nullable=True)
    local = db.Column(db.String(100), nullable=True)
    instrutor = db.Column(db.String(150), nullable=True)
    capacidade = db.Column(db.Integer, nullable=False, default=10)
    status = db.Column(db.String(20), nullable=False, default="Planejada", index=True)
    ticket_id = db.Column(db.Integer, nullable=True, index=True)
    observacao = db.Column(db.Text, nullable=True)
    criado_por = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    treinamento = db.relationship("LPTreinamento", lazy="joined")
    participantes = db.relationship(
        "LPParticipante", backref="sessao", lazy="selectin",
        cascade="all, delete-orphan", order_by="LPParticipante.nome",
    )

    @property
    def inscritos(self):
        return len(self.participantes)

    @property
    def vagas(self):
        return max((self.capacidade or 0) - self.inscritos, 0)

    def to_dict(self, com_participantes=False):
        item = {
            "id": self.id,
            "tipo": self.tipo,
            "titulo": self.titulo,
            "treinamento_id": self.treinamento_id,
            "treinamento": self.treinamento.nome if self.treinamento else "",
            "processo": self.processo or (self.treinamento.processo if self.treinamento else "") or "",
            "data": _iso(self.data),
            "hora_inicio": self.hora_inicio or "",
            "hora_fim": self.hora_fim or "",
            "turno": self.turno or "",
            "area": self.area or "",
            "local": self.local or "",
            "instrutor": self.instrutor or "",
            "capacidade": self.capacidade or 0,
            "inscritos": self.inscritos,
            "vagas": self.vagas,
            "presentes": sum(1 for p in self.participantes if p.presenca == "Presente"),
            "status": self.status,
            "ticket_id": self.ticket_id,
            "observacao": self.observacao or "",
        }
        if com_participantes:
            item["participantes"] = [p.to_dict() for p in self.participantes]
        return item


class LPParticipante(db.Model):
    __tablename__ = "lp_participantes"
    __table_args__ = (db.UniqueConstraint("sessao_id", "login", name="uq_lp_participante_sessao"),)

    id = db.Column(db.Integer, primary_key=True)
    sessao_id = db.Column(db.Integer, db.ForeignKey("lp_sessoes.id"), nullable=False, index=True)
    login = db.Column(db.String(50), nullable=False, index=True)
    nome = db.Column(db.String(150), nullable=True)
    presenca = db.Column(db.String(20), nullable=False, default="Pendente")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "sessao_id": self.sessao_id,
            "login": self.login,
            "nome": self.nome or self.login,
            "presenca": self.presenca,
        }


class LPRampupPlano(db.Model):
    __tablename__ = "lp_rampup_planos"

    id = db.Column(db.Integer, primary_key=True)
    login = db.Column(db.String(50), nullable=False, index=True)
    nome = db.Column(db.String(150), nullable=True)
    processo = db.Column(db.String(150), nullable=False, index=True)
    horas_inicio = db.Column(db.Float, nullable=False, default=0)
    nivel_inicio = db.Column(db.String(20), nullable=True)
    nivel_alvo = db.Column(db.String(20), nullable=False)
    horas_semana = db.Column(db.Float, nullable=False)
    data_inicio = db.Column(db.Date, nullable=False)
    data_alvo = db.Column(db.Date, nullable=True)
    ajuste_motivo = db.Column(db.Text, nullable=True)
    ajustes = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="Ativo", index=True)
    ticket_id = db.Column(db.Integer, nullable=True)
    criado_por = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    def projecao(self, horas_atual=None, hoje=None):
        return projetar_rampup(
            self.horas_inicio, self.horas_semana, self.nivel_alvo, self.data_inicio,
            hoje=hoje, horas_atual=horas_atual, data_alvo=self.data_alvo,
        )

    def to_dict(self, horas_atual=None, hoje=None):
        return {
            "id": self.id,
            "login": self.login,
            "nome": self.nome or "",
            "processo": self.processo,
            "horas_inicio": self.horas_inicio,
            "nivel_inicio": self.nivel_inicio or lc_por_horas(self.horas_inicio),
            "nivel_alvo": self.nivel_alvo,
            "horas_semana": self.horas_semana,
            "data_inicio": _iso(self.data_inicio),
            "data_alvo": _iso(self.data_alvo),
            "ajuste_motivo": self.ajuste_motivo or "",
            "ajustes": self.ajustes or 0,
            "status": self.status,
            "ticket_id": self.ticket_id,
            "projecao": self.projecao(horas_atual=horas_atual, hoje=hoje),
        }


class LPTicketAcompanhamento(db.Model):
    """Estado do ticket do Maestro dentro do Learning. Chave = id do ticket no Maestro."""

    __tablename__ = "lp_ticket_acompanhamento"

    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, nullable=False, unique=True, index=True)
    categoria = db.Column(db.String(20), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="Novo")
    sessao_id = db.Column(db.Integer, nullable=True)
    rampup_id = db.Column(db.Integer, nullable=True)
    responsavel_login = db.Column(db.String(50), nullable=True)
    observacao = db.Column(db.Text, nullable=True)
    atualizado_por = db.Column(db.String(50), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {
            "status": self.status,
            "sessao_id": self.sessao_id,
            "rampup_id": self.rampup_id,
            "responsavel_login": self.responsavel_login or "",
            "observacao": self.observacao or "",
            "atualizado_por": self.atualizado_por or "",
            "atualizado_em": _iso(self.updated_at),
        }


# ── Regras: aptidao (validador de processo) ──────────────────────────

def requisitos_do_processo(processo):
    return (
        LPRequisitoProcesso.query
        .filter(func.lower(LPRequisitoProcesso.processo) == _chave_processo(processo))
        .order_by(LPRequisitoProcesso.ordem.asc(), LPRequisitoProcesso.id.asc())
        .all()
    )


def conclusoes_por_login(logins):
    """{login: {treinamento_id: [conclusoes aprovadas, mais recente primeiro]}}"""
    chaves = sorted({(login or "").strip().lower() for login in logins if login})
    resultado = {login: {} for login in chaves}
    if not chaves:
        return resultado
    registros = (
        LPConclusao.query
        .filter(func.lower(LPConclusao.login).in_(chaves))
        .filter(LPConclusao.resultado == "Aprovado")
        .order_by(LPConclusao.data_conclusao.desc(), LPConclusao.id.desc())
        .all()
    )
    for conclusao in registros:
        resultado.setdefault(conclusao.login.strip().lower(), {}).setdefault(conclusao.treinamento_id, []).append(conclusao)
    return resultado


def avaliar_aptidao(login, processo, hoje=None, requisitos=None, conclusoes=None):
    """Apto = todos os requisitos do processo concluidos (Aprovado) e dentro da validade."""
    hoje = hoje or date.today()
    login_key = (login or "").strip().lower()
    requisitos = requisitos if requisitos is not None else requisitos_do_processo(processo)
    if conclusoes is None:
        conclusoes = conclusoes_por_login([login_key]).get(login_key, {})

    itens = []
    for req in requisitos:
        historico = conclusoes.get(req.treinamento_id) or []
        ultima = historico[0] if historico else None
        if ultima and ultima.valida_em(hoje):
            situacao = "Concluído"
        elif ultima:
            situacao = "Vencido"
        else:
            situacao = "Pendente"
        itens.append({
            "treinamento_id": req.treinamento_id,
            "treinamento": req.treinamento.nome if req.treinamento else "",
            "ordem": req.ordem,
            "situacao": situacao,
            "data_conclusao": _iso(ultima.data_conclusao) if ultima else None,
            "vence_em": _iso(ultima.vence_em()) if ultima else None,
        })

    concluidos = sum(1 for item in itens if item["situacao"] == "Concluído")
    proximo = next((item for item in itens if item["situacao"] != "Concluído"), None)
    return {
        "login": login_key,
        "processo": processo,
        "apto": bool(itens) and concluidos == len(itens),
        "sem_requisitos": not itens,
        "concluidos": concluidos,
        "total": len(itens),
        "proximo": proximo,
        "itens": itens,
    }


# ── Regras: inscricao em sessao ──────────────────────────────────────

def _sobrepoe(a_inicio, a_fim, b_inicio, b_fim):
    ai, af, bi, bf = (_parse_hora(v) for v in (a_inicio, a_fim, b_inicio, b_fim))
    if None in (ai, af, bi, bf):
        return True  # sem horario definido = ocupa o dia
    return ai < bf and bi < af


def validar_inscricao(sessao, login, hoje=None, existe_no_hc=None):
    """Regras de treinamento aplicadas antes de inscrever um AA numa sessao.

    Bloqueios impedem a inscricao; avisos so informam.
    """
    hoje = hoje or date.today()
    login_key = (login or "").strip().lower()
    bloqueios, avisos = [], []

    if sessao.status in ("Cancelada", "Realizada"):
        bloqueios.append(f"Sessão {sessao.status.lower()} não aceita inscrições.")
    if any(p.login.strip().lower() == login_key for p in sessao.participantes):
        bloqueios.append("Já está inscrito nesta sessão.")
    elif sessao.inscritos >= (sessao.capacidade or 0):
        bloqueios.append(f"Sessão lotada ({sessao.inscritos} de {sessao.capacidade} vagas).")

    conflitos = (
        LPParticipante.query.join(LPSessao)
        .filter(func.lower(LPParticipante.login) == login_key)
        .filter(LPSessao.data == sessao.data, LPSessao.id != (sessao.id or 0))
        .filter(LPSessao.status != "Cancelada")
        .all()
    )
    for part in conflitos:
        outra = part.sessao
        if _sobrepoe(sessao.hora_inicio, sessao.hora_fim, outra.hora_inicio, outra.hora_fim):
            faixa = f"{outra.hora_inicio}–{outra.hora_fim}" if outra.hora_inicio and outra.hora_fim else "o dia todo"
            bloqueios.append(f"Já está em \"{outra.titulo}\" ({faixa}) no mesmo dia.")

    if sessao.treinamento_id:
        conclusoes = conclusoes_por_login([login_key]).get(login_key, {})
        referencia = sessao.data or hoje
        ja_feito = conclusoes.get(sessao.treinamento_id) or []
        if ja_feito and ja_feito[0].valida_em(referencia):
            avisos.append(f"Já concluiu este treinamento em {ja_feito[0].data_conclusao.strftime('%d/%m/%Y')}.")

        exigencias = LPRequisitoProcesso.query.filter_by(treinamento_id=sessao.treinamento_id).all()
        for exigencia in exigencias:
            anteriores = [
                req for req in requisitos_do_processo(exigencia.processo)
                if req.ordem < exigencia.ordem
            ]
            for anterior in anteriores:
                historico = conclusoes.get(anterior.treinamento_id) or []
                ultima = historico[0] if historico else None
                nome_anterior = anterior.treinamento.nome if anterior.treinamento else "requisito anterior"
                if not ultima or not ultima.valida_em(referencia):
                    bloqueios.append(f"Falta concluir \"{nome_anterior}\" (pré-requisito de {exigencia.processo}).")
                    continue
            if anteriores and exigencia.intervalo_min_dias:
                anterior = anteriores[-1]
                historico = conclusoes.get(anterior.treinamento_id) or []
                if historico:
                    liberado = historico[0].data_conclusao + timedelta(days=exigencia.intervalo_min_dias)
                    if referencia < liberado:
                        nome_anterior = anterior.treinamento.nome if anterior.treinamento else "o requisito anterior"
                        bloqueios.append(
                            f"Precisa de {exigencia.intervalo_min_dias} dia(s) após \"{nome_anterior}\": "
                            f"liberado a partir de {liberado.strftime('%d/%m/%Y')}."
                        )

    if existe_no_hc is False:
        avisos.append("Login não encontrado no HC deste site.")

    # remove duplicados mantendo a ordem
    bloqueios = list(dict.fromkeys(bloqueios))
    avisos = list(dict.fromkeys(avisos))
    return {"ok": not bloqueios, "bloqueios": bloqueios, "avisos": avisos}


# ── Regras: ramp up ──────────────────────────────────────────────────

def semanas_para_meta(horas_inicio, horas_semana, meta):
    horas_inicio = float(horas_inicio or 0)
    if horas_inicio > meta or (meta == 0 and horas_inicio >= 0):
        return 0
    if not horas_semana or horas_semana <= 0:
        return None
    semanas = math.ceil((meta - horas_inicio) / horas_semana)
    if horas_inicio + semanas * horas_semana <= meta:
        semanas += 1  # precisa PASSAR do limite (40 h ainda e LC1)
    return max(semanas, 0)


def projetar_rampup(horas_inicio, horas_semana, nivel_alvo, data_inicio, hoje=None, horas_atual=None, data_alvo=None):
    """Curva planejada semana a semana, posicao atual contra o plano e o ajuste necessario."""
    hoje = hoje or date.today()
    horas_inicio = float(horas_inicio or 0)
    horas_semana = float(horas_semana or 0)
    meta = horas_minimas_nivel(nivel_alvo)
    semanas = semanas_para_meta(horas_inicio, horas_semana, meta)
    data_alvo_calc = data_inicio + timedelta(weeks=semanas) if semanas is not None else None
    data_alvo = data_alvo or data_alvo_calc

    curva = []
    if semanas is not None:
        for semana in range(0, semanas + 1):
            horas = round(horas_inicio + horas_semana * semana, 1)
            curva.append({
                "semana": semana,
                "data": _iso(data_inicio + timedelta(weeks=semana)),
                "horas": horas,
                "nivel": lc_por_horas(horas),
            })

    semanas_passadas = max((hoje - data_inicio).days, 0) / 7
    esperado = horas_inicio + horas_semana * semanas_passadas
    if semanas is not None:
        esperado = min(esperado, horas_inicio + horas_semana * semanas)
    esperado = round(esperado, 1)

    resultado = {
        "meta_horas": meta,
        "nivel_alvo": nivel_alvo,
        "semanas": semanas,
        "data_alvo": _iso(data_alvo),
        "esperado_hoje": esperado,
        "horas_atual": None,
        "nivel_atual": None,
        "desvio_horas": None,
        "ritmo": "sem dado",
        "horas_semana_ajustada": None,
        "nova_data_alvo": None,
        "curva": curva,
    }
    if horas_atual is None:
        return resultado

    horas_atual = float(horas_atual)
    desvio = round(horas_atual - esperado, 1)
    tolerancia = max(2.0, horas_semana * 0.25)
    if horas_atual > meta:
        ritmo = "atingido"
    elif desvio < -tolerancia:
        ritmo = "atrasado"
    elif desvio > tolerancia:
        ritmo = "adiantado"
    else:
        ritmo = "no ritmo"

    resultado.update({
        "horas_atual": round(horas_atual, 1),
        "nivel_atual": lc_por_horas(horas_atual),
        "desvio_horas": desvio,
        "ritmo": ritmo,
    })

    if ritmo in ("atrasado", "adiantado") and data_alvo:
        dias_restantes = (data_alvo - hoje).days
        falta = meta - horas_atual
        if dias_restantes >= 7 and falta > 0:
            # horas/semana necessarias pra ainda chegar na data combinada (+0,1 h pra passar do limite)
            resultado["horas_semana_ajustada"] = round((falta + 0.1) / (dias_restantes / 7), 1)
        elif falta > 0 and horas_semana > 0:
            resultado["nova_data_alvo"] = _iso(hoje + timedelta(weeks=semanas_para_meta(horas_atual, horas_semana, meta)))
    return resultado
