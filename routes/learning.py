"""Rotas e APIs do Learning Portal (subdominio LearningPortal.software.hcoverviewcout.online).

Mantem o visual e o fluxo isolados do HC Overview, compartilhando autenticacao
(Operadores), roteamento multi-FC (FCRoutingSession) e leitura de HC/LC/Tickets.
"""
import io
from calendar import monthrange
from datetime import date, datetime, timedelta

import openpyxl
import pandas as pd
from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func

from models import db, get_current_fc
from models.hc_gig2 import HCGig2
from models.lc_atual import LCAtual
from models.learning import (
    CATEGORIAS_TREINAMENTO,
    LC_NIVEIS,
    MODALIDADES,
    PRESENCAS,
    RAMPUP_STATUS,
    RESULTADOS,
    SESSAO_STATUS,
    SESSAO_TIPOS,
    TICKET_STATUS,
    LPConclusao,
    LPParticipante,
    LPRampupPlano,
    LPRequisitoProcesso,
    LPSessao,
    LPTicketAcompanhamento,
    LPTreinamento,
    avaliar_aptidao,
    conclusoes_por_login,
    lc_por_horas,
    normalizar_nivel,
    requisitos_do_processo,
    validar_inscricao,
)
from models.ticket import Ticket

learning_bp = Blueprint("learning", __name__, url_prefix="/learning")

LP_MODELOS = (
    LPTreinamento, LPRequisitoProcesso, LPConclusao, LPSessao,
    LPParticipante, LPRampupPlano, LPTicketAcompanhamento,
)
_FCS_COM_TABELAS_LP = set()


@learning_bp.before_app_request
def _garantir_tabelas_learning():
    """Cria as tabelas lp_* da FC atual se ainda nao existirem.

    O boot (app.py) cria tudo num unico create_all; no Postgres o DDL e'
    transacional, entao qualquer falha ali (ou uma FC sob demanda que nao
    passou pelo boot) deixa o portal sem as tabelas e toda tela vira 500.
    Aqui so' as lp_* sao tocadas, com checkfirst, uma vez por FC/processo.
    """
    if not request.path.startswith("/learning"):
        return
    fc = get_current_fc()
    if fc in _FCS_COM_TABELAS_LP or fc not in db.engines:
        return
    try:
        engine = db.engines[fc]
        tabelas = [m.__table__ for m in LP_MODELOS]
        db.metadatas[None].create_all(bind=engine, tables=tabelas, checkfirst=True)
        _FCS_COM_TABELAS_LP.add(fc)
        print(f"[LEARNING:{fc}] Tabelas lp_* verificadas na primeira requisicao.")
    except Exception as e:
        print(f"[LEARNING:{fc}] ERRO ao criar tabelas lp_*: {e}")

DEFAULT_LEARNING_HOSTS = (
    "learningportal.software.hcoverviewcout.online",
)


def is_learning_portal_host(host=None):
    """Retorna True quando a requisicao chegou pelo subdominio do Learning Portal."""
    raw = (host if host is not None else request.host) or ""
    hostname = raw.split(":", 1)[0].strip().lower()
    if not hostname:
        return False
    configured = current_app.config.get("LEARNING_PORTAL_HOSTS") or DEFAULT_LEARNING_HOSTS
    return hostname in {h.strip().lower() for h in configured if h}


def _pode_ver_learning():
    return bool(
        getattr(current_user, "can_dashboard", False)
        or getattr(current_user, "is_learning", False)
        or getattr(current_user, "is_admin", False)
    )


def _pode_editar_learning():
    return bool(
        getattr(current_user, "is_learning", False)
        or getattr(current_user, "is_admin", False)
        or getattr(current_user, "can_edit", False)
    )


def _parse_date(valor):
    if not valor:
        return None
    if isinstance(valor, date) and not isinstance(valor, datetime):
        return valor
    texto = str(valor).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(texto[:10], fmt).date()
        except ValueError:
            continue
    return None


def _parse_int(valor, default=None):
    if valor is None or str(valor).strip() == "":
        return default
    try:
        return int(float(str(valor).strip().replace(",", ".")))
    except (TypeError, ValueError):
        return default


def _parse_float(valor, default=None):
    if valor is None or str(valor).strip() == "":
        return default
    try:
        return float(str(valor).strip().replace(",", "."))
    except (TypeError, ValueError):
        return default


def _classificar_ticket_learning(ticket):
    """Classifica um ticket do Maestro em Onboarding, Treinamento, Ramp up ou Outro."""
    ptype = (ticket.premise_type or "").strip().upper()
    texto = " ".join(
        str(v or "")
        for v in (
            ticket.premise_name,
            ticket.process_name,
            ticket.premise_note_snapshot,
            ticket.sector_key,
        )
    ).lower()

    if ptype == "ON" or any(k in texto for k in ("onboard", "onbord", "new hire", "integracao", "integração")):
        return "Onboarding"
    if any(k in texto for k in ("ramp up", "ramp-up", "rampup", "rump up", "curva de aprendizado", "learning curve")):
        return "Ramp up"
    if any(k in texto for k in ("treinamento", "training", "trainning", "capacitacao", "capacitação", "reciclagem", "pit trainee")):
        return "Treinamento"
    if ptype == "RP":
        return "Ramp up"
    return "Outro"


def _carregar_tickets_maestro():
    """Le os tickets ativos da tabela externa 'tickets' sem quebrar se nao existir."""
    try:
        tickets = (
            Ticket.query
            # premise_id e' a PK do model e vira NULL depois que o ticket e' validado;
            # sem esse filtro o ORM devolve None para essas linhas (mesma regra de routes/hc.py).
            .filter(Ticket.premise_id.isnot(None))
            .filter(db.or_(Ticket.hcview_cancelado.is_(False), Ticket.hcview_cancelado.is_(None)))
            .order_by(Ticket.work_date.desc().nullslast(), Ticket.premise_id.desc())
            .limit(400)
            .all()
        )
    except Exception:
        db.session.rollback()
        return []
    return [t for t in tickets if t is not None]


def _contagem_tickets_novos():
    tickets = _carregar_tickets_maestro()
    if not tickets:
        return 0
    # So' alimenta o contador do menu: nunca pode derrubar a pagina inteira.
    try:
        acomp_map = {
            a.ticket_id: a for a in LPTicketAcompanhamento.query.all()
        }
    except Exception as e:
        db.session.rollback()
        print(f"[LEARNING] Contador de tickets indisponivel: {e}")
        return 0
    total = 0
    for t in tickets:
        cat = _classificar_ticket_learning(t)
        if cat == "Outro":
            continue
        tid = t.id or t.premise_id
        acomp = acomp_map.get(tid)
        status = acomp.status if acomp else "Novo"
        if status in ("Novo", "Em planejamento"):
            total += 1
    return total


def _portal_context(active_tab):
    return {
        "active_tab": active_tab,
        "can_edit_learning": _pode_editar_learning(),
        "is_portal_subdomain": is_learning_portal_host(),
        "tickets_pendentes_count": _contagem_tickets_novos(),
        "lc_niveis": LC_NIVEIS,
        "categorias_treinamento": CATEGORIAS_TREINAMENTO,
        "modalidades": MODALIDADES,
        "sessao_status": SESSAO_STATUS,
        "ticket_status_list": TICKET_STATUS,
        "rampup_status_list": RAMPUP_STATUS,
    }


def _read_upload_df(arquivo):
    nome = (arquivo.filename or "").lower()
    if nome.endswith((".xlsx", ".xls")):
        arquivo.seek(0)
        return pd.read_excel(arquivo, dtype=str)
    for encoding in ("utf-8-sig", "latin-1"):
        for sep in (None, ";", ","):
            try:
                arquivo.seek(0)
                kwargs = {"encoding": encoding, "dtype": str}
                if sep is None:
                    kwargs.update({"sep": None, "engine": "python"})
                else:
                    kwargs["sep"] = sep
                df = pd.read_csv(arquivo, **kwargs)
                if len(df.columns) > 1:
                    return df
            except Exception:
                continue
    raise ValueError("Nao foi possivel ler a planilha. Envie um arquivo .xlsx ou .csv valido.")


def _col_match(df, *palavras):
    import unicodedata

    def norm(s):
        return unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode("ascii").lower().strip()

    for col in df.columns:
        nc = norm(col)
        for p in palavras:
            if norm(p) == nc or norm(p) in nc:
                return col
    return None


def _clean_cell(val):
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none") else s


# ── Paginas HTML ─────────────────────────────────────────────────────

@learning_bp.route("/")
@login_required
def index():
    if not _pode_ver_learning():
        return redirect(url_for("hc.home"))
    return redirect(url_for("learning.onboarding_page"))


@learning_bp.route("/onboarding")
@login_required
def onboarding_page():
    if not _pode_ver_learning():
        return redirect(url_for("hc.home"))
    return render_template("learning/onboarding.html", **_portal_context("onboarding"))


@learning_bp.route("/training")
@login_required
def training_page():
    if not _pode_ver_learning():
        return redirect(url_for("hc.home"))
    return render_template("learning/training.html", **_portal_context("training"))


@learning_bp.route("/rampup")
@login_required
def rampup_page():
    if not _pode_ver_learning():
        return redirect(url_for("hc.home"))
    return render_template("learning/rampup.html", **_portal_context("rampup"))


@learning_bp.route("/tickets")
@login_required
def tickets_page():
    if not _pode_ver_learning():
        return redirect(url_for("hc.home"))
    return render_template("learning/tickets.html", **_portal_context("tickets"))


@learning_bp.route("/creation")
@login_required
def creation_page():
    if not _pode_ver_learning():
        return redirect(url_for("hc.home"))
    return render_template("learning/creation.html", **_portal_context("creation"))


@learning_bp.route("/trocar-fc", methods=["POST"])
@login_required
def trocar_fc():
    fc = (request.form.get("fc") or (request.get_json(silent=True) or {}).get("fc") or "").strip().upper()
    if fc in current_app.config.get("FC_DATABASES", {}):
        session["fc"] = fc
    if request.is_json:
        return jsonify({"fc": session.get("fc") or get_current_fc()})
    return redirect(request.referrer or url_for("learning.onboarding_page"))


# ── API: colaboradores (autocomplete / lookup) ───────────────────────

@learning_bp.route("/api/colaboradores", methods=["GET"])
@login_required
def api_colaboradores():
    q = (request.args.get("q") or "").strip().lower()
    query = HCGig2.query
    if q:
        like = f"%{q}%"
        query = query.filter(
            db.or_(
                func.lower(HCGig2.login).like(like),
                func.lower(HCGig2.nome_completo).like(like),
            )
        )
    itens = query.order_by(HCGig2.nome_completo.asc()).limit(40).all()
    return jsonify([
        {
            "login": (c.login or "").strip().lower(),
            "nome": c.nome_completo or "",
            "area": c.area or "",
            "turno": c.turno or "",
            "cargo": c.cargo or "",
            "status": c.status or "",
        }
        for c in itens if c.login
    ])


# ── API: Sessoes (Planning Onboarding & Planning Training) ───────────

@learning_bp.route("/api/sessoes", methods=["GET"])
@login_required
def listar_sessoes():
    tipo = (request.args.get("tipo") or "").strip().upper()
    ano = _parse_int(request.args.get("ano"), date.today().year)
    mes = _parse_int(request.args.get("mes"))
    turno = (request.args.get("turno") or "").strip()
    area = (request.args.get("area") or "").strip()
    status = (request.args.get("status") or "").strip()

    query = LPSessao.query
    if tipo in SESSAO_TIPOS:
        query = query.filter(LPSessao.tipo == tipo)
    if mes and 1 <= mes <= 12:
        inicio = date(ano, mes, 1)
        fim = date(ano, mes, monthrange(ano, mes)[1])
        query = query.filter(LPSessao.data >= inicio, LPSessao.data <= fim)
    else:
        inicio = date(ano, 1, 1)
        fim = date(ano, 12, 31)
        query = query.filter(LPSessao.data >= inicio, LPSessao.data <= fim)

    if turno:
        query = query.filter(func.lower(LPSessao.turno) == turno.lower())
    if area:
        query = query.filter(func.lower(LPSessao.area) == area.lower())
    if status:
        query = query.filter(LPSessao.status == status)

    sessoes = query.order_by(LPSessao.data.asc(), LPSessao.hora_inicio.asc(), LPSessao.id.asc()).all()
    ativas = [s for s in sessoes if s.status != "Cancelada"]
    capacidade_total = sum(s.capacidade or 0 for s in ativas)
    inscritos_total = sum(s.inscritos for s in ativas)
    vagas_total = sum(s.vagas for s in ativas)

    # Resumo mensal (para visao anual de Onboarding / Treinamento)
    resumo_anual = []
    if not mes:
        por_mes = {m: {"mes": m, "sessoes": 0, "capacidade": 0, "inscritos": 0, "vagas": 0} for m in range(1, 13)}
        for s in ativas:
            bucket = por_mes[s.data.month]
            bucket["sessoes"] += 1
            bucket["capacidade"] += s.capacidade or 0
            bucket["inscritos"] += s.inscritos
            bucket["vagas"] += s.vagas
        resumo_anual = list(por_mes.values())

    return jsonify({
        "ano": ano,
        "mes": mes,
        "resumo": {
            "total_sessoes": len(ativas),
            "capacidade_total": capacidade_total,
            "inscritos_total": inscritos_total,
            "vagas_disponiveis": vagas_total,
            "ocupacao_pct": round((inscritos_total / capacidade_total) * 100, 1) if capacidade_total else 0.0,
        },
        "resumo_anual": resumo_anual,
        "sessoes": [s.to_dict(com_participantes=True) for s in sessoes],
    })


@learning_bp.route("/api/sessoes", methods=["POST"])
@login_required
def criar_sessao():
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para criar sessoes."}), 403
    data = request.get_json() or {}
    tipo = (data.get("tipo") or "ONBOARDING").strip().upper()
    if tipo not in SESSAO_TIPOS:
        return jsonify({"erro": "Tipo de sessao invalido."}), 400
    titulo = (data.get("titulo") or "").strip()
    dt = _parse_date(data.get("data"))
    if not titulo or not dt:
        return jsonify({"erro": "Titulo e data sao obrigatorios."}), 400

    capacidade = _parse_int(data.get("capacidade"), 10)
    if capacidade is None or capacidade < 1:
        return jsonify({"erro": "Capacidade deve ser maior que zero."}), 400

    treinamento_id = _parse_int(data.get("treinamento_id"))
    treinamento = db.session.get(LPTreinamento, treinamento_id) if treinamento_id else None
    processo = (data.get("processo") or (treinamento.processo if treinamento else "") or "").strip() or None
    status = (data.get("status") or "Planejada").strip()
    if status not in SESSAO_STATUS:
        status = "Planejada"

    sessao = LPSessao(
        tipo=tipo,
        titulo=titulo,
        treinamento_id=treinamento.id if treinamento else None,
        processo=processo,
        data=dt,
        hora_inicio=(data.get("hora_inicio") or "").strip() or None,
        hora_fim=(data.get("hora_fim") or "").strip() or None,
        turno=(data.get("turno") or "").strip() or None,
        area=(data.get("area") or "").strip() or None,
        local=(data.get("local") or "").strip() or None,
        instrutor=(data.get("instrutor") or "").strip() or None,
        capacidade=capacidade,
        status=status,
        ticket_id=_parse_int(data.get("ticket_id")),
        observacao=(data.get("observacao") or "").strip() or None,
        criado_por=getattr(current_user, "login", None),
    )
    db.session.add(sessao)
    db.session.flush()

    if sessao.ticket_id:
        acomp = LPTicketAcompanhamento.query.filter_by(ticket_id=sessao.ticket_id).first()
        if not acomp:
            acomp = LPTicketAcompanhamento(ticket_id=sessao.ticket_id, categoria="Onboarding" if tipo == "ONBOARDING" else "Treinamento")
            db.session.add(acomp)
        acomp.status = "Agendado"
        acomp.sessao_id = sessao.id
        acomp.atualizado_por = getattr(current_user, "login", None)

    db.session.commit()
    return jsonify({"item": sessao.to_dict(com_participantes=True)}), 201


@learning_bp.route("/api/sessoes/<int:sessao_id>", methods=["PUT"])
@login_required
def atualizar_sessao(sessao_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para editar sessoes."}), 403
    sessao = db.session.get(LPSessao, sessao_id)
    if not sessao:
        return jsonify({"erro": "Sessao nao encontrada."}), 404
    data = request.get_json() or {}

    if "titulo" in data and (data.get("titulo") or "").strip():
        sessao.titulo = data["titulo"].strip()
    if "data" in data:
        dt = _parse_date(data.get("data"))
        if not dt:
            return jsonify({"erro": "Data invalida."}), 400
        sessao.data = dt
    if "capacidade" in data:
        cap = _parse_int(data.get("capacidade"))
        if cap is None or cap < 1:
            return jsonify({"erro": "Capacidade invalida."}), 400
        sessao.capacidade = cap
    if "status" in data and data["status"] in SESSAO_STATUS:
        sessao.status = data["status"]
    if "treinamento_id" in data:
        tid = _parse_int(data.get("treinamento_id"))
        sessao.treinamento_id = tid if (tid and db.session.get(LPTreinamento, tid)) else None
    for campo in ("processo", "hora_inicio", "hora_fim", "turno", "area", "local", "instrutor", "observacao"):
        if campo in data:
            setattr(sessao, campo, (data.get(campo) or "").strip() or None)

    db.session.commit()
    return jsonify({"item": sessao.to_dict(com_participantes=True)})


@learning_bp.route("/api/sessoes/<int:sessao_id>", methods=["DELETE"])
@login_required
def excluir_sessao(sessao_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para excluir sessoes."}), 403
    sessao = db.session.get(LPSessao, sessao_id)
    if not sessao:
        return jsonify({"erro": "Sessao nao encontrada."}), 404
    db.session.delete(sessao)
    db.session.commit()
    return jsonify({"mensagem": "Sessao removida."})


@learning_bp.route("/api/sessoes/<int:sessao_id>/participantes", methods=["POST"])
@login_required
def inscrever_participante(sessao_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para inscrever participantes."}), 403
    sessao = db.session.get(LPSessao, sessao_id)
    if not sessao:
        return jsonify({"erro": "Sessao nao encontrada."}), 404
    data = request.get_json() or {}
    login_val = (data.get("login") or "").strip().lower()
    if not login_val:
        return jsonify({"erro": "Login do associado e obrigatorio."}), 400

    colab = HCGig2.query.filter(func.lower(HCGig2.login) == login_val).first()
    nome = (data.get("nome") or (colab.nome_completo if colab else "") or login_val).strip()

    validacao = validar_inscricao(sessao, login_val, existe_no_hc=bool(colab))
    if not validacao["ok"]:
        return jsonify({"erro": " ".join(validacao["bloqueios"]), "validacao": validacao}), 400

    participante = LPParticipante(sessao_id=sessao.id, login=login_val, nome=nome, presenca="Pendente")
    db.session.add(participante)
    db.session.commit()
    return jsonify({
        "item": sessao.to_dict(com_participantes=True),
        "validacao": validacao,
    }), 201


@learning_bp.route("/api/sessoes/<int:sessao_id>/participantes/<int:part_id>", methods=["PUT", "DELETE"])
@login_required
def gerenciar_participante(sessao_id, part_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao."}), 403
    part = LPParticipante.query.filter_by(id=part_id, sessao_id=sessao_id).first()
    if not part:
        return jsonify({"erro": "Participante nao encontrado."}), 404
    sessao = part.sessao

    if request.method == "DELETE":
        db.session.delete(part)
        db.session.commit()
        return jsonify({"item": sessao.to_dict(com_participantes=True)})

    data = request.get_json() or {}
    presenca = (data.get("presenca") or "").strip()
    if presenca not in PRESENCAS:
        return jsonify({"erro": "Presenca invalida."}), 400
    part.presenca = presenca
    db.session.commit()
    return jsonify({"item": sessao.to_dict(com_participantes=True)})


@learning_bp.route("/api/sessoes/<int:sessao_id>/concluir", methods=["POST"])
@login_required
def concluir_sessao(sessao_id):
    """Marca a sessao como Realizada e gera conclusoes para os participantes presentes."""
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para concluir sessoes."}), 403
    sessao = db.session.get(LPSessao, sessao_id)
    if not sessao:
        return jsonify({"erro": "Sessao nao encontrada."}), 404

    sessao.status = "Realizada"
    criadas = 0
    if sessao.treinamento_id:
        for part in sessao.participantes:
            if part.presenca != "Presente":
                continue
            ja_existe = LPConclusao.query.filter_by(
                sessao_id=sessao.id, login=part.login, treinamento_id=sessao.treinamento_id
            ).first()
            if ja_existe:
                continue
            db.session.add(LPConclusao(
                login=part.login,
                nome=part.nome,
                treinamento_id=sessao.treinamento_id,
                data_conclusao=sessao.data,
                resultado="Aprovado",
                instrutor=sessao.instrutor,
                sessao_id=sessao.id,
                origem="Sessão",
                registrado_por=getattr(current_user, "login", None),
            ))
            criadas += 1

    if sessao.ticket_id:
        acomp = LPTicketAcompanhamento.query.filter_by(ticket_id=sessao.ticket_id).first()
        if acomp:
            acomp.status = "Concluído"
            acomp.atualizado_por = getattr(current_user, "login", None)

    db.session.commit()
    return jsonify({
        "item": sessao.to_dict(com_participantes=True),
        "conclusoes_geradas": criadas,
    })


# ── API: LC Ramp Up ──────────────────────────────────────────────────

def _mapa_lc_atual():
    """Mapa {(login_lower, processo_lower): LCAtual} + lista enriquecida com HCGig2."""
    hc_por_login = {
        (c.login or "").strip().lower(): c
        for c in HCGig2.query.all()
        if c.login
    }
    registros = LCAtual.query.order_by(LCAtual.login.asc(), LCAtual.process_name.asc()).all()
    mapa = {}
    lista = []
    for r in registros:
        lk = (r.login or "").strip().lower()
        pk = (r.process_name or "").strip().lower()
        mapa[(lk, pk)] = r
        colab = hc_por_login.get(lk)
        lista.append({
            "id": r.id,
            "login": lk,
            "nome": colab.nome_completo if colab else lk,
            "area": (colab.area if colab else "") or "",
            "turno": (colab.turno if colab else "") or "",
            "status_hc": (colab.status if colab else "") or "",
            "process_name": r.process_name or "",
            "lc_level": r.lc_level or lc_por_horas(r.horas_processo or 0),
            "horas_processo": round(r.horas_processo, 1) if r.horas_processo is not None else 0.0,
            "rate_na_lc": r.rate_na_lc or "",
            "week": r.week or "",
        })
    return mapa, lista


@learning_bp.route("/api/rampup", methods=["GET"])
@login_required
def listar_rampup():
    q = (request.args.get("q") or "").strip().lower()
    processo_f = (request.args.get("processo") or "").strip().lower()
    nivel_f = (request.args.get("lc_level") or "").strip().upper()
    area_f = (request.args.get("area") or "").strip().lower()
    status_f = (request.args.get("status") or "").strip()

    mapa_lc, lista_lc = _mapa_lc_atual()

    # Filtrar curvas atuais
    curvas_filtradas = []
    for item in lista_lc:
        if q and q not in item["login"] and q not in item["nome"].lower() and q not in item["process_name"].lower():
            continue
        if processo_f and item["process_name"].lower() != processo_f:
            continue
        if nivel_f and item["lc_level"].upper() != nivel_f:
            continue
        if area_f and item["area"].lower() != area_f:
            continue
        curvas_filtradas.append(item)

    # Distribuicao por nivel LC
    dist = {nivel: 0 for nivel in LC_NIVEIS}
    for item in curvas_filtradas:
        nv = normalizar_nivel(item["lc_level"]) or "LC1"
        dist[nv] = dist.get(nv, 0) + 1

    # Planos de Ramp Up
    planos_query = LPRampupPlano.query
    if status_f:
        planos_query = planos_query.filter(LPRampupPlano.status == status_f)
    planos = planos_query.order_by(LPRampupPlano.updated_at.desc(), LPRampupPlano.id.desc()).all()

    hoje = date.today()
    planos_out = []
    em_atraso = 0
    for p in planos:
        lc_reg = mapa_lc.get(((p.login or "").strip().lower(), (p.processo or "").strip().lower()))
        horas_atual = lc_reg.horas_processo if (lc_reg and lc_reg.horas_processo is not None) else p.horas_inicio
        d = p.to_dict(horas_atual=horas_atual, hoje=hoje)
        if q and q not in d["login"] and q not in d["nome"].lower() and q not in d["processo"].lower():
            continue
        if processo_f and d["processo"].lower() != processo_f:
            continue
        if d["status"] == "Ativo" and d["projecao"]["ritmo"] == "atrasado":
            em_atraso += 1
        planos_out.append(d)

    processos_disp = sorted({i["process_name"] for i in lista_lc if i["process_name"]})
    areas_disp = sorted({i["area"] for i in lista_lc if i["area"]})

    return jsonify({
        "resumo": {
            "total_curvas": len(curvas_filtradas),
            "em_rampup_inicial": sum(dist.get(n, 0) for n in ("LC1", "LC2", "LC3")),
            "planos_ativos": sum(1 for p in planos_out if p["status"] == "Ativo"),
            "planos_atrasados": em_atraso,
        },
        "distribuicao_lc": [{"nivel": n, "quantidade": dist.get(n, 0)} for n in LC_NIVEIS],
        "filtros": {"processos": processos_disp, "areas": areas_disp, "niveis": list(LC_NIVEIS)},
        "planos": planos_out,
        "curvas": curvas_filtradas[:250],
    })


@learning_bp.route("/api/rampup/planos", methods=["POST"])
@login_required
def criar_plano_rampup():
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para criar planos de ramp up."}), 403
    data = request.get_json() or {}
    login_val = (data.get("login") or "").strip().lower()
    processo = (data.get("processo") or "").strip()
    nivel_alvo = normalizar_nivel(data.get("nivel_alvo"))
    horas_semana = _parse_float(data.get("horas_semana"))
    data_inicio = _parse_date(data.get("data_inicio")) or date.today()

    if not login_val or not processo or not nivel_alvo:
        return jsonify({"erro": "Login, processo e nivel alvo sao obrigatorios."}), 400
    if not horas_semana or horas_semana <= 0:
        return jsonify({"erro": "Horas por semana deve ser maior que zero."}), 400

    colab = HCGig2.query.filter(func.lower(HCGig2.login) == login_val).first()
    lc_reg = (
        LCAtual.query
        .filter(func.lower(LCAtual.login) == login_val)
        .filter(func.lower(LCAtual.process_name) == processo.lower())
        .first()
    )
    horas_inicio = _parse_float(data.get("horas_inicio"))
    if horas_inicio is None:
        horas_inicio = float(lc_reg.horas_processo or 0) if lc_reg else 0.0

    nome = (data.get("nome") or (colab.nome_completo if colab else "") or login_val).strip()
    plano = LPRampupPlano(
        login=login_val,
        nome=nome,
        processo=processo,
        horas_inicio=horas_inicio,
        nivel_inicio=lc_por_horas(horas_inicio),
        nivel_alvo=nivel_alvo,
        horas_semana=horas_semana,
        data_inicio=data_inicio,
        data_alvo=_parse_date(data.get("data_alvo")),
        ajuste_motivo=(data.get("ajuste_motivo") or "").strip() or None,
        status="Ativo",
        ticket_id=_parse_int(data.get("ticket_id")),
        criado_por=getattr(current_user, "login", None),
    )
    db.session.add(plano)
    db.session.flush()

    if plano.ticket_id:
        acomp = LPTicketAcompanhamento.query.filter_by(ticket_id=plano.ticket_id).first()
        if not acomp:
            acomp = LPTicketAcompanhamento(ticket_id=plano.ticket_id, categoria="Ramp up")
            db.session.add(acomp)
        acomp.status = "Em planejamento"
        acomp.rampup_id = plano.id
        acomp.atualizado_por = getattr(current_user, "login", None)

    db.session.commit()
    return jsonify({"item": plano.to_dict(horas_atual=horas_inicio)}), 201


@learning_bp.route("/api/rampup/planos/<int:plano_id>", methods=["PUT", "DELETE"])
@login_required
def atualizar_plano_rampup(plano_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para alterar planos."}), 403
    plano = db.session.get(LPRampupPlano, plano_id)
    if not plano:
        return jsonify({"erro": "Plano nao encontrado."}), 404

    if request.method == "DELETE":
        db.session.delete(plano)
        db.session.commit()
        return jsonify({"mensagem": "Plano removido."})

    data = request.get_json() or {}
    ajustou = False

    if "nivel_alvo" in data:
        nv = normalizar_nivel(data.get("nivel_alvo"))
        if not nv:
            return jsonify({"erro": "Nivel alvo invalido."}), 400
        if nv != plano.nivel_alvo:
            plano.nivel_alvo = nv
            ajustou = True
    if "horas_semana" in data:
        hs = _parse_float(data.get("horas_semana"))
        if not hs or hs <= 0:
            return jsonify({"erro": "Horas por semana deve ser maior que zero."}), 400
        if hs != plano.horas_semana:
            plano.horas_semana = hs
            ajustou = True
    if "data_alvo" in data:
        nova_dt = _parse_date(data.get("data_alvo"))
        if nova_dt != plano.data_alvo:
            plano.data_alvo = nova_dt
            ajustou = True
    if "ajuste_motivo" in data:
        plano.ajuste_motivo = (data.get("ajuste_motivo") or "").strip() or None
    if "status" in data and data["status"] in RAMPUP_STATUS:
        plano.status = data["status"]
    if ajustou:
        plano.ajustes = (plano.ajustes or 0) + 1

    db.session.commit()
    lc_reg = (
        LCAtual.query
        .filter(func.lower(LCAtual.login) == (plano.login or "").lower())
        .filter(func.lower(LCAtual.process_name) == (plano.processo or "").lower())
        .first()
    )
    horas_atual = lc_reg.horas_processo if (lc_reg and lc_reg.horas_processo is not None) else plano.horas_inicio
    return jsonify({"item": plano.to_dict(horas_atual=horas_atual)})


# ── API: Learning Tickets (Maestro) ──────────────────────────────────

@learning_bp.route("/api/tickets", methods=["GET"])
@login_required
def listar_tickets_learning():
    categoria_f = (request.args.get("categoria") or "").strip()
    status_f = (request.args.get("status") or "").strip()
    q = (request.args.get("q") or "").strip().lower()
    incluir_outros = (request.args.get("todos") or "").strip().lower() in ("1", "true", "sim")

    tickets = _carregar_tickets_maestro()
    acomp_map = {a.ticket_id: a for a in LPTicketAcompanhamento.query.all()}

    itens = []
    por_cat = {"Onboarding": 0, "Treinamento": 0, "Ramp up": 0, "Outro": 0}
    por_status = {s: 0 for s in TICKET_STATUS}

    for t in tickets:
        tid = t.id or t.premise_id
        acomp = acomp_map.get(tid)
        categoria = (acomp.categoria if acomp and acomp.categoria else None) or _classificar_ticket_learning(t)
        if not incluir_outros and categoria == "Outro" and not categoria_f:
            continue

        status_lp = acomp.status if acomp else "Novo"
        por_cat[categoria] = por_cat.get(categoria, 0) + 1
        por_status[status_lp] = por_status.get(status_lp, 0) + 1

        if categoria_f and categoria.lower() != categoria_f.lower():
            continue
        if status_f and status_lp.lower() != status_f.lower():
            continue

        base = t.to_dict()
        texto_busca = " ".join(
            str(base.get(k) or "")
            for k in ("premise_id", "ticket_id", "tipo_label", "sector_key", "process_name", "colaborador", "colaborador_login", "nota", "owner_nome")
        ).lower()
        if q and q not in texto_busca:
            continue

        base["learning_ticket_id"] = tid
        base["learning_categoria"] = categoria
        base["learning_status"] = status_lp
        base["learning_sessao_id"] = acomp.sessao_id if acomp else None
        base["learning_rampup_id"] = acomp.rampup_id if acomp else None
        base["learning_responsavel"] = (acomp.responsavel_login if acomp else "") or ""
        base["learning_observacao"] = (acomp.observacao if acomp else "") or ""
        itens.append(base)

    return jsonify({
        "resumo": {
            "total": len(itens),
            "onboarding": por_cat.get("Onboarding", 0),
            "treinamento": por_cat.get("Treinamento", 0),
            "rampup": por_cat.get("Ramp up", 0),
            "novos": por_status.get("Novo", 0),
            "em_planejamento": por_status.get("Em planejamento", 0),
            "agendados": por_status.get("Agendado", 0),
            "concluidos": por_status.get("Concluído", 0),
        },
        "tickets": itens,
    })


@learning_bp.route("/api/tickets/<int:ticket_id>/acompanhamento", methods=["PUT"])
@login_required
def atualizar_ticket_learning(ticket_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para atualizar tickets."}), 403
    data = request.get_json() or {}
    acomp = LPTicketAcompanhamento.query.filter_by(ticket_id=ticket_id).first()
    if not acomp:
        acomp = LPTicketAcompanhamento(ticket_id=ticket_id)
        db.session.add(acomp)

    if "status" in data and data["status"] in TICKET_STATUS:
        acomp.status = data["status"]
    if "categoria" in data and data["categoria"] in ("Onboarding", "Treinamento", "Ramp up", "Outro"):
        acomp.categoria = data["categoria"]
    if "responsavel_login" in data:
        acomp.responsavel_login = (data.get("responsavel_login") or "").strip().lower() or None
    if "observacao" in data:
        acomp.observacao = (data.get("observacao") or "").strip() or None
    if "sessao_id" in data:
        acomp.sessao_id = _parse_int(data.get("sessao_id"))
    if "rampup_id" in data:
        acomp.rampup_id = _parse_int(data.get("rampup_id"))

    acomp.atualizado_por = getattr(current_user, "login", None)
    db.session.commit()
    return jsonify({"item": acomp.to_dict()})


# ── API: Learning Creation (Catalogo, Massa, Conclusoes, Validador) ──

@learning_bp.route("/api/treinamentos", methods=["GET"])
@login_required
def listar_treinamentos():
    q = (request.args.get("q") or "").strip().lower()
    processo = (request.args.get("processo") or "").strip().lower()
    somente_ativos = (request.args.get("ativos") or "").strip().lower() in ("1", "true", "sim")

    query = LPTreinamento.query
    if somente_ativos:
        query = query.filter(LPTreinamento.ativo.is_(True))
    itens = query.order_by(LPTreinamento.processo.asc().nullslast(), LPTreinamento.nome.asc()).all()
    out = []
    for t in itens:
        d = t.to_dict()
        if q and q not in d["nome"].lower() and q not in d["codigo"].lower() and q not in d["processo"].lower():
            continue
        if processo and d["processo"].lower() != processo:
            continue
        out.append(d)
    return jsonify({"treinamentos": out, "total": len(out)})


@learning_bp.route("/api/treinamentos", methods=["POST"])
@login_required
def criar_treinamento():
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para criar treinamentos."}), 403
    data = request.get_json() or {}
    nome = (data.get("nome") or "").strip()
    if not nome:
        return jsonify({"erro": "Nome do treinamento e obrigatorio."}), 400

    categoria = (data.get("categoria") or "Processo").strip()
    if categoria not in CATEGORIAS_TREINAMENTO:
        categoria = "Processo"
    modalidade = (data.get("modalidade") or "Presencial").strip()
    if modalidade not in MODALIDADES:
        modalidade = "Presencial"

    item = LPTreinamento(
        codigo=(data.get("codigo") or "").strip().upper() or None,
        nome=nome,
        processo=(data.get("processo") or "").strip() or None,
        categoria=categoria,
        modalidade=modalidade,
        carga_horas=_parse_float(data.get("carga_horas")),
        validade_dias=_parse_int(data.get("validade_dias")),
        capacidade_padrao=_parse_int(data.get("capacidade_padrao"), 10),
        descricao=(data.get("descricao") or "").strip() or None,
        ativo=bool(data.get("ativo", True)),
        criado_por=getattr(current_user, "login", None),
    )
    db.session.add(item)
    db.session.commit()
    return jsonify({"item": item.to_dict()}), 201


@learning_bp.route("/api/treinamentos/<int:treinamento_id>", methods=["PUT", "DELETE"])
@login_required
def atualizar_treinamento(treinamento_id):
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao."}), 403
    item = db.session.get(LPTreinamento, treinamento_id)
    if not item:
        return jsonify({"erro": "Treinamento nao encontrado."}), 404

    if request.method == "DELETE":
        em_uso = LPRequisitoProcesso.query.filter_by(treinamento_id=item.id).first()
        if em_uso:
            item.ativo = False
            db.session.commit()
            return jsonify({"mensagem": "Treinamento desativado por estar vinculado a requisitos de processo."})
        db.session.delete(item)
        db.session.commit()
        return jsonify({"mensagem": "Treinamento removido."})

    data = request.get_json() or {}
    if "nome" in data and (data.get("nome") or "").strip():
        item.nome = data["nome"].strip()
    if "codigo" in data:
        item.codigo = (data.get("codigo") or "").strip().upper() or None
    if "processo" in data:
        item.processo = (data.get("processo") or "").strip() or None
    if "categoria" in data and data["categoria"] in CATEGORIAS_TREINAMENTO:
        item.categoria = data["categoria"]
    if "modalidade" in data and data["modalidade"] in MODALIDADES:
        item.modalidade = data["modalidade"]
    if "carga_horas" in data:
        item.carga_horas = _parse_float(data.get("carga_horas"))
    if "validade_dias" in data:
        item.validade_dias = _parse_int(data.get("validade_dias"))
    if "capacidade_padrao" in data:
        item.capacidade_padrao = _parse_int(data.get("capacidade_padrao"))
    if "descricao" in data:
        item.descricao = (data.get("descricao") or "").strip() or None
    if "ativo" in data:
        item.ativo = bool(data["ativo"])

    db.session.commit()
    return jsonify({"item": item.to_dict()})


@learning_bp.route("/api/treinamentos/modelo", methods=["GET"])
@login_required
def baixar_modelo_treinamentos():
    tipo = (request.args.get("tipo") or "catalogo").strip().lower()
    wb = openpyxl.Workbook()
    ws = wb.active
    if tipo == "conclusoes":
        ws.title = "Conclusoes"
        ws.append(["login", "treinamento", "data_conclusao", "resultado", "nota", "instrutor"])
        ws.append(["jhonatan.s", "Each Receive Day 1", date.today().strftime("%Y-%m-%d"), "Aprovado", 95, "Instrutor Learning"])
        nome_arq = "modelo_conclusoes_learning.xlsx"
    else:
        ws.title = "Treinamentos"
        ws.append(["codigo", "nome", "processo", "categoria", "modalidade", "carga_horas", "validade_dias", "capacidade_padrao", "descricao"])
        ws.append(["ER-D1", "Each Receive Day 1", "Each Receive", "Processo", "Presencial", 4, 180, 12, "Teoria e fluxo de recebimento"])
        ws.append(["ER-D2", "Each Receive Day 2", "Each Receive", "Processo", "On the job", 6, 180, 10, "Pratica supervisionada na estacao"])
        nome_arq = "modelo_treinamentos_learning.xlsx"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=nome_arq,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@learning_bp.route("/api/treinamentos/importar", methods=["POST"])
@login_required
def importar_treinamentos_massa():
    """Cadastro em massa de treinamentos via Excel/CSV (e opcionalmente cria requisitos de processo)."""
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para importar treinamentos."}), 403
    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie um arquivo .xlsx ou .csv."}), 400

    try:
        df = _read_upload_df(arquivo)
    except Exception as e:
        return jsonify({"erro": str(e)}), 400

    col_nome = _col_match(df, "nome", "treinamento", "titulo")
    if not col_nome:
        return jsonify({"erro": "Coluna 'nome' (ou 'treinamento') nao encontrada na planilha."}), 400

    col_codigo = _col_match(df, "codigo", "code")
    col_processo = _col_match(df, "processo", "process")
    col_categoria = _col_match(df, "categoria")
    col_modalidade = _col_match(df, "modalidade")
    col_carga = _col_match(df, "carga_horas", "carga", "horas")
    col_validade = _col_match(df, "validade_dias", "validade")
    col_cap = _col_match(df, "capacidade_padrao", "capacidade")
    col_desc = _col_match(df, "descricao", "observacao")

    existentes_cod = {t.codigo.upper(): t for t in LPTreinamento.query.all() if t.codigo}
    existentes_nome = {t.nome.strip().lower(): t for t in LPTreinamento.query.all()}

    criados = 0
    atualizados = 0
    ignorados = 0

    for _, row in df.iterrows():
        nome = _clean_cell(row.get(col_nome))
        if not nome:
            ignorados += 1
            continue
        codigo = _clean_cell(row.get(col_codigo)).upper() if col_codigo else ""
        processo = _clean_cell(row.get(col_processo)) if col_processo else ""
        categoria = _clean_cell(row.get(col_categoria)) if col_categoria else "Processo"
        if categoria not in CATEGORIAS_TREINAMENTO:
            categoria = "Processo"
        modalidade = _clean_cell(row.get(col_modalidade)) if col_modalidade else "Presencial"
        if modalidade not in MODALIDADES:
            modalidade = "Presencial"
        carga = _parse_float(_clean_cell(row.get(col_carga))) if col_carga else None
        validade = _parse_int(_clean_cell(row.get(col_validade))) if col_validade else None
        cap = _parse_int(_clean_cell(row.get(col_cap)), 10) if col_cap else 10
        desc = _clean_cell(row.get(col_desc)) if col_desc else ""

        alvo = (existentes_cod.get(codigo) if codigo else None) or existentes_nome.get(nome.lower())
        if alvo:
            alvo.nome = nome
            if codigo:
                alvo.codigo = codigo
            if processo:
                alvo.processo = processo
            alvo.categoria = categoria
            alvo.modalidade = modalidade
            if carga is not None:
                alvo.carga_horas = carga
            if validade is not None:
                alvo.validade_dias = validade
            if cap:
                alvo.capacidade_padrao = cap
            if desc:
                alvo.descricao = desc
            alvo.ativo = True
            atualizados += 1
        else:
            novo = LPTreinamento(
                codigo=codigo or None,
                nome=nome,
                processo=processo or None,
                categoria=categoria,
                modalidade=modalidade,
                carga_horas=carga,
                validade_dias=validade,
                capacidade_padrao=cap or 10,
                descricao=desc or None,
                ativo=True,
                criado_por=getattr(current_user, "login", None),
            )
            db.session.add(novo)
            if codigo:
                existentes_cod[codigo] = novo
            existentes_nome[nome.lower()] = novo
            criados += 1

    db.session.commit()
    return jsonify({
        "mensagem": f"Importacao concluida: {criados} criado(s), {atualizados} atualizado(s).",
        "criados": criados,
        "atualizados": atualizados,
        "ignorados": ignorados,
    })


@learning_bp.route("/api/conclusoes", methods=["GET", "POST"])
@login_required
def gerenciar_conclusoes():
    if request.method == "GET":
        login_f = (request.args.get("login") or "").strip().lower()
        query = LPConclusao.query
        if login_f:
            query = query.filter(func.lower(LPConclusao.login) == login_f)
        itens = query.order_by(LPConclusao.data_conclusao.desc(), LPConclusao.id.desc()).limit(150).all()
        return jsonify({"conclusoes": [c.to_dict() for c in itens]})

    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para registrar conclusoes."}), 403
    data = request.get_json() or {}
    login_val = (data.get("login") or "").strip().lower()
    tid = _parse_int(data.get("treinamento_id"))
    dt = _parse_date(data.get("data_conclusao")) or date.today()
    resultado = (data.get("resultado") or "Aprovado").strip()
    if resultado not in RESULTADOS:
        resultado = "Aprovado"

    if not login_val or not tid:
        return jsonify({"erro": "Login e treinamento sao obrigatorios."}), 400
    trein = db.session.get(LPTreinamento, tid)
    if not trein:
        return jsonify({"erro": "Treinamento nao encontrado."}), 404

    colab = HCGig2.query.filter(func.lower(HCGig2.login) == login_val).first()
    conclusao = LPConclusao(
        login=login_val,
        nome=(data.get("nome") or (colab.nome_completo if colab else "") or login_val).strip(),
        treinamento_id=trein.id,
        data_conclusao=dt,
        resultado=resultado,
        nota=_parse_float(data.get("nota")),
        instrutor=(data.get("instrutor") or "").strip() or None,
        origem="Manual",
        registrado_por=getattr(current_user, "login", None),
    )
    db.session.add(conclusao)
    db.session.commit()
    return jsonify({"item": conclusao.to_dict()}), 201


@learning_bp.route("/api/conclusoes/importar", methods=["POST"])
@login_required
def importar_conclusoes_massa():
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para importar conclusoes."}), 403
    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie um arquivo .xlsx ou .csv."}), 400
    try:
        df = _read_upload_df(arquivo)
    except Exception as e:
        return jsonify({"erro": str(e)}), 400

    col_login = _col_match(df, "login")
    col_trein = _col_match(df, "treinamento", "codigo", "curso")
    if not col_login or not col_trein:
        return jsonify({"erro": "Planilha precisa das colunas 'login' e 'treinamento' (ou 'codigo')."}), 400

    col_data = _col_match(df, "data_conclusao", "data")
    col_res = _col_match(df, "resultado")
    col_nota = _col_match(df, "nota")
    col_inst = _col_match(df, "instrutor")

    por_cod = {t.codigo.upper(): t for t in LPTreinamento.query.all() if t.codigo}
    por_nome = {t.nome.strip().lower(): t for t in LPTreinamento.query.all()}
    hc_map = {(c.login or "").strip().lower(): c.nome_completo for c in HCGig2.query.all() if c.login}

    criadas = 0
    erros = []
    for idx, row in df.iterrows():
        login_val = _clean_cell(row.get(col_login)).lower()
        ref = _clean_cell(row.get(col_trein))
        if not login_val or not ref:
            continue
        trein = por_cod.get(ref.upper()) or por_nome.get(ref.lower())
        if not trein:
            erros.append(f"Linha {idx + 2}: treinamento '{ref}' nao encontrado.")
            continue
        dt = _parse_date(_clean_cell(row.get(col_data))) if col_data else None
        dt = dt or date.today()
        res = _clean_cell(row.get(col_res)) if col_res else "Aprovado"
        if res not in RESULTADOS:
            res = "Aprovado"
        db.session.add(LPConclusao(
            login=login_val,
            nome=hc_map.get(login_val, login_val),
            treinamento_id=trein.id,
            data_conclusao=dt,
            resultado=res,
            nota=_parse_float(_clean_cell(row.get(col_nota))) if col_nota else None,
            instrutor=_clean_cell(row.get(col_inst)) if col_inst else None,
            origem="Planilha",
            registrado_por=getattr(current_user, "login", None),
        ))
        criadas += 1

    db.session.commit()
    return jsonify({
        "mensagem": f"{criadas} conclusao(oes) registrada(s).",
        "criadas": criadas,
        "erros": erros[:20],
    })


# ── API: Requisitos de Processo & Validador de Aptidao ───────────────

@learning_bp.route("/api/requisitos", methods=["GET"])
@login_required
def listar_requisitos():
    reqs = LPRequisitoProcesso.query.order_by(
        LPRequisitoProcesso.processo.asc(),
        LPRequisitoProcesso.ordem.asc(),
        LPRequisitoProcesso.id.asc(),
    ).all()
    agrupado = {}
    for r in reqs:
        agrupado.setdefault(r.processo, []).append(r.to_dict())
    processos = [
        {"processo": proc, "requisitos": lista}
        for proc, lista in sorted(agrupado.items(), key=lambda x: x[0].lower())
    ]
    return jsonify({"processos": processos})


@learning_bp.route("/api/requisitos", methods=["POST"])
@login_required
def salvar_requisitos_processo():
    """Substitui a trilha de requisitos de um processo (ex.: Each Receive = Day 1 + Day 2)."""
    if not _pode_editar_learning():
        return jsonify({"erro": "Sem permissao para configurar requisitos."}), 403
    data = request.get_json() or {}
    processo = (data.get("processo") or "").strip()
    itens = data.get("requisitos") or []
    if not processo:
        return jsonify({"erro": "Informe o nome do processo."}), 400

    LPRequisitoProcesso.query.filter(
        func.lower(LPRequisitoProcesso.processo) == processo.lower()
    ).delete(synchronize_session=False)

    vistos = set()
    novos = []
    for idx, item in enumerate(itens, start=1):
        tid = _parse_int(item.get("treinamento_id") if isinstance(item, dict) else item)
        if not tid or tid in vistos:
            continue
        if not db.session.get(LPTreinamento, tid):
            continue
        vistos.add(tid)
        ordem = _parse_int(item.get("ordem"), idx) if isinstance(item, dict) else idx
        intervalo = _parse_int(item.get("intervalo_min_dias"), 0) if isinstance(item, dict) else 0
        req = LPRequisitoProcesso(
            processo=processo,
            treinamento_id=tid,
            ordem=max(ordem or idx, 1),
            intervalo_min_dias=max(intervalo or 0, 0),
        )
        db.session.add(req)
        novos.append(req)

    db.session.commit()
    return jsonify({
        "processo": processo,
        "requisitos": [r.to_dict() for r in requisitos_do_processo(processo)],
    })


@learning_bp.route("/api/validador", methods=["GET"])
@login_required
def validar_aptidao_processo():
    """Valida quais AAs estao aptos em um processo (ou um login especifico)."""
    processo = (request.args.get("processo") or "").strip()
    login_f = (request.args.get("login") or "").strip().lower()
    area_f = (request.args.get("area") or "").strip().lower()
    turno_f = (request.args.get("turno") or "").strip().lower()
    somente = (request.args.get("situacao") or "").strip().lower()

    if not processo:
        return jsonify({"erro": "Selecione um processo para validar."}), 400

    reqs = requisitos_do_processo(processo)
    hoje = date.today()

    if login_f:
        colab = HCGig2.query.filter(func.lower(HCGig2.login) == login_f).first()
        conclusoes = conclusoes_por_login([login_f]).get(login_f, {})
        av = avaliar_aptidao(login_f, processo, hoje=hoje, requisitos=reqs, conclusoes=conclusoes)
        av["nome"] = colab.nome_completo if colab else login_f
        av["area"] = (colab.area if colab else "") or ""
        av["turno"] = (colab.turno if colab else "") or ""
        return jsonify({
            "processo": processo,
            "requisitos": [r.to_dict() for r in reqs],
            "resumo": {"total": 1, "aptos": 1 if av["apto"] else 0, "pendentes": 0 if av["apto"] else 1},
            "resultados": [av],
        })

    query = HCGig2.query.filter(HCGig2.login.isnot(None))
    if area_f:
        query = query.filter(func.lower(HCGig2.area) == area_f)
    if turno_f:
        query = query.filter(func.lower(HCGig2.turno) == turno_f)
    colaboradores = query.order_by(HCGig2.nome_completo.asc()).limit(300).all()

    logins = [(c.login or "").strip().lower() for c in colaboradores if c.login]
    mapa_conc = conclusoes_por_login(logins)

    resultados = []
    aptos = 0
    for c in colaboradores:
        lk = (c.login or "").strip().lower()
        if not lk:
            continue
        av = avaliar_aptidao(lk, processo, hoje=hoje, requisitos=reqs, conclusoes=mapa_conc.get(lk, {}))
        av["nome"] = c.nome_completo or lk
        av["area"] = c.area or ""
        av["turno"] = c.turno or ""
        if av["apto"]:
            aptos += 1
        if somente == "aptos" and not av["apto"]:
            continue
        if somente == "pendentes" and av["apto"]:
            continue
        resultados.append(av)

    total_avaliados = len(logins)
    return jsonify({
        "processo": processo,
        "requisitos": [r.to_dict() for r in reqs],
        "resumo": {
            "total": total_avaliados,
            "aptos": aptos,
            "pendentes": max(total_avaliados - aptos, 0),
        },
        "resultados": resultados,
    })
