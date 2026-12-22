"""Retrato de presença ao vivo enviado pelo userscript do FCLM (Tampermonkey).

Fica no banco central (GIG2) com a coluna `fc`, porque a chamada do
userscript não tem sessão de FC. É SÓ LEITURA para auditoria no Tree: nada
aqui altera status, presença ou setor do HC.
"""
import json
import re
import unicodedata
from datetime import date, datetime, timedelta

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
STATUS_ESPERADOS_NO_TURNO = ("OPERACIONAL",)
# Pedido do usuário: auditar só AA (Associado) e PIT operacionais do turno exato.
CARGOS_AUDITADOS = {"ASSOCIADO", "AA", "PIT", "PIT TRAINEE"}


def elegivel_auditoria(colaborador, turno):
    """AA/PIT, OPERACIONAL, do turno exato (sem ADM). Vale para a lista que vai
    ao userscript e para as faltas do Tree, para os números baterem com o LIST."""
    return (
        (colaborador.turno or "").strip().upper() == (turno or "").strip().upper()
        and colaborador.status in STATUS_ESPERADOS_NO_TURNO
        and (colaborador.cargo or "").strip().upper() in CARGOS_AUDITADOS
    )
PALAVRAS_IGNORADAS = {"DE", "DA", "DO", "DAS", "DOS", "E"}
DURACAO_TURNO_H = 12
TOLERANCIA_FIM_TURNO_MIN = 30


def inicio_turno(turno, hora_config):
    """(h, m) de INÍCIO do turno a partir da Configuração de Shifts.

    O campo guarda ora o início (07:00 / 19:00, como o usuário cadastrou), ora
    o fim (padrão do sistema: DAY 20:00, NIGHT 08:00). Turno DAY começa de
    manhã e NIGHT à noite: se o horário não cai nessa faixa, é o fim -> -12 h."""
    if not hora_config:
        return None
    h, m = hora_config
    t = (turno or "").upper()
    if t.endswith("DAY"):
        return (h, m) if 3 <= h <= 11 else ((h - DURACAO_TURNO_H) % 24, m)
    if t.endswith("NIGHT"):
        return (h, m) if 15 <= h <= 23 else ((h - DURACAO_TURNO_H) % 24, m)
    return None


# Escala BLUE/RED (calendário do RH, conferido em dez/2026): ciclo de 10 dias
# RED RED · BLUE BLUE · RED RED RED · BLUE BLUE BLUE, começando em 03/12/2026.
# A cor do dia vale para o DAY daquele dia e para o NIGHT que começa nele.
ESCALA_REFERENCIA = date(2026, 12, 3)
ESCALA_CICLO = "RRBBRRRBBB"


def escala_do_dia(dia):
    """'BLUE' ou 'RED' trabalha nesse dia, pela escala do RH."""
    if isinstance(dia, datetime):
        dia = dia.date()
    return "BLUE" if ESCALA_CICLO[(dia - ESCALA_REFERENCIA).days % len(ESCALA_CICLO)] == "B" else "RED"


def classificar_fora_do_turno(turno_hc, momento, horarios):
    """Quem é de outro turno e apareceu no FCLM.

    Cruza o HORÁRIO do turno (Configuração de Shifts, 12 h) com a ESCALA do
    dia (BLUE/RED): só é "turno_anterior" quem está dentro de um turno que é
    seu de verdade (ex.: RED NIGHT que começou num dia RED, até 07:00 + 30 min;
    ou chegando até 30 min antes do próprio turno). O resto é HE - inclusive
    trabalhar no dia de folga da escala (RED DAY num dia BLUE).
    momento: hora local (SP) da última atividade.
    Devolve (situacao, fim 'HH:MM', motivo)."""
    turno = (turno_hc or "").upper()
    ini = inicio_turno(turno, (horarios or {}).get(turno))
    if ini is None or momento is None:
        return None, "", ""
    cor = turno.split()[0] if turno.split() else ""
    tol = timedelta(minutes=TOLERANCIA_FIM_TURNO_MIN)
    inicio = momento.replace(hour=ini[0], minute=ini[1], second=0, microsecond=0)
    if inicio > momento:
        inicio -= timedelta(days=1)
    fim = inicio + timedelta(hours=DURACAO_TURNO_H)
    proximo = inicio + timedelta(days=1)
    if momento <= fim + tol and escala_do_dia(inicio) == cor:
        return "turno_anterior", fim.strftime("%H:%M"), "dentro do próprio turno"
    if momento >= proximo - tol and escala_do_dia(proximo) == cor:
        return "turno_anterior", (proximo + timedelta(hours=DURACAO_TURNO_H)).strftime("%H:%M"), "chegando para o próprio turno"
    if momento <= fim + tol:
        return "he", fim.strftime("%H:%M"), f"folga na escala ({inicio:%d/%m} é dia {escala_do_dia(inicio)})"
    return "he", fim.strftime("%H:%M"), f"depois do fim do turno ({fim:%H:%M})"


def inicio_turno_auditado(turno, horarios, referencia):
    """Início (datetime SP) do turno auditado que está correndo em `referencia`."""
    ini = inicio_turno(turno, (horarios or {}).get((turno or "").upper()))
    if ini is None or referencia is None:
        return None
    inicio = referencia.replace(hour=ini[0], minute=ini[1], second=0, microsecond=0)
    if inicio > referencia + timedelta(minutes=TOLERANCIA_FIM_TURNO_MIN):
        inicio -= timedelta(days=1)
    return inicio


def motivo_sem_producao(p):
    """Quem é de outro turno só conta como HE (e só pode virar VTE) se produziu
    no dia. Regras do usuário (16/12/2026):
      - sem processo lançado (só tempo pago no Time on Task, sem função) = não é HE;
      - processo "Time on Task" sai do relatório de HE;
      - nenhum bipe hoje (Activity Details) = não é HE nem VTE.
    bipes_hoje só vem da verificação por login; None = não consultado (não pesa).
    Devolve o motivo ('' se produziu)."""
    processo = str(p.get("processo") or "").strip()
    setor = str(p.get("setor") or "").strip().lower()
    if not processo or processo.startswith("(") or setor == "sem lançamento":
        return "sem processo lançado no dia (só tempo no Time on Task)"
    proc_baixo = processo.lower()
    if "time on task" in proc_baixo or "time off task" in proc_baixo:
        return f"só {processo}, sem processo produtivo"
    bipes = p.get("bipes_hoje")
    if bipes is not None and int(bipes) <= 0:
        return "nenhum bipe hoje"
    return ""


def _momento_atividade(ultimo_fim, referencia):
    """'12/15-10:53:12' (Time Details) -> datetime; vazio = segmento em aberto,
    vale a hora da coleta (referencia)."""
    m = re.match(r"\s*(\d{1,2})/(\d{1,2})-(\d{1,2}):(\d{2})(?::(\d{2}))?", str(ultimo_fim or ""))
    if not m or referencia is None:
        return referencia
    mes, dia, h, mi, s = (int(x) if x else 0 for x in m.groups())
    try:
        dt = referencia.replace(month=mes, day=dia, hour=h, minute=mi, second=s, microsecond=0)
    except ValueError:
        return referencia
    if dt > referencia + timedelta(days=1):  # virada de ano
        dt = dt.replace(year=dt.year - 1)
    return dt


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


class FCLMVerificacaoTurno(db.Model):
    """Resultado da verificação login a login: o HC manda ao userscript os
    logins do turno, o userscript consulta cada um no FCLM (Time Details) e
    devolve aqui. Mais confiável que casar pelo nome do retrato geral."""

    __bind_key__ = "GIG2"
    __tablename__ = "fclm_verificacoes_turno"
    __table_args__ = {"extend_existing": True}

    id = db.Column(db.Integer, primary_key=True)
    fc = db.Column(db.String(20), nullable=False, index=True)
    turno = db.Column(db.String(30), nullable=False, index=True)
    coletado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    enviado_por = db.Column(db.String(100), nullable=True)
    total = db.Column(db.Integer, nullable=False, default=0)
    resultados_json = db.Column(db.Text, nullable=False, default="[]")

    def resultados(self):
        try:
            dados = json.loads(self.resultados_json or "[]")
        except ValueError:
            return []
        return [r for r in dados if isinstance(r, dict)]


def turno_mais_presente(colaboradores, pessoas_fclm):
    """Turno (BLUE/RED DAY/NIGHT) com mais gente casada no retrato do FCLM.
    O HC não sabe qual escala trabalha hoje; o retrato ao vivo diz."""
    contagem = {}
    resultado = auditar_presenca(colaboradores, pessoas_fclm, "")
    turnos = {c.id: (c.turno or "").strip().upper() for c in colaboradores}
    for id_hc, overlay in resultado["por_id"].items():
        turno = turnos.get(id_hc, "")
        if overlay.get("presente") and turno and turno != "ADM":
            contagem[turno] = contagem.get(turno, 0) + 1
    if not contagem:
        return None
    return max(contagem.items(), key=lambda kv: kv[1])[0]


# ── Cruzamento FCLM x HC ─────────────────────────────────────────────

def tokens_nome(nome):
    """'SILVA,João Pedro' e 'João Pedro da Silva' viram o mesmo conjunto de tokens."""
    texto = unicodedata.normalize("NFKD", str(nome or "")).encode("ascii", "ignore").decode("ascii").upper()
    return {t for t in re.split(r"[^A-Z]+", texto) if len(t) > 1 and t not in PALAVRAS_IGNORADAS}


def _casar_por_nome(tokens_fclm, candidatos):
    """candidatos: lista de (tokens_hc, colaborador). Só devolve match único.

    Todas as palavras do nome mais curto precisam aparecer no outro (iguais ou
    com 1 letra de diferença: o FCLM tem erros como "PREIRA" e "RAPOSOS").
    Entre os que servem, vence quem tem mais palavras em comum; empate = ninguém.
    """
    if len(tokens_fclm) < 2:
        return None
    melhores, melhor_nota = [], None
    for toks, c in candidatos:
        if len(toks) < 2:
            continue
        menor, maior = (tokens_fclm, toks) if len(tokens_fclm) <= len(toks) else (toks, tokens_fclm)
        if not _contido_aproximado(menor, maior):
            continue
        exatas = len(tokens_fclm & toks)
        nota = (len(menor), exatas)
        if melhor_nota is None or nota > melhor_nota:
            melhores, melhor_nota = [c], nota
        elif nota == melhor_nota:
            melhores.append(c)
    return melhores[0] if len(melhores) == 1 else None


def _uma_letra_de_diferenca(a, b):
    """Distância de edição <= 1 (troca, inclusão ou remoção de uma letra)."""
    if a == b:
        return True
    if min(len(a), len(b)) < 4 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    curto, longo = (a, b) if len(a) < len(b) else (b, a)
    i = j = 0
    pulou = False
    while i < len(curto) and j < len(longo):
        if curto[i] == longo[j]:
            i += 1
            j += 1
        elif pulou:
            return False
        else:
            pulou = True
            j += 1
    return True


def _contido_aproximado(menor, maior):
    """Cada palavra de `menor` casa (igual ou com 1 letra de diferença) com uma
    palavra diferente de `maior`."""
    if len(menor) < 2:
        return False
    livres = list(maior)
    cortes = 0
    for t in sorted(menor, key=len, reverse=True):
        par = next((x for x in livres if x == t), None) or next((x for x in livres if _uma_letra_de_diferenca(t, x)), None)
        if par is None and cortes == 0:
            # O FCLM corta o sobrenome no limite do campo: "FERNANDA DUARTE DOS
            # SA,JESSICA" = "... dos SANTOS". Aceita UMA palavra cortada (início
            # igual, 2+ letras) por nome.
            par = next((x for x in livres if _cortado(t, x)), None)
            if par is not None:
                cortes += 1
        if par is None:
            return False
        livres.remove(par)
    return True


def _cortado(a, b):
    """Uma palavra é o começo da outra (nome truncado), com 2+ letras."""
    curto, longo = (a, b) if len(a) <= len(b) else (b, a)
    return len(curto) >= 2 and len(curto) < len(longo) and longo.startswith(curto)


class FCLMDerrubado(db.Model):
    """Pessoa de outro turno "pendurada" no FCLM (ex.: esqueceu logada em Time
    Off Task) que o Tree derrubou da auditoria (pedido do usuário, 19/12/2026).
    Vale para o turno auditado (VERIFICACAO_VALIDA_HORAS): sai de HE / sem
    produção / turno anterior, não aparece como produzindo e vai para o
    relatório "Pendurados para tratar". Não muda nada no HC nem no FCLM."""

    __bind_key__ = "GIG2"
    __tablename__ = "fclm_derrubados"
    __table_args__ = {"extend_existing": True}

    id = db.Column(db.Integer, primary_key=True)
    fc = db.Column(db.String(20), nullable=False, index=True)
    turno = db.Column(db.String(30), nullable=False, index=True)
    hc_id = db.Column(db.Integer, nullable=False, index=True)
    login = db.Column(db.String(50), nullable=True)
    nome = db.Column(db.String(150), nullable=True)
    processo = db.Column(db.String(150), nullable=True)
    motivo = db.Column(db.String(300), nullable=True)
    derrubado_em = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    derrubado_por = db.Column(db.String(100), nullable=True)
    tratado = db.Column(db.Boolean, default=False, nullable=False)
    tratado_em = db.Column(db.DateTime, nullable=True)
    tratado_por = db.Column(db.String(100), nullable=True)

    def to_dict(self):
        def iso(d):
            return d.strftime("%Y-%m-%dT%H:%M:%SZ") if d else ""
        return {
            "derrubado_id": self.id, "derrubado_em": iso(self.derrubado_em), "derrubado_por": self.derrubado_por or "",
            "motivo_derrubada": self.motivo or "", "processo_derrubada": self.processo or "",
            "tratado": bool(self.tratado), "tratado_em": iso(self.tratado_em), "tratado_por": self.tratado_por or "",
        }


def auditar_presenca(colaboradores, pessoas_fclm, turno, verificacao=None,
                     horarios=None, momento_retrato=None, momento_verificacao=None,
                     derrubados=None):
    """Compara o HC (todos os colaboradores ativos do FC) com o retrato do FCLM.

    verificacao: resultados da consulta login a login do turno (ver
    FCLMVerificacaoTurno). Quando um colaborador foi verificado pelo login,
    vale o resultado dele; senão cai no casamento pelo nome do retrato.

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

    # ID numérico do FCLM -> colaborador, anotado pela verificação login a login.
    # O retrato geral não traz login: com isso casa mesmo quando o nome difere.
    por_id_hc = {c.id: c for c in colaboradores}
    por_fclm_id = {}
    for r in verificacao or []:
        fid = str(r.get("fclm_id") or "").strip()
        try:
            alvo_v = por_id_hc.get(int(r.get("hc_id")))
        except (TypeError, ValueError):
            alvo_v = None
        if fid and alvo_v is not None:
            # Mesmo ID para logins diferentes = o script pegou o ID errado
            # (ex.: o de quem está logado no FCLM). Ignora esse ID.
            if fid in por_fclm_id and por_fclm_id[fid] is not alvo_v:
                por_fclm_id[fid] = None
            elif fid not in por_fclm_id:
                por_fclm_id[fid] = alvo_v
    por_fclm_id = {k: v for k, v in por_fclm_id.items() if v is not None}
    # Pedido do usuário: validar por LOGIN (login do retrato ou ID do FCLM
    # anotado pela verificação); quem não casar assim tenta pelo NOME.

    casados = {}  # id_hc -> pessoa FCLM
    casado_por = {}  # id_hc -> "login" | "nome"
    fclm_sem_hc = []
    # 1ª passada: login/ID. 2ª: nome, só para quem sobrou - assim o nome nunca
    # toma o lugar de alguém que casaria pelo login.
    sobra = []
    for p in pessoas_fclm:
        alvo = None
        login = str(p.get("login") or "").strip().lower()
        if login:
            alvo = por_login.get(login)
        if alvo is None:
            alvo = por_fclm_id.get(str(p.get("fclm_id") or "").strip())
        if alvo is None or alvo.id in casados:
            sobra.append(p)
            continue
        casados[alvo.id] = p
        casado_por[alvo.id] = "login"
    livres = [(toks, c) for toks, c in candidatos if c.id not in casados]
    for p in sobra:
        alvo = _casar_por_nome(tokens_nome(p.get("nome")), livres)
        if alvo is None or alvo.id in casados:
            fclm_sem_hc.append(p)
            continue
        casados[alvo.id] = p
        casado_por[alvo.id] = "nome"

    # Verificação por login: só conta quem foi consultado sem erro de rede.
    verificados = {}
    for r in verificacao or []:
        try:
            id_hc = int(r.get("hc_id"))
        except (TypeError, ValueError):
            continue
        if r.get("erro"):
            continue
        verificados[id_hc] = r

    turno = (turno or "").strip().upper()
    por_id, faltas, ls_detectados, outro_turno = {}, [], [], []
    he, turno_anterior, sem_producao, pendurados = [], [], [], []
    derrubados = derrubados or {}
    tratados = {"ls": 0, "he": 0}
    for c in colaboradores:
        turno_hc = (c.turno or "").strip().upper()
        no_turno = turno_hc in (turno, "ADM")
        area_hc = (c.area or "").strip().upper()
        p = casados.get(c.id)
        fonte = casado_por.get(c.id, "nome")

        v = verificados.get(c.id)
        if v is not None:
            fonte = "login"
            # Login com atividade no FCLM vale mais que o nome do retrato geral.
            # Se o retrato também casou (pelo ID ou nome), mantém os dados dele
            # (UPH, gestor, horas) - a presença vem do login.
            retrato = p
            p = None
            if v.get("presente") and retrato is not None:
                p = dict(retrato, no_relogio=bool(v.get("no_relogio")), ultimo_fim=v.get("ultimo_fim") or "",
                         bipes_hoje=v.get("bipes_hoje"))
                if not str(v.get("processo") or "").strip():
                    # Login sem função lançada nas últimas 14 h: vale o login.
                    p["processo"], p["funcao"] = "", ""
            elif v.get("presente"):
                p = {
                    "setor": v.get("setor") or "",
                    "processo": v.get("processo") or "",
                    "funcao": v.get("funcao") or "",
                    "uph": None,
                    "ultimo_fim": v.get("ultimo_fim") or "",
                    "no_relogio": bool(v.get("no_relogio")),
                    "bipes_hoje": v.get("bipes_hoje"),
                }
                casados.setdefault(c.id, p)

        if p is None:
            if elegivel_auditoria(c, turno):
                por_id[c.id] = {"presente": False, "fonte": fonte}
                faltas.append({**_resumo_hc(c), "fonte": fonte})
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
            "fonte": fonte,
            "ultimo_fim": p.get("ultimo_fim") or "",
            # Ficha do Tree: dados extras do retrato (vazios na verificação por login).
            "fclm_id": str(p.get("fclm_id") or ""),
            "nome_fclm": p.get("nome") or "",
            "gestor": p.get("gestor") or "",
            "horas": p.get("horas"),
            "no_relogio": p.get("no_relogio"),
        }
        # Bateu a saída (verificação por login: último registro do relógio é
        # off-clock). Veio ao turno (presença conta), mas não está produzindo.
        if p.get("no_relogio") is False and fonte == "login":
            saida = _momento_atividade(p.get("ultimo_fim"), momento_verificacao)
            overlay["saiu"] = True
            overlay["hora_saida"] = saida.strftime("%d/%m %H:%M") if saida else ""
        if area_fclm and area_hc in AREAS_COMPARAVEIS and area_fclm != area_hc:
            overlay["ls_detectado"] = True
            overlay["area_origem"] = area_hc
            # LS já aplicado no HC: tratado, sai do relatório.
            if c.status == "LS":
                tratados["ls"] += 1
            else:
                ls_detectados.append({**_resumo_hc(c), **overlay})
        por_id[c.id] = overlay
        if no_turno and c.id in derrubados:
            # Do próprio turno, pendurado (ex.: Time Off Task sem bipe): derrubado
            # no Tree para tratar depois. Veio (presença conta), mas não produz.
            overlay.update(derrubados[c.id])
            overlay["pendurado"] = True
            overlay["situacao_turno"] = "pendurado"
            overlay["motivo_turno"] = derrubados[c.id].get("motivo_derrubada") or "derrubado no Tree"
            pendurados.append({**_resumo_hc(c), **overlay})
        if not no_turno:
            # Última atividade: fim do último segmento (verificação) ou a coleta.
            referencia = momento_verificacao if fonte == "login" else momento_retrato
            momento = _momento_atividade(p.get("ultimo_fim"), referencia)
            situacao, fim, motivo = classificar_fora_do_turno(turno_hc, momento, horarios)
            # Caso real (pedrowpa, 19/12/2026): trabalhou a noite anterior até
            # 05:37 e bateu a saída; a auditoria do DAY das 07:00 pegava essa
            # atividade (as 14 h do FCLM) e mostrava HE. Quem encerrou ANTES do
            # turno auditado começar e não está no relógio não é HE deste turno.
            inicio_aud = inicio_turno_auditado(turno, horarios, referencia)
            if (situacao == "he" and inicio_aud is not None and momento is not None
                    and not p.get("no_relogio")
                    and momento < inicio_aud - timedelta(minutes=TOLERANCIA_FIM_TURNO_MIN)):
                situacao = "turno_anterior"
                motivo = (f"encerrou {momento:%d/%m %H:%M} e bateu a saída, antes do início "
                          f"deste turno ({inicio_aud:%H:%M}) - não é HE de {turno}")
            if situacao == "he":
                sem = motivo_sem_producao(p)
                if sem:
                    situacao, motivo = "sem_producao", sem
            overlay["fim_turno"] = fim
            overlay["hora_atividade"] = momento.strftime("%d/%m %H:%M") if momento else ""
            derrubada = derrubados.get(c.id)
            if derrubada is not None:
                # Derrubado no Tree: pendurado, não é HE nem produção deste turno.
                overlay.update(derrubada)
                overlay["pendurado"] = True
                overlay["situacao_original"] = situacao or ""
                overlay["motivo_original"] = motivo
                situacao = "pendurado"
                motivo = derrubada.get("motivo_derrubada") or "derrubado no Tree"
            overlay["situacao_turno"] = situacao or ""
            overlay["motivo_turno"] = motivo
            overlay["he"] = situacao == "he"
            item = {**_resumo_hc(c), **overlay}
            outro_turno.append(item)
            if situacao == "pendurado":
                pendurados.append(item)
            elif situacao == "he" and (c.status == "VTE" or getattr(c, "status_agendado", None) == "VTE"):
                tratados["he"] += 1  # VTE já confirmado: sai do relatório
            elif situacao == "he":
                he.append(item)
            elif situacao == "turno_anterior":
                turno_anterior.append(item)
            elif situacao == "sem_producao":
                sem_producao.append(item)

    return {
        "por_id": por_id,
        "faltas": faltas,
        "ls_detectados": ls_detectados,
        "fclm_sem_hc": fclm_sem_hc,
        "outro_turno": outro_turno,
        "he": he,
        "turno_anterior": turno_anterior,
        "sem_producao": sem_producao,
        "pendurados": pendurados,
        "tratados": tratados,
        "casamento": "login" if por_fclm_id else "nome",
        "casados_por_login": sum(1 for v in casado_por.values() if v == "login"),
        "casados_por_nome": sum(1 for v in casado_por.values() if v == "nome"),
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


# ── Indicadores do Dashboard (dados validados do Tree) ─────────────────────
STATUS_ESCALADOS = ("OPERACIONAL", "Ausência", "Ausencia")


def _eh_pit(cargo):
    return (cargo or "").strip().upper().startswith("PIT")


def indicadores_presenca(colaboradores, auditoria, turno):
    """Presença do turno a partir da auditoria FCLM do Tree (auditar_presenca).

    Escalados (regra do usuário, 17/12/2026) = a expectativa do turno: os AA/PIT
    OPERACIONAIS mais quem recebeu Ausência (era esperado antes da Ausência e
    não veio = falta confirmada). LS, Férias, Licença, VTO etc. não são
    escalados e aparecem em "fora da conta". Presente = operacional visto no
    FCLM; falta confirmada = Ausência ou operacional sem atividade no login;
    a confirmar = falta só pelo nome.
    HE confirmado = status VTE (ou VTE agendado) no turno. LS emprestado = status
    LS no turno, pelo setor de destino.
    """
    turno = (turno or "").strip().upper()
    por_id = auditoria.get("por_id") or {}
    faltas_login = {f["id"] for f in auditoria.get("faltas") or [] if f.get("fonte") == "login"}

    setores = {}

    def setor(nome):
        nome = nome or "Sem setor"
        return setores.setdefault(nome, {
            "setor": nome, "escalados": 0, "presentes": 0, "faltas": 0, "a_confirmar": 0, "vto": 0,
            "aa_presentes": 0, "pit_presentes": 0, "ls_saiu": 0, "ls_entrou": 0, "he": 0,
            "ausencias": 0, "saiu": 0, "pessoas": [],
        })

    presentes = {"AA": 0, "PIT": 0}
    fora = {}  # status que não entram nos escalados (Férias, Licença, VTO...)
    faltas_lista, a_confirmar_lista, he_lista, ls_lista = [], [], [], []
    for c in colaboradores:
        if (c.cargo or "").strip().upper() not in CARGOS_AUDITADOS:
            continue
        if (c.turno or "").strip().upper() != turno:
            continue
        resumo = _resumo_hc(c)
        cargo = "PIT" if _eh_pit(c.cargo) else "AA"
        visto = bool((por_id.get(c.id) or {}).get("presente"))

        if c.status == "VTE" or getattr(c, "status_agendado", None) == "VTE":
            s = setor(c.area)
            s["he"] += 1
            he_lista.append({**resumo, "cargo_grupo": cargo, "visto": visto,
                             "agendado": c.status != "VTE",
                             "area_origem": c.vte_area_origem or "", "turno_origem": c.vte_turno_origem or ""})
            continue
        if c.status == "LS":
            # Emprestado: não é escalado (não está OPERACIONAL), mas trabalha no
            # setor de destino - entra no "No setor agora" de lá.
            origem = c.ls_area_origem or ""
            setor(origem or c.area)["ls_saiu"] += 1
            setor(c.area)["ls_entrou"] += 1
            ls_lista.append({**resumo, "cargo_grupo": cargo, "visto": visto, "area_origem": origem})
        if c.status not in STATUS_ESCALADOS:
            fora[c.status or "Sem status"] = fora.get(c.status or "Sem status", 0) + 1
            if c.status == "VTO":
                setor(c.area)["vto"] += 1
            continue

        s = setor(c.area)
        s["escalados"] += 1
        if c.status in ("Ausência", "Ausencia"):
            # Era esperado (operacional antes da Ausência) e não veio: falta.
            situacao = "Ausência aplicada"
            s["faltas"] += 1
            s["ausencias"] += 1
            faltas_lista.append({**resumo, "motivo": situacao})
        elif visto:
            situacao = "presente"
            if (por_id.get(c.id) or {}).get("saiu"):
                situacao = "presente · já saiu"
                s["saiu"] += 1
            s["presentes"] += 1
            s["aa_presentes" if cargo == "AA" else "pit_presentes"] += 1
            presentes[cargo] += 1
        elif c.id in faltas_login:
            situacao = "falta pelo login"
            s["faltas"] += 1
            faltas_lista.append({**resumo, "motivo": "sem atividade no login"})
        else:
            situacao = "a confirmar"
            s["a_confirmar"] += 1
            a_confirmar_lista.append({**resumo, "motivo": "só pelo nome"})
        s["pessoas"].append({"id": c.id, "nome_completo": c.nome_completo, "login": c.login or "",
                             "cargo": cargo, "situacao": situacao})

    def pct(p, e):
        return round(p * 100.0 / e, 1) if e else None

    linhas = []
    ordem = {"Ausência aplicada": 0, "falta pelo login": 1, "a confirmar": 2, "presente · já saiu": 3, "presente": 4}
    for s in setores.values():
        s["pessoas"].sort(key=lambda x: (ordem.get(x["situacao"], 9), x["nome_completo"] or ""))
        s["attendance"] = pct(s["presentes"], s["escalados"])
        # Quem está trabalhando no setor agora: operacionais presentes do setor,
        # mais quem veio de LS e de HE (quem saiu de LS já não é operacional aqui).
        # Quem bateu a saída veio (attendance), mas não está mais no setor.
        s["efetivo"] = s["presentes"] - s["saiu"] + s["ls_entrou"] + s["he"]
        linhas.append(s)
    linhas.sort(key=lambda s: (-s["escalados"], s["setor"]))

    tot = {k: sum(s[k] for s in linhas) for k in ("escalados", "presentes", "faltas", "a_confirmar", "vto", "he")}
    ls_por_destino = {}
    for item in ls_lista:
        d = ls_por_destino.setdefault(item["area"] or "Sem setor", {"setor": item["area"] or "Sem setor", "total": 0, "origens": {}})
        d["total"] += 1
        d["origens"][item["area_origem"] or "Sem setor"] = d["origens"].get(item["area_origem"] or "Sem setor", 0) + 1
    he_por_setor = {}
    for item in he_lista:
        he_por_setor[item["area"] or "Sem setor"] = he_por_setor.get(item["area"] or "Sem setor", 0) + 1

    return {
        "turno": turno,
        "turno_total": {**tot, "fora": dict(sorted(fora.items(), key=lambda x: -x[1])),
                        "attendance": pct(tot["presentes"], tot["escalados"]),
                        "attendance_confirmado": pct(tot["escalados"] - tot["faltas"], tot["escalados"])},
        "presentes": {**presentes, "total": presentes["AA"] + presentes["PIT"],
                      "he_aa": sum(1 for h in he_lista if h["cargo_grupo"] == "AA" and not h["agendado"]),
                      "he_pit": sum(1 for h in he_lista if h["cargo_grupo"] == "PIT" and not h["agendado"])},
        "setores": linhas,
        "he": {"total": len(he_lista), "por_setor": dict(sorted(he_por_setor.items(), key=lambda x: -x[1])),
               "lista": sorted(he_lista, key=lambda h: (h["area"], h["nome_completo"]))},
        "ls": {"total": len(ls_lista),
               "por_destino": sorted(ls_por_destino.values(), key=lambda d: -d["total"]),
               "lista": sorted(ls_lista, key=lambda h: (h["area"], h["nome_completo"]))},
        "faltas": sorted(faltas_lista, key=lambda h: (h["area"], h["nome_completo"])),
        "a_confirmar": sorted(a_confirmar_lista, key=lambda h: (h["area"], h["nome_completo"])),
    }
