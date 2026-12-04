"""Retrato de presença ao vivo enviado pelo userscript do FCLM (Tampermonkey).

Fica no banco central (GIG2) com a coluna `fc`, porque a chamada do
userscript não tem sessão de FC. É SÓ LEITURA para auditoria no Tree: nada
aqui altera status, presença ou setor do HC.
"""
import json
import re
import unicodedata
from datetime import datetime

from models import db

# Setor do FCLM (coluna do userscript) -> área do HC.
# "Indireto / Suporte" e "Sem lançamento" não entram: não dá pra afirmar empréstimo.
SETOR_FCLM_PARA_AREA = {
    "INBOUND": "INBOUND",
    "OUTBOUND": "OUTBOUND",
    "TRANSFER OUT": "TRANSFER OUT",
    "TRANSFER IN": "TRANSFER IN",
    "C-RET": "C-RET",
}
AREAS_COMPARAVEIS = set(SETOR_FCLM_PARA_AREA.values())
STATUS_ESPERADOS_NO_TURNO = ("OPERACIONAL", "Treinamento", "LS")
PALAVRAS_IGNORADAS = {"DE", "DA", "DO", "DAS", "DOS", "E"}


class FCLMPresencaSnapshot(db.Model):
    __bind_key__ = "GIG2"
    __tablename__ = "fclm_presenca_snapshots"
    __table_args__ = {"extend_existing": True}

    id = db.Column(db.Integer, primary_key=True)
    fc = db.Column(db.String(20), nullable=False, index=True)
    warehouse = db.Column(db.String(20), nullable=True)
    coletado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    janela = db.Column(db.String(80), nullable=True)
    enviado_por = db.Column(db.String(100), nullable=True)
    total = db.Column(db.Integer, nullable=False, default=0)
    pessoas_json = db.Column(db.Text, nullable=False, default="[]")

    def pessoas(self):
        try:
            dados = json.loads(self.pessoas_json or "[]")
        except ValueError:
            return []
        return [p for p in dados if isinstance(p, dict)]


# ── Cruzamento FCLM x HC ─────────────────────────────────────────────

def tokens_nome(nome):
    """'SILVA,João Pedro' e 'João Pedro da Silva' viram o mesmo conjunto de tokens."""
    texto = unicodedata.normalize("NFKD", str(nome or "")).encode("ascii", "ignore").decode("ascii").upper()
    return {t for t in re.split(r"[^A-Z]+", texto) if len(t) > 1 and t not in PALAVRAS_IGNORADAS}


def _casar_por_nome(tokens_fclm, candidatos):
    """candidatos: lista de (tokens_hc, colaborador). Só devolve match único."""
    if len(tokens_fclm) < 2:
        return None
    achados = [c for toks, c in candidatos if tokens_fclm <= toks]
    if not achados:
        # FCLM às vezes traz o nome mais completo que o cadastro do HC.
        achados = [c for toks, c in candidatos if len(toks) >= 2 and toks <= tokens_fclm]
    return achados[0] if len(achados) == 1 else None


def auditar_presenca(colaboradores, pessoas_fclm, turno):
    """Compara o HC (todos os colaboradores ativos do FC) com o retrato do FCLM.

    Devolve, sem alterar nada no banco:
      - por_id: {id_hc: overlay pro card do Tree}
      - faltas: esperados no turno que não aparecem no FCLM
      - ls_detectados: presentes no FCLM em setor diferente da área do HC
      - fclm_sem_hc: presentes no FCLM que não casaram com ninguém do HC
      - outro_turno: casaram, mas o HC diz que são de outro turno
    """
    por_login = {}
    candidatos = []
    for c in colaboradores:
        if c.login:
            por_login[c.login.strip().lower()] = c
        candidatos.append((tokens_nome(c.nome_completo), c))

    casados = {}  # id_hc -> pessoa FCLM
    fclm_sem_hc = []
    for p in pessoas_fclm:
        alvo = None
        login = str(p.get("login") or "").strip().lower()
        if login:
            alvo = por_login.get(login)
        if alvo is None:
            alvo = _casar_por_nome(tokens_nome(p.get("nome")), candidatos)
        if alvo is None or alvo.id in casados:
            fclm_sem_hc.append(p)
            continue
        casados[alvo.id] = p

    turno = (turno or "").strip().upper()
    por_id, faltas, ls_detectados, outro_turno = {}, [], [], []
    for c in colaboradores:
        turno_hc = (c.turno or "").strip().upper()
        no_turno = turno_hc in (turno, "ADM")
        p = casados.get(c.id)
        area_hc = (c.area or "").strip().upper()

        if p is None:
            if no_turno and c.status in STATUS_ESPERADOS_NO_TURNO:
                por_id[c.id] = {"presente": False}
                faltas.append(_resumo_hc(c))
            continue

        setor = str(p.get("setor") or "")
        area_fclm = SETOR_FCLM_PARA_AREA.get(setor.strip().upper())
        overlay = {
            "presente": True,
            "setor_fclm": setor,
            "area_fclm": area_fclm or "",
            "processo": p.get("processo") or "",
            "funcao": p.get("funcao") or "",
            "uph": p.get("uph"),
            "ls_detectado": False,
            "ls_registrado": c.status == "LS",
        }
        if area_fclm and area_hc in AREAS_COMPARAVEIS and area_fclm != area_hc:
            overlay["ls_detectado"] = True
            overlay["area_origem"] = area_hc
            ls_detectados.append({**_resumo_hc(c), **overlay})
        por_id[c.id] = overlay
        if not no_turno:
            outro_turno.append({**_resumo_hc(c), **overlay})

    return {
        "por_id": por_id,
        "faltas": faltas,
        "ls_detectados": ls_detectados,
        "fclm_sem_hc": fclm_sem_hc,
        "outro_turno": outro_turno,
        "casados": len(casados),
    }


def _resumo_hc(c):
    return {
        "id": c.id,
        "nome_completo": c.nome_completo,
        "login": c.login or "",
        "area": c.area or "",
        "turno": c.turno or "",
        "status": c.status,
        "cargo": c.cargo or "",
    }
