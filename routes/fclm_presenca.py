"""Integração FCLM (userscript Tampermonkey) -> auditoria de presença no Tree.

POST /api/fclm/presenca            userscript envia o retrato (Bearer <chave da aplicação 'fclm-presenca'>)
GET  /api/hc/tree/auditoria-fclm   Tree lê o último retrato da FC atual cruzado com o HC

Só auditoria: nenhuma rota daqui altera status, presença ou setor do HC.
"""
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from sqlalchemy import select

from models import db, get_current_fc
from models.fclm_presenca import (
    CARGOS_AUDITADOS,
    _casar_por_nome,
    tokens_nome,
    elegivel_auditoria,
    FCLMDerrubado,
    FCLMPresencaSnapshot,
    FCLMVerificacaoTurno,
    DURACAO_TURNO_H,
    auditar_presenca,
    escala_do_dia,
    indicadores_presenca,
    inicio_turno,
    turno_mais_presente,
)
from models.attendance_diario import HCAttendancePessoa, HCAttendanceTurno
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


def _horarios_turnos(fc=None):
    """{turno: (h, m)} da Configuração de Shifts (Usuários) do FC atual (ou do fc pedido)."""
    horarios = {}
    try:
        if fc:
            configs = db.session.execute(
                select(HCTurnoConfig), bind_arguments={"bind": db.engines[fc]}).scalars().all()
        else:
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


def _indicadores_do_turno(fc, turno):
    """(indicadores_presenca, retrato, verificação) do turno - a mesma conta do
    Dashboard. (None, None, None) sem dados do FCLM."""
    limite = datetime.utcnow() - timedelta(hours=VERIFICACAO_VALIDA_HORAS)
    snap = (
        FCLMPresencaSnapshot.query.filter_by(fc=fc)
        .filter(FCLMPresencaSnapshot.coletado_em >= limite)
        .order_by(FCLMPresencaSnapshot.coletado_em.desc(), FCLMPresencaSnapshot.id.desc())
        .first()
    )
    verif = _ultima_verificacao(fc, turno)
    if snap is None and verif is None:
        return None, None, None
    colaboradores = HCGig2.query.filter(~HCGig2.status.in_(STATUS_FORA_DA_AUDITORIA)).all()
    auditoria = auditar_presenca(
        colaboradores, snap.pessoas() if snap else [], turno,
        verificacao=verif.resultados() if verif else None,
        horarios=_horarios_turnos(),
        momento_retrato=_utc_para_sp(snap.coletado_em) if snap else None,
        momento_verificacao=_utc_para_sp(verif.coletado_em) if verif else None,
        derrubados=_derrubados_ativos(fc, turno),
    )
    return indicadores_presenca(colaboradores, auditoria, turno), snap, verif


# ── Controle de HC diário: attendance gravado no fechamento do turno ──────

def janela_turno(turno, horarios, agora, encerrado=True):
    """(início, fim) em hora de SP do turno. encerrado=True: o último que já
    terminou; False: o que está correndo (ou acabou de começar). None se o
    turno não tem horário ou se, pela escala BLUE/RED, não trabalhou nesse dia."""
    ini = inicio_turno(turno, (horarios or {}).get(turno))
    if ini is None:
        return None
    inicio = agora.replace(hour=ini[0], minute=ini[1], second=0, microsecond=0)
    duracao = timedelta(hours=DURACAO_TURNO_H)
    if encerrado:
        while inicio + duracao > agora:
            inicio -= timedelta(days=1)
    elif inicio > agora:
        inicio -= timedelta(days=1)
    cor = turno.split()[0] if turno.split() else ""
    if escala_do_dia(inicio) != cor:
        return None
    return inicio, inicio + duracao


def gravar_attendance_turno(fc, turno, inicio, fim, origem="automatico", por=None):
    """Grava (ou regrava) o attendance do turno: linha TOTAL + uma por setor.
    Devolve quantas linhas gravou (0 = sem dados do FCLM)."""
    ind, snap, verif = _indicadores_do_turno(fc, turno)
    if ind is None:
        return 0
    fonte = ", ".join(x for x in (
        f"verificação {_utc_para_sp(verif.coletado_em):%d/%m %H:%M}" if verif else "",
        f"retrato {_utc_para_sp(snap.coletado_em):%d/%m %H:%M}" if snap else "",
    ) if x)
    return salvar_indicadores_attendance(fc, turno, inicio, fim, ind, origem, fonte, por)


def salvar_indicadores_attendance(fc, turno, inicio, fim, ind, origem, fonte, por):
    """Substitui as linhas (TOTAL + setores) de fc/dia/turno pelos indicadores dados."""
    HCAttendanceTurno.query.filter_by(fc=fc, data_turno=inicio.date(), turno=turno).delete()
    comum = dict(fc=fc, data_turno=inicio.date(), turno=turno, inicio_turno=inicio, fim_turno=fim,
                 origem=origem, fonte_fclm=fonte[:120], gravado_por=(por or "sistema")[:100])
    t = ind["turno_total"]
    setores = ind["setores"]
    soma = lambda k: sum(s.get(k, 0) for s in setores)
    linhas = [HCAttendanceTurno(
        setor="TOTAL", escalados=t["escalados"], presentes=t["presentes"], faltas=t["faltas"],
        ausencias=soma("ausencias"), a_confirmar=t["a_confirmar"], attendance=t["attendance"],
        attendance_confirmado=t["attendance_confirmado"],
        aa_presentes=ind["presentes"]["AA"], pit_presentes=ind["presentes"]["PIT"],
        ls_entrou=soma("ls_entrou"), ls_saiu=soma("ls_saiu"), he=soma("he"),
        sinergia=soma("ls_entrou") + soma("he"), vto=t["vto"], efetivo=soma("efetivo"), **comum)]
    for s in setores:
        e = s["escalados"]
        linhas.append(HCAttendanceTurno(
            setor=(s["setor"] or "Sem setor")[:50], escalados=e, presentes=s["presentes"], faltas=s["faltas"],
            ausencias=s["ausencias"], a_confirmar=s["a_confirmar"], attendance=s["attendance"],
            attendance_confirmado=round((e - s["faltas"]) * 100.0 / e, 1) if e else None,
            aa_presentes=s["aa_presentes"], pit_presentes=s["pit_presentes"],
            ls_entrou=s["ls_entrou"], ls_saiu=s["ls_saiu"], he=s["he"], sinergia=s["ls_entrou"] + s["he"],
            vto=s["vto"], efetivo=s["efetivo"], **comum))
    db.session.add_all(linhas)
    _salvar_pessoas(fc, turno, inicio.date(), ind, origem)
    db.session.commit()
    return len(linhas)


def _salvar_pessoas(fc, turno, dia, ind, origem):
    """Uma linha por pessoa do turno: escalados (presente/falta/a confirmar),
    quem veio de HE e quem estava em LS. Substitui a gravação anterior do turno."""
    HCAttendancePessoa.query.filter_by(fc=fc, data_turno=dia, turno=turno).delete()
    comum = dict(fc=fc, data_turno=dia, turno=turno, origem=origem)
    vistos = set()
    pessoas = []

    def add(hc_id, **campos):
        chave = hc_id if hc_id is not None else (campos.get("login"), campos.get("situacao"))
        if chave in vistos:
            return
        vistos.add(chave)
        campos["nome"] = (campos.get("nome") or "")[:150]
        pessoas.append(HCAttendancePessoa(hc_id=hc_id, **campos, **comum))

    for s in ind.get("setores") or []:
        for p in s.get("pessoas") or []:
            add(p.get("id"), login=p.get("login") or "", nome=p.get("nome_completo"), cargo=p.get("cargo"),
                setor=(s["setor"] or "")[:50], situacao=p["situacao"][:30], presente=p["situacao"].startswith("presente"))
    for h in (ind.get("he") or {}).get("lista") or []:
        if h.get("agendado"):
            continue
        add(h.get("id"), login=h.get("login") or "", nome=h.get("nome_completo"), cargo=h.get("cargo_grupo"),
            setor=(h.get("area") or "")[:50], situacao="HE", presente=bool(h.get("visto", True)),
            setor_origem=(h.get("area_origem") or "")[:50], turno_origem=(h.get("turno_origem") or "")[:30])
    for l in (ind.get("ls") or {}).get("lista") or []:
        add(l.get("id"), login=l.get("login") or "", nome=l.get("nome_completo"), cargo=l.get("cargo_grupo"),
            setor=(l.get("area") or "")[:50], situacao="LS", presente=bool(l.get("visto")),
            setor_origem=(l.get("area_origem") or "")[:50])
    db.session.add_all(pessoas)
    return len(pessoas)


_ATTENDANCE_FEITO = {}  # (fc, turno, data, marco) -> True (gravado) ou momento da última tentativa sem dados
PARCIAL_A_CADA = timedelta(hours=4)
ORIGEM_FINAL = "automatico"  # gravação do fechamento; "parcial" = parcial do turno em andamento; "manual" = botão


def _marco_parcial(inicio, agora):
    """Último marco de 4 h já passado no turno (início + 4 h, + 8 h...), ou None."""
    n = int((agora - inicio) / PARCIAL_A_CADA)
    return inicio + n * PARCIAL_A_CADA if n >= 1 else None


def gravar_attendance_pendente(agora=None, so_final=False, pausa=0):
    """Grava o attendance que estiver devendo, sem nunca derrubar a página:
    - turno em andamento: parcial a cada 4 h (regrava as linhas do dia, origem 'parcial');
    - turno que fechou (até 12 h depois): a gravação final, origem 'automatico'.
    Chamado pelo timer do servidor (a cada 10 min) e na checagem de virada de turno."""
    feitos = 0
    try:
        fc = get_current_fc()
        agora = agora or _utc_para_sp(datetime.utcnow())
        horarios = _horarios_turnos()
        for turno in TURNOS_OPERACIONAIS:
            pendencias = []
            janela = janela_turno(turno, horarios, agora)  # o último que fechou
            if janela is not None and agora - janela[1] <= timedelta(hours=DURACAO_TURNO_H):
                pendencias.append((janela, "final"))
            janela = None if so_final else janela_turno(turno, horarios, agora, encerrado=False)  # o que está correndo
            if janela is not None and janela[1] > agora:
                marco = _marco_parcial(janela[0], agora)
                if marco is not None:
                    pendencias.append((janela, marco))
            for (inicio, fim), marco in pendencias:
                chave = (fc, turno, inicio.date(), marco)
                ultima = _ATTENDANCE_FEITO.get(chave)
                if ultima is True or (ultima and agora - ultima < timedelta(minutes=10)):
                    continue
                ja = HCAttendanceTurno.query.filter_by(
                    fc=fc, data_turno=inicio.date(), turno=turno, setor="TOTAL").first()
                if ja is not None and (ja.origem == ORIGEM_FINAL or (
                        marco != "final" and _utc_para_sp(ja.gravado_em) >= marco)):
                    _ATTENDANCE_FEITO[chave] = True
                    continue
                origem = ORIGEM_FINAL if marco == "final" else "parcial"
                n = gravar_attendance_turno(fc, turno, inicio, fim, origem=origem)
                _ATTENDANCE_FEITO[chave] = True if n else agora
                if pausa:
                    time.sleep(pausa)  # timer: devolve a CPU às requisições entre um cálculo e outro
                if n:
                    feitos += 1
                    print(f"[ATTENDANCE:{fc}] {turno} {inicio:%d/%m} gravado ({origem}, {n} linhas).")
    except Exception as e:  # tabela ainda não criada, banco fora etc.
        db.session.rollback()
        print(f"[ATTENDANCE] não gravou: {e}")
    return feitos


gravar_attendance_turnos_encerrados = gravar_attendance_pendente  # nome antigo (routes/hc.py)

ATTENDANCE_TIMER_MIN = 10
_ATTENDANCE_LOCK_ID = 774201  # pg advisory lock: um worker/instância grava por vez


def _rodar_attendance_todos_fcs(app):
    """Uma passada do timer: para cada FC, grava o que estiver devendo."""
    from flask import session

    engine = db.engines.get("GIG2")
    conn = None
    try:
        if engine is not None and engine.dialect.name == "postgresql":
            conn = engine.connect()
            from sqlalchemy import text
            if not conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _ATTENDANCE_LOCK_ID}).scalar():
                return  # outro worker (ou a instância antiga no deploy) já está gravando
        for fc in app.config.get("FC_DATABASES", {}) or [app.config.get("DEFAULT_FC", "GIG2")]:
            with app.test_request_context("/_timer/attendance"):
                session["fc"] = fc
                try:
                    gravar_attendance_pendente(pausa=2)
                finally:
                    db.session.remove()
            time.sleep(2)
    finally:
        if conn is not None:
            try:
                from sqlalchemy import text
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _ATTENDANCE_LOCK_ID})
            finally:
                conn.close()


def iniciar_timer_attendance(app):
    """Timer em segundo plano: a cada 10 min confere e grava o attendance
    (parcial a cada 4 h de turno + final no fechamento), sem depender de alguém
    abrir o sistema. Desligado em testes ou com ATTENDANCE_TIMER=0."""
    import os
    import threading
    import time

    if app.config.get("TESTING") or os.environ.get("ATTENDANCE_TIMER", "1") == "0":
        return None
    if os.environ.get("HC_TIMER_ADIADO") == "1":
        return None  # gunicorn com preload: cada worker liga o seu no post_fork (gunicorn.conf.py)

    def laco():
        time.sleep(300)  # longe do boot/deploy: primeiro as requisições (login do Maestro) se estabilizam
        while True:
            try:
                _rodar_attendance_todos_fcs(app)
            except Exception as e:
                print(f"[ATTENDANCE] timer falhou: {e}")
            time.sleep(ATTENDANCE_TIMER_MIN * 60)

    t = threading.Thread(target=laco, name="attendance-timer", daemon=True)
    t.start()
    print(f"[ATTENDANCE] timer ligado (a cada {ATTENDANCE_TIMER_MIN} min; parcial a cada 4 h de turno + final no fechamento).")
    return t


# ── Attendance retroativo (turnos passados) ─────────────────────────────
# O banco não guarda histórico do FCLM: o script consulta de novo o FCLM na
# janela do turno passado (Time On Task de todo mundo + Time Details login a
# login de quem não apareceu) e o HC aplica as mesmas regras:
# sem batida e sem processo no turno = falta.

RETRO_MAX_DIAS = 62
HE_RETRO_MIN_HORAS = 2.0  # de outro turno com >= 2 h de Time On Task na janela = HE
STATUS_TEMPORARIOS = {"VTO", "Ausência", "Ausencia"}
ORIGENS_PROTEGIDAS = (ORIGEM_FINAL, "manual")  # gravações do próprio turno: o retroativo não sobrescreve


class _ComoEra:
    """O colaborador como ele estava na data do turno passado (sobrescreve campos)."""

    def __init__(self, colaborador, **campos):
        self.__dict__["_c"] = colaborador
        self.__dict__["_campos"] = campos

    def __getattr__(self, nome):
        campos = self.__dict__["_campos"]
        return campos[nome] if nome in campos else getattr(self.__dict__["_c"], nome)


def roster_na_data(fc, dia):
    """HC como estava no dia: quem já tinha entrado e ainda não tinha saído.
    Status temporário de hoje (LS, VTE, VTO, Ausência) não vale para o passado:
    a pessoa volta a ser OPERACIONAL na área/turno de origem. Férias/Licença
    valem só se as datas cobrem o dia."""
    todos = db.session.execute(select(HCGig2), bind_arguments={"bind": db.engines[fc]}).scalars().all()
    out = []
    for c in todos:
        if c.created_at is not None and c.created_at.date() > dia:
            continue  # entrou depois
        st, campos = c.status, {"status_agendado": None}
        if st == "Desligado":
            if c.data_desligamento is None or c.data_desligamento <= dia:
                continue
            campos["status"] = "OPERACIONAL"
        elif st == "LS":
            campos.update(status="OPERACIONAL", area=c.ls_area_origem or c.area, turno=c.ls_turno_origem or c.turno)
        elif st == "VTE":
            campos.update(status="OPERACIONAL", area=c.vte_area_origem or c.area, turno=c.vte_turno_origem or c.turno)
        elif st in STATUS_TEMPORARIOS:
            campos["status"] = "OPERACIONAL"
        elif st in ("Férias", "Licença") and c.data_inicio_licenca:
            fim = c.data_fim_licenca
            if not (c.data_inicio_licenca <= dia and (fim is None or dia <= fim)):
                campos["status"] = "OPERACIONAL"
        out.append(_ComoEra(c, **campos))
    return out


def janela_turno_na_data(turno, horarios, dia):
    """(início, fim) do turno que começou no dia, ou None (sem horário / folga pela escala)."""
    ini = inicio_turno(turno, (horarios or {}).get(turno))
    if ini is None:
        return None
    inicio = datetime(dia.year, dia.month, dia.day, ini[0], ini[1])
    if escala_do_dia(inicio) != (turno.split()[0] if turno.split() else ""):
        return None
    return inicio, inicio + timedelta(hours=DURACAO_TURNO_H)


def _horas(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def calcular_attendance_retroativo(roster, turno, tot, verificacao):
    """Indicadores do turno passado com as regras do Dashboard.
    tot: linhas do Time On Task da janela ({fclm_id, nome, login, horas_tot, horas_total}).
    verificacao: Time Details login a login ({hc_id, presente, erro, fclm_id}).
    Devolve (indicadores, pendentes) - pendentes = escalados que ninguém viu e
    ainda não foram consultados pelo login."""
    turno = turno.strip().upper()
    por_id = {c.id: c for c in roster}
    por_login = {(c.login or "").strip().lower(): c for c in roster if (c.login or "").strip()}
    verificados = {}
    por_fclm = {}
    for r in verificacao or []:
        try:
            c = por_id.get(int(r.get("hc_id")))
        except (TypeError, ValueError):
            c = None
        if c is None:
            continue
        if not r.get("erro"):
            verificados[c.id] = bool(r.get("presente"))
        fid = str(r.get("fclm_id") or "").strip()
        if fid:
            por_fclm[fid] = c if por_fclm.get(fid, c) is c else None

    candidatos = [(tokens_nome(c.nome_completo), c) for c in roster]
    horas = {}  # hc_id -> (horas no Time On Task, horas pagas)
    for p in tot or []:
        c = por_login.get(str(p.get("login") or "").strip().lower()) or por_fclm.get(str(p.get("fclm_id") or "").strip())
        if c is None:
            c = _casar_por_nome(tokens_nome(p.get("nome")), candidatos)
        if c is None:
            continue
        ht, hp = _horas(p.get("horas_tot")), _horas(p.get("horas_total"))
        antes = horas.get(c.id, (0.0, 0.0))
        horas[c.id] = (max(antes[0], ht), max(antes[1], hp))

    escalados = [c for c in roster if elegivel_auditoria(c, turno)]
    overlay, faltas, pendentes = {}, [], []
    for c in escalados:
        if c.id in verificados:
            overlay[c.id] = {"presente": verificados[c.id]}
            if not verificados[c.id]:
                faltas.append({"id": c.id, "fonte": "login"})
        elif horas.get(c.id, (0, 0))[1] > 0:
            overlay[c.id] = {"presente": True}
        else:
            pendentes.append({"hc_id": c.id, "login": (c.login or "").strip()})

    # HE: AA/PIT de outro turno que trabalhou de verdade na janela.
    lista = []
    for c in roster:
        outro = (c.turno or "").strip().upper()
        if (outro and outro != turno and c.status == "OPERACIONAL"
                and (c.cargo or "").strip().upper() in CARGOS_AUDITADOS
                and horas.get(c.id, (0, 0))[0] >= HE_RETRO_MIN_HORAS):
            lista.append(_ComoEra(c, status="VTE", turno=turno, vte_area_origem=c.area, vte_turno_origem=c.turno))
            overlay[c.id] = {"presente": True}  # trabalhou na janela
        else:
            lista.append(c)
    ind = indicadores_presenca(lista, {"por_id": overlay, "faltas": faltas}, turno)
    return ind, pendentes


def _ler_data(valor):
    try:
        return datetime.strptime(str(valor or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


@fclm_bp.route("/api/fclm/attendance-retroativo/lista", methods=["GET"])
def lista_attendance_retroativo():
    """Para o script: janela do turno passado e os logins escalados naquele dia."""
    _modo, _quem, erro = _acesso_api_fclm()
    if erro:
        return erro
    fc = (request.args.get("fc") or "").strip().upper()
    turno = (request.args.get("turno") or "").strip().upper()
    dia = _ler_data(request.args.get("data"))
    if fc not in current_app.config["FC_DATABASES"] or fc not in db.engines:
        return jsonify({"erro": f"FC desconhecida: {fc or '(vazia)'}."}), 400
    if turno not in TURNOS_OPERACIONAIS or dia is None:
        return jsonify({"erro": "Informe turno e data (AAAA-MM-DD)."}), 400
    janela = janela_turno_na_data(turno, _horarios_turnos(fc), dia)
    base = {"fc": fc, "turno": turno, "data": dia.isoformat()}
    if janela is None:
        return jsonify({**base, "folga": True})
    inicio, fim = janela
    if fim > _utc_para_sp(datetime.utcnow()):
        return jsonify({**base, "folga": True, "motivo": "turno ainda não terminou"})
    ja = HCAttendanceTurno.query.filter_by(fc=fc, data_turno=dia, turno=turno, setor="TOTAL").first()
    escalados = [c for c in roster_na_data(fc, dia) if elegivel_auditoria(c, turno)]
    return jsonify({
        **base, "folga": False,
        "inicio": inicio.strftime("%Y-%m-%dT%H:%M"), "fim": fim.strftime("%Y-%m-%dT%H:%M"),
        "ja_gravado": ja.origem if ja else None,
        "escalados": len(escalados),
        "colaboradores": [{"hc_id": c.id, "login": (c.login or "").strip()} for c in escalados if (c.login or "").strip()],
    })


@fclm_bp.route("/api/fclm/attendance-retroativo", methods=["POST"])
def gravar_attendance_retroativo():
    """O script manda o Time On Task da janela (tot) e, depois, a consulta login
    a login dos pendentes (verificacao). Sem 'gravar', só devolve os pendentes."""
    _modo, quem, erro = _acesso_api_fclm()
    if erro:
        return erro
    data = request.get_json(silent=True) or {}
    fc = str(data.get("fc") or "").strip().upper()
    turno = str(data.get("turno") or "").strip().upper()
    dia = _ler_data(data.get("data"))
    if fc not in current_app.config["FC_DATABASES"] or fc not in db.engines:
        return jsonify({"erro": f"FC desconhecida: {fc or '(vazia)'}."}), 400
    if turno not in TURNOS_OPERACIONAIS or dia is None:
        return jsonify({"erro": "Informe turno e data (AAAA-MM-DD)."}), 400
    hoje = _utc_para_sp(datetime.utcnow()).date()
    if (hoje - dia).days > RETRO_MAX_DIAS:
        return jsonify({"erro": f"Só dá para recalcular até {RETRO_MAX_DIAS} dias para trás."}), 400
    janela = janela_turno_na_data(turno, _horarios_turnos(fc), dia)
    if janela is None:
        return jsonify({"erro": f"{turno} não trabalhou em {dia:%d/%m} pela escala (ou não tem horário)."}), 409
    tot, verificacao = data.get("tot") or [], data.get("verificacao") or []
    if not isinstance(tot, list) or not isinstance(verificacao, list) or len(tot) + len(verificacao) > MAX_PESSOAS_POR_ENVIO * 2:
        return jsonify({"erro": "Envio inválido."}), 400

    ind, pendentes = calcular_attendance_retroativo(roster_na_data(fc, dia), turno, tot, verificacao)
    if not data.get("gravar"):
        return jsonify({"pendentes": pendentes})
    if not tot and not verificacao:
        return jsonify({"erro": "Sem dados do FCLM para esse turno."}), 409
    ja = HCAttendanceTurno.query.filter_by(fc=fc, data_turno=dia, turno=turno, setor="TOTAL").first()
    if ja is not None and ja.origem in ORIGENS_PROTEGIDAS and not data.get("forcar"):
        return jsonify({"mensagem": f"{turno} {dia:%d/%m} já gravado no fechamento ({ja.origem}); mantido.", "linhas": 0, "mantido": True})
    fonte = f"retroativo FCLM ({len(tot)} no Time On Task, {len(verificacao)} pelo login)"
    n = salvar_indicadores_attendance(fc, turno, *janela, ind, "retroativo", fonte, quem)
    t = ind["turno_total"]
    return jsonify({
        "mensagem": f"{turno} {dia:%d/%m}: {t['presentes']}/{t['escalados']} presentes, {t['faltas']} falta(s), HE {t['he']} - {n} linha(s).",
        "linhas": n, "attendance": t["attendance"], "faltas": t["faltas"], "a_confirmar": t["a_confirmar"],
    })


def _pode_ver_attendance():
    return bool(getattr(current_user, "can_dashboard", False) or getattr(current_user, "can_lc_tree", False))


def _aplicacao_por_chave():
    """Aplicação ativa autenticada pela chave (Authorization: Bearer), ou None.
    Ferramentas de outro servidor (Assumptions, DBR) leem o attendance assim,
    sem sessão de login - a mesma chave do /api/central/autorizar."""
    if not request.headers.get("Authorization", "").startswith("Bearer "):
        return None
    from routes.central import _resolver_chave_aplicacao

    _, aplicacao = _resolver_chave_aplicacao()
    return aplicacao if aplicacao is not None and aplicacao.ativa else None


@fclm_bp.route("/api/hc/attendance-diario", methods=["GET"])
def listar_attendance_diario():
    """Controle de HC diário (para DBR/ferramentas). Filtros: de, ate
    (AAAA-MM-DD, dia do turno), turno, setor, fc (padrão: FC atual; 'todas').
    Aceita a sessão de login ou a chave de aplicação (Bearer); com a chave,
    o parâmetro fc é obrigatório."""
    por_chave = request.headers.get("Authorization", "").startswith("Bearer ")
    if por_chave:
        if _aplicacao_por_chave() is None:
            return jsonify({"erro": "Credencial da aplicação ausente, inválida, revogada ou expirada."}), 401
        if not (request.args.get("fc") or "").strip():
            return jsonify({"erro": "Informe fc (ex.: GIG2, CNF2 ou TODAS)."}), 400
    elif not current_user.is_authenticated:
        return jsonify({"erro": "Login necessário."}), 401
    elif not _pode_ver_attendance():
        return jsonify({"erro": "Acesso negado."}), 403
    q = HCAttendanceTurno.query
    fc = (request.args.get("fc") or get_current_fc()).strip().upper()
    if fc != "TODAS":
        q = q.filter_by(fc=fc)
    for campo, op in (("de", ">="), ("ate", "<=")):
        valor = (request.args.get(campo) or "").strip()
        if valor:
            try:
                d = datetime.strptime(valor, "%Y-%m-%d").date()
            except ValueError:
                return jsonify({"erro": f"Data inválida em '{campo}' (use AAAA-MM-DD)."}), 400
            q = q.filter(HCAttendanceTurno.data_turno >= d if op == ">=" else HCAttendanceTurno.data_turno <= d)
    if request.args.get("turno"):
        q = q.filter_by(turno=request.args["turno"].strip().upper())
    if request.args.get("setor"):
        q = q.filter_by(setor=request.args["setor"].strip().upper())
    linhas = q.order_by(HCAttendanceTurno.data_turno.desc(), HCAttendanceTurno.turno, HCAttendanceTurno.setor).limit(5000).all()
    return jsonify({"total": len(linhas), "linhas": [l.to_dict() for l in linhas]})


@fclm_bp.route("/api/hc/attendance-diario/pessoas", methods=["GET"])
def listar_attendance_pessoas():
    """Quem estava em cada turno (uma linha por pessoa). Filtros: de, ate, turno,
    setor, situacao, login, fc. Mesma autenticação do /api/hc/attendance-diario."""
    if request.headers.get("Authorization", "").startswith("Bearer "):
        if _aplicacao_por_chave() is None:
            return jsonify({"erro": "Credencial da aplicação ausente, inválida, revogada ou expirada."}), 401
        if not (request.args.get("fc") or "").strip():
            return jsonify({"erro": "Informe fc (ex.: GIG2, CNF2 ou TODAS)."}), 400
    elif not current_user.is_authenticated:
        return jsonify({"erro": "Login necessário."}), 401
    elif not _pode_ver_attendance():
        return jsonify({"erro": "Acesso negado."}), 403
    q = HCAttendancePessoa.query
    fc = (request.args.get("fc") or get_current_fc()).strip().upper()
    if fc != "TODAS":
        q = q.filter_by(fc=fc)
    for campo in ("de", "ate"):
        valor = (request.args.get(campo) or "").strip()
        if valor:
            d = _ler_data(valor)
            if d is None:
                return jsonify({"erro": f"Data inválida em '{campo}' (use AAAA-MM-DD)."}), 400
            q = q.filter(HCAttendancePessoa.data_turno >= d if campo == "de" else HCAttendancePessoa.data_turno <= d)
    for campo in ("turno", "setor"):
        if request.args.get(campo):
            q = q.filter_by(**{campo: request.args[campo].strip().upper()})
    if request.args.get("situacao"):
        q = q.filter_by(situacao=request.args["situacao"].strip())
    if request.args.get("login"):
        q = q.filter_by(login=request.args["login"].strip().lower())
    linhas = q.order_by(HCAttendancePessoa.data_turno.desc(), HCAttendancePessoa.turno,
                        HCAttendancePessoa.setor, HCAttendancePessoa.nome).limit(20000).all()
    return jsonify({"total": len(linhas), "linhas": [l.to_dict() for l in linhas]})


@fclm_bp.route("/api/hc/attendance-diario/gravar", methods=["POST"])
@login_required
def gravar_attendance_manual():
    """Grava agora o attendance do turno em andamento (ou regrava um já gravado)."""
    if not (_pode_ver_attendance() and getattr(current_user, "can_edit", False)):
        return jsonify({"erro": "Acesso negado."}), 403
    data = request.get_json(silent=True) or {}
    turno = (data.get("turno") or "").strip().upper()
    if turno not in TURNOS_OPERACIONAIS:
        return jsonify({"erro": "Turno inválido."}), 400
    fc = get_current_fc()
    agora = _utc_para_sp(datetime.utcnow())
    janela = janela_turno(turno, _horarios_turnos(), agora, encerrado=False)
    if janela is None:
        return jsonify({"erro": f"{turno} não tem horário configurado ou não trabalha hoje pela escala."}), 409
    n = gravar_attendance_turno(fc, turno, *janela, origem="manual", por=_quem_sou())
    if not n:
        return jsonify({"erro": "Sem dados do FCLM para esse turno (rode o retrato / Verificar turno)."}), 409
    return jsonify({"mensagem": f"Attendance de {turno} ({janela[0]:%d/%m}) gravado: {n} linha(s).", "linhas": n})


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

    base = {"fc": fc, "turno": turno, "turnos": TURNOS_OPERACIONAIS}
    ind, snap, verif = _indicadores_do_turno(fc, turno)
    if ind is None:
        return jsonify({**base, "disponivel": False})
    return jsonify({
        **base, **ind,
        "disponivel": True,
        "retrato_em": snap.coletado_em.strftime("%Y-%m-%dT%H:%M:%SZ") if snap else None,
        "retrato_idade_min": _idade_min(snap.coletado_em) if snap else None,
        "verificacao_em": verif.coletado_em.strftime("%Y-%m-%dT%H:%M:%SZ") if verif else None,
        "verificacao_idade_min": _idade_min(verif.coletado_em) if verif else None,
    })
