"""Integração FCLM (userscript Tampermonkey) -> auditoria de presença no Tree.

POST /api/fclm/presenca            userscript envia o retrato (Bearer <chave da aplicação 'fclm-presenca'>)
GET  /api/hc/tree/auditoria-fclm   Tree lê o último retrato da FC atual cruzado com o HC

Só auditoria: nenhuma rota daqui altera status, presença ou setor do HC.
"""
import json
from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from models import db, get_current_fc
from models.fclm_presenca import FCLMPresencaSnapshot, auditar_presenca
from models.hc_gig2 import HCGig2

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
    if snap is None:
        return jsonify({"disponivel": False, "fc": fc})

    colaboradores = HCGig2.query.filter(~HCGig2.status.in_(STATUS_FORA_DA_AUDITORIA)).all()
    resultado = auditar_presenca(colaboradores, snap.pessoas(), turno)
    idade_min = int((datetime.utcnow() - snap.coletado_em) / timedelta(minutes=1))
    return jsonify({
        "disponivel": True,
        "fc": fc,
        "turno": turno,
        "coletado_em": snap.coletado_em.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "idade_min": idade_min,
        "janela": snap.janela or "",
        "total_fclm": snap.total,
        "casados": resultado["casados"],
        "por_id": {str(k): v for k, v in resultado["por_id"].items()},
        "faltas": resultado["faltas"],
        "ls_detectados": resultado["ls_detectados"],
        "fclm_sem_hc": resultado["fclm_sem_hc"],
        "outro_turno": resultado["outro_turno"],
    })
