"""Integração FCLM (userscript Tampermonkey) -> auditoria de presença no Tree.

POST /api/fclm/presenca            userscript envia o retrato (Bearer <chave da aplicação 'fclm-presenca'>)
GET  /api/hc/tree/auditoria-fclm   Tree lê o último retrato da FC atual cruzado com o HC

Só auditoria: nenhuma rota daqui altera status, presença ou setor do HC.
"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from sqlalchemy import select

from models import db, get_current_fc
from models.fclm_presenca import (
    elegivel_auditoria,
    FCLMDerrubado,
    FCLMPresencaSnapshot,
    FCLMVerificacaoTurno,
    auditar_presenca,
    indicadores_presenca,
    turno_mais_presente,
)
from models.hc_gig2 import HCGig2
from models.turno_config import HCTurnoConfig

TURNOS_OPERACIONAIS = ["BLUE DAY", "BLUE NIGHT", "RED DAY", "RED NIGHT"]
VERIFICACAO_VALIDA_HORAS = 14

fclm_bp = Blueprint("fclm", __name__)

SNAPSHOTS_GUARDADOS_POR_FC = 48
STATUS_FORA_DA_AUDITORIA = ("Desligado",)


MAX_PESSOAS_POR_ENVIO = 3000


def _aplicacao_fclm_autorizada():
    from routes.central import _resolver_chave_aplicacao

    chave, aplicacao = _resolver_chave_aplicacao()
    slug = current_app.config.get("FCLM_APP_SLUG", "fclm-presenca")
    if not aplicacao or not aplicacao.ativa or aplicacao.slug != slug:
        return None
    return chave


@fclm_bp.route("/api/fclm/presenca", methods=["POST", "OPTIONS"])
def receber_presenca_fclm():
    """Chave e' OPCIONAL por padrao (pedido do usuario: so' validar o FC).
    Risco aceito: qualquer um que conheca a URL pode mandar um retrato falso,
    mas isso so' afeta a auditoria do Tree - nada aqui muda o HC. Para voltar
    a exigir a chave da aplicacao 'fclm-presenca', defina FCLM_EXIGE_CHAVE=1."""
    if request.method == "OPTIONS":
        return ("", 204)
    chave = _aplicacao_fclm_autorizada() if request.headers.get("Authorization") else None
    if chave is None and current_app.config.get("FCLM_EXIGE_CHAVE"):
        return jsonify({"erro": "Chave inválida para a aplicação fclm-presenca."}), 401

    data = request.get_json(silent=True) or {}
    fc = str(data.get("fc") or "").strip().upper()
    if fc not in current_app.config["FC_DATABASES"]:
        return jsonify({"erro": f"FC desconhecida: {fc or '(vazia)'}."}), 400
    if len(data.get("pessoas") or []) > MAX_PESSOAS_POR_ENVIO:
        return jsonify({"erro": f"Envio grande demais (máximo {MAX_PESSOAS_POR_ENVIO} pessoas)."}), 413

    pessoas = []
    for p in data.get("pessoas") or []:
        if not isinstance(p, dict):
            continue
        nome = str(p.get("nome") or "").strip()
        if not nome:
            continue
        pessoas.append({
            "fclm_id": str(p.get("fclm_id") or "")[:30],
            "nome": nome[:150],
            "login": str(p.get("login") or "").strip()[:50],
            "gestor": str(p.get("gestor") or "")[:150],
            "setor": str(p.get("setor") or "")[:40],
            "processo": str(p.get("processo") or "")[:100],
            "funcao": str(p.get("funcao") or "")[:100],
            "uph": p.get("uph") if isinstance(p.get("uph"), (int, float)) else None,
            "horas": p.get("horas") if isinstance(p.get("horas"), (int, float)) else None,
        })

    snap = FCLMPresencaSnapshot(
        fc=fc,
        warehouse=str(data.get("warehouse") or "")[:20],
        janela=str(data.get("janela") or "")[:80],
        enviado_por=chave.nome if chave else "tampermonkey (sem chave)",
        total=len(pessoas),
        pessoas_json=json.dumps(pessoas, ensure_ascii=False),
    )
    db.session.add(snap)
    db.session.flush()

    # Guarda só os últimos retratos por FC: é auditoria do momento, não histórico.
    antigos = (
        FCLMPresencaSnapshot.query.filter_by(fc=fc)
        .order_by(FCLMPresencaSnapshot.coletado_em.desc(), FCLMPresencaSnapshot.id.desc())
        .offset(SNAPSHOTS_GUARDADOS_POR_FC)
        .all()
    )
    for velho in antigos:
        db.session.delete(velho)
    db.session.commit()
    return jsonify({"mensagem": f"{len(pessoas)} presença(s) recebida(s) para {fc}.", "total": len(pessoas)}), 201


def _idade_min(quando):
    return int((datetime.utcnow() - quando) / timedelta(minutes=1))


def _ultima_verificacao(fc, turno):
    """Última verificação por login desse turno, se ainda for do turno corrente
    (até VERIFICACAO_VALIDA_HORAS atrás)."""
    if not turno:
        return None
    limite = datetime.utcnow() - timedelta(hours=VERIFICACAO_VALIDA_HORAS)
    return (
        FCLMVerificacaoTurno.query.filter_by(fc=fc, turno=turno)
        .filter(FCLMVerificacaoTurno.coletado_em >= limite)
        .order_by(FCLMVerificacaoTurno.coletado_em.desc(), FCLMVerificacaoTurno.id.desc())
        .first()
    )


def _colaboradores_da_fc(fc):
    """HCGig2 da FC pedida pelo userscript, sem depender da FC da sessão do
    navegador (FCRoutingSession aceita bind explícito)."""
    return db.session.execute(
        select(HCGig2).where(~HCGig2.status.in_(STATUS_FORA_DA_AUDITORIA)),
        bind_arguments={"bind": db.engines[fc]},
    ).scalars().all()


def _acesso_api_fclm():
    """Quem pode usar as rotas da verificação do turno.

    Pedido do usuário: o login no HC não pode travar o script (no Firefox o
    cookie do HC não vai junto na chamada feita a partir do FCLM). Então:
      - sessão do HC com acesso ao Tree -> acesso completo ("sessao");
      - chave da aplicação 'fclm-presenca' -> completo ("chave");
      - sem nada -> aceito ("anonimo"), mas a lista do turno vai SEM nome,
        área e status (só id interno + login), que é o mínimo pro script.
    FCLM_EXIGE_CHAVE=1 fecha o acesso anônimo de novo.
    Devolve (modo, quem, resposta_de_erro)."""
    if current_user.is_authenticated:
        if getattr(current_user, "can_lc_tree", False):
            return "sessao", current_user.login, None
    chave = _aplicacao_fclm_autorizada() if request.headers.get("Authorization") else None
    if chave is not None:
        return "chave", chave.nome, None
    if current_app.config.get("FCLM_EXIGE_CHAVE"):
        return None, None, (jsonify({"erro": "Chave inválida para a aplicação fclm-presenca."}), 401)
    return "anonimo", "tampermonkey (sem login)", None


@fclm_bp.route("/api/fclm/turno-atual", methods=["GET"])
def turno_atual_para_fclm():
    """Lista de logins do turno corrente que o userscript vai consultar no FCLM.
    Sem sessão nem chave, vai só id interno + login (ver _acesso_api_fclm)."""
    modo, _quem, erro = _acesso_api_fclm()
    if erro:
        return erro
    fc = (request.args.get("fc") or "").strip().upper()
    if fc not in current_app.config["FC_DATABASES"] or fc not in db.engines:
        return jsonify({"erro": f"FC desconhecida: {fc or '(vazia)'}."}), 400

    colaboradores = _colaboradores_da_fc(fc)
    turno = (request.args.get("turno") or "").strip().upper()
    fonte = "escolhido no script"
    if turno not in TURNOS_OPERACIONAIS:
        turno, fonte = None, ""
        snap = (
            FCLMPresencaSnapshot.query.filter_by(fc=fc)
            .filter(FCLMPresencaSnapshot.coletado_em >= datetime.utcnow() - timedelta(minutes=90))
            .order_by(FCLMPresencaSnapshot.coletado_em.desc(), FCLMPresencaSnapshot.id.desc())
            .first()
        )
        if snap is not None:
            turno = turno_mais_presente(colaboradores, snap.pessoas())
            fonte = "turno com mais presentes no último retrato do FCLM"
    if not turno:
        return jsonify({
            "erro": "Não deu para descobrir o turno atual: escolha o turno no script (ou envie um retrato antes).",
            "turnos": TURNOS_OPERACIONAIS,
        }), 409

    # Só AA e PIT operacionais do turno exato (sem ADM) - mesmo total do LIST.
    lista = [
        {"hc_id": c.id, "login": (c.login or "").strip(), "nome": c.nome_completo, "area": c.area or "", "turno": c.turno or "", "status": c.status}
        for c in colaboradores
        if elegivel_auditoria(c, turno)
    ]
    com_login = [c for c in lista if c["login"]]
    sem_login = [c["nome"] for c in lista if not c["login"]]
    # Todos os demais logins do HC (outros cargos e OUTROS TURNOS): o script
    # consulta para validar por login - anota o ID do FCLM (casa o retrato) e
    # mostra quem de outro turno ainda está no FC (fim de turno x HE).
    # Não contam falta.
    ids_lista = {c["hc_id"] for c in lista}
    mapear = [
        # turno: o script conta os bipes do dia de quem é de OUTRO turno e está
        # no FC (sem bipe hoje não é HE nem VTE - ver motivo_sem_producao).
        {"hc_id": c.id, "login": c.login.strip(), "turno": (c.turno or "").strip().upper()}
        for c in colaboradores
        if c.id not in ids_lista and (c.login or "").strip()
    ]
    if modo == "anonimo":
        # Chamada sem sessão: só o mínimo para o script consultar o FCLM.
        com_login = [{"hc_id": c["hc_id"], "login": c["login"]} for c in com_login]
        sem_login = len(sem_login)
    return jsonify({
        "fc": fc,
        "turno": turno,
        "turno_fonte": fonte,
        "turnos": TURNOS_OPERACIONAIS,
        "acesso": modo,
        "colaboradores": com_login,
        "mapear": mapear,
        "sem_login": sem_login,
    })


def _int_ou_none(valor):
    """Contagem de bipes do dia; None quando o script não consultou."""
    if valor is None or valor == "":
        return None
    try:
        return max(0, int(valor))
    except (TypeError, ValueError):
        return None


@fclm_bp.route("/api/fclm/verificacao", methods=["POST"])
def receber_verificacao_fclm():
    _modo, quem, erro = _acesso_api_fclm()
    if erro:
        return erro
    data = request.get_json(silent=True) or {}
    fc = str(data.get("fc") or "").strip().upper()
    turno = str(data.get("turno") or "").strip().upper()
    if fc not in current_app.config["FC_DATABASES"]:
        return jsonify({"erro": f"FC desconhecida: {fc or '(vazia)'}."}), 400
    if turno not in TURNOS_OPERACIONAIS:
        return jsonify({"erro": f"Turno inválido: {turno or '(vazio)'}."}), 400
    brutos = data.get("resultados") or []
    if len(brutos) > MAX_PESSOAS_POR_ENVIO:
        return jsonify({"erro": f"Envio grande demais (máximo {MAX_PESSOAS_POR_ENVIO})."}), 413

    resultados = []
    for r in brutos:
        if not isinstance(r, dict):
            continue
        try:
            hc_id = int(r.get("hc_id"))
        except (TypeError, ValueError):
            continue
        resultados.append({
            "hc_id": hc_id,
            "login": str(r.get("login") or "")[:50],
            "presente": bool(r.get("presente")),
            "no_relogio": bool(r.get("no_relogio")),
            "setor": str(r.get("setor") or "")[:40],
            "processo": str(r.get("processo") or "")[:100],
            "funcao": str(r.get("funcao") or "")[:100],
            "ultimo_fim": str(r.get("ultimo_fim") or "")[:40],
            "erro": str(r.get("erro") or "")[:200],
            "fclm_id": "".join(ch for ch in str(r.get("fclm_id") or "") if ch.isdigit())[:30],
            "mapeamento": bool(r.get("mapeamento")),
            "bipes_hoje": _int_ou_none(r.get("bipes_hoje")),
        })

    db.session.add(FCLMVerificacaoTurno(
        fc=fc, turno=turno, enviado_por=quem, total=len(resultados),
        resultados_json=json.dumps(resultados, ensure_ascii=False),
    ))
    db.session.flush()
    antigos = (
        FCLMVerificacaoTurno.query.filter_by(fc=fc)
        .order_by(FCLMVerificacaoTurno.coletado_em.desc(), FCLMVerificacaoTurno.id.desc())
        .offset(SNAPSHOTS_GUARDADOS_POR_FC)
        .all()
    )
    for velho in antigos:
        db.session.delete(velho)
    db.session.commit()
    auditados = [r for r in resultados if not r["mapeamento"]]
    presentes = sum(1 for r in auditados if r["presente"] and not r["erro"])
    com_id = sum(1 for r in resultados if r["fclm_id"])
    return jsonify({
        "mensagem": (
            f"Verificação de {turno} recebida: {presentes} de {len(auditados)} login(s) com atividade no FCLM"
            f" · ID do FCLM casado em {com_id} de {len(resultados)}."
        ),
        "presentes": presentes,
        "total": len(auditados),
        "ids_fclm": com_id,
    }), 201


def _utc_para_sp(dt):
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)


def _horarios_turnos():
    """{turno: (h, m)} da Configuração de Shifts (Usuários) do FC atual."""
    horarios = {}
    try:
        configs = HCTurnoConfig.query.all()
    except Exception:  # FC sem a tabela ainda: sem horário, não classifica HE
        db.session.rollback()
        return horarios
    for cfg in configs:
        try:
            h, m = [int(x) for x in (cfg.hora_reset or "").split(":", 1)]
        except ValueError:
            continue
        horarios[(cfg.turno or "").strip().upper()] = (h, m)
    return horarios


@fclm_bp.route("/api/hc/tree/auditoria-fclm", methods=["GET"])
@login_required
def auditoria_fclm_tree():
    if not current_user.can_lc_tree:
        return jsonify({"erro": "Acesso negado."}), 403

    fc = get_current_fc()
    turno = (request.args.get("turno") or "").strip().upper()
    snap = (
        FCLMPresencaSnapshot.query.filter_by(fc=fc)
        .order_by(FCLMPresencaSnapshot.coletado_em.desc(), FCLMPresencaSnapshot.id.desc())
        .first()
    )
    verif = _ultima_verificacao(fc, turno)
    if snap is None and verif is None:
        return jsonify({"disponivel": False, "fc": fc})

    colaboradores = HCGig2.query.filter(~HCGig2.status.in_(STATUS_FORA_DA_AUDITORIA)).all()
    resultado = auditar_presenca(
        colaboradores, snap.pessoas() if snap else [], turno,
        verificacao=verif.resultados() if verif else None,
        horarios=_horarios_turnos(),
        momento_retrato=_utc_para_sp(snap.coletado_em) if snap else None,
        momento_verificacao=_utc_para_sp(verif.coletado_em) if verif else None,
        derrubados=_derrubados_ativos(fc, turno),
    )
    referencia = snap.coletado_em if snap else verif.coletado_em
    verif_info = None
    if verif is not None:
        res = verif.resultados()
        verif_info = {
            "coletado_em": verif.coletado_em.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "idade_min": _idade_min(verif.coletado_em),
            "total": sum(1 for r in res if not r.get("mapeamento")),
            "presentes": sum(1 for r in res if r.get("presente") and not r.get("erro") and not r.get("mapeamento")),
            "erros": sum(1 for r in res if r.get("erro") and not r.get("mapeamento")),
            "ids_fclm": sum(1 for r in res if r.get("fclm_id")),
        }
    return jsonify({
        "disponivel": True,
        "fc": fc,
        "turno": turno,
        "coletado_em": referencia.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "idade_min": _idade_min(referencia),
        "janela": (snap.janela if snap else "") or "",
        "warehouse": ((snap.warehouse if snap else "") or fc),
        "total_fclm": snap.total if snap else 0,
        "verificacao": verif_info,
        "casados": resultado["casados"],
        "por_id": {str(k): v for k, v in resultado["por_id"].items()},
        "faltas": resultado["faltas"],
        "ls_detectados": resultado["ls_detectados"],
        "fclm_sem_hc": resultado["fclm_sem_hc"],
        "outro_turno": resultado["outro_turno"],
        "he": resultado["he"],
        "turno_anterior": resultado["turno_anterior"],
        "sem_producao": resultado["sem_producao"],
        "pendurados": resultado["pendurados"],
        "tratados": resultado["tratados"],
        "casamento": resultado["casamento"],
        "casados_por_login": resultado["casados_por_login"],
        "casados_por_nome": resultado["casados_por_nome"],
    })


def _derrubados_ativos(fc, turno):
    """{hc_id: dados da derrubada} do turno auditado (vale por VERIFICACAO_VALIDA_HORAS)."""
    if not turno:
        return {}
    limite = datetime.utcnow() - timedelta(hours=VERIFICACAO_VALIDA_HORAS)
    linhas = (FCLMDerrubado.query.filter_by(fc=fc, turno=turno)
              .filter(FCLMDerrubado.derrubado_em >= limite)
              .order_by(FCLMDerrubado.derrubado_em.asc()).all())
    return {d.hc_id: d.to_dict() for d in linhas}


def _quem_sou():
    nome = getattr(current_user, "nome", "") or ""
    login = getattr(current_user, "login", "") or getattr(current_user, "username", "") or ""
    return (f"{nome} ({login})" if nome and login else (nome or login or "Tree"))[:100]


@fclm_bp.route("/api/hc/tree/auditoria-fclm/derrubar", methods=["POST"])
@login_required
def derrubar_pendurados():
    """Derruba da auditoria quem está pendurado no FCLM (ex.: Time Off Task de
    outro turno). Só a auditoria muda: o HC e o FCLM ficam como estão."""
    if not (current_user.can_lc_tree and current_user.can_edit):
        return jsonify({"erro": "Acesso negado."}), 403
    data = request.get_json(silent=True) or {}
    turno = (data.get("turno") or "").strip().upper()
    if turno not in TURNOS_OPERACIONAIS:
        return jsonify({"erro": "Turno inválido."}), 400
    ids = []
    for x in data.get("ids") or []:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    if not ids:
        return jsonify({"erro": "Ninguém para derrubar."}), 400
    fc = get_current_fc()
    motivos = data.get("motivos") or {}
    ja = _derrubados_ativos(fc, turno)
    quem = _quem_sou()
    feitos = 0
    for c in HCGig2.query.filter(HCGig2.id.in_(ids)).all():
        if c.id in ja:
            continue
        db.session.add(FCLMDerrubado(
            fc=fc, turno=turno, hc_id=c.id, login=(c.login or "")[:50], nome=(c.nome_completo or "")[:150],
            processo=str(motivos.get(str(c.id), {}).get("processo") or "")[:150],
            motivo=str(motivos.get(str(c.id), {}).get("motivo") or "pendurado no FCLM (derrubado no Tree)")[:300],
            derrubado_por=quem,
        ))
        feitos += 1
    db.session.commit()
    return jsonify({"mensagem": f"{feitos} pessoa(s) derrubada(s) da auditoria de {turno}.", "derrubados": feitos})


@fclm_bp.route("/api/hc/tree/auditoria-fclm/derrubados/<int:derrubado_id>", methods=["POST", "DELETE"])
@login_required
def tratar_derrubado(derrubado_id):
    """POST = marcar como tratado (continua fora da produção); DELETE = desfazer."""
    if not (current_user.can_lc_tree and current_user.can_edit):
        return jsonify({"erro": "Acesso negado."}), 403
    d = FCLMDerrubado.query.filter_by(id=derrubado_id, fc=get_current_fc()).first()
    if d is None:
        return jsonify({"erro": "Registro não encontrado."}), 404
    if request.method == "DELETE":
        db.session.delete(d)
        db.session.commit()
        return jsonify({"mensagem": "Derrubada desfeita: a pessoa volta para a auditoria."})
    d.tratado = True
    d.tratado_em = datetime.utcnow()
    d.tratado_por = _quem_sou()
    db.session.commit()
    return jsonify({"mensagem": "Marcado como tratado."})


def _turno_padrao_dashboard(fc):
    """Turno que o Dashboard abre: o da verificação por login mais recente (até
    VERIFICACAO_VALIDA_HORAS) ou o com mais presentes no último retrato."""
    limite = datetime.utcnow() - timedelta(hours=VERIFICACAO_VALIDA_HORAS)
    verif = (
        FCLMVerificacaoTurno.query.filter_by(fc=fc)
        .filter(FCLMVerificacaoTurno.coletado_em >= limite)
        .order_by(FCLMVerificacaoTurno.coletado_em.desc(), FCLMVerificacaoTurno.id.desc())
        .first()
    )
    if verif is not None and verif.turno in TURNOS_OPERACIONAIS:
        return verif.turno
    snap = (
        FCLMPresencaSnapshot.query.filter_by(fc=fc)
        .filter(FCLMPresencaSnapshot.coletado_em >= limite)
        .order_by(FCLMPresencaSnapshot.coletado_em.desc(), FCLMPresencaSnapshot.id.desc())
        .first()
    )
    if snap is not None:
        turno = turno_mais_presente(HCGig2.query.filter(~HCGig2.status.in_(STATUS_FORA_DA_AUDITORIA)).all(), snap.pessoas())
        if turno in TURNOS_OPERACIONAIS:
            return turno
    return TURNOS_OPERACIONAIS[0]


@fclm_bp.route("/api/hc/dashboard/presenca", methods=["GET"])
@login_required
def dashboard_presenca():
    """Indicadores de presença do turno para o Dashboard, com os mesmos dados
    validados da auditoria FCLM do Tree (retrato + verificação por login + os
    status aplicados: Ausência, VTE, LS, VTO). Só leitura."""
    if not (getattr(current_user, "can_dashboard", False) or getattr(current_user, "can_lc_tree", False)):
        return jsonify({"erro": "Acesso negado."}), 403
    fc = get_current_fc()
    turno = (request.args.get("turno") or "").strip().upper()
    if turno not in TURNOS_OPERACIONAIS:
        turno = _turno_padrao_dashboard(fc)

    limite = datetime.utcnow() - timedelta(hours=VERIFICACAO_VALIDA_HORAS)
    snap = (
        FCLMPresencaSnapshot.query.filter_by(fc=fc)
        .filter(FCLMPresencaSnapshot.coletado_em >= limite)
        .order_by(FCLMPresencaSnapshot.coletado_em.desc(), FCLMPresencaSnapshot.id.desc())
        .first()
    )
    verif = _ultima_verificacao(fc, turno)
    base = {"fc": fc, "turno": turno, "turnos": TURNOS_OPERACIONAIS}
    if snap is None and verif is None:
        return jsonify({**base, "disponivel": False})

    colaboradores = HCGig2.query.filter(~HCGig2.status.in_(STATUS_FORA_DA_AUDITORIA)).all()
    auditoria = auditar_presenca(
        colaboradores, snap.pessoas() if snap else [], turno,
        verificacao=verif.resultados() if verif else None,
        horarios=_horarios_turnos(),
        momento_retrato=_utc_para_sp(snap.coletado_em) if snap else None,
        momento_verificacao=_utc_para_sp(verif.coletado_em) if verif else None,
        derrubados=_derrubados_ativos(fc, turno),
    )
    ind = indicadores_presenca(colaboradores, auditoria, turno)
    return jsonify({
        **base, **ind,
        "disponivel": True,
        "retrato_em": snap.coletado_em.strftime("%Y-%m-%dT%H:%M:%SZ") if snap else None,
        "retrato_idade_min": _idade_min(snap.coletado_em) if snap else None,
        "verificacao_em": verif.coletado_em.strftime("%Y-%m-%dT%H:%M:%SZ") if verif else None,
        "verificacao_idade_min": _idade_min(verif.coletado_em) if verif else None,
    })
