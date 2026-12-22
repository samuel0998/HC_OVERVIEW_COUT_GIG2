import json
import os
import smtplib
import unicodedata
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText
from io import BytesIO
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pandas as pd
from flask import Blueprint, abort, current_app, has_request_context, jsonify, render_template, request, send_file
from flask_login import current_user, login_required
from sqlalchemy import or_, text
from sqlalchemy.orm import sessionmaker

from models import db, get_current_fc
from models.hc_gig2 import HCGig2
from models.lc_atual import LCAtual
from models.registro_atividade import RegistroAtividade
from models.ticket import TICKET_TYPES, Ticket
from models.turno_config import HCTurnoConfig, ensure_default_turno_config

hc_bp = Blueprint("hc", __name__)

CARGOS  = ["Associado", "PA", "PIT", "Analista", "Supervisor", "Líder", "Técnico", "Fiscal", "Coordenador", "Gerente"]
# Usada só nos formulários de cadastro/edição: "PIT Trainee" é apenas um rótulo de
# seleção para deixar claro que é um PIT recém-chegado em Treinamento — o cargo
# gravado no banco é sempre "PIT" puro (ver _formatar_cargo), então ele conta
# normalmente na capacidade de PIT. Por isso NÃO entra em CARGOS (usada também
# como filtro do LIST e na importação; lá só fazem sentido valores que existem
# de fato no banco).
CARGOS_CADASTRO = ["Associado", "PA", "PIT", "PIT Trainee", "Analista", "Supervisor", "Líder", "Técnico", "Fiscal", "Coordenador", "Gerente"]
AREAS   = ["INBOUND", "OUTBOUND", "TRANSFER IN", "TRANSFER OUT", "ICQA", "INSUMOS", "LEARNING", "LP", "FACILITIES", "RME", "SUPORTE", "C-RET", "TOM", "ADM"]
TURNOS  = ["BLUE DAY", "BLUE NIGHT", "RED DAY", "RED NIGHT", "ADM"]
STATUS  = ["OPERACIONAL", "LS", "VTE", "VTO", "Treinamento", "Ausência", "Licença", "Férias", "Desligado", "OFF"]
# CNF2 e IXD - CNF2 são o mesmo FC físico rodando em dois bancos separados.
# A troca de site é a única transferência "definitiva" (não-LS) suportada hoje:
# manda o cadastro de um banco pro outro (ver transferir_colaborador_site).
SITE_TRANSFER_PARTNER = {"CNF2": "IXD_CNF2", "IXD_CNF2": "CNF2"}
# Mantido em espelho com TIPO_LABELS em templates/historico.html - usado no
# relatório de DD exportado (ver exportar_historico).
TIPO_ATIVIDADE_LABELS = {
    "adicao": "Adição",
    "edicao": "Edição",
    "edicao_status": "Edição de Status",
    "promocao": "Promoção",
    "agendamento_ls": "Retorno LS agendado",
    "retorno_ls": "Retorno LS",
    "transferencia_operacao": "Transferência de Operação",
    "exclusao": "Exclusão",
    "desligamento_automatico": "Desligamento Automático",
    "ticket_resolvido": "Ticket resolvido",
}
PROCESSOS_POR_AREA = {
    "C-RET": ["C-RET PROCESS", "C-RET STOW", "C-RET PS", "C-RET SUPPORT"],
    "TRANSFER IN": ["Transfer In Decant", "Each Transfer In", "Pallet Transfer In", "Tote Transfer In", "Transfer In Support", "Transfer In"],
    "TRANSFER OUT": ["Transfer Out Pick", "Transfer Out Dock", "Transfer Support"],
    "OUTBOUND": ["Pick", "Sort", "Pack Singles", "Pack Multis", "Outbound support", "OB Support", "Container Build", "Container Move", "Container Load"],
    "INBOUND": ["PS INBOUND"],
}
PROCESSOS = [processo for processos in PROCESSOS_POR_AREA.values() for processo in processos]
RH_EMAIL = "rh_gig2-br@id-logistics.com"
APP_URL  = "https://hcoverviewcoutgig2-production.up.railway.app/atualizar"


# ── Helpers ────────────────────────────────────────────────────


def _parse_date(value):
    from datetime import datetime
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _normalizar(s):
    return unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode("ascii").lower().strip()


def _identificador_fc_exportacao():
    """Retorna o site ativo em formato seguro para nomes de arquivo e aba."""
    fc_ativo = get_current_fc()
    if fc_ativo.startswith("IXD_"):
        fc_ativo = "IXD"

    identificador = "".join(
        caractere if caractere.isalnum() else "_"
        for caractere in _normalizar(fc_ativo)
    )
    return "_".join(parte for parte in identificador.split("_") if parte) or "hc"


def _find_col(df, keyword):
    norm_kw = _normalizar(keyword)
    for col in df.columns:
        if norm_kw in _normalizar(col):
            return col
    return None


def _clean_excel_value(value):
    if pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in ("nan", "none") else text


def _read_lc_upload(arquivo):
    """Localiza o cabecalho da LC tradicional ou do relatorio largo de horas."""
    arquivo.seek(0)
    preview = pd.read_excel(arquivo, header=None, dtype=str, nrows=20)
    header_row = None
    for idx, row in preview.iterrows():
        colunas = {_normalizar(value) for value in row if _clean_excel_value(value)}
        formato_tradicional = "process name" in colunas and "lc level" in colunas
        formato_horas = "employee id" in colunas and "job title" in colunas
        if "login" in colunas and (formato_tradicional or formato_horas):
            header_row = idx
            break
    if header_row is None:
        raise ValueError(
            "Cabecalho nao encontrado. Esperado o formato LC tradicional ou "
            "o relatorio 'Total de horas do Associado no Processo'."
        )
    arquivo.seek(0)
    return pd.read_excel(arquivo, header=header_row, dtype=str)


def _horas_float(valor):
    if valor is None or pd.isna(valor):
        return None
    if isinstance(valor, (int, float)):
        return max(float(valor), 0.0)
    texto = str(valor).strip()
    if not texto or texto.lower() in ("nan", "none", "-"):
        return None
    if "," in texto and "." in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif "," in texto:
        texto = texto.replace(",", ".")
    try:
        return max(float(texto), 0.0)
    except ValueError:
        return None


def _lc_por_horas(horas):
    """Faixas oficiais: LC1 ate 40h; LC2 80h; LC3 120h; LC4 160h; LC5 400h."""
    horas = float(horas)
    if horas <= 40:
        return "LC1"
    if horas <= 80:
        return "LC2"
    if horas <= 120:
        return "LC3"
    if horas <= 160:
        return "LC4"
    if horas <= 400:
        return "LC5"
    return "LC6(VET)"


def _read_csv_upload(arquivo):
    tentativas = [
        ("utf-8-sig", {"sep": None, "engine": "python"}),
        ("utf-8-sig", {"sep": ";"}),
        ("utf-8-sig", {"sep": ","}),
        ("latin-1", {"sep": None, "engine": "python"}),
        ("latin-1", {"sep": ";"}),
        ("latin-1", {"sep": ","}),
    ]
    ultimo_erro = None

    for encoding, opcoes in tentativas:
        try:
            arquivo.seek(0)
            df = pd.read_csv(arquivo, encoding=encoding, dtype=str, **opcoes)
            if len(df.columns) > 1:
                return df
            ultimo_erro = ValueError("CSV lido com apenas uma coluna.")
        except Exception as e:
            ultimo_erro = e

    raise ultimo_erro


def _read_excel_import_upload(arquivo):
    """Le a primeira planilha de um .xlsx/.xls exportado direto (ex.: lista do
    SharePoint), cabecalho na primeira linha - igual o CSV de colaboradores."""
    arquivo.seek(0)
    df = pd.read_excel(arquivo, dtype=str)
    if len(df.columns) <= 1:
        raise ValueError("Planilha lida com apenas uma coluna.")
    return df


def _read_planilha_upload(arquivo):
    """Aceita CSV ou Excel (.xlsx/.xls) em qualquer import de planilha - decide
    pelo nome do arquivo enviado. Usada pelo import de colaboradores e pelo
    import de agências."""
    nome_arquivo = (arquivo.filename or "").lower()
    if nome_arquivo.endswith((".xlsx", ".xls")):
        return _read_excel_import_upload(arquivo)
    return _read_csv_upload(arquivo)


def _cargo_normalizado(cargo):
    return _normalizar(cargo).upper()


def _cargo_eh(cargo, *valores):
    return _cargo_normalizado(cargo) in {_cargo_normalizado(valor) for valor in valores}


def _formatar_cargo(cargo):
    texto = (cargo or "").strip()
    if not texto or texto.lower() in ("nan", "none"):
        return ""

    cargo_map = {
        "AA": "Associado",          # AA e Associado sao o mesmo cargo - consolidado
        "ASSOCIADO": "Associado",
        "PIT": "PIT",
        "PIT TRAINEE": "PIT",        # rotulo de selecao apenas; grava e conta como PIT
        "ANALISTA": "Analista",
        "SUPERVISOR": "Supervisor",
        "LIDER": "Líder",
        "TECNICO": "Técnico",
        "FISCAL": "Fiscal",
        "COORDENADOR": "Coordenador",
        "GERENTE": "Gerente",
    }
    return cargo_map.get(_cargo_normalizado(texto), texto)


def _formatar_job(job):
    texto = (job or "").strip()
    if not texto or _normalizar(texto) in ("nan", "none", "sem job", "sem processo"):
        return None

    normalizado = _normalizar(texto)
    for processo in PROCESSOS:
        if _normalizar(processo) == normalizado:
            return processo
    return texto


def _mapear_jobs_existentes():
    jobs_por_login = {}
    jobs_por_nome = {}

    for item in HCGig2.query.filter(HCGig2.job.isnot(None)).all():
        job = _formatar_job(item.job)
        if not job:
            continue

        login_key = (item.login or "").strip().lower()
        nome_key = _normalizar(item.nome_completo or "")
        if login_key:
            jobs_por_login[login_key] = job
        if nome_key:
            jobs_por_nome[nome_key] = job

    return jobs_por_login, jobs_por_nome


def _job_importado_ou_preservado(job_importado, login, nome, jobs_por_login, jobs_por_nome):
    if job_importado:
        return job_importado, False

    login_key = (login or "").strip().lower()
    nome_key = _normalizar(nome or "")
    job_existente = jobs_por_login.get(login_key) or jobs_por_nome.get(nome_key)
    return job_existente, bool(job_existente)


def _formatar_turno_extra(turno):
    texto = (turno or "").strip()
    if not texto or texto.lower() in ("nan", "none"):
        return None

    normalizado = _normalizar(texto).upper()
    for item in TURNOS:
        if _normalizar(item).upper() == normalizado:
            return item
    return texto


def _jobs_por_area(area):
    area_norm = _normalizar(area).upper()
    aliases = {
        "TRANSFERIN": "TRANSFER IN",
    }
    area_key = aliases.get(area_norm, area_norm)
    return PROCESSOS_POR_AREA.get(area_key, [])


def _parse_multi_filtro(value):
    """Aceita filtro simples ou multi-filtro (valores separados por vírgula)."""
    if not value:
        return []
    return [v.strip() for v in value.split(",") if v.strip()]


def _parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    texto = _normalizar(value)
    if not texto or texto in ("nan", "none"):
        return default
    if texto in ("nao", "n", "false", "0", "no", "ausente", "fora", "fora do fc", "off"):
        return False
    if texto in ("sim", "s", "true", "1", "yes", "y", "presente", "no fc", "fc", "on"):
        return True
    return default


def _turno_inicial(turno=None):
    return (turno or "").strip() or None


def _hora_reset_turno(turno):
    """(hora, minuto) configurados em Gerenciar Permissões > Configuração de
    Shifts pro turno. Sem config (turno vazio/desconhecido), cai em 00:00."""
    config = HCTurnoConfig.query.get(turno) if turno else None
    if config and config.hora_reset:
        try:
            hora, minuto = [int(parte) for parte in config.hora_reset.split(":", 1)]
            return hora, minuto
        except Exception:
            pass
    return 0, 0


def _calcular_ls_retorno_em(retorno_data, turno_origem, agora_sp=None):
    """Horário exato (UTC naive) em que um LS deve voltar sozinho: o PRÓXIMO
    horário de virada do turno de ORIGEM do colaborador (Configuração de
    Shifts em /usuarios), a partir da data de retorno marcada - não 24h
    corridas nem meia-noite fixa. Ex.: sxmoraes é RED DAY (reseta 20:00);
    emprestado hoje, ele volta hoje às 20:00 (ou amanhã às 20:00, se o
    empréstimo foi registrado depois das 20:00 de hoje - "próximo turno").
    Pra uma data futura marcada, cai certinho no reset daquele dia, já que
    nunca vai estar "no passado" em relação a agora."""
    hora, minuto = _hora_reset_turno(turno_origem)
    agora_sp = agora_sp or datetime.now(ZoneInfo("America/Sao_Paulo"))
    candidato_sp = datetime.combine(
        retorno_data, datetime.min.time(), tzinfo=ZoneInfo("America/Sao_Paulo")
    ).replace(hour=hora, minute=minuto)
    if candidato_sp <= agora_sp:
        candidato_sp += timedelta(days=1)
    return candidato_sp.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _pendencia_turno_expr():
    return db.and_(HCGig2.status == "OPERACIONAL", HCGig2.cargo == "PIT", HCGig2.turno.is_(None))


def _pendencia_transferencia_expr():
    """Colaborador que chegou por uma transferência definitiva de site (CNF2 <->
    IXD - CNF2) e ainda não teve o setor definido no destino (ver
    transferir_colaborador_site)."""
    return HCGig2.pendente_transferencia_origem.isnot(None)


def _pendencia_filtro():
    """Quem precisa de uma data definida. O prazo de terça é só alerta visual: mesmo
    depois de virar OFF automaticamente, o colaborador continua aqui até alguém
    definir a data (off_origem guarda de onde ele veio)."""
    return or_(
        db.and_(HCGig2.status.in_(["Licença", "Férias"]), HCGig2.data_inicio_licenca.is_(None)),
        db.and_(HCGig2.status == "Desligado", HCGig2.data_desligamento.is_(None)),
        db.and_(HCGig2.status == "OFF", HCGig2.off_origem.isnot(None)),
        _pendencia_turno_expr(),
        _pendencia_transferencia_expr(),
    )


def _origem_tree():
    """True quando a alteração veio do Tree (cabeçalho X-HC-Origem: tree).
    Pedido do usuário: troca de status pelo Tree é automação do sistema e
    aparece assim no histórico."""
    try:
        return has_request_context() and request.headers.get("X-HC-Origem", "").strip().lower() == "tree"
    except Exception:
        return False


def _usuario_atual(sistema=False):
    """Login/nome a atribuir num registro de atividade. sistema=True nunca toca
    current_user - seguro de chamar fora de request (boot, automacao).
    Pelo Tree: nome "Automação Tree · <quem clicou>", login de quem clicou."""
    if sistema:
        return "sistema", "Automação"
    try:
        if current_user.is_authenticated:
            if _origem_tree():
                return current_user.login, f"Automação Tree · {current_user.nome}"
            return current_user.login, current_user.nome
    except Exception:
        pass
    return "sistema", "Sistema"


def _registrar(tipo, op, descricao, dados_ant=None, dados_nov=None, sistema=False):
    """Log an activity to registro_atividade."""
    u_login, u_nome = _usuario_atual(sistema)
    if not sistema and _origem_tree() and descricao and not descricao.startswith("Automação Tree"):
        descricao = f"Automação Tree: {descricao}"

    reg = RegistroAtividade(
        tipo=tipo,
        operador_id=op.id if op else None,
        operador_login=op.login if op else None,
        operador_nome=op.nome_completo if op else None,
        usuario_login=u_login,
        usuario_nome=u_nome,
        descricao=descricao,
        dados_anteriores=dados_ant,
        dados_novos=dados_nov,
    )
    db.session.add(reg)


def reparar_area_turno_apagados(desde=None):
    """Conserta quem perdeu setor/escala pelo bug do botão Ausência do Tree
    (PUT só com status apagava area/turno, 16-17/12/2026). Usa o histórico:
    a edição que levou para Ausência guardou area/turno de antes. Só restaura
    quem continua sem o campo (idempotente). Devolve quantos consertou."""
    desde = desde or datetime(2026, 12, 15)
    registros = (
        RegistroAtividade.query
        .filter(RegistroAtividade.timestamp >= desde,
                RegistroAtividade.tipo.in_(("edicao", "edicao_status")))
        .order_by(RegistroAtividade.timestamp.asc())
        .all()
    )
    consertados = 0
    vistos = set()
    for reg in registros:
        if not reg.operador_id or reg.operador_id in vistos:
            continue
        antes, depois = _json_dict(reg.dados_anteriores), _json_dict(reg.dados_novos)
        if depois.get("status") != "Ausência":
            continue
        perdeu_area = antes.get("area") and not depois.get("area")
        perdeu_turno = antes.get("turno") and not depois.get("turno")
        if not (perdeu_area or perdeu_turno):
            continue
        vistos.add(reg.operador_id)
        colaborador = db.session.get(HCGig2, reg.operador_id)
        if colaborador is None:
            continue
        mudou = []
        if perdeu_area and not colaborador.area:
            colaborador.area = antes["area"]
            mudou.append(f"setor → {colaborador.area}")
        if perdeu_turno and not colaborador.turno:
            colaborador.turno = antes["turno"]
            mudou.append(f"escala → {colaborador.turno}")
        if mudou:
            consertados += 1
            _registrar(
                "edicao", colaborador,
                f"Correção automática: {'; '.join(mudou)} (apagados pelo botão Ausência do Tree)",
                dados_ant=json.dumps({"area": "" if perdeu_area else colaborador.area or "",
                                      "turno": "" if perdeu_turno else colaborador.turno or ""}),
                dados_nov=json.dumps({"area": colaborador.area or "", "turno": colaborador.turno or ""}),
                sistema=True,
            )
    if consertados:
        db.session.commit()
    return consertados


def _ensure_destino_migrado(fc):
    """Roda sob demanda a mesma migração ALTER TABLE do boot (app.py) no banco de
    destino de um movimento entre sites, cobrindo o caso do IXD - CNF2 ainda não
    ter sido migrado (ele só bootstrapa no primeiro login - ver
    _inicializar_fc_sob_demanda em routes/auth.py)."""
    from app import _migrate_hc_table_for_fc
    _migrate_hc_table_for_fc(fc)


def _mover_colaborador_entre_bancos(
    colaborador, destino_fc, campos_destino, descricao_saida, descricao_chegada,
    tipo="transferencia_operacao", sistema=False, dados_ant_saida=None, dados_nov_saida=None,
):
    """Move um colaborador de um banco (FC) pro outro: cria em destino_fc com
    campos_destino, loga histórico dos dois lados, e só então apaga o registro
    de origem (nessa ordem - nunca ao contrário, pra nunca perder um cadastro
    se a exclusão falhar depois de criado no destino; o pior caso vira
    duplicidade, nunca perda). Usada tanto pela transferência definitiva quanto
    pelo empréstimo (LS) cruzado entre sites, na ida e na volta.

    Não comita sozinha - quem chama decide o momento (permite processar vários
    colaboradores numa única transação por banco)."""
    _ensure_destino_migrado(destino_fc)
    u_login, u_nome = _usuario_atual(sistema)

    dest_session = sessionmaker(bind=db.engines[destino_fc])()
    try:
        novo = HCGig2(**campos_destino)
        dest_session.add(novo)
        dest_session.flush()
        dest_session.add(RegistroAtividade(
            tipo=tipo,
            operador_id=novo.id,
            operador_login=novo.login,
            operador_nome=novo.nome_completo,
            usuario_login=u_login,
            usuario_nome=u_nome,
            descricao=descricao_chegada,
        ))
        dest_session.commit()
    except Exception:
        dest_session.rollback()
        raise
    finally:
        dest_session.close()

    # O destino já está confirmado - só agora remove da origem.
    _registrar(tipo, colaborador, descricao_saida, dados_ant=dados_ant_saida, dados_nov=dados_nov_saida, sistema=sistema)
    db.session.delete(colaborador)


def _aplicar_regra_hc_atual(registros, hoje=None, commit=True):
    alterou = False
    agora = datetime.utcnow()
    hoje = hoje or datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    for registro in registros:
        if registro.retorno_ls_cruzado_devido(hoje, agora):
            # Empréstimo (LS) cruzado com prazo vencido: precisa voltar pro
            # banco do site de origem (ver ls_site_origem) - isso não é uma
            # mudança de campo comum, é mover o cadastro entre bancos, então
            # fica fora do fluxo genérico de "antes/depois" abaixo.
            origem_fc = registro.ls_site_origem
            fc_databases = current_app.config["FC_DATABASES"]
            origem_label = fc_databases.get(origem_fc, {}).get("label", origem_fc)
            atual_label = fc_databases.get(get_current_fc(), {}).get("label", get_current_fc())
            campos_origem = dict(
                nome_completo=registro.nome_completo,
                login=registro.login,
                cargo=registro.cargo,
                pit_trainee=registro.pit_trainee,
                area=registro.ls_area_origem,
                turno=registro.ls_turno_origem,
                status="OPERACIONAL",
                job=registro.job,
                presente_fc=True,
                presenca_manual=False,
            )
            try:
                _mover_colaborador_entre_bancos(
                    registro, origem_fc, campos_origem,
                    descricao_saida=f"Retorno automático do empréstimo: enviado de volta para {origem_label}.",
                    descricao_chegada=(
                        f"Retorno automático do empréstimo de {atual_label}: setor/escala restaurados "
                        f"({registro.ls_area_origem or '-'} / {registro.ls_turno_origem or '-'})."
                    ),
                    tipo="retorno_ls",
                    sistema=True,
                )
                alterou = True
            except Exception as e:
                print(f"[LS-CRUZADO] Falha ao retornar '{registro.nome_completo}' pra {origem_label}: {e}")
            continue

        antes = {
            "status": registro.status,
            "status_agendado": registro.status_agendado or "",
            "area": registro.area or "",
            "turno": registro.turno or "",
            "ls_retorno_data": registro.ls_retorno_data.isoformat() if registro.ls_retorno_data else "",
            "ls_retorno_em": registro.ls_retorno_em.isoformat() if registro.ls_retorno_em else "",
            "ls_area_origem": registro.ls_area_origem or "",
            "ls_turno_origem": registro.ls_turno_origem or "",
            "ls_ticket_id": registro.ls_ticket_id,
        }
        if registro.aplicar_status_por_data(hoje, agora):
            alterou = True
            depois = {
                "status": registro.status,
                "status_agendado": registro.status_agendado or "",
                "area": registro.area or "",
                "turno": registro.turno or "",
                "ls_retorno_data": registro.ls_retorno_data.isoformat() if registro.ls_retorno_data else "",
                "ls_retorno_em": registro.ls_retorno_em.isoformat() if registro.ls_retorno_em else "",
                "ls_area_origem": registro.ls_area_origem or "",
                "ls_turno_origem": registro.ls_turno_origem or "",
                "ls_ticket_id": registro.ls_ticket_id,
            }
            if antes["ls_retorno_data"] and not depois["ls_retorno_data"]:
                _registrar(
                    "retorno_ls",
                    registro,
                    (
                        f"Retorno automático do LS #{antes['ls_ticket_id']}: "
                        f"setor/escala {antes['area'] or '-'} / {antes['turno'] or '-'} → "
                        f"{depois['area'] or '-'} / {depois['turno'] or '-'}"
                    ),
                    dados_ant=json.dumps(antes),
                    dados_nov=json.dumps(depois),
                    sistema=True,
                )
            temporario_antes = antes["status"] if antes["status"] in ("VTE", "VTO") else antes["status_agendado"]
            if temporario_antes in ("VTE", "VTO"):
                if registro.status == "OPERACIONAL":
                    descricao = f"Retorno automático de {temporario_antes} para OPERACIONAL após 12h"
                else:
                    descricao = f"Ativação automática de {temporario_antes} na data agendada"
                if antes["area"] != depois["area"] or antes["turno"] != depois["turno"]:
                    descricao += (
                        f"; setor/escala: {antes['area'] or '-'} / {antes['turno'] or '-'}"
                        f" → {depois['area'] or '-'} / {depois['turno'] or '-'}"
                    )
                _registrar(
                    "edicao_status",
                    registro,
                    descricao,
                    dados_ant=json.dumps(antes),
                    dados_nov=json.dumps(depois),
                    sistema=True,
                )
            elif antes["status"] in ("Ausência", "Ausencia") and registro.status == "OPERACIONAL":
                # Antes só ficava registrado quando o boot rodava processar_status_automatico
                # (app.py); como a maioria das viradas de dia acontece com o app já no ar
                # (esta função roda a cada carregamento do LIST/Pendências), o retorno
                # automático da Ausência ficava sem nenhum rastro no histórico.
                _registrar(
                    "edicao_status",
                    registro,
                    "Retorno automático para OPERACIONAL - ausência de 24h encerrada",
                    dados_ant=json.dumps(antes),
                    dados_nov=json.dumps(depois),
                    sistema=True,
                )
            elif antes["status"] in ("Licenca", "Licença", "Ferias", "Férias") and registro.status == "OPERACIONAL":
                _registrar(
                    "edicao_status",
                    registro,
                    f"Retorno automático para OPERACIONAL - período de {antes['status']} encerrado",
                    dados_ant=json.dumps(antes),
                    dados_nov=json.dumps(depois),
                    sistema=True,
                )
            elif antes["status"] == "Treinamento" and registro.status == "OPERACIONAL":
                _registrar(
                    "edicao_status",
                    registro,
                    f"Virada automática de Treinamento para OPERACIONAL ({registro.cargo})",
                    dados_ant=json.dumps(antes),
                    dados_nov=json.dumps(depois),
                    sistema=True,
                )
            elif antes["status_agendado"] and not depois["status_agendado"] and registro.status == antes["status_agendado"]:
                _registrar(
                    "edicao_status",
                    registro,
                    f"Ativação automática: '{antes['status_agendado']}' passou a valer (data agendada atingida)",
                    dados_ant=json.dumps(antes),
                    dados_nov=json.dumps(depois),
                    sistema=True,
                )
    if alterou and commit:
        db.session.commit()
    return alterou


def _reset_chamada_por_virada_de_turno():
    configs_criadas = ensure_default_turno_config()
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    configs = HCTurnoConfig.query.all()
    configs_vencidas = []

    for config in configs:
        try:
            hora, minuto = [int(parte) for parte in config.hora_reset.split(":", 1)]
        except Exception:
            continue

        horario_reset = agora.replace(hour=hora, minute=minuto, second=0, microsecond=0)
        reset_key = f"{agora.date().isoformat()}:{config.turno}:{config.hora_reset}"
        if agora >= horario_reset and config.last_reset_key != reset_key:
            configs_vencidas.append((config, reset_key))

    if not configs_vencidas:
        if configs_criadas:
            db.session.commit()
        return False

    # Só na virada (uma vez por turno), antes de a Ausência voltar para
    # OPERACIONAL: grava o attendance final do turno que fechou. As parciais e o
    # resto ficam com o timer em segundo plano - cálculo pesado não roda nas
    # requisições das páginas (derrubava o login do Maestro depois de deploy).
    from routes.fclm_presenca import gravar_attendance_pendente
    if configs_criadas:
        db.session.commit()  # o rollback de uma falha na gravação não pode levar as configs junto
    gravar_attendance_pendente(so_final=True)
    configs_vencidas = [(HCTurnoConfig.query.get(c.turno), k) for c, k in configs_vencidas]

    for registro in HCGig2.query.filter(HCGig2.status == "OPERACIONAL").all():
        registro.presente_fc = True
        registro.presenca_manual = False

    # Faltante (Ausência) volta pra OPERACIONAL na PRÓXIMA troca de turno, não
    # só no dia seguinte: quem é marcado ausente no Blue Day precisa voltar já
    # no Blue Night, sem esperar virar a data. aplicar_status_por_data mantém
    # o retorno por dia como rede de segurança (caso ninguém abra o sistema
    # até a próxima virada), mas na prática este laço aqui é quem resolve.
    for ausente in HCGig2.query.filter(HCGig2.status.in_(["Ausência", "Ausencia"])).all():
        status_ant = ausente.status
        ausente.status = "OPERACIONAL"
        ausente.data_inicio_ausencia = None
        _registrar(
            "edicao_status",
            ausente,
            "Retorno automático para OPERACIONAL - troca de turno encerrou a Ausência",
            dados_ant=json.dumps({"status": status_ant}),
            dados_nov=json.dumps({"status": "OPERACIONAL"}),
            sistema=True,
        )

    for config, reset_key in configs_vencidas:
        config.last_reset_key = reset_key

    db.session.commit()
    return True


def _pendencias_count():
    """Conta pendencias cadastrais e tickets visiveis para o usuario atual."""
    _reset_chamada_por_virada_de_turno()
    _aplicar_regra_hc_atual(HCGig2.query.all())
    total = HCGig2.query.filter(_pendencia_filtro()).count()
    tickets = _tickets_visiveis()
    return total + (len(tickets) if tickets is not None else 0)


# ── Tickets de premissas (LS, LT, TOFF, RP, ON) ──────────────────


def _cargo_match_key(valor):
    """Chave de comparacao de cargo. 'AA' e Associado sao o mesmo cargo."""
    c = _cargo_normalizado(valor)
    return "ASSOCIADO" if c in ("AA", "ASSOCIATE", "ASSOCIADO") else c


def _match_valor_conhecido(valor, lista):
    """Casa o valor vindo do ticket (sector_key/shift_name/labor_type) com uma opcao
    conhecida do sistema (AREAS/TURNOS/CARGOS), ignorando acentos/caixa. Sem match
    confiavel, retorna vazio em vez de forcar um filtro/valor errado no List."""
    if not valor:
        return ""
    if lista is AREAS:
        alvo = _area_normalizada(valor)
    elif lista is TURNOS:
        alvo = _turno_normalizado(valor)
    elif lista is CARGOS:
        alvo = _cargo_match_key(valor)
    else:
        alvo = _normalizar(valor)
    for item in lista:
        if lista is AREAS:
            conhecido = _area_normalizada(item)
        elif lista is TURNOS:
            conhecido = _turno_normalizado(item)
        elif lista is CARGOS:
            conhecido = _cargo_match_key(item)
        else:
            conhecido = _normalizar(item)
        if conhecido == alvo:
            return item
    return ""


def _area_normalizada(valor):
    alvo = _normalizar(valor).replace("-", " ").replace("_", " ")
    alvo = " ".join(alvo.split())
    compacto = alvo.replace(" ", "")
    aliases = {
        "in": "inbound",
        "ib": "inbound",
        "inb": "inbound",
        "receive": "inbound",
        "receiving": "inbound",
        "out": "outbound",
        "ob": "outbound",
        "outb": "outbound",
        "shipping": "outbound",
        "ti": "transferin",
        "tfi": "transferin",
        "tfin": "transferin",
        "trin": "transferin",
        "transin": "transferin",
        "transferinbound": "transferin",
        "to": "transferout",
        "tfo": "transferout",
        "tfout": "transferout",
        "trout": "transferout",
        "transout": "transferout",
        "transferoutbound": "transferout",
        "cret": "cret",
    }
    return aliases.get(compacto, compacto)


def _area_corresponde(valor_hc, valor_ticket):
    return not valor_ticket or _area_normalizada(valor_hc) == _area_normalizada(valor_ticket)


def _turno_normalizado(valor):
    texto = _normalizar(valor).replace("-", " ").replace("_", " ")
    compacto = "".join(texto.split())
    aliases = {
        "bd": "blueday",
        "dayblue": "blueday",
        "azuldia": "blueday",
        "bn": "bluenight",
        "nightblue": "bluenight",
        "azulnoite": "bluenight",
        "rd": "redday",
        "dayred": "redday",
        "vermelhodia": "redday",
        "rn": "rednight",
        "nightred": "rednight",
        "vermelhonoite": "rednight",
        "d": "day",
        "dayshift": "day",
        "diurno": "day",
        "dia": "day",
        "n": "night",
        "nightshift": "night",
        "noturno": "night",
        "noite": "night",
        "administrativo": "adm",
    }
    return aliases.get(compacto, compacto)


def _turno_corresponde(valor_hc, valor_ticket):
    if not valor_ticket:
        return True
    hc = _turno_normalizado(valor_hc)
    ticket = _turno_normalizado(valor_ticket)
    if hc == ticket:
        return True
    # A ferramenta de premissas pode enviar apenas Day/Night, enquanto o HC
    # distingue BLUE/RED. Nesse caso a parte do dia ainda e uma correspondencia valida.
    if ticket in ("day", "night"):
        return hc.endswith(ticket)
    if hc in ("day", "night"):
        return ticket.endswith(hc)
    # A ferramenta pode enviar SO' a escala (BLUE/RED) sem o periodo - acontece no
    # lado ORIGEM de transferencias (turno_origem vem vazio). A escala ja basta.
    if ticket in ("blue", "red"):
        return hc.startswith(ticket)
    if hc in ("blue", "red"):
        return ticket.startswith(hc)
    return False


def _escala_de(turno_hc):
    """'BLUE DAY' -> 'BLUE'. Vazio se nao der pra dizer."""
    n = _turno_normalizado(turno_hc)
    if n.startswith("blue"):
        return "BLUE"
    if n.startswith("red"):
        return "RED"
    return ""


def _periodo_de(turno_hc):
    """'BLUE DAY' -> 'DAY'; 'Night' -> 'NIGHT'. Vazio se nao der pra dizer."""
    n = _turno_normalizado(turno_hc)
    if n.endswith("night"):
        return "NIGHT"
    if n.endswith("day"):
        return "DAY"
    return ""


def _ticket_escala(escala_campo, shift_combinado):
    """Escala (BLUE/RED) que o ticket pede: do campo separado (escala/escala_origem)
    ou, se vazio, extraida do campo combinado (shift_name/source_shift_name)."""
    if escala_campo and str(escala_campo).strip():
        return _escala_de(escala_campo) or str(escala_campo).strip().upper()
    return _escala_de(shift_combinado)


def _ticket_periodo(turno_campo, shift_combinado):
    """Periodo (DAY/NIGHT) que o ticket pede: do campo separado (turno/turno_origem)
    ou, se vazio, extraido do campo combinado."""
    if turno_campo and str(turno_campo).strip():
        return _periodo_de(turno_campo)
    return _periodo_de(shift_combinado)


def _lado_pedido_bate(cargo_hc, turno_hc, area_hc, *, cargo_ticket, setor_ticket, escala_ticket, periodo_ticket):
    """Um lado do pedido (origem OU destino) bate com o estado do colaborador?
    CARGO e SETOR sao obrigatorios. ESCALA e PERIODO so' reprovam se o colaborador
    tiver um valor concreto que CONTRADIZ o pedido - se o turno do HC ainda nao
    diz escala/periodo (ex.: recem-cadastrado em Treinamento, PIT com turno 'ADM'),
    nao bloqueia."""
    if not _cargo_ticket_corresponde(cargo_hc, cargo_ticket):
        return False
    if not _area_corresponde(area_hc, setor_ticket):
        return False
    escala_hc = _escala_de(turno_hc)
    if escala_ticket and escala_hc and escala_hc != escala_ticket:
        return False
    periodo_hc = _periodo_de(turno_hc)
    if periodo_ticket and periodo_hc and periodo_hc != periodo_ticket:
        return False
    return True


def _cargo_ticket_corresponde(cargo_hc, cargo_ticket):
    cargo = _cargo_normalizado(cargo_hc)
    esperado = _cargo_normalizado(cargo_ticket)
    if not esperado or esperado in ("ALL", "TODOS", "HC"):
        return cargo in ("AA", "ASSOCIADO", "PIT")
    if esperado in ("AA", "ASSOCIATE", "ASSOCIADO"):
        return cargo in ("AA", "ASSOCIADO")
    return cargo == esperado


def _hc_turno_por_login(login):
    """Turno real (escala BLUE/RED) do colaborador no HC. Vazio se nao encontrar
    ninguem com esse login."""
    login = (login or "").strip().lower()
    if not login:
        return ""
    hc = HCGig2.query.filter(
        db.func.lower(db.func.trim(HCGig2.login)) == login
    ).first()
    return (hc.turno or "") if hc else ""


def _ticket_escala_lado(login, *fallbacks):
    """Escala (BLUE/RED + Day/Night) de um lado do ticket.

    Prioriza o valor do PROPRIO ticket (source_shift_name/shift_key etc.). So' cai
    no turno do responsavel no HC como ultimo recurso - ele apenas designa quem se
    move e pode estar em outra escala (ex.: RME de BLUE NIGHT designando um PIT que
    trabalha BLUE DAY). Usar o turno dele aqui mostrava a origem errada na tela."""
    for valor in fallbacks:
        if valor:
            return valor
    return _hc_turno_por_login(login)


def _ticket_lado_contexto(sector_key, shift_name, shift_key):
    """(area, turno) de um lado do ticket, a partir dos campos do proprio ticket -
    casados com AREAS/TURNOS quando da', senao o texto bruto. NUNCA usa o cadastro
    do responsavel (ele designa o AA, nao e' quem se move)."""
    area = _match_valor_conhecido(sector_key, AREAS) or (sector_key or "").strip()
    turno_raw = shift_name or shift_key
    turno = _match_valor_conhecido(turno_raw, TURNOS) or (turno_raw or "").strip()
    return area, turno


def _ticket_owner_contexto(t):
    """(area, turno) da ORIGEM da movimentacao descrita no ticket. Para transferencia
    e' o lado source_*; para TOFF/RP e' o proprio setor do ticket."""
    if t.is_transferencia:
        return _ticket_lado_contexto(t.source_sector_key, t.source_shift_name, t.source_shift_key)
    return _ticket_lado_contexto(t.sector_key, t.shift_name, t.shift_key)


def _ticket_resolver_url(t):
    """Link de 'Resolver Pendencia': ON manda para Novo HC, os demais para o List
    (Atualizar) ja filtrado pelo turno/setor de quem precisa agir."""
    if t.premise_type == "ON":
        pares = [
            ("area", _match_valor_conhecido(t.sector_key, AREAS)),
            ("turno", _match_valor_conhecido(t.shift_name or t.shift_key, TURNOS)),
            ("cargo", _match_valor_conhecido(t.labor_type, CARGOS)),
            ("ticket_id", t.premise_id),
        ]
        pares = [p for p in pares if p[1]]
        return "/novo" + (f"?{urlencode(pares)}" if pares else "")

    area, turno = _ticket_owner_contexto(t)
    # Para o link so' vale filtro que casa com as opcoes do List (filtro errado
    # esconde todo mundo); a validacao usa o texto cru, aqui nao.
    area = _match_valor_conhecido(area, AREAS)
    turno = _match_valor_conhecido(turno, TURNOS)
    cargo_ticket = (t.source_labor_type or t.labor_type) if t.is_transferencia else t.labor_type
    cargo = _match_valor_conhecido(cargo_ticket, CARGOS)

    pares = [p for p in (("area", area), ("turno", turno), ("cargo", cargo), ("ticket_id", t.premise_id)) if p[1]]
    return "/atualizar" + (f"?{urlencode(pares)}" if pares else "")


def _ticket_lado_cola(setor_raw, escala_campo, turno_campo, shift_combinado):
    """Descreve um lado (origem/destino) do pedido para a 'cola' que o shift ve."""
    setor = _match_valor_conhecido(setor_raw, AREAS) or (setor_raw or "").strip().upper()
    escala = _ticket_escala(escala_campo, shift_combinado)      # BLUE / RED / ""
    periodo = _ticket_periodo(turno_campo, shift_combinado)     # DAY / NIGHT / ""
    turno_hc = " ".join(p for p in (escala, periodo) if p)      # "BLUE DAY" / "BLUE" / ""
    partes = [p for p in (setor, turno_hc) if p]
    return {
        "setor": setor,
        "escala": escala,
        "turno": periodo,
        "turno_hc": turno_hc,
        "label": " · ".join(partes) if partes else "—",
    }


def _ticket_cola(t):
    """Resumo objetivo do que o shift precisa fazer para resolver a pendencia."""
    tipo = (t.premise_type or "").upper()
    qtd = max(t.amount or 1, 1)
    cargo = _formatar_cargo(t.source_labor_type or t.labor_type) or (t.source_labor_type or t.labor_type or "").strip()
    quem = f"{qtd} {cargo}".strip() or f"{qtd} colaborador(es)"

    destino = _ticket_lado_cola(t.sector_key, getattr(t, "escala", ""), getattr(t, "turno", ""), t.shift_name)
    origem = (
        _ticket_lado_cola(t.source_sector_key, getattr(t, "escala_origem", ""), getattr(t, "turno_origem", ""), t.source_shift_name)
        if t.is_transferencia else None
    )

    try:
        progresso = len(_acoes_validas_ticket(t))
    except Exception:
        db.session.rollback()
        progresso = 0

    if t.is_transferencia:
        instrucao = f"Transfira {quem} de {origem['label']} para {destino['label']}."
        passos = [
            f"No LIST (já filtrado), localize {quem} que esteja em {origem['label']}.",
            "Clique em Editar no colaborador.",
            f"Mude Área para {destino['setor'] or '—'} e Turno para {destino['turno_hc'] or '—'}.",
            "Clique em Salvar alteração. Repita até completar a quantidade.",
        ]
        if tipo == "LS" and t.end_date:
            passos.append(
                f"O retorno para {origem['label']} será automático em {t.end_date.strftime('%d/%m/%Y')}."
            )
    elif tipo in ("TOFF", "RP"):
        instrucao = f"Desligue {quem} de {destino['label']}."
        passos = [
            f"No LIST (já filtrado), localize {quem} em {destino['label']}.",
            "Clique em Editar, mude o Status para Desligado e informe a data e o motivo.",
            "Clique em Salvar alteração. Repita até completar a quantidade.",
        ]
    elif tipo == "ON":
        instrucao = f"Cadastre {quem} novo(s) em {destino['label']}."
        passos = [
            "Abra Novo HC (Início → Novo HC).",
            f"Cadastre cada um com Cargo {cargo or '—'}, Área {destino['setor'] or '—'} e Turno {destino['turno_hc'] or '—'}.",
            f"Repita até cadastrar {qtd}.",
        ]
    else:
        instrucao = "Consulte o time de Planejamento para entender o pedido."
        passos = []

    prazo_em = t.prazo_em()
    prazo_label = (
        prazo_em.strftime("%d/%m/%Y %H:%M")
        if prazo_em else t.prazo.strftime("%d/%m/%Y") if t.prazo else None
    )
    return {
        "premise_id": t.premise_id,
        "tipo_label": t.tipo_label,
        "premise_type": tipo,
        "is_transferencia": t.is_transferencia,
        "cargo": cargo,
        "quantidade": qtd,
        "progresso": progresso,
        "prazo": prazo_label,
        "vencido": t.vencido,
        "retorno_ls": t.end_date.strftime("%d/%m/%Y") if tipo == "LS" and t.end_date else None,
        "origem": origem,
        "destino": destino,
        "instrucao": instrucao,
        "passos": passos,
        "comentario": (t.premise_note_snapshot or "").strip(),
    }


def _json_dict(valor):
    if not valor:
        return {}
    try:
        dados = json.loads(valor)
        return dados if isinstance(dados, dict) else {}
    except (TypeError, ValueError):
        return {}


def _registro_cumpre_ticket(t, registro, owner_area="", owner_turno=""):
    """Valida uma acao auditada do HC contra a regra concreta do ticket.
    A acao so' conta se CARGO, SETOR, ESCALA e PERIODO (Day/Night) baterem com o
    que o ticket pede - na origem E no destino, para transferencias."""
    antes = _json_dict(registro.dados_anteriores)
    depois = _json_dict(registro.dados_novos)
    tipo = (t.premise_type or "").upper()

    # Escala/periodo que o ticket pede em cada lado (campo separado ou combinado).
    dst_escala  = _ticket_escala(getattr(t, "escala", ""), t.shift_name)
    dst_periodo = _ticket_periodo(getattr(t, "turno", ""), t.shift_name)
    src_escala  = _ticket_escala(getattr(t, "escala_origem", ""), t.source_shift_name)
    src_periodo = _ticket_periodo(getattr(t, "turno_origem", ""), t.source_shift_name)

    if tipo == "ON":
        if registro.tipo != "adicao":
            return False
        return _lado_pedido_bate(
            depois.get("cargo"), depois.get("turno"), depois.get("area"),
            cargo_ticket=t.labor_type,
            setor_ticket=t.sector_key,
            escala_ticket=dst_escala,
            periodo_ticket=dst_periodo,
        )

    cargo_antes = antes.get("cargo") or depois.get("cargo")
    cargo_depois = depois.get("cargo") or cargo_antes

    if tipo in ("LS", "LT", "LM"):
        if registro.tipo not in ("edicao", "edicao_status"):
            return False
        mudou_alocacao = (
            _normalizar(antes.get("area")) != _normalizar(depois.get("area"))
            or _normalizar(antes.get("turno")) != _normalizar(depois.get("turno"))
        )
        origem_ok = _lado_pedido_bate(
            cargo_antes, antes.get("turno"), antes.get("area"),
            cargo_ticket=t.source_labor_type or t.labor_type,
            setor_ticket=t.source_sector_key or owner_area,
            escala_ticket=src_escala,
            periodo_ticket=src_periodo,
        )
        destino_ok = _lado_pedido_bate(
            cargo_depois, depois.get("turno"), depois.get("area"),
            cargo_ticket=t.labor_type or t.source_labor_type,
            setor_ticket=t.sector_key,
            escala_ticket=dst_escala,
            periodo_ticket=dst_periodo,
        )
        # LS e' um emprestimo temporario: alem do deslocamento, o historico
        # precisa registrar a data de retorno pedida. Assim, nao basta o
        # colaborador estar hoje no setor de destino.
        retorno_ls_ok = True
        if tipo == "LS" and getattr(t, "end_date", None):
            retorno_ls_ok = (
                depois.get("status") == "LS"
                and depois.get("ls_retorno_data") == t.end_date.isoformat()
                and _area_normalizada(depois.get("ls_area_origem"))
                    == _area_normalizada(t.source_sector_key or owner_area)
            )
        return mudou_alocacao and origem_ok and destino_ok and retorno_ls_ok

    if tipo in ("TOFF", "RP"):
        if registro.tipo not in ("edicao", "edicao_status"):
            return False
        desligado_antes = antes.get("status") == "Desligado" or antes.get("status_agendado") == "Desligado"
        desligado_depois = depois.get("status") == "Desligado" or depois.get("status_agendado") == "Desligado"
        return (
            not desligado_antes
            and desligado_depois
            and _lado_pedido_bate(
                cargo_antes, antes.get("turno"), antes.get("area"),
                cargo_ticket=t.labor_type,
                setor_ticket=t.sector_key or owner_area,
                escala_ticket=dst_escala,
                periodo_ticket=dst_periodo,
            )
        )

    return False


def _ids_acoes_ja_consumidas():
    from models.registro_atividade import RegistroAtividade

    ids = set()
    registros = RegistroAtividade.query.filter(
        RegistroAtividade.tipo == "ticket_resolvido",
        RegistroAtividade.dados_novos.isnot(None),
    ).all()
    for registro in registros:
        dados = _json_dict(registro.dados_novos)
        ids.update(dados.get("acao_ids") or [])
    return ids


def _janela_inicio_ticket(t):
    """Limite inferior da busca de acoes. Pega o MAIS CEDO entre created_at e
    (data solicitada - 30d) / start_date - a ferramenta externa reescreve
    created_at a cada sync e isso empurrava a janela para depois da acao que o
    usuario ja tinha feito. Piso rigido de 60 dias atras para nao ficar ilimitado."""
    candidatos = []
    if t.created_at:
        candidatos.append(t.created_at)
    base = t.start_date or (t.work_date - timedelta(days=30) if t.work_date else None)
    if base:
        candidatos.append(datetime.combine(base, datetime.min.time()))
    piso = datetime.combine(date.today() - timedelta(days=60), datetime.min.time())
    return max(min(candidatos), piso) if candidatos else piso


def _acoes_validas_ticket(t):
    """Acoes auditadas do HC que cumprem a regra concreta do ticket.

    NAO filtra por quem executou a acao: o endpoint resolver_ticket ja restringe
    quem pode concluir (owner do ticket ou EXPERT). Aqui olha-se apenas o conteudo
    da acao - setor/turno/cargo origem->destino e transicao de status - dentro da
    janela do ticket, sem contar a mesma pessoa movida duas vezes.
    """
    from models.registro_atividade import RegistroAtividade

    tipo = (t.premise_type or "").upper()
    tipos_acao = ("adicao",) if tipo == "ON" else ("edicao", "edicao_status")
    query = RegistroAtividade.query.filter(RegistroAtividade.tipo.in_(tipos_acao))
    query = query.filter(RegistroAtividade.timestamp >= _janela_inicio_ticket(t))

    owner_area, owner_turno = _ticket_owner_contexto(t)
    acoes_consumidas = _ids_acoes_ja_consumidas()
    encontrados = []
    operadores_vistos = set()
    for registro in query.order_by(RegistroAtividade.timestamp.asc()).all():
        if registro.id in acoes_consumidas:
            continue
        if not _registro_cumpre_ticket(t, registro, owner_area, owner_turno):
            continue
        # Quantidade representa pessoas, portanto a mesma pessoa nao pode contar duas vezes.
        chave = registro.operador_id or registro.operador_login or registro.id
        if chave in operadores_vistos:
            continue
        operadores_vistos.add(chave)
        encontrados.append(registro)
    return encontrados


def _log_ticket_nao_validado(t, progresso, necessarias):
    """Diagnostico nos logs (Railway) quando 'Validar conclusao' nao acha a acao.
    Lista os candidatos na janela e por que cada um nao casou com a regra."""
    from models.registro_atividade import RegistroAtividade

    tipo = (t.premise_type or "").upper()
    tipos_acao = ("adicao",) if tipo == "ON" else ("edicao", "edicao_status")
    inicio = _janela_inicio_ticket(t)
    owner_area, owner_turno = _ticket_owner_contexto(t)
    consumidas = _ids_acoes_ja_consumidas()
    candidatos = (
        RegistroAtividade.query
        .filter(RegistroAtividade.tipo.in_(tipos_acao))
        .filter(RegistroAtividade.timestamp >= inicio)
        .order_by(RegistroAtividade.timestamp.desc())
        .limit(25)
        .all()
    )
    print(
        f"[TICKET-VALIDACAO] #{t.premise_id} {tipo} nao validado ({progresso}/{necessarias}). "
        f"regra: cargo={t.source_labor_type or t.labor_type!r} "
        f"origem={t.source_sector_key or owner_area!r}/"
        f"{t.source_shift_name or t.source_shift_key or owner_turno!r} -> "
        f"destino={t.sector_key!r}/{t.shift_name or t.shift_key!r} "
        f"created_at={t.created_at} janela>={inicio:%Y-%m-%d %H:%M} candidatos={len(candidatos)}"
    )
    print(
        f"[TICKET-VALIDACAO]   CAMPOS CRUS: origem setor_origem={t.source_sector_key!r} "
        f"escala_origem={getattr(t, 'escala_origem', None)!r} turno_origem={getattr(t, 'turno_origem', None)!r} "
        f"(=> {t.source_shift_name!r}) funcao={t.source_labor_type!r} resp_login={t.source_responsible_login!r} "
        f"| destino setor={t.sector_key!r} escala={getattr(t, 'escala', None)!r} turno={getattr(t, 'turno', None)!r} "
        f"(=> {t.shift_name!r}) funcao={t.labor_type!r} resp_login={t.responsible_login!r} "
        f"| work_date={t.work_date} start_date={t.start_date} amount={t.amount} "
        f"| owner_contexto=({owner_area!r},{owner_turno!r})"
    )
    for r in candidatos:
        antes, depois = _json_dict(r.dados_anteriores), _json_dict(r.dados_novos)
        if r.id in consumidas:
            motivo = "ja consumida por outro ticket"
        elif _registro_cumpre_ticket(t, r, owner_area, owner_turno):
            motivo = "OK (casaria)"
        else:
            motivo = "nao casa com a regra"
        print(
            f"[TICKET-VALIDACAO]   reg#{r.id} {r.tipo} ts={r.timestamp:%Y-%m-%d %H:%M} "
            f"por {r.usuario_login!r} :: op={r.operador_nome!r} "
            f"{antes.get('cargo')!r} {antes.get('area')!r}/{antes.get('turno')!r} "
            f"status={antes.get('status')!r} -> {depois.get('area')!r}/{depois.get('turno')!r} "
            f"status={depois.get('status')!r} agendado={depois.get('status_agendado')!r} :: {motivo}"
        )


def _agendar_retornos_ls(t, acoes):
    """Vincula cada colaborador validado no LS ao retorno da sua propria origem."""
    if (t.premise_type or "").upper() != "LS" or not t.end_date:
        return []

    from models.registro_atividade import RegistroAtividade

    agendados = []
    for acao in acoes:
        colaborador = HCGig2.query.get(acao.operador_id) if acao.operador_id else None
        if colaborador is None and acao.operador_login:
            colaborador = HCGig2.query.filter(
                db.func.lower(db.func.trim(HCGig2.login)) == acao.operador_login.strip().lower()
            ).first()
        if colaborador is None:
            continue

        antes_acao = _json_dict(acao.dados_anteriores)
        area_origem = antes_acao.get("area") or _match_valor_conhecido(t.source_sector_key, AREAS) or t.source_sector_key
        turno_origem = antes_acao.get("turno") or _match_valor_conhecido(t.source_shift_name, TURNOS) or t.source_shift_name
        if not area_origem or not turno_origem:
            continue

        dados_ant = {
            "area": colaborador.area or "",
            "turno": colaborador.turno or "",
            "ls_retorno_data": colaborador.ls_retorno_data.isoformat() if colaborador.ls_retorno_data else "",
            "ls_retorno_em": colaborador.ls_retorno_em.isoformat() if colaborador.ls_retorno_em else "",
            "ls_ticket_id": colaborador.ls_ticket_id,
        }
        # Quando a acao ja foi feita pelo fluxo de status LS, a data, a origem
        # e o retorno de 24h (se aplicavel) ja foram registrados no historico.
        # Preserva esse agendamento em vez de troca-lo por meia-noite.
        if (
            colaborador.ls_retorno_data == t.end_date
            and colaborador.ls_area_origem
            and _area_normalizada(colaborador.ls_area_origem) == _area_normalizada(area_origem)
        ):
            colaborador.ls_ticket_id = t.premise_id
            agendados.append(colaborador.id)
            continue
        colaborador.ls_retorno_data = t.end_date
        colaborador.ls_retorno_em = _calcular_ls_retorno_em(t.end_date, turno_origem)
        colaborador.ls_area_origem = area_origem
        colaborador.ls_turno_origem = turno_origem
        colaborador.ls_ticket_id = t.premise_id
        dados_nov = {
            "area": colaborador.area or "",
            "turno": colaborador.turno or "",
            "ls_retorno_data": t.end_date.isoformat(),
            "ls_retorno_em": colaborador.ls_retorno_em.isoformat(),
            "ls_area_origem": area_origem,
            "ls_turno_origem": turno_origem,
            "ls_ticket_id": t.premise_id,
        }
        db.session.add(RegistroAtividade(
            tipo="agendamento_ls",
            operador_id=colaborador.id,
            operador_login=colaborador.login,
            operador_nome=colaborador.nome_completo,
            usuario_login=acao.usuario_login,
            usuario_nome=acao.usuario_nome,
            descricao=(
                f"Retorno do LS #{t.premise_id} agendado para {t.end_date.strftime('%d/%m/%Y')}: "
                f"{colaborador.area or '-'} / {colaborador.turno or '-'} → {area_origem} / {turno_origem}"
            ),
            dados_anteriores=json.dumps(dados_ant),
            dados_novos=json.dumps(dados_nov),
        ))
        agendados.append(colaborador.id)
    return agendados


def _concluir_ticket_se_validado(t, verbose=False):
    if t.hcview_resolvido:
        return True, max(t.amount or 1, 1), max(t.amount or 1, 1)

    necessarias = max(t.amount or 1, 1)

    # LS com retorno pedido incoerente (antes da própria data solicitada) nunca
    # valida - mas ticket SEM data de retorno (comum: quem resolve é quem
    # decide/define o retorno no cadastro) valida normalmente, usando a data
    # que o resolvedor escolheu (obrigatória no formulário de LS - ver
    # atualizar_colaborador; a checagem fica em _registro_cumpre_ticket).
    if (t.premise_type or "").upper() == "LS" and t.end_date and t.work_date and t.end_date < t.work_date:
        if verbose:
            _log_ticket_nao_validado(t, 0, necessarias)
        return False, 0, necessarias

    acoes = _acoes_validas_ticket(t)
    progresso = len(acoes)
    if progresso < necessarias:
        if verbose:
            _log_ticket_nao_validado(t, progresso, necessarias)
        return False, progresso, necessarias

    acao_final = acoes[necessarias - 1]
    t.hcview_resolvido = True
    t.hcview_resolvido_em = acao_final.timestamp or datetime.utcnow()
    t.hcview_resolvido_por_login = acao_final.usuario_login
    t.hcview_resolvido_por_nome = acao_final.usuario_nome

    from models.registro_atividade import RegistroAtividade
    retornos_ls = _agendar_retornos_ls(t, acoes[:necessarias])
    db.session.add(RegistroAtividade(
        tipo="ticket_resolvido",
        usuario_login=acao_final.usuario_login,
        usuario_nome=acao_final.usuario_nome,
        descricao=(
            f"Ticket {t.tipo_label} #{t.premise_id} concluido automaticamente: "
            f"{progresso}/{necessarias} acao(oes) validada(s)."
        ),
        dados_novos=json.dumps({
            "ticket_id": t.premise_id,
            "acao_ids": [acao.id for acao in acoes[:necessarias]],
            "retornos_ls_operador_ids": retornos_ls,
            "retorno_ls_em": t.end_date.isoformat() if retornos_ls and t.end_date else None,
        }),
    ))
    return True, progresso, necessarias


def _sincronizar_tickets_por_acoes(tickets):
    alterou = False
    tickets = [t for t in (tickets or []) if t is not None]
    ordenados = sorted(tickets, key=lambda t: t.created_at.isoformat() if t.created_at else "")
    for ticket in ordenados:
        if ticket.hcview_resolvido:
            continue
        resolvido, _, _ = _concluir_ticket_se_validado(ticket)
        alterou = alterou or resolvido
    if alterou:
        db.session.commit()
    return alterou


def _processar_desarquivamentos_programados(tickets):
    """Ticket arquivado cujo horário programado por Planning já chegou volta
    sozinho a ficar ativo pro shift - sem precisar ninguém desarquivar na mão
    (ver programar_desarquivamento_ticket)."""
    agora = datetime.utcnow()
    alterou = False
    for t in tickets:
        if t.hcview_arquivado and t.hcview_desarquivar_em and agora >= t.hcview_desarquivar_em:
            t.hcview_arquivado = False
            t.hcview_arquivado_por = None
            t.hcview_arquivado_em = None
            t.hcview_desarquivar_em = None
            t.hcview_desarquivar_agendado_por = None
            alterou = True
    if alterou:
        db.session.commit()
    return alterou


def _tickets_visiveis(arquivados=False):
    """Tickets visiveis para o usuario logado.

    arquivados=False (padrao): tickets EM ABERTO, nao arquivados/cancelados/resolvidos.
        EXPERT+ ve tudo; demais niveis so' os tickets em que sao o owner.
    arquivados=True: SO' os arquivados (nao cancelados/resolvidos). So' EXPERT+ ve
        (para os demais retorna lista vazia). Leitura - nao valida nem resolve.

    Owner vale para TODAS as premissas, inclusive ON (owner vem de
    source_responsible_login/responsible_login)."""
    try:
        tickets = (
            Ticket.query
            .filter(Ticket.premise_id.isnot(None))  # PK do model; linha sem ele vira None no ORM
            .filter(Ticket.premise_type.in_(TICKET_TYPES))
            .filter(or_(
                Ticket.premise_status.is_(None),
                db.func.upper(Ticket.premise_status) != "FINALIZADA",
            ))
            .all()
        )
    except Exception:
        db.session.rollback()
        return None  # tabela 'tickets' indisponivel nesta FC (integracao externa nao provisionada)

    # Cancelado/resolvido somem pra todo mundo, sempre.
    tickets = [
        t for t in tickets
        if t is not None and not t.hcview_cancelado and not t.hcview_resolvido
    ]

    try:
        _processar_desarquivamentos_programados([t for t in tickets if t.hcview_arquivado])
    except Exception:
        db.session.rollback()

    eh_expert = current_user.is_admin

    if arquivados:
        if not eh_expert:
            return []
        arq = [t for t in tickets if t.hcview_arquivado]
        arq.sort(key=lambda t: t.prazo or t.work_date or date.max)
        return arq

    ativos = [t for t in tickets if not t.hcview_arquivado]

    try:
        _sincronizar_tickets_por_acoes(ativos)
    except Exception:
        # A leitura dos tickets continua disponivel mesmo que um historico legado
        # incompleto nao possa ser validado automaticamente.
        db.session.rollback()

    login_atual = (current_user.login or "").strip().lower()
    visiveis = []
    for t in ativos:
        if t.hcview_resolvido:  # a sincronizacao acima pode ter resolvido
            continue
        if eh_expert:
            visiveis.append(t)
            continue
        owner = (t.owner_login or "").strip().lower()
        if owner and owner == login_atual:
            visiveis.append(t)

    visiveis.sort(key=lambda t: t.prazo or t.work_date or date.max)
    return visiveis


# ── Page routes ────────────────────────────────────────────────


@hc_bp.route("/")
@login_required
def home():
    count = _pendencias_count()
    return render_template("hc_overview.html", pendencias_count=count)


@hc_bp.route("/novo")
@login_required
def novo_hc():
    if not current_user.can_add_colaborador:
        abort(403)
    return render_template("newcolaborator.html", cargos=CARGOS_CADASTRO, areas=AREAS, turnos=TURNOS, status_list=STATUS)


@hc_bp.route("/atualizar")
@login_required
def atualizar():
    if not current_user.can_edit:
        abort(403)
    fc_atual = get_current_fc()
    site_destino_fc = SITE_TRANSFER_PARTNER.get(fc_atual)
    site_destino_label = (
        current_app.config["FC_DATABASES"].get(site_destino_fc, {}).get("label", site_destino_fc)
        if site_destino_fc else None
    )
    return render_template(
        "atualizar.html",
        cargos=CARGOS,
        cargos_cadastro=CARGOS_CADASTRO,
        areas=AREAS,
        turnos=TURNOS,
        status_list=STATUS,
        processos=PROCESSOS,
        site_destino_fc=site_destino_fc,
        site_destino_label=site_destino_label,
        rh_ativos_liberado=fc_atual in RH_ATIVOS_FCS,
    )


@hc_bp.route("/dashboard")
@login_required
def dashboard():
    if not current_user.can_dashboard:
        abort(403)
    return render_template("dashboard_hc.html")


@hc_bp.route("/lc")
@login_required
def lc_page():
    if not current_user.can_lc_tree:
        abort(403)
    return render_template("lc_atual.html")


@hc_bp.route("/tree")
@login_required
def tree_page():
    if not current_user.can_lc_tree:
        abort(403)
    return render_template("tree.html", turnos=TURNOS)


def _ids_derrubados_no_turno(turno):
    try:
        from models.fclm_presenca import FCLMDerrubado
        limite = datetime.utcnow() - timedelta(hours=14)
        return {d.hc_id for d in FCLMDerrubado.query.filter_by(fc=get_current_fc(), turno=turno)
                .filter(FCLMDerrubado.derrubado_em >= limite).all()}
    except Exception:  # base sem a tabela (ou sem o bind GIG2): ninguém derrubado
        db.session.rollback()
        return set()


@hc_bp.route("/api/hc/tree")
@login_required
def tree_data():
    """Dados pra árvore de drag-and-drop (setor -> colaboradores) de um turno.
    Só mostra quem está "na operação" nesse momento (OPERACIONAL/Treinamento/
    Ausência/LS) - Licença, Férias, Desligado, OFF etc. não fazem sentido num
    board de posicionamento ao vivo. LS entra porque arrastar um card pra
    outro setor cria um empréstimo (ver PUT /api/hc/<id>) - a pessoa precisa
    continuar aparecendo, agora no setor de destino, senão o arrasto "some"
    com ela da árvore."""
    if not current_user.can_lc_tree:
        return jsonify({"erro": "Acesso negado."}), 403

    turno = (request.args.get("turno") or "BLUE DAY").strip().upper()
    if turno not in TURNOS:
        turno = "BLUE DAY"

    # VTE também: está trabalhando neste turno (HE), no setor de destino - e
    # pode ser VTE em cima de um LS (status_extra).
    colaboradores = HCGig2.query.filter(
        HCGig2.status.in_(["OPERACIONAL", "Treinamento", "Ausência", "LS", "VTE"]),
        or_(HCGig2.turno == turno, HCGig2.turno == "ADM"),
    ).order_by(HCGig2.nome_completo.asc()).all()

    # Pedido do usuário (18/12/2026): o Tree é só da operação - setores
    # operacionais e cargos AA/PIT. Os demais setores/cargos (e quem está sem
    # setor) não aparecem nem nos filtros.
    colaboradores = [
        c for c in colaboradores
        if _cargo_eh(c.cargo, *CARGOS_DASHBOARD) and _area_operacional(c.area)
    ]
    # Derrubados na auditoria (pendurados no FCLM, ex.: Time Off Task): saem da
    # árvore até alguém desfazer - ficam em "Pendurados para tratar".
    derrubados = _ids_derrubados_no_turno(turno)
    colaboradores = [c for c in colaboradores if c.id not in derrubados]
    areas = {area: [] for area in AREAS if area in AREAS_OPERACIONAIS}
    for colaborador in colaboradores:
        areas[(colaborador.area or "").strip().upper()].append(colaborador.to_dict())

    # Só manda pro front as áreas com gente - evita colunas vazias poluindo a árvore.
    areas_com_gente = {area: itens for area, itens in areas.items() if itens}

    return jsonify({
        "turno": turno,
        "areas": areas_com_gente,
        "total": len(colaboradores),
        "pode_mover": bool(current_user.can_edit),
        "derrubados": len(derrubados),
    })


@hc_bp.route("/pendencias")
@login_required
def pendencias_page():
    if not current_user.can_edit:
        abort(403)
    return render_template("pendencias.html")


@hc_bp.route("/historico")
@login_required
def historico_page():
    if not current_user.can_historico:
        abort(403)
    return render_template("historico.html", cargos=CARGOS, areas=AREAS, turnos=TURNOS, status_list=STATUS)


# ── API: Colaboradores ─────────────────────────────────────────


@hc_bp.route("/api/hc", methods=["GET"])
@login_required
def listar_colaboradores():
    _reset_chamada_por_virada_de_turno()
    termo = request.args.get("q", "").strip()
    query = HCGig2.query

    if termo:
        like = f"%{termo}%"
        query = query.filter(
            or_(
                HCGig2.nome_completo.ilike(like),
                HCGig2.login.ilike(like),
                HCGig2.cargo.ilike(like),
                HCGig2.area.ilike(like),
                HCGig2.turno.ilike(like),
                HCGig2.status.ilike(like),
            )
        )

    registros = query.order_by(HCGig2.nome_completo.asc()).all()

    _aplicar_regra_hc_atual(registros)

    return jsonify([r.to_dict() for r in registros])


@hc_bp.route("/api/hc/ferias/<login>", methods=["GET"])
@hc_bp.route("/api/hc/ferias", methods=["GET"])
@login_required
def consultar_ferias(login=None):
    """Dia que o colaborador SAI de férias/licença e o dia que VOLTA.
    Uso: /api/hc/ferias/<login>  ou  /api/hc/ferias?login=<login>"""
    login = (login or request.args.get("login") or "").strip().lower()
    if not login:
        return jsonify({"erro": "Informe o login: /api/hc/ferias/<login>"}), 400

    hc = HCGig2.query.filter(
        db.func.lower(db.func.trim(HCGig2.login)) == login
    ).first()
    if not hc:
        return jsonify({"erro": f"Nenhum colaborador com login '{login}'."}), 404

    # Ativa status agendado se a data já chegou (mesma regra do resto do sistema).
    _aplicar_regra_hc_atual([hc])

    hoje = date.today()
    if hc.status in ("Férias", "Licença"):
        tipo, situacao = hc.status, "em_andamento"
    elif hc.status_agendado in ("Férias", "Licença"):
        tipo, situacao = hc.status_agendado, "agendado"
    elif hc.status == "OFF" and hc.off_origem in ("Férias", "Licença"):
        tipo, situacao = hc.off_origem, "pendente_sem_data"
    else:
        tipo, situacao = None, "sem_afastamento"

    sai = hc.data_inicio_licenca
    volta = hc.data_fim_licenca
    dias = (volta - sai).days if sai and volta else None
    dias_ate_voltar = (volta - hoje).days if volta else None

    return jsonify({
        "login": hc.login,
        "nome_completo": hc.nome_completo,
        "cargo": hc.cargo,
        "area": hc.area or "",
        "turno": hc.turno or "",
        "status_atual": hc.status,
        "status_agendado": hc.status_agendado or "",
        "tipo": tipo or "",
        "situacao": situacao,
        "sai_em": sai.strftime("%Y-%m-%d") if sai else None,
        "volta_em": volta.strftime("%Y-%m-%d") if volta else None,
        "dias_afastado": dias,
        "dias_ate_voltar": dias_ate_voltar,
        "hoje": hoje.strftime("%Y-%m-%d"),
    })


@hc_bp.route("/api/hc", methods=["POST"])
@login_required
def novo_colaborador():
    if not current_user.can_add_colaborador:
        return jsonify({"erro": "Sem permissao para cadastrar colaborador."}), 403
    data = request.get_json() or {}

    login = (data.get("login") or "").strip() or None

    if login:
        existente = HCGig2.query.filter_by(login=login).first()
        if existente:
            return jsonify({"erro": "Já existe colaborador com esse login."}), 409

    cargo_bruto = data.get("cargo")
    colaborador = HCGig2(
        nome_completo=(data.get("nome_completo") or "").strip(),
        login=login,
        cargo=_formatar_cargo(cargo_bruto),
        pit_trainee=_cargo_normalizado(cargo_bruto) == "PIT TRAINEE",
        area=(data.get("area") or "").strip() or None,
        turno=None,
        status="Treinamento",
        presente_fc=_parse_bool(data.get("presente_fc"), default=True),
        presenca_manual="presente_fc" in data,
        job=_formatar_job(data.get("job")),
        hora_extra_turno=_formatar_turno_extra(data.get("hora_extra_turno")),
        treinamento_inicio_em=date.today(),
    )
    colaborador.turno = _turno_inicial(data.get("turno"))

    if not colaborador.nome_completo or not colaborador.cargo:
        return jsonify({"erro": "Nome e cargo são obrigatórios."}), 400

    db.session.add(colaborador)
    db.session.flush()  # get id before commit

    _registrar(
        "adicao",
        colaborador,
        f"Novo colaborador cadastrado: {colaborador.nome_completo} ({colaborador.cargo})",
        dados_nov=json.dumps({
            "nome_completo": colaborador.nome_completo,
            "login": colaborador.login or "",
            "cargo": colaborador.cargo_exibicao(),
            "area": colaborador.area or "",
            "turno": colaborador.turno or "",
            "status": colaborador.status,
            "presente_fc": colaborador.presente_fc,
            "job": colaborador.job or "",
            "hora_extra_turno": colaborador.hora_extra_turno or "",
        }),
    )

    db.session.commit()
    return jsonify({"mensagem": "Colaborador cadastrado com sucesso.", "item": colaborador.to_dict()}), 201


# ── Cadastro em massa (planilha) ───────────────────────────────────────
# Colunas da aba "Cadastro" do template, na ordem. Chave = nome interno.
CADASTRO_MASSA_COLUNAS = [
    ("nome_completo", "Nome completo"),
    ("login", "Login"),
    ("cargo", "Cargo"),
    ("area", "Área"),
    ("turno", "Turno"),
    ("agencia", "Agência"),
]
CADASTRO_MASSA_ABA = "Cadastro"
CADASTRO_MASSA_MAX_LINHAS = 2000


def _valor_lista(valor, lista):
    """Casa o valor digitado com um item da lista oficial, ignorando
    maiúsculas/acentos/espaços extras. Devolve o item oficial ou None."""
    alvo = " ".join(_normalizar(valor).split())
    for item in lista:
        if " ".join(_normalizar(item).split()) == alvo:
            return item
    return None


def _celula_texto(valor):
    texto = "" if valor is None else str(valor).strip()
    return "" if texto.lower() in ("nan", "none") else texto


@hc_bp.route("/api/hc/cadastro-massa/template", methods=["GET"])
@login_required
def template_cadastro_massa():
    """Template .xlsx: aba 1 = Instruções (como preencher), aba 2 = Cadastro
    (onde vão os dados, com listas suspensas de Cargo/Área/Turno), aba 3 =
    Listas (valores aceitos - fonte das listas suspensas)."""
    if not current_user.can_add_colaborador:
        abort(403)

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    azul = PatternFill("solid", fgColor="0A4C78")
    branco_negrito = Font(bold=True, color="FFFFFF")

    wb = Workbook()

    # ── Aba 1: Instruções ──
    ins = wb.active
    ins.title = "Instruções"
    ins.column_dimensions["A"].width = 18
    ins.column_dimensions["B"].width = 14
    ins.column_dimensions["C"].width = 60
    ins.column_dimensions["D"].width = 26

    linhas = [
        ("CADASTRO EM MASSA — HC OVERVIEW", None),
        (f"Site: {get_current_fc()}  ·  O arquivo cadastra os colaboradores no site em que você está logado.", None),
        ("", None),
        ("COMO PREENCHER", "secao"),
        ("1. Preencha os dados na aba \"Cadastro\" — uma pessoa por linha, a partir da linha 2.", None),
        ("2. NÃO altere, renomeie nem mude a ordem dos cabeçalhos, e não renomeie a aba \"Cadastro\".", None),
        ("3. Cargo, Área e Turno têm lista suspensa — use sempre um valor da lista (os aceitos estão também na aba \"Listas\").", None),
        ("4. Salve como .xlsx e envie em Novo HC → Cadastro em massa.", None),
        ("", None),
        ("REGRAS DE VALIDAÇÃO", "secao"),
        ("• Se QUALQUER linha tiver erro, NADA é cadastrado. O sistema devolve a lista de erros com o número da linha — corrija e envie de novo.", None),
        ("• Login não pode repetir: nem dentro da planilha, nem com alguém que já existe no sistema.", None),
        ("• Linhas totalmente vazias são ignoradas.", None),
        (f"• Máximo de {CADASTRO_MASSA_MAX_LINHAS} linhas por arquivo.", None),
        ("", None),
        ("O QUE O SISTEMA FAZ SOZINHO", "secao"),
        ("• Todo colaborador entra com status Treinamento (vira OPERACIONAL automaticamente: 2 dias AA/Associado, 5 dias PIT).", None),
        ("• \"PIT Trainee\" é gravado e contado como PIT (só o rótulo muda na tela).", None),
        ("• Cada cadastro fica registrado no Histórico como Adição, com o seu usuário.", None),
        ("", None),
    ]
    for texto, tipo in linhas:
        ins.append([texto])
        celula = ins.cell(row=ins.max_row, column=1)
        if ins.max_row == 1:
            celula.font = Font(bold=True, size=14, color="0A4C78")
        elif tipo == "secao":
            celula.font = Font(bold=True, color="0A4C78")

    ins.append(["COLUNAS DA ABA \"CADASTRO\""])
    ins.cell(row=ins.max_row, column=1).font = Font(bold=True, color="0A4C78")
    ins.append(["Coluna", "Obrigatório", "Valores aceitos", "Exemplo"])
    for c in range(1, 5):
        cel = ins.cell(row=ins.max_row, column=c)
        cel.fill = azul
        cel.font = branco_negrito
    detalhes = [
        ("Nome completo", "SIM", "Nome como no crachá.", "Maria Souza Lima"),
        ("Login", "não", "Login Amazon. Único — não pode repetir.", "msouzal"),
        ("Cargo", "SIM", ", ".join(CARGOS_CADASTRO), "Associado"),
        ("Área", "não", ", ".join(AREAS), "INBOUND"),
        ("Turno", "não", ", ".join(TURNOS), "BLUE DAY"),
        ("Agência", "não", "Texto livre (agência de contratação).", "ID LOGISTICS"),
    ]
    for linha in detalhes:
        ins.append(list(linha))
        for c in range(1, 5):
            ins.cell(row=ins.max_row, column=c).alignment = Alignment(wrap_text=True, vertical="top")

    # ── Aba 3: Listas (fonte das listas suspensas) ──
    listas = wb.create_sheet("Listas")
    listas.append(["Cargo", "Área", "Turno"])
    for c in range(1, 4):
        cel = listas.cell(row=1, column=c)
        cel.fill = azul
        cel.font = branco_negrito
        listas.column_dimensions[cel.column_letter].width = 18
    maior = max(len(CARGOS_CADASTRO), len(AREAS), len(TURNOS))
    for i in range(maior):
        listas.append([
            CARGOS_CADASTRO[i] if i < len(CARGOS_CADASTRO) else None,
            AREAS[i] if i < len(AREAS) else None,
            TURNOS[i] if i < len(TURNOS) else None,
        ])

    # ── Aba 2: Cadastro (inserida entre Instruções e Listas) ──
    cad = wb.create_sheet(CADASTRO_MASSA_ABA, 1)
    cad.append([titulo for _, titulo in CADASTRO_MASSA_COLUNAS])
    larguras = [34, 16, 18, 18, 16, 22]
    for c, largura in enumerate(larguras, start=1):
        cel = cad.cell(row=1, column=c)
        cel.fill = azul
        cel.font = branco_negrito
        cad.column_dimensions[cel.column_letter].width = largura
    cad.freeze_panes = "A2"

    ultima = CADASTRO_MASSA_MAX_LINHAS + 1
    for coluna, lista_col, tamanho in (("C", "A", len(CARGOS_CADASTRO)), ("D", "B", len(AREAS)), ("E", "C", len(TURNOS))):
        dv = DataValidation(
            type="list",
            formula1=f"=Listas!${lista_col}$2:${lista_col}${tamanho + 1}",
            allow_blank=True,
            showErrorMessage=True,
            errorTitle="Valor inválido",
            error="Escolha um valor da lista (veja a aba Instruções).",
        )
        cad.add_data_validation(dv)
        dv.add(f"{coluna}2:{coluna}{ultima}")

    wb.active = 0
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=f"template_cadastro_massa_{_identificador_fc_exportacao()}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@hc_bp.route("/api/hc/cadastro-massa", methods=["POST"])
@login_required
def cadastro_massa():
    """Cadastra vários colaboradores de uma vez a partir do template. Valida
    TUDO antes de gravar: se uma linha tiver erro, nada é cadastrado e o
    usuário recebe a lista de erros por linha (mesmo número da planilha)."""
    if not current_user.can_add_colaborador:
        return jsonify({"erro": "Sem permissão para cadastrar colaboradores."}), 403

    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie o arquivo .xlsx do template."}), 400

    try:
        if (arquivo.filename or "").lower().endswith(".csv"):
            df = pd.read_csv(arquivo, dtype=str, sep=None, engine="python", encoding="utf-8-sig")
        else:
            abas = pd.read_excel(arquivo, sheet_name=None, dtype=str)
            df = abas.get(CADASTRO_MASSA_ABA)
            if df is None:
                return jsonify({"erro": f"Aba \"{CADASTRO_MASSA_ABA}\" não encontrada. Use o template e não renomeie a aba."}), 400
    except Exception as e:
        return jsonify({"erro": f"Erro ao ler o arquivo: {e}"}), 400

    # Casa cabeçalho pelo nome (tolerante a acento/maiúscula).
    mapa = {}
    for coluna in df.columns:
        for chave, titulo in CADASTRO_MASSA_COLUNAS:
            if _normalizar(coluna) == _normalizar(titulo):
                mapa[chave] = coluna
    faltando = [titulo for chave, titulo in CADASTRO_MASSA_COLUNAS if chave in ("nome_completo", "cargo") and chave not in mapa]
    if faltando:
        return jsonify({"erro": f"Cabeçalho obrigatório ausente: {', '.join(faltando)}. Use o template sem alterar os cabeçalhos."}), 400

    linhas_validas = []
    erros = []
    logins_vistos = {}

    for idx, row in df.iterrows():
        numero_linha = idx + 2  # linha 1 é o cabeçalho
        valores = {chave: _celula_texto(row.get(col)) for chave, col in mapa.items()}
        if not any(valores.values()):
            continue  # linha vazia

        problemas = []
        nome = valores.get("nome_completo", "")
        if not nome:
            problemas.append("Nome completo vazio")

        cargo_bruto = valores.get("cargo", "")
        cargo_oficial = _valor_lista(cargo_bruto, CARGOS_CADASTRO) if cargo_bruto else None
        if not cargo_bruto:
            problemas.append("Cargo vazio")
        elif not cargo_oficial:
            problemas.append(f"Cargo \"{cargo_bruto}\" inválido")

        area_bruta = valores.get("area", "")
        area_oficial = _valor_lista(area_bruta, AREAS) if area_bruta else None
        if area_bruta and not area_oficial:
            problemas.append(f"Área \"{area_bruta}\" inválida")

        turno_bruto = valores.get("turno", "")
        turno_oficial = _valor_lista(turno_bruto, TURNOS) if turno_bruto else None
        if turno_bruto and not turno_oficial:
            problemas.append(f"Turno \"{turno_bruto}\" inválido")

        login = valores.get("login", "")
        if login:
            chave_login = login.lower()
            if chave_login in logins_vistos:
                problemas.append(f"Login \"{login}\" repetido na planilha (também na linha {logins_vistos[chave_login]})")
            else:
                logins_vistos[chave_login] = numero_linha
                existe = HCGig2.query.filter(db.func.lower(db.func.trim(HCGig2.login)) == chave_login).first()
                if existe:
                    problemas.append(f"Login \"{login}\" já cadastrado no sistema ({existe.nome_completo})")

        if problemas:
            erros.append({"linha": numero_linha, "nome": nome or "—", "erros": problemas})
            continue

        linhas_validas.append({
            "nome_completo": nome,
            "login": login or None,
            "cargo_bruto": cargo_oficial,
            "area": area_oficial,
            "turno": turno_oficial,
            "agencia": valores.get("agencia") or None,
        })

    if len(linhas_validas) + len(erros) > CADASTRO_MASSA_MAX_LINHAS:
        return jsonify({"erro": f"Máximo de {CADASTRO_MASSA_MAX_LINHAS} linhas por arquivo."}), 400
    if erros:
        return jsonify({
            "erro": f"{len(erros)} linha(s) com erro — nada foi cadastrado. Corrija e envie de novo.",
            "erros": erros,
            "total_validas": len(linhas_validas),
        }), 400
    if not linhas_validas:
        return jsonify({"erro": "A planilha não tem nenhuma linha preenchida."}), 400

    hoje = date.today()
    for item in linhas_validas:
        colaborador = HCGig2(
            nome_completo=item["nome_completo"],
            login=item["login"],
            cargo=_formatar_cargo(item["cargo_bruto"]),
            pit_trainee=_cargo_normalizado(item["cargo_bruto"]) == "PIT TRAINEE",
            area=item["area"],
            turno=_turno_inicial(item["turno"]),
            agencia=item["agencia"],
            status="Treinamento",
            presente_fc=True,
            treinamento_inicio_em=hoje,
        )
        db.session.add(colaborador)
        db.session.flush()
        _registrar(
            "adicao",
            colaborador,
            f"Novo colaborador cadastrado (cadastro em massa): {colaborador.nome_completo} ({colaborador.cargo_exibicao()})",
            dados_nov=json.dumps({
                "nome_completo": colaborador.nome_completo,
                "login": colaborador.login or "",
                "cargo": colaborador.cargo_exibicao(),
                "area": colaborador.area or "",
                "turno": colaborador.turno or "",
                "agencia": colaborador.agencia or "",
                "status": colaborador.status,
            }),
        )

    db.session.commit()
    return jsonify({
        "mensagem": f"{len(linhas_validas)} colaborador(es) cadastrado(s) com sucesso.",
        "cadastrados": len(linhas_validas),
    }), 201


@hc_bp.route("/api/hc/<int:item_id>", methods=["PUT"])
@login_required
def atualizar_colaborador(item_id):
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissão para editar colaborador."}), 403
    colaborador = HCGig2.query.get_or_404(item_id)
    data = request.get_json() or {}

    if not current_user.can_edit_dados_cadastrais:
        # LC5: só o status (e os dados do próprio status - LS, licença,
        # desligamento) pode mudar. Ignora o que vier nos campos cadastrais e
        # mantém o valor atual. area/turno são reaproveitados abaixo como
        # "valor novo", então recebem o atual em vez de serem removidos;
        # cargo sai do payload pra não reavaliar o rótulo PIT Trainee.
        for campo in ("nome_completo", "login", "cargo", "agencia"):
            data.pop(campo, None)
        data["area"] = colaborador.area or ""
        data["turno"] = colaborador.turno or ""

    dados_ant = json.dumps({
        "nome_completo": colaborador.nome_completo,
        "login": colaborador.login or "",
        "cargo": colaborador.cargo_exibicao(),
        "area": colaborador.area or "",
        "turno": colaborador.turno or "",
        "agencia": colaborador.agencia or "",
        "status": colaborador.status,
        "status_agendado": colaborador.status_agendado or "",
        "off_origem": colaborador.off_origem or "",
        "causa_afastamento": colaborador.causa_afastamento or "",
        "status_temporario_inicio": colaborador.status_temporario_inicio.isoformat() if colaborador.status_temporario_inicio else "",
        "status_temporario_fim": colaborador.status_temporario_fim.isoformat() if colaborador.status_temporario_fim else "",
        "vte_area_origem": colaborador.vte_area_origem or "",
        "vte_turno_origem": colaborador.vte_turno_origem or "",
        "vte_area_destino": colaborador.vte_area_destino or "",
        "vte_turno_destino": colaborador.vte_turno_destino or "",
        "ls_retorno_data": colaborador.ls_retorno_data.isoformat() if colaborador.ls_retorno_data else "",
        "ls_retorno_em": colaborador.ls_retorno_em.isoformat() if colaborador.ls_retorno_em else "",
        "ls_area_origem": colaborador.ls_area_origem or "",
        "ls_turno_origem": colaborador.ls_turno_origem or "",
        "ls_ticket_id": colaborador.ls_ticket_id,
    })

    novo_login = (data.get("login") or "").strip() or None
    if novo_login and novo_login != colaborador.login:
        existe_login = HCGig2.query.filter(HCGig2.login == novo_login, HCGig2.id != item_id).first()
        if existe_login:
            return jsonify({"erro": "Já existe outro colaborador com esse login."}), 409

    novo_status = (data.get("status") or colaborador.status).strip()

    if novo_status in ("VTE", "VTO") and novo_status != colaborador.status:
        return jsonify({"erro": f"O status {novo_status} só pode ser aplicado pela validação de um ticket de RH."}), 400

    if colaborador.status == "LS" and colaborador.ls_site_origem and novo_status != "LS":
        # Empréstimo cruzado (outro banco): "voltar" exige mover o cadastro pro
        # banco de origem, o que esta edição genérica não faz. Usa o botão
        # dedicado "Retornar agora" (retornar_ls_antecipado), que trata isso.
        return jsonify({"erro": "Este colaborador está emprestado para outro site. Use o botão \"Retornar agora\" pra encerrar o empréstimo."}), 400

    status_anterior          = colaborador.status
    status_agendado_anterior = colaborador.status_agendado
    preserva_temporario = (
        novo_status == status_anterior
        and (status_anterior in ("VTE", "VTO") or colaborador.status_agendado in ("VTE", "VTO"))
    )

    if novo_status in ("Licença", "Férias"):
        descricao = (data.get("causa_afastamento") or "").strip()
        if not descricao:
            return jsonify({"erro": f"Descrição é obrigatória para status '{novo_status}'."}), 400

    if novo_status == "Desligado":
        descricao = (data.get("causa_afastamento") or "").strip()
        if not descricao:
            return jsonify({"erro": "Descrição é obrigatória para Desligamento."}), 400

    retorno_ls = None
    destino_ls = None
    area_origem_ls = None
    turno_origem_ls = None
    if novo_status == "LS":
        retorno_ls = _parse_date(data.get("ls_retorno_data"))
        destino_ls = (data.get("ls_area_destino") or data.get("area") or "").strip()
        if not retorno_ls:
            return jsonify({"erro": "Informe a data de retorno do LS."}), 400
        if retorno_ls < date.today():
            return jsonify({"erro": "A data de retorno do LS não pode estar no passado."}), 400
        if not destino_ls:
            return jsonify({"erro": "Selecione o setor de destino do LS."}), 400
        # Captura antes da atualizacao generica de area/turno abaixo.
        area_origem_ls = colaborador.ls_area_origem or colaborador.area
        turno_origem_ls = colaborador.ls_turno_origem or colaborador.turno

    colaborador.nome_completo = (data.get("nome_completo") or colaborador.nome_completo).strip()
    colaborador.login         = novo_login if novo_login else colaborador.login
    colaborador.cargo         = _formatar_cargo(data.get("cargo") or colaborador.cargo)
    if data.get("cargo"):
        # Só reavalia o rótulo "PIT Trainee" quando o cargo veio no payload (o
        # formulário de edição sempre manda); sem isso, mantém o que já estava.
        colaborador.pit_trainee = _cargo_normalizado(data.get("cargo")) == "PIT TRAINEE"
    # Só mexe em área/turno quando vieram no payload. O formulário do LIST
    # sempre manda (vazio = limpar); os botões do Tree (Ausência, LS) mandam só
    # o status - antes isso apagava setor e escala de quem recebia Ausência.
    if "area" in data:
        colaborador.area = (data.get("area") or "").strip() or None
    if "turno" in data:
        colaborador.turno = (data.get("turno") or "").strip() or None
    if "presente_fc" in data:
        colaborador.presente_fc = _parse_bool(data.get("presente_fc"), default=True)
        colaborador.presenca_manual = True
    colaborador.job           = _formatar_job(data.get("job", colaborador.job))
    colaborador.hora_extra_turno = _formatar_turno_extra(data.get("hora_extra_turno", colaborador.hora_extra_turno))
    if "agencia" in data:
        colaborador.agencia = (data.get("agencia") or "").strip() or None
    colaborador.causa_afastamento = (data.get("causa_afastamento") or "").strip() or None

    hoje = date.today()
    # Qualquer edição manual resolve uma eventual pendência de "OFF por prazo vencido".
    colaborador.off_origem = None

    # Licença/Férias/Desligado só passam a valer de fato quando a data marcada chega;
    # até lá o colaborador continua com o status atual e a mudança fica "agendada".
    if novo_status == "LS":
        # Reaplicar LS em quem já está emprestado conserva a origem inicial.
        area_origem = area_origem_ls
        turno_origem = turno_origem_ls
        if not area_origem:
            return jsonify({"erro": "O colaborador precisa ter um setor de origem para receber LS."}), 400
        if _area_normalizada(destino_ls) == _area_normalizada(area_origem):
            return jsonify({"erro": "O setor de destino do LS deve ser diferente do setor de origem."}), 400

        colaborador.limpar_status_temporario()
        colaborador.area = destino_ls
        colaborador.status = "LS"
        colaborador.status_agendado = None
        colaborador.data_inicio_licenca = None
        colaborador.data_fim_licenca = None
        colaborador.data_desligamento = None
        colaborador.data_inicio_ausencia = None
        colaborador.ls_retorno_data = retorno_ls
        # A data continua registrada para auditoria e validacao do ticket. O
        # retorno efetivo cai no proximo horario de virada do turno de ORIGEM
        # (Configuracao de Shifts em /usuarios) - ver _calcular_ls_retorno_em.
        colaborador.ls_retorno_em = _calcular_ls_retorno_em(retorno_ls, turno_origem)
        colaborador.ls_area_origem = area_origem
        colaborador.ls_turno_origem = turno_origem
        colaborador.ls_ticket_id = None
    elif novo_status in ("Licença", "Férias"):
        colaborador.limpar_status_temporario()
        data_inicio = _parse_date(data.get("data_inicio_licenca"))
        data_fim    = _parse_date(data.get("data_fim_licenca"))
        colaborador.data_inicio_licenca = data_inicio
        colaborador.data_fim_licenca    = data_fim
        colaborador.data_desligamento   = None
        if data_inicio and data_inicio > hoje:
            colaborador.status_agendado = novo_status
        else:
            colaborador.status = novo_status
            colaborador.status_agendado = None
    elif novo_status == "Desligado":
        colaborador.limpar_status_temporario()
        data_deslig = _parse_date(data.get("data_desligamento"))
        colaborador.data_desligamento   = data_deslig
        colaborador.data_inicio_licenca = None
        colaborador.data_fim_licenca    = None
        if data_deslig and data_deslig > hoje:
            colaborador.status_agendado = "Desligado"
        else:
            colaborador.status = novo_status
            colaborador.status_agendado = None
    elif preserva_temporario:
        colaborador.status = novo_status
    else:
        # Ao encerrar manualmente um LS (trocando o status pelo dropdown, sem usar
        # o botão "Retornar agora"), devolve pro setor/escala de origem - igual o
        # retorno automático faz (ver aplicar_status_por_data). Sem isso, os campos
        # de área/turno do formulário continuam com o destino do LS (é o que
        # aparecia pré-preenchido) e a origem some sem nunca ter sido aplicada.
        # Retornos agendados por tickets mantem status OPERACIONAL e nao entram aqui.
        if status_anterior == "LS":
            colaborador.area = colaborador.ls_area_origem or colaborador.area
            colaborador.turno = colaborador.ls_turno_origem or colaborador.turno
            colaborador.limpar_retorno_ls()
        colaborador.limpar_status_temporario()
        colaborador.status            = novo_status
        colaborador.status_agendado   = None
        colaborador.data_inicio_licenca = None
        colaborador.data_fim_licenca    = None
        colaborador.data_desligamento   = None
        if novo_status in ("Ausência", "Ausencia"):
            # Ausência dura 24h: marca hoje e a rotina automática devolve para
            # OPERACIONAL a partir do dia seguinte (ver aplicar_status_por_data).
            if status_anterior not in ("Ausência", "Ausencia") or not colaborador.data_inicio_ausencia:
                colaborador.data_inicio_ausencia = hoje
        else:
            colaborador.data_inicio_ausencia = None

    if colaborador.status == "Treinamento":
        colaborador.turno = _turno_inicial(colaborador.turno)
        if status_anterior != "Treinamento":
            # Novo ciclo de Treinamento (inclusive reaplicado manualmente bem
            # depois do cadastro original): reconta os dias a partir de hoje,
            # em vez de usar created_at (ver aplicar_status_por_data). É essa
            # conta antiga que fazia o status voltar sozinho pra OPERACIONAL
            # na mesma edição quando o colaborador já tinha sido cadastrado
            # há mais de 2/5 dias.
            colaborador.treinamento_inicio_em = hoje
    elif status_anterior == "Treinamento":
        colaborador.treinamento_inicio_em = None

    # Qualquer setor definido manualmente resolve a pendência de transferência
    # definitiva de site (ver transferir_colaborador_site / _pendencia_filtro).
    if colaborador.area:
        colaborador.pendente_transferencia_origem = None

    colaborador.aplicar_status_por_data()

    dados_nov = json.dumps({
        "nome_completo": colaborador.nome_completo,
        "login": colaborador.login or "",
        "cargo": colaborador.cargo_exibicao(),
        "area": colaborador.area or "",
        "turno": colaborador.turno or "",
        "agencia": colaborador.agencia or "",
        "status": colaborador.status,
        "status_agendado": colaborador.status_agendado or "",
        "presente_fc": colaborador.presente_fc,
        "job": colaborador.job or "",
        "hora_extra_turno": colaborador.hora_extra_turno or "",
        "causa_afastamento": colaborador.causa_afastamento or "",
        "status_temporario_inicio": colaborador.status_temporario_inicio.isoformat() if colaborador.status_temporario_inicio else "",
        "status_temporario_fim": colaborador.status_temporario_fim.isoformat() if colaborador.status_temporario_fim else "",
        "vte_area_origem": colaborador.vte_area_origem or "",
        "vte_turno_origem": colaborador.vte_turno_origem or "",
        "vte_area_destino": colaborador.vte_area_destino or "",
        "vte_turno_destino": colaborador.vte_turno_destino or "",
        "ls_retorno_data": colaborador.ls_retorno_data.isoformat() if colaborador.ls_retorno_data else "",
        "ls_retorno_em": colaborador.ls_retorno_em.isoformat() if colaborador.ls_retorno_em else "",
        "ls_area_origem": colaborador.ls_area_origem or "",
        "ls_turno_origem": colaborador.ls_turno_origem or "",
        "ls_ticket_id": colaborador.ls_ticket_id,
    })

    status_final = colaborador.status
    partes_status = []
    if status_anterior != status_final:
        partes_status.append(f"status: {status_anterior} → {status_final}")
    if status_agendado_anterior != colaborador.status_agendado:
        if colaborador.status_agendado:
            data_ref = (
                colaborador.data_desligamento
                if colaborador.status_agendado == "Desligado"
                else colaborador.data_inicio_licenca
            )
            data_txt = data_ref.strftime("%d/%m/%Y") if data_ref else "data indefinida"
            partes_status.append(f"{colaborador.status_agendado} agendado(a) para {data_txt}")
        else:
            partes_status.append("agendamento cancelado")
    antes_dict = _json_dict(dados_ant)
    depois_dict = _json_dict(dados_nov)
    partes_movimentacao = []
    if antes_dict.get("area") != depois_dict.get("area"):
        partes_movimentacao.append(f"setor: {antes_dict.get('area') or '-'} → {depois_dict.get('area') or '-'}")
    if antes_dict.get("turno") != depois_dict.get("turno"):
        partes_movimentacao.append(f"turno/escala: {antes_dict.get('turno') or '-'} → {depois_dict.get('turno') or '-'}")
    if antes_dict.get("agencia") != depois_dict.get("agencia"):
        partes_movimentacao.append(f"agência: {antes_dict.get('agencia') or '-'} → {depois_dict.get('agencia') or '-'}")
    houve_troca_cargo = antes_dict.get("cargo") != depois_dict.get("cargo")
    if houve_troca_cargo:
        partes_movimentacao.append(f"cargo: {antes_dict.get('cargo') or '-'} → {depois_dict.get('cargo') or '-'}")
    detalhes = partes_movimentacao + partes_status
    msg_status = f" ({'; '.join(detalhes)})" if detalhes else ""
    # Troca de cargo (ex.: Associado -> PIT, Associado -> PIT Trainee) vira o
    # próprio tipo "promocao", tendo prioridade sobre edição de status - fica
    # filtrável separado no Histórico, pra relatório de DD de promoções.
    if houve_troca_cargo:
        tipo = "promocao"
    elif partes_status:
        tipo = "edicao_status"
    else:
        tipo = "edicao"
    _registrar(
        tipo,
        colaborador,
        f"Colaborador atualizado: {colaborador.nome_completo}{msg_status}",
        dados_ant=dados_ant,
        dados_nov=dados_nov,
    )

    db.session.commit()
    return jsonify({"mensagem": "Colaborador atualizado com sucesso.", "item": colaborador.to_dict()})


@hc_bp.route("/api/hc/<int:item_id>/retornar-ls", methods=["POST"])
@login_required
def retornar_ls_antecipado(item_id):
    """'Puxar de volta' quem emprestou: retorna manualmente um colaborador em LS
    para o setor/escala de origem antes da data agendada, sem precisar esperar
    o prazo nem editar campo por campo. Espelha o que o retorno automático faz
    (ver aplicar_status_por_data), só que disparado na hora pelo botão no LIST."""
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissão para retornar colaboradores de LS."}), 403

    colaborador = HCGig2.query.get_or_404(item_id)
    if colaborador.ls_por_baixo() and not colaborador.ls_site_origem:
        # VTE em cima de LS: encerra só o LS. O VTE segue e, quando acabar, a
        # pessoa vai direto para a origem do LS.
        vte_origem_ant = (colaborador.vte_area_origem, colaborador.vte_turno_origem)
        colaborador.vte_area_origem = colaborador.ls_area_origem or colaborador.vte_area_origem
        colaborador.vte_turno_origem = colaborador.ls_turno_origem or colaborador.vte_turno_origem
        ls_ticket_id_ant = colaborador.ls_ticket_id
        colaborador.limpar_retorno_ls()
        _registrar(
            "retorno_ls", colaborador,
            (f"Retorno manual do LS #{ls_ticket_id_ant or 'manual'} durante um VTE: o VTE continua e, ao acabar, "
             f"volta para {colaborador.vte_area_origem or '-'} / {colaborador.vte_turno_origem or '-'}"),
            dados_ant=json.dumps({"vte_area_origem": vte_origem_ant[0] or "", "vte_turno_origem": vte_origem_ant[1] or ""}),
            dados_nov=json.dumps({"vte_area_origem": colaborador.vte_area_origem or "", "vte_turno_origem": colaborador.vte_turno_origem or ""}),
        )
        db.session.commit()
        return jsonify({"mensagem": "LS encerrado. O VTE continua e, quando acabar, volta para o setor de origem.",
                        "item": colaborador.to_dict()})
    if colaborador.status != "LS":
        return jsonify({"erro": "Este colaborador não está em LS."}), 400

    retorno_previsto = colaborador.ls_retorno_data
    prazo_txt = retorno_previsto.strftime("%d/%m/%Y") if retorno_previsto else "-"

    if colaborador.ls_site_origem:
        # Empréstimo cruzado (outro banco) - "voltar" aqui significa mover o
        # cadastro de volta pro banco de origem, não só trocar área/turno.
        origem_fc = colaborador.ls_site_origem
        fc_databases = current_app.config["FC_DATABASES"]
        origem_label = fc_databases.get(origem_fc, {}).get("label", origem_fc)
        atual_label = fc_databases.get(get_current_fc(), {}).get("label", get_current_fc())
        campos_origem = dict(
            nome_completo=colaborador.nome_completo,
            login=colaborador.login,
            cargo=colaborador.cargo,
            pit_trainee=colaborador.pit_trainee,
            area=colaborador.ls_area_origem,
            turno=colaborador.ls_turno_origem,
            status="OPERACIONAL",
            job=colaborador.job,
            presente_fc=True,
            presenca_manual=False,
        )
        try:
            _mover_colaborador_entre_bancos(
                colaborador, origem_fc, campos_origem,
                descricao_saida=f"Retorno manual do empréstimo antes do prazo (previsto para {prazo_txt}): enviado de volta para {origem_label}.",
                descricao_chegada=(
                    f"Retorno manual do empréstimo de {atual_label} antes do prazo: setor/escala restaurados "
                    f"({colaborador.ls_area_origem or '-'} / {colaborador.ls_turno_origem or '-'})."
                ),
                tipo="retorno_ls",
            )
        except Exception as e:
            return jsonify({"erro": f"Falha ao retornar para {origem_label}: {e}"}), 500
        db.session.commit()
        return jsonify({"mensagem": f"Colaborador retornado do empréstimo para {origem_label} com sucesso."})

    area_ant = colaborador.area
    turno_ant = colaborador.turno
    ls_ticket_id_ant = colaborador.ls_ticket_id

    colaborador.area = colaborador.ls_area_origem or colaborador.area
    colaborador.turno = colaborador.ls_turno_origem or colaborador.turno
    colaborador.status = "OPERACIONAL"
    colaborador.limpar_retorno_ls()

    _registrar(
        "retorno_ls",
        colaborador,
        (
            f"Retorno manual do LS #{ls_ticket_id_ant or 'manual'} antes do prazo (previsto para {prazo_txt}): "
            f"setor/escala {area_ant or '-'} / {turno_ant or '-'} → {colaborador.area or '-'} / {colaborador.turno or '-'}"
        ),
        dados_ant=json.dumps({"status": "LS", "area": area_ant or "", "turno": turno_ant or ""}),
        dados_nov=json.dumps({"status": "OPERACIONAL", "area": colaborador.area or "", "turno": colaborador.turno or ""}),
    )
    db.session.commit()
    return jsonify({"mensagem": "Colaborador retornado do LS com sucesso.", "item": colaborador.to_dict()})


@hc_bp.route("/api/hc/<int:item_id>/emprestimo-site", methods=["POST"])
@login_required
def emprestimo_ls_cruzado(item_id):
    """Empréstimo (LS) TEMPORÁRIO entre os bancos-irmãos CNF2 e IXD - CNF2:
    funciona igual o LS normal - mesma regra de retorno (na data marcada, ou
    24h depois se for hoje) - só que, como os dois sites vivem em bancos
    separados, o colaborador migra fisicamente pro banco do site de destino
    enquanto durar o empréstimo, e volta sozinho pro banco de origem quando o
    prazo chega (ver retorno_ls_cruzado_devido / _aplicar_regra_hc_atual)."""
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissão para emprestar colaboradores."}), 403

    origem_fc = get_current_fc()
    destino_fc = SITE_TRANSFER_PARTNER.get(origem_fc)
    if not destino_fc:
        return jsonify({"erro": "Empréstimo entre sites só está disponível entre CNF2 e IXD - CNF2."}), 400

    data = request.get_json(silent=True) or {}
    destino_solicitado = (data.get("destino_fc") or "").strip().upper()
    if destino_solicitado != destino_fc:
        return jsonify({"erro": "Site de destino inválido para esta operação."}), 400

    area_destino = (data.get("area_destino") or "").strip()
    if not area_destino:
        return jsonify({"erro": "Selecione o setor de destino do empréstimo."}), 400

    retorno = _parse_date(data.get("ls_retorno_data"))
    if not retorno:
        return jsonify({"erro": "Informe a data de retorno do empréstimo."}), 400
    hoje = date.today()
    if retorno < hoje:
        return jsonify({"erro": "A data de retorno não pode estar no passado."}), 400

    colaborador = HCGig2.query.get_or_404(item_id)
    if colaborador.status == "LS":
        return jsonify({"erro": "Este colaborador já está em LS. Finalize o empréstimo atual antes de abrir outro."}), 400

    area_origem = colaborador.area
    turno_origem = colaborador.turno
    if not area_origem:
        return jsonify({"erro": "O colaborador precisa ter um setor de origem para ser emprestado."}), 400

    # Mesma regra do LS normal: retorna no próximo horário de virada do turno
    # de origem (Configuração de Shifts em /usuarios) - ver _calcular_ls_retorno_em.
    ls_retorno_em = _calcular_ls_retorno_em(retorno, turno_origem)

    fc_databases = current_app.config["FC_DATABASES"]
    origem_label = fc_databases.get(origem_fc, {}).get("label", origem_fc)
    destino_label = fc_databases.get(destino_fc, {}).get("label", destino_fc)

    campos_destino = dict(
        nome_completo=colaborador.nome_completo,
        login=colaborador.login,
        cargo=colaborador.cargo,
        pit_trainee=colaborador.pit_trainee,
        area=area_destino,
        turno=colaborador.turno,
        status="LS",
        job=colaborador.job,
        presente_fc=True,
        presenca_manual=False,
        ls_retorno_data=retorno,
        ls_retorno_em=ls_retorno_em,
        ls_area_origem=area_origem,
        ls_turno_origem=turno_origem,
        ls_site_origem=origem_fc,
    )

    try:
        _mover_colaborador_entre_bancos(
            colaborador, destino_fc, campos_destino,
            descricao_saida=(
                f"Empréstimo (LS) enviado para {destino_label} / {area_destino}; "
                f"retorno previsto para {retorno.strftime('%d/%m/%Y')}."
            ),
            descricao_chegada=(
                f"Empréstimo (LS) recebido de {origem_label} / {area_origem or '-'} / {turno_origem or '-'}; "
                f"retorno previsto para {retorno.strftime('%d/%m/%Y')}."
            ),
            tipo="agendamento_ls",
            dados_ant_saida=json.dumps({"status": "OPERACIONAL", "area": area_origem or "", "turno": turno_origem or ""}),
            dados_nov_saida=json.dumps({"status": "LS", "destino_fc": destino_fc, "area": area_destino}),
        )
    except Exception as e:
        return jsonify({"erro": f"Falha ao emprestar para {destino_label}: {e}"}), 500

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({
            "erro": (
                f"O colaborador já foi criado em {destino_label}, mas houve falha ao remover o "
                f"registro original em {origem_label}: {e}. Verifique manualmente para evitar duplicidade."
            )
        }), 500

    return jsonify({
        "mensagem": (
            f"Colaborador emprestado para {destino_label} / {area_destino}, "
            f"com retorno previsto para {retorno.strftime('%d/%m/%Y')}."
        )
    })


@hc_bp.route("/api/hc/<int:item_id>/transferencia-site", methods=["POST"])
@login_required
def transferir_colaborador_site(item_id):
    """Transferência DEFINITIVA de cadastro entre os bancos-irmãos CNF2 e
    IXD - CNF2 (troca de site, não um empréstimo/LS temporário): o colaborador
    sai do banco do site atual e é recriado no banco do site de destino, sem
    setor definido (fica em Pendências lá até alguém preencher a área). Fica
    registrado como 'transferencia_operacao' no histórico dos dois lados."""
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissão para transferir colaboradores."}), 403

    origem_fc = get_current_fc()
    destino_fc = SITE_TRANSFER_PARTNER.get(origem_fc)
    if not destino_fc:
        return jsonify({"erro": "Transferência definitiva de site só está disponível entre CNF2 e IXD - CNF2."}), 400

    data = request.get_json(silent=True) or {}
    destino_solicitado = (data.get("destino_fc") or "").strip().upper()
    if destino_solicitado != destino_fc:
        return jsonify({"erro": "Site de destino inválido para esta operação."}), 400

    colaborador = HCGig2.query.get_or_404(item_id)

    fc_databases = current_app.config["FC_DATABASES"]
    origem_label = fc_databases.get(origem_fc, {}).get("label", origem_fc)
    destino_label = fc_databases.get(destino_fc, {}).get("label", destino_fc)

    campos_destino = dict(
        nome_completo=colaborador.nome_completo,
        login=colaborador.login,
        cargo=colaborador.cargo,
        pit_trainee=colaborador.pit_trainee,
        area=None,
        turno=colaborador.turno,
        status="OPERACIONAL",
        job=colaborador.job,
        presente_fc=True,
        presenca_manual=False,
        pendente_transferencia_origem=origem_label,
    )

    try:
        _mover_colaborador_entre_bancos(
            colaborador, destino_fc, campos_destino,
            descricao_saida=f"Transferência de operação: enviado para {destino_label} (login {colaborador.login or '-'}).",
            descricao_chegada=f"Transferência de operação: recebido de {origem_label}. Aguardando definição de setor.",
            tipo="transferencia_operacao",
            dados_ant_saida=json.dumps({
                "area": colaborador.area or "",
                "turno": colaborador.turno or "",
                "status": colaborador.status,
            }),
            dados_nov_saida=json.dumps({"status": "TRANSFERIDO", "destino_fc": destino_fc}),
        )
    except Exception as e:
        return jsonify({"erro": f"Falha ao transferir para {destino_label}: {e}"}), 500

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({
            "erro": (
                f"O colaborador já foi criado em {destino_label}, mas houve falha ao remover o "
                f"registro original em {origem_label}: {e}. Verifique manualmente para evitar duplicidade."
            )
        }), 500

    return jsonify({
        "mensagem": (
            f"Colaborador transferido definitivamente para {destino_label}. "
            f"Ele aparece em Pendências lá aguardando definição de setor."
        )
    })


@hc_bp.route("/api/hc/<int:item_id>", methods=["DELETE"])
@login_required
def excluir_colaborador(item_id):
    if not current_user.can_delete:
        return jsonify({"erro": "Sem permissão para excluir colaboradores."}), 403
    colaborador = HCGig2.query.get_or_404(item_id)
    nome = colaborador.nome_completo

    # If terminated, archive before deleting
    if colaborador.status == "Desligado":
        from models.historico import HistoricoOperacional
        try:
            u_login = current_user.login if current_user.is_authenticated else "sistema"
        except Exception:
            u_login = "sistema"

        hist = HistoricoOperacional(
            hc_id_original=colaborador.id,
            nome_completo=colaborador.nome_completo,
            login=colaborador.login,
            cargo=colaborador.cargo,
            area=colaborador.area,
            turno=colaborador.turno,
            status_final=colaborador.status,
            data_desligamento=colaborador.data_desligamento,
            data_inicio_licenca=colaborador.data_inicio_licenca,
            data_fim_licenca=colaborador.data_fim_licenca,
            causa=colaborador.causa_afastamento,
            data_criacao_original=colaborador.created_at,
            arquivado_por=u_login,
        )
        db.session.add(hist)

    _registrar(
        "exclusao",
        colaborador,
        f"Colaborador removido: {colaborador.nome_completo} ({colaborador.cargo} | {colaborador.status})",
        dados_ant=json.dumps(colaborador.to_dict()),
    )

    db.session.delete(colaborador)
    db.session.commit()
    return jsonify({"mensagem": f"Colaborador '{nome}' excluído com sucesso."})


# ── API: Pendências ────────────────────────────────────────────


@hc_bp.route("/api/hc/<int:item_id>/alocacao", methods=["PATCH"])
@login_required
def atualizar_alocacao(item_id):
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissao para atualizar alocacao."}), 403

    colaborador = HCGig2.query.get_or_404(item_id)
    data = request.get_json() or {}

    dados_ant = json.dumps({
        "presente_fc": colaborador.presente_fc,
        "job": colaborador.job or "",
        "hora_extra_turno": colaborador.hora_extra_turno or "",
    })

    if "presente_fc" in data:
        colaborador.presente_fc = _parse_bool(data.get("presente_fc"), default=True)
        colaborador.presenca_manual = True
    if "job" in data:
        colaborador.job = _formatar_job(data.get("job"))
    if "hora_extra_turno" in data:
        colaborador.hora_extra_turno = _formatar_turno_extra(data.get("hora_extra_turno"))

    dados_nov = json.dumps({
        "presente_fc": colaborador.presente_fc,
        "job": colaborador.job or "",
        "hora_extra_turno": colaborador.hora_extra_turno or "",
    })

    _registrar(
        "edicao",
        colaborador,
        f"Chamada/job/hora extra atualizados: {colaborador.nome_completo}",
        dados_ant=dados_ant,
        dados_nov=dados_nov,
    )

    db.session.commit()
    return jsonify({"mensagem": "Alocacao atualizada.", "item": colaborador.to_dict()})


@hc_bp.route("/api/hc/pendencias", methods=["GET"])
@login_required
def listar_pendencias():
    hoje = date.today()
    weekday = hoje.weekday()
    _aplicar_regra_hc_atual(HCGig2.query.all(), hoje=hoje)

    # Next Tuesday (or today if Tuesday)
    if weekday <= 1:
        days_to_tuesday = 1 - weekday
    else:
        days_to_tuesday = 8 - weekday
    proxima_terca = hoje + timedelta(days=days_to_tuesday)
    prazo_vencido = weekday > 1

    pendentes = HCGig2.query.filter(_pendencia_filtro()).order_by(HCGig2.nome_completo.asc()).all()
    tickets = _tickets_visiveis()
    total_tickets = len(tickets) if tickets is not None else 0

    def _pendencia_tipo(p):
        if p.status == "OPERACIONAL" and p.cargo == "PIT" and not p.turno:
            return "turno"
        if p.pendente_transferencia_origem:
            return "setor"
        return "data"

    return jsonify({
        "pendencias": [
            {
                **p.to_dict(),
                "pendencia_tipo": _pendencia_tipo(p),
            }
            for p in pendentes
        ],
        "total": len(pendentes) + total_tickets,
        "total_colaboradores": len(pendentes),
        "total_tickets": total_tickets,
        "prazo": proxima_terca.strftime("%d/%m/%Y"),
        "prazo_vencido": prazo_vencido,
    })


@hc_bp.route("/api/hc/tickets-pendentes", methods=["GET"])
@login_required
def listar_tickets_pendentes():
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissao."}), 403

    arquivados = _parse_bool(request.args.get("arquivados"), default=False)
    visiveis = _tickets_visiveis(arquivados=arquivados)
    if visiveis is None:
        return jsonify({"tickets": [], "total": 0, "integracao_disponivel": False})

    itens = []
    for t in visiveis:
        item = t.to_dict()
        item["resolver_url"] = _ticket_resolver_url(t)
        item["progresso"] = len(_acoes_validas_ticket(t))
        item["quantidade_necessaria"] = max(t.amount or 1, 1)
        if t.is_transferencia:
            item["origem_escala"] = _ticket_escala_lado(
                t.source_responsible_login, t.source_shift_name, t.source_shift_key
            )
            item["destino_escala"] = _ticket_escala_lado(
                t.responsible_login, t.shift_name, t.shift_key
            )
            src_cargo = _formatar_cargo(t.source_labor_type) or (t.source_labor_type or "").strip()
            dst_cargo = _formatar_cargo(t.labor_type) or (t.labor_type or "").strip()
            if src_cargo and dst_cargo and src_cargo.lower() != dst_cargo.lower():
                item["cargo_label"] = f"{src_cargo} → {dst_cargo}"
            else:
                item["cargo_label"] = src_cargo or dst_cargo
        else:
            item["origem_escala"] = ""
            item["destino_escala"] = _ticket_escala_lado(
                t.responsible_login, t.shift_name, t.shift_key
            )
            item["cargo_label"] = _formatar_cargo(t.labor_type) or (t.labor_type or "").strip()
        itens.append(item)

    return jsonify({
        "tickets": itens,
        "total": len(itens),
        "integracao_disponivel": True,
        "arquivados": arquivados,
        "pode_gerenciar": current_user.is_hard_expert,   # arquivar / cancelar (Planning)
        "pode_ver_arquivados": current_user.is_admin,    # EXPERT+ ve a aba de arquivados
    })


@hc_bp.route("/api/hc/tickets/<int:premise_id>/arquivar", methods=["POST"])
@login_required
def arquivar_ticket(premise_id):
    """Arquiva/desarquiva um ticket (botao -/+). So' o time de Planning (LC-HARD-EXPERT).
    Ticket arquivado some das Pendencias do owner; EXPERT ve so' leitura na aba
    'Arquivados' e nao pode validar/resolver."""
    if not current_user.is_hard_expert:
        return jsonify({"erro": "Somente o time de Planning (LC-HARD-EXPERT) pode arquivar tickets."}), 403
    ticket = Ticket.query.get(premise_id)
    if ticket is None:
        return jsonify({"erro": "Ticket nao encontrado."}), 404

    data = request.get_json(silent=True) or {}
    arquivar = _parse_bool(data.get("arquivar"), default=not bool(ticket.hcview_arquivado))
    ticket.hcview_arquivado = arquivar
    ticket.hcview_arquivado_por = current_user.login if arquivar else None
    ticket.hcview_arquivado_em = datetime.utcnow() if arquivar else None
    # Desarquivar na mão ou arquivar de novo cancela um agendamento antigo -
    # um novo precisa ser programado do zero se for o caso.
    ticket.hcview_desarquivar_em = None
    ticket.hcview_desarquivar_agendado_por = None
    db.session.commit()
    return jsonify({
        "mensagem": "Ticket arquivado." if arquivar else "Ticket desarquivado.",
        "arquivado": arquivar,
    })


@hc_bp.route("/api/hc/tickets/<int:premise_id>/programar-desarquivamento", methods=["POST"])
@login_required
def programar_desarquivamento_ticket(premise_id):
    """Planning (LC-HARD-EXPERT) programa dia/hora pro ticket voltar sozinho a
    ficar ativo pro shift, sem precisar ninguém desarquivar na mão depois (ver
    _processar_desarquivamentos_programados, rodado a cada listagem de tickets).
    Chamar sem 'em' cancela um agendamento existente."""
    if not current_user.is_hard_expert:
        return jsonify({"erro": "Somente o time de Planning (LC-HARD-EXPERT) pode programar desarquivamento."}), 403
    ticket = Ticket.query.get(premise_id)
    if ticket is None:
        return jsonify({"erro": "Ticket nao encontrado."}), 404
    if not ticket.hcview_arquivado:
        return jsonify({"erro": "Só é possível programar desarquivamento de um ticket arquivado."}), 400

    data = request.get_json(silent=True) or {}
    em_bruto = (data.get("em") or "").strip()

    if not em_bruto:
        ticket.hcview_desarquivar_em = None
        ticket.hcview_desarquivar_agendado_por = None
        db.session.commit()
        return jsonify({"mensagem": "Agendamento de desarquivamento cancelado.", "item": ticket.to_dict()})

    try:
        data_hora_local = datetime.fromisoformat(em_bruto)
    except ValueError:
        return jsonify({"erro": "Data/hora inválida."}), 400
    if data_hora_local.tzinfo is None:
        data_hora_local = data_hora_local.replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
    if data_hora_local <= datetime.now(ZoneInfo("America/Sao_Paulo")):
        return jsonify({"erro": "A data/hora programada precisa ser no futuro."}), 400

    ticket.hcview_desarquivar_em = data_hora_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    ticket.hcview_desarquivar_agendado_por = current_user.login
    db.session.commit()
    return jsonify({
        "mensagem": f"Desarquivamento programado para {data_hora_local.strftime('%d/%m/%Y %H:%M')}.",
        "item": ticket.to_dict(),
    })


def _ids_premissa_do_payload(data, chave="premise_ids"):
    ids = []
    for valor in (data.get(chave) or []):
        try:
            ids.append(int(valor))
        except (TypeError, ValueError):
            continue
    return list(dict.fromkeys(ids))


@hc_bp.route("/api/hc/tickets/arquivar-em-massa", methods=["POST"])
@login_required
def arquivar_tickets_em_massa():
    """Botao 'Arquivar todas' das Pendencias: arquiva de uma vez os tickets que
    o Planning (LC-HARD-EXPERT) esta vendo na lista (filtros ja aplicados no front).
    Mesma regra do arquivar individual: zera qualquer agendamento antigo."""
    if not current_user.is_hard_expert:
        return jsonify({"erro": "Somente o time de Planning (LC-HARD-EXPERT) pode arquivar tickets."}), 403
    ids = _ids_premissa_do_payload(request.get_json(silent=True) or {})
    if not ids:
        return jsonify({"erro": "Nenhum ticket informado."}), 400

    agora = datetime.utcnow()
    arquivados = 0
    for ticket in Ticket.query.filter(Ticket.premise_id.in_(ids)).all():
        if ticket is None or ticket.hcview_arquivado or ticket.hcview_cancelado or ticket.hcview_resolvido:
            continue
        ticket.hcview_arquivado = True
        ticket.hcview_arquivado_por = current_user.login
        ticket.hcview_arquivado_em = agora
        ticket.hcview_desarquivar_em = None
        ticket.hcview_desarquivar_agendado_por = None
        arquivados += 1
    db.session.commit()
    return jsonify({"mensagem": f"{arquivados} ticket(s) arquivado(s).", "arquivados": arquivados})


@hc_bp.route("/api/hc/tickets/programar-desarquivamento-em-massa", methods=["POST"])
@login_required
def programar_desarquivamento_em_massa():
    """Botao 'Programar todas' da aba Arquivados: ativa de uma vez o
    desarquivamento automatico de cada ticket, cada um com a sua data/hora
    (a sugestao pre-preenchida ou a que o Planning ajustou no campo).
    Payload: {"itens": [{"premise_id": 1, "em": "2026-12-03T05:00"}, ...]}."""
    if not current_user.is_hard_expert:
        return jsonify({"erro": "Somente o time de Planning (LC-HARD-EXPERT) pode programar desarquivamento."}), 403
    itens = (request.get_json(silent=True) or {}).get("itens") or []
    if not itens:
        return jsonify({"erro": "Nenhum ticket informado."}), 400

    fuso = ZoneInfo("America/Sao_Paulo")
    agora_local = datetime.now(fuso)
    datas = {}
    erros = []
    for item in itens:
        try:
            pid = int(item.get("premise_id"))
        except (TypeError, ValueError, AttributeError):
            continue
        em_bruto = str(item.get("em") or "").strip()
        if not em_bruto:
            erros.append({"premise_id": pid, "erro": "Sem data/hora."})
            continue
        try:
            data_hora_local = datetime.fromisoformat(em_bruto)
        except ValueError:
            erros.append({"premise_id": pid, "erro": "Data/hora inválida."})
            continue
        if data_hora_local.tzinfo is None:
            data_hora_local = data_hora_local.replace(tzinfo=fuso)
        if data_hora_local <= agora_local:
            erros.append({"premise_id": pid, "erro": "Data/hora no passado."})
            continue
        datas[pid] = data_hora_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    programados = 0
    if datas:
        for ticket in Ticket.query.filter(Ticket.premise_id.in_(list(datas))).all():
            if ticket is None:
                continue
            if not ticket.hcview_arquivado:
                erros.append({"premise_id": ticket.premise_id, "erro": "Ticket não está arquivado."})
                continue
            ticket.hcview_desarquivar_em = datas[ticket.premise_id]
            ticket.hcview_desarquivar_agendado_por = current_user.login
            programados += 1
        db.session.commit()

    return jsonify({
        "mensagem": f"{programados} desarquivamento(s) programado(s)."
                    + (f" {len(erros)} ticket(s) ficaram de fora." if erros else ""),
        "programados": programados,
        "erros": erros,
    })


@hc_bp.route("/api/hc/tickets/<int:premise_id>/cancelar", methods=["POST"])
@login_required
def cancelar_ticket(premise_id):
    """Cancela (equivale a excluir) um ticket. So' o time de Planning (LC-HARD-EXPERT).
    Ticket cancelado some para todos - nao volta a aparecer."""
    if not current_user.is_hard_expert:
        return jsonify({"erro": "Somente o time de Planning (LC-HARD-EXPERT) pode cancelar tickets."}), 403
    ticket = Ticket.query.get(premise_id)
    if ticket is None:
        return jsonify({"erro": "Ticket nao encontrado."}), 404

    ticket.hcview_cancelado = True
    ticket.hcview_cancelado_por = current_user.login
    ticket.hcview_cancelado_em = datetime.utcnow()
    db.session.commit()
    return jsonify({"mensagem": "Ticket cancelado."})


@hc_bp.route("/api/hc/tickets/<int:premise_id>/resolver", methods=["POST"])
@login_required
def resolver_ticket(premise_id):
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissao."}), 403

    ticket = Ticket.query.get_or_404(premise_id)
    eh_expert = current_user.is_admin

    if ticket.hcview_cancelado:
        return jsonify({"erro": "Ticket cancelado pelo time de Planning."}), 409
    if ticket.hcview_arquivado:
        return jsonify({"erro": "Ticket arquivado pelo time de Planning - indisponivel para validacao."}), 409
    if (ticket.premise_type or "").upper() == "LS":
        # Sem data de retorno NO TICKET, quem resolve é quem define o retorno
        # no cadastro (campo obrigatório no formulário de LS) - não bloqueia
        # aqui. Só rejeita retorno explicitamente incoerente (antes da própria
        # data solicitada).
        if ticket.end_date and ticket.work_date and ticket.end_date < ticket.work_date:
            return jsonify({"erro": "A data de retorno do LS não pode ser anterior à data solicitada."}), 422

    # Vale para todas as premissas, inclusive ON: o responsavel (owner) ou um EXPERT.
    if not eh_expert:
        owner = (ticket.owner_login or "").strip().lower()
        if not owner or owner != (current_user.login or "").strip().lower():
            return jsonify({"erro": "Somente o responsavel pelo ticket ou um EXPERT pode concluir."}), 403

    resolvido, progresso, necessarias = _concluir_ticket_se_validado(ticket, verbose=True)
    if not resolvido:
        return jsonify({
            "erro": (
                "A acao correspondente ainda nao foi localizada no historico do HC. "
                f"Progresso validado: {progresso}/{necessarias}."
            ),
            "progresso": progresso,
            "quantidade_necessaria": necessarias,
        }), 409

    db.session.commit()
    return jsonify({
        "mensagem": f"Ticket concluido: {progresso}/{necessarias} acao(oes) validada(s).",
        "item": ticket.to_dict(),
    })


@hc_bp.route("/api/hc/tickets/<int:premise_id>/cola", methods=["GET"])
@login_required
def ticket_cola(premise_id):
    """'Cola' da pendencia: o que o shift precisa fazer (cargo, setor, escala,
    turno, quantidade) - mostrada no topo do LIST ao clicar em Resolver Pendencia."""
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissao."}), 403
    try:
        ticket = Ticket.query.get(premise_id)
    except Exception:
        db.session.rollback()
        return jsonify({"erro": "Integracao de tickets indisponivel."}), 503
    if ticket is None:
        return jsonify({"erro": "Ticket nao encontrado."}), 404
    return jsonify(_ticket_cola(ticket))


@hc_bp.route("/api/hc/debug/tickets", methods=["GET"])
@login_required
def debug_tickets_schema():
    """Diagnostico (EXPERT): schema REAL da tabela 'tickets' + amostra crua de
    linhas, direto do banco. Serve para conferir nomes/valores de coluna que o
    model reconstruiu sem acesso ao Postgres. Use ?premise_id=NN para 1 ticket."""
    if not current_user.is_admin:
        return jsonify({"erro": "Somente EXPERT."}), 403

    def _serial(v):
        return v.isoformat() if hasattr(v, "isoformat") else v

    # SQL textual não carrega o model `Ticket` e, por isso, não passa pelo
    # roteamento automático de sessão. Usa explicitamente a mesma fonte externa
    # selecionada para GIG2, evitando diagnosticar por engano a base local do HC.
    from app import _ticket_engine_for_fc
    from models import get_current_fc

    engine = _ticket_engine_for_fc(get_current_fc())
    resposta = {
        "fc": get_current_fc(),
        "fonte": "ARIEL_PLANNING" if get_current_fc() == "GIG2" and "ARIEL_PLANNING" in db.engines else get_current_fc(),
    }
    try:
        with engine.connect() as conn:
            cols = conn.execute(text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'tickets' ORDER BY ordinal_position"
            )).all()
            resposta["colunas"] = [{"nome": c[0], "tipo": c[1]} for c in cols]

            resumo = conn.execute(text(
                "SELECT COALESCE(premise_type, '<vazio>') AS tipo, "
                "COALESCE(premise_status, '<vazio>') AS status, COUNT(*) AS total "
                "FROM tickets GROUP BY premise_type, premise_status ORDER BY tipo, status"
            )).mappings().all()
            resposta["resumo"] = [dict(item) for item in resumo]

            premise_id = request.args.get("premise_id", type=int)
            if premise_id is not None:
                rows = conn.execute(
                    text("SELECT * FROM tickets WHERE premise_id = :pid"), {"pid": premise_id}
                ).mappings().all()
            else:
                rows = conn.execute(text("SELECT * FROM tickets ORDER BY premise_id DESC LIMIT 10")).mappings().all()
            resposta["linhas"] = [{k: _serial(v) for k, v in dict(r).items()} for r in rows]
    except Exception as e:
        resposta["erro"] = str(e)

    return jsonify(resposta)


# ── API: Histórico ─────────────────────────────────────────────


def _historico_query(args):
    """Monta a consulta do Registro de Atividades com os filtros do relatório
    de DD: tipo, cargo/setor/turno/status ATUAIS do colaborador (join com
    HCGig2 por operador_id - quem já foi excluído ou transferido de site não
    bate mais nesses filtros, mas continua aparecendo quando nenhum deles é
    usado), período e busca livre. Usada tanto pela listagem quanto pela
    exportação, pra manter os dois sempre consistentes."""
    tipo = (args.get("tipo") or "").strip()
    cargo = (args.get("cargo") or "").strip()
    area = (args.get("area") or "").strip()
    turno = (args.get("turno") or "").strip()
    status = (args.get("status") or "").strip()
    busca = (args.get("q") or "").strip()
    data_de = _parse_date(args.get("data_de"))
    data_ate = _parse_date(args.get("data_ate"))

    query = db.session.query(RegistroAtividade, HCGig2).outerjoin(
        HCGig2, HCGig2.id == RegistroAtividade.operador_id
    )
    if tipo:
        query = query.filter(RegistroAtividade.tipo == tipo)
    if cargo:
        query = query.filter(HCGig2.cargo == cargo)
    if area:
        query = query.filter(HCGig2.area == area)
    if turno:
        query = query.filter(HCGig2.turno == turno)
    if status:
        query = query.filter(HCGig2.status == status)
    if data_de:
        query = query.filter(RegistroAtividade.timestamp >= datetime.combine(data_de, datetime.min.time()))
    if data_ate:
        query = query.filter(RegistroAtividade.timestamp < datetime.combine(data_ate + timedelta(days=1), datetime.min.time()))
    if busca:
        like = f"%{busca}%"
        query = query.filter(or_(
            RegistroAtividade.operador_nome.ilike(like),
            RegistroAtividade.operador_login.ilike(like),
            RegistroAtividade.usuario_nome.ilike(like),
            RegistroAtividade.descricao.ilike(like),
        ))
    return query.order_by(RegistroAtividade.timestamp.desc())


@hc_bp.route("/api/hc/historico", methods=["GET"])
@login_required
def listar_historico():
    limite = int(request.args.get("limite", 200))
    linhas = _historico_query(request.args).limit(limite).all()

    resultado = []
    for reg, colaborador in linhas:
        item = reg.to_dict()
        item["cargo_atual"] = colaborador.cargo_exibicao() if colaborador else ""
        item["area_atual"] = colaborador.area or "" if colaborador else ""
        item["turno_atual"] = colaborador.turno or "" if colaborador else ""
        item["status_atual"] = colaborador.status if colaborador else ""
        resultado.append(item)
    return jsonify(resultado)


@hc_bp.route("/api/hc/historico/export", methods=["GET"])
@login_required
def exportar_historico():
    """Relatório de DD: exporta o Registro de Atividades filtrado (mesmos
    filtros da tela - tipo, cargo/setor/turno/status atuais, período, busca)
    pra Excel, com o cargo/setor/turno/status atual do colaborador em colunas
    próprias pra facilitar pivotar/filtrar fora do sistema."""
    if not current_user.can_historico:
        return jsonify({"erro": "Sem permissão para exportar o histórico."}), 403

    linhas = _historico_query(request.args).limit(5000).all()

    dados = []
    for reg, colaborador in linhas:
        d = reg.to_dict()
        dados.append({
            "Data/Hora": d["timestamp"] or "",
            "Tipo": TIPO_ATIVIDADE_LABELS.get(d["tipo"], d["tipo"]),
            "Colaborador": d["operador_nome"] or "",
            "Login": d["operador_login"] or "",
            "Cargo atual": colaborador.cargo_exibicao() if colaborador else "",
            "Setor atual": (colaborador.area or "") if colaborador else "",
            "Turno/Escala atual": (colaborador.turno or "") if colaborador else "",
            "Status atual": colaborador.status if colaborador else "",
            "Usuário responsável": d["usuario_nome"] or "",
            "Login responsável": d["usuario_login"] or "",
            "Descrição": d["descricao"] or "",
        })

    df = pd.DataFrame(dados)
    fc_exportacao = _identificador_fc_exportacao()
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Historico_DD")
    output.seek(0)

    agora = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%Y%m%d_%H%M")
    return send_file(
        output,
        as_attachment=True,
        download_name=f"dd_historico_{fc_exportacao}_{agora}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@hc_bp.route("/api/hc/historico-operacional", methods=["GET"])
@login_required
def listar_historico_operacional():
    from models.historico import HistoricoOperacional
    registros = HistoricoOperacional.query.order_by(HistoricoOperacional.data_arquivo.desc()).all()
    return jsonify([r.to_dict() for r in registros])


# ── API: Auditoria de Histórico ────────────────────────────────

AUDITORIA_PERIODO_PADRAO_DIAS = 30
AUDITORIA_MAX_DIAS = 366
AUDITORIA_AMOSTRA_VALIDACAO = 50
# Mesmo evento (tipo + colaborador + descrição) gravado de novo dentro desta
# janela costuma ser clique duplo / reenvio, não uma segunda ação real.
AUDITORIA_JANELA_DUPLICADO = timedelta(minutes=2)
# Tipos em que o colaborador some de hc_gig2 de propósito: não é inconsistência
# o registro apontar pra um id que não existe mais.
_TIPOS_SAIDA = {"exclusao", "desligamento_automatico", "transferencia_operacao"}
_TIPOS_SEM_COLABORADOR = {"ticket_resolvido"}
_SP = ZoneInfo("America/Sao_Paulo")
_UTC = ZoneInfo("UTC")


def _utc_para_sp(dt):
    return dt.replace(tzinfo=_UTC).astimezone(_SP).replace(tzinfo=None) if dt else None


def _periodo_auditoria(args):
    """Período em dias de São Paulo. Sem datas = últimos 30 dias até hoje.
    Devolve (data_de, data_ate, inicio_utc, fim_utc) - os limites em UTC
    porque registro_atividade.timestamp é gravado com utcnow."""
    hoje = datetime.now(_SP).date()
    data_ate = _parse_date(args.get("data_ate")) or hoje
    data_de = _parse_date(args.get("data_de")) or (data_ate - timedelta(days=AUDITORIA_PERIODO_PADRAO_DIAS - 1))
    if data_de > data_ate:
        data_de, data_ate = data_ate, data_de
    if (data_ate - data_de).days + 1 > AUDITORIA_MAX_DIAS:
        data_de = data_ate - timedelta(days=AUDITORIA_MAX_DIAS - 1)

    def _limite(d):
        return datetime.combine(d, datetime.min.time(), tzinfo=_SP).astimezone(_UTC).replace(tzinfo=None)

    return data_de, data_ate, _limite(data_de), _limite(data_ate + timedelta(days=1))


def _auditoria_query(args, inicio_utc, fim_utc):
    """Mesmos filtros do Registro de Atividades (tipo e cargo/setor/turno/status
    atuais), mas com o período já convertido pro fuso de São Paulo."""
    sem_periodo = {k: v for k, v in args.items() if k not in ("data_de", "data_ate", "q")}
    return _historico_query(sem_periodo).filter(
        RegistroAtividade.timestamp >= inicio_utc,
        RegistroAtividade.timestamp < fim_utc,
    )


def _contar(pares):
    contagem = {}
    for chave in pares:
        contagem[chave] = contagem.get(chave, 0) + 1
    return sorted(contagem.items(), key=lambda kv: (-kv[1], str(kv[0])))


def _item_validacao(reg, motivo=None):
    ts = _utc_para_sp(reg.timestamp)
    item = {
        "id": reg.id,
        "timestamp": ts.strftime("%d/%m/%Y %H:%M") if ts else "",
        "tipo": reg.tipo,
        "tipo_label": TIPO_ATIVIDADE_LABELS.get(reg.tipo, reg.tipo),
        "operador": reg.operador_nome or "",
        "login": reg.operador_login or "",
        "usuario": reg.usuario_nome or reg.usuario_login or "",
        "descricao": reg.descricao or "",
    }
    if motivo:
        item["motivo"] = motivo
    return item


def _validacoes_auditoria(linhas):
    """Checagens de qualidade do histórico no período. Cada uma devolve total,
    severidade e uma amostra dos registros pra conferência."""
    sem_usuario, sem_colaborador, orfaos, sem_alteracao, duplicados = [], [], [], [], []
    ultimo_por_chave = {}

    for reg, colaborador in sorted(linhas, key=lambda par: par[0].timestamp):
        if not (reg.usuario_login or "").strip():
            sem_usuario.append(reg)
        if reg.tipo not in _TIPOS_SEM_COLABORADOR:
            if reg.operador_id is None and not (reg.operador_login or reg.operador_nome):
                sem_colaborador.append(reg)
            elif reg.operador_id is not None and colaborador is None and reg.tipo not in _TIPOS_SAIDA:
                orfaos.append(reg)
        if reg.tipo in ("edicao", "edicao_status") and (reg.dados_anteriores or reg.dados_novos):
            if not reg.to_dict()["alteracoes"] and (reg.dados_anteriores or "") == (reg.dados_novos or ""):
                sem_alteracao.append(reg)

        chave = (reg.tipo, reg.operador_id, reg.operador_login, (reg.descricao or "").strip())
        anterior = ultimo_por_chave.get(chave)
        if anterior is not None and reg.timestamp - anterior <= AUDITORIA_JANELA_DUPLICADO:
            duplicados.append(reg)
        ultimo_por_chave[chave] = reg.timestamp

    # LS com retorno já vencido e que continua em LS: o retorno automático
    # deveria ter acontecido e não há "Retorno LS" registrado depois do prazo.
    agora_utc = datetime.utcnow()
    hoje_sp = datetime.now(_SP).date()
    ls_vencidos = []
    for c in HCGig2.query.filter(HCGig2.status == "LS").all():
        if c._retorno_ls_no_prazo(hoje_sp, agora_utc):
            retorno = _utc_para_sp(c.ls_retorno_em)
            ls_vencidos.append({
                "id": c.id,
                "timestamp": retorno.strftime("%d/%m/%Y %H:%M") if retorno else (
                    c.ls_retorno_data.strftime("%d/%m/%Y") if c.ls_retorno_data else ""),
                "tipo": "ls",
                "tipo_label": "LS vencido",
                "operador": c.nome_completo or "",
                "login": c.login or "",
                "usuario": "",
                "descricao": f"Em LS {c.ls_area_origem or '—'} → {c.area or '—'} com retorno previsto já passado.",
            })

    def _bloco(chave, titulo, descricao, severidade, itens, ja_formatado=False):
        amostra = itens[:AUDITORIA_AMOSTRA_VALIDACAO]
        return {
            "chave": chave,
            "titulo": titulo,
            "descricao": descricao,
            "severidade": severidade if itens else "ok",
            "total": len(itens),
            "itens": amostra if ja_formatado else [_item_validacao(r) for r in amostra],
        }

    return [
        _bloco("duplicados", "Possíveis registros duplicados",
               "Mesmo tipo, colaborador e descrição gravados de novo em até 2 minutos (clique duplo / reenvio).",
               "alerta", duplicados),
        _bloco("sem_usuario", "Sem usuário responsável",
               "Evento sem login de quem fez a ação - não dá pra rastrear o responsável.",
               "critico", sem_usuario),
        _bloco("sem_colaborador", "Sem colaborador vinculado",
               "Evento que deveria estar ligado a um colaborador, mas não tem id, login nem nome.",
               "critico", sem_colaborador),
        _bloco("orfaos", "Colaborador não existe mais no HC",
               "Evento de edição/adição cujo colaborador foi removido da base sem um registro de saída.",
               "alerta", orfaos),
        _bloco("sem_alteracao", "Edição sem alteração",
               "Edição gravada sem nenhuma diferença entre antes e depois.",
               "info", sem_alteracao),
        _bloco("ls_vencidos", "LS com retorno vencido",
               "Colaborador continua em LS mas o horário de retorno já passou (situação atual, independe do período).",
               "alerta", ls_vencidos, ja_formatado=True),
    ]


def _montar_auditoria(args):
    data_de, data_ate, inicio_utc, fim_utc = _periodo_auditoria(args)
    linhas = _auditoria_query(args, inicio_utc, fim_utc).all()
    dias = (data_ate - data_de).days + 1

    # Período anterior de mesmo tamanho, pra comparação.
    ant_ate = data_de - timedelta(days=1)
    ant_de = ant_ate - timedelta(days=dias - 1)
    _, _, ant_ini_utc, ant_fim_utc = _periodo_auditoria({"data_de": ant_de.isoformat(), "data_ate": ant_ate.isoformat()})
    total_anterior = _auditoria_query(args, ant_ini_utc, ant_fim_utc).count()

    por_dia = {}
    por_hora = [0] * 24
    por_dia_semana = [0] * 7  # segunda = 0
    tipos_vistos = set()
    usuarios, colaboradores = set(), set()
    automaticos = 0
    for reg, _ in linhas:
        ts = _utc_para_sp(reg.timestamp)
        dia = ts.date().isoformat()
        bucket = por_dia.setdefault(dia, {"total": 0, "por_tipo": {}})
        bucket["total"] += 1
        bucket["por_tipo"][reg.tipo] = bucket["por_tipo"].get(reg.tipo, 0) + 1
        por_hora[ts.hour] += 1
        por_dia_semana[ts.weekday()] += 1
        tipos_vistos.add(reg.tipo)
        if reg.usuario_login:
            usuarios.add(reg.usuario_login)
        if reg.usuario_login == "sistema":
            automaticos += 1
        if reg.operador_id is not None or reg.operador_login:
            colaboradores.add(reg.operador_id or reg.operador_login)

    total = len(linhas)
    pico = max(por_dia.items(), key=lambda kv: kv[1]["total"]) if por_dia else None
    variacao = None
    if total_anterior:
        variacao = round((total - total_anterior) * 100.0 / total_anterior, 1)

    validacoes = _validacoes_auditoria(linhas)
    return {
        "periodo": {"data_de": data_de.isoformat(), "data_ate": data_ate.isoformat(), "dias": dias},
        "periodo_anterior": {"data_de": ant_de.isoformat(), "data_ate": ant_ate.isoformat(), "total": total_anterior},
        "metricas": {
            "total": total,
            "media_dia": round(total / dias, 1) if dias else 0,
            "dias_com_evento": len(por_dia),
            "pico_dia": pico[0] if pico else None,
            "pico_total": pico[1]["total"] if pico else 0,
            "colaboradores": len(colaboradores),
            "usuarios": len(usuarios - {"sistema"}),
            "automaticos": automaticos,
            "manuais": total - automaticos,
            "variacao_pct": variacao,
            "inconsistencias": sum(v["total"] for v in validacoes if v["severidade"] in ("critico", "alerta")),
        },
        "tipos": {t: TIPO_ATIVIDADE_LABELS.get(t, t) for t in sorted(tipos_vistos | set(TIPO_ATIVIDADE_LABELS))},
        "por_tipo": [{"tipo": t, "label": TIPO_ATIVIDADE_LABELS.get(t, t), "total": n}
                     for t, n in _contar(reg.tipo for reg, _ in linhas)],
        "por_dia": por_dia,
        "por_hora": por_hora,
        "por_dia_semana": por_dia_semana,
        "por_usuario": [{"login": login, "nome": nome, "total": n} for (login, nome), n in _contar(
            ((reg.usuario_login or "—"), (reg.usuario_nome or reg.usuario_login or "—")) for reg, _ in linhas)][:15],
        "por_setor": [{"nome": s, "total": n} for s, n in _contar(
            ((c.area if c else None) or "Sem setor / fora do HC") for _, c in linhas)],
        "por_cargo": [{"nome": s, "total": n} for s, n in _contar(
            ((c.cargo_exibicao() if c else None) or "Fora do HC") for _, c in linhas)],
        "por_turno": [{"nome": s, "total": n} for s, n in _contar(
            ((c.turno if c else None) or "Sem turno / fora do HC") for _, c in linhas)],
        "top_colaboradores": [{"nome": nome, "login": login, "total": n} for (nome, login), n in _contar(
            ((reg.operador_nome or "—"), (reg.operador_login or "")) for reg, _ in linhas
            if reg.tipo not in _TIPOS_SEM_COLABORADOR)][:10],
        "validacoes": validacoes,
        "_linhas": linhas,
    }


@hc_bp.route("/api/hc/historico/auditoria", methods=["GET"])
@login_required
def auditoria_historico():
    """Dashboard de auditoria do histórico: quantidade por tipo/dia/hora/
    usuário/setor, métricas do período vs. período anterior e validações de
    consistência dos registros."""
    if not current_user.can_historico:
        return jsonify({"erro": "Sem permissão para ver o histórico."}), 403
    dados = _montar_auditoria(request.args)
    dados.pop("_linhas")
    return jsonify(dados)


@hc_bp.route("/api/hc/historico/auditoria/export", methods=["GET"])
@login_required
def exportar_auditoria_historico():
    """Relatório gerencial do histórico em Excel: resumo, quantidade por tipo,
    matriz dia x tipo, ranking de usuários, setores/cargos, validações e o
    detalhe completo do período."""
    if not current_user.can_historico:
        return jsonify({"erro": "Sem permissão para exportar o histórico."}), 403

    dados = _montar_auditoria(request.args)
    linhas = dados.pop("_linhas")
    m = dados["metricas"]
    per = dados["periodo"]

    def _br(iso):
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%d/%m/%Y") if iso else "—"

    filtros = ", ".join(f"{k}={v}" for k, v in request.args.items() if v and k not in ("data_de", "data_ate")) or "nenhum"
    resumo = pd.DataFrame([
        ("Site", get_current_fc()),
        ("Período", f"{_br(per['data_de'])} a {_br(per['data_ate'])} ({per['dias']} dias)"),
        ("Filtros", filtros),
        ("Gerado em", datetime.now(_SP).strftime("%d/%m/%Y %H:%M")),
        ("Gerado por", getattr(current_user, "login", "")),
        ("Total de eventos", m["total"]),
        ("Período anterior", f"{m['variacao_pct']:+.1f}% ({dados['periodo_anterior']['total']} eventos)"
            if m["variacao_pct"] is not None else f"{dados['periodo_anterior']['total']} eventos"),
        ("Média por dia", m["media_dia"]),
        ("Dias com evento", m["dias_com_evento"]),
        ("Dia de pico", f"{_br(m['pico_dia'])} ({m['pico_total']} eventos)" if m["pico_dia"] else "—"),
        ("Colaboradores impactados", m["colaboradores"]),
        ("Usuários ativos", m["usuarios"]),
        ("Ações manuais", m["manuais"]),
        ("Ações automáticas", m["automaticos"]),
        ("Inconsistências (crítico + alerta)", m["inconsistencias"]),
    ], columns=["Indicador", "Valor"])

    por_tipo = pd.DataFrame(
        [(t["label"], t["total"], round(t["total"] * 100.0 / m["total"], 1) if m["total"] else 0) for t in dados["por_tipo"]],
        columns=["Tipo", "Quantidade", "% do total"],
    )

    tipos_ordem = [t["tipo"] for t in dados["por_tipo"]]
    linhas_dia = []
    d = datetime.strptime(per["data_de"], "%Y-%m-%d").date()
    fim = datetime.strptime(per["data_ate"], "%Y-%m-%d").date()
    while d <= fim:
        b = dados["por_dia"].get(d.isoformat(), {"total": 0, "por_tipo": {}})
        linha = {"Data": d.strftime("%d/%m/%Y")}
        for t in tipos_ordem:
            linha[TIPO_ATIVIDADE_LABELS.get(t, t)] = b["por_tipo"].get(t, 0)
        linha["Total"] = b["total"]
        linhas_dia.append(linha)
        d += timedelta(days=1)
    por_dia = pd.DataFrame(linhas_dia)

    por_usuario = pd.DataFrame([(u["nome"], u["login"], u["total"]) for u in dados["por_usuario"]],
                               columns=["Usuário", "Login", "Eventos"])
    dimensoes = pd.DataFrame(
        [("Setor", s["nome"], s["total"]) for s in dados["por_setor"]]
        + [("Cargo", s["nome"], s["total"]) for s in dados["por_cargo"]]
        + [("Turno", s["nome"], s["total"]) for s in dados["por_turno"]],
        columns=["Dimensão (atual)", "Valor", "Eventos"],
    )

    validacoes_resumo = pd.DataFrame(
        [(v["titulo"], v["severidade"].upper(), v["total"], v["descricao"]) for v in dados["validacoes"]],
        columns=["Validação", "Severidade", "Ocorrências", "O que significa"],
    )
    validacoes_det = pd.DataFrame(
        [{"Validação": v["titulo"], "Data/Hora": i["timestamp"], "Tipo": i["tipo_label"],
          "Colaborador": i["operador"], "Login": i["login"], "Usuário": i["usuario"], "Descrição": i["descricao"]}
         for v in dados["validacoes"] for i in v["itens"]],
        columns=["Validação", "Data/Hora", "Tipo", "Colaborador", "Login", "Usuário", "Descrição"],
    )

    detalhe = pd.DataFrame([{
        "Data/Hora": _utc_para_sp(reg.timestamp).strftime("%d/%m/%Y %H:%M"),
        "Tipo": TIPO_ATIVIDADE_LABELS.get(reg.tipo, reg.tipo),
        "Colaborador": reg.operador_nome or "",
        "Login": reg.operador_login or "",
        "Cargo atual": colaborador.cargo_exibicao() if colaborador else "",
        "Setor atual": (colaborador.area or "") if colaborador else "",
        "Turno atual": (colaborador.turno or "") if colaborador else "",
        "Usuário responsável": reg.usuario_nome or "",
        "Login responsável": reg.usuario_login or "",
        "Descrição": reg.descricao or "",
    } for reg, colaborador in sorted(linhas, key=lambda par: par[0].timestamp, reverse=True)],
        columns=["Data/Hora", "Tipo", "Colaborador", "Login", "Cargo atual", "Setor atual", "Turno atual",
                 "Usuário responsável", "Login responsável", "Descrição"])

    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for nome, df in (
            ("Resumo", resumo), ("Por tipo", por_tipo), ("Por dia", por_dia), ("Por usuário", por_usuario),
            ("Setor-Cargo-Turno", dimensoes), ("Validações", validacoes_resumo),
            ("Validações - detalhe", validacoes_det), ("Detalhe", detalhe),
        ):
            df.to_excel(writer, index=False, sheet_name=nome)
            ws = writer.sheets[nome]
            for col in ws.columns:
                largura = max((len(str(c.value)) for c in col if c.value is not None), default=8)
                ws.column_dimensions[col[0].column_letter].width = min(max(largura + 2, 10), 70)
            ws.freeze_panes = "A2"
    output.seek(0)

    agora = datetime.now(_SP).strftime("%Y%m%d_%H%M")
    return send_file(
        output,
        as_attachment=True,
        download_name=f"auditoria_historico_{_identificador_fc_exportacao()}_{agora}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ── API: Admin – trigger status processing ────────────────────


@hc_bp.route("/api/admin/processar-status", methods=["POST"])
@login_required
def trigger_processar_status():
    if not current_user.is_admin:
        return jsonify({"erro": "Acesso negado."}), 403
    from app import processar_status_automatico
    try:
        processar_status_automatico()
        return jsonify({"mensagem": "Processamento concluído."})
    except Exception as e:
        return jsonify({"erro": str(e)}), 500


@hc_bp.route("/api/admin/migrar-portal-tickets", methods=["POST"])
@login_required
def migrar_portal_tickets():
    if not current_user.is_admin:
        return jsonify({"erro": "Acesso negado."}), 403
    from app import _migrate_portal_ticket_claims_for_fc
    from models import get_current_fc
    fc = get_current_fc()
    try:
        _migrate_portal_ticket_claims_for_fc(fc)
        return jsonify({"mensagem": f"Tabela portal_ticket_claims criada/verificada para {fc}."})
    except Exception as e:
        return jsonify({"erro": str(e)}), 500


# ── API: Email ────────────────────────────────────────────────


@hc_bp.route("/api/hc/<int:item_id>/pedir-data-desligamento", methods=["POST"])
@login_required
def pedir_data_desligamento(item_id):
    colaborador = HCGig2.query.get_or_404(item_id)
    nome = colaborador.nome_completo

    corpo = (
        f"Olá equipe de RH,\n\n"
        f"Solicito uma previsão de data para o desligamento do colaborador {nome}.\n\n"
        f"Você pode adicionar a data sugerida no link: {APP_URL}\n\n"
        f"Att"
    )

    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_pass = os.getenv("SMTP_PASS", "")

    if not smtp_user or not smtp_pass:
        import urllib.parse
        assunto  = urllib.parse.quote(f"Previsão de data de desligamento – {nome}")
        corpo_q  = urllib.parse.quote(corpo)
        mailto   = f"mailto:{RH_EMAIL}?subject={assunto}&body={corpo_q}"
        return jsonify({"mailto": mailto, "aviso": "SMTP não configurado — use o link mailto."}), 202

    try:
        msg = MIMEText(corpo, "plain", "utf-8")
        msg["Subject"] = f"Previsão de data de desligamento – {nome}"
        msg["From"]    = smtp_user
        msg["To"]      = RH_EMAIL

        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, [RH_EMAIL], msg.as_string())

        return jsonify({"mensagem": f"E-mail enviado para {RH_EMAIL} com sucesso."})
    except Exception as e:
        return jsonify({"erro": f"Falha ao enviar e-mail: {str(e)}"}), 500


# ── API: Import / Export ───────────────────────────────────────


@hc_bp.route("/api/hc/import-csv", methods=["POST"])
@login_required
def importar_csv():
    if not current_user.can_edit_dados_cadastrais:
        return jsonify({"erro": "Sem permissão para importar a base."}), 403
    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie um arquivo CSV ou Excel (.xlsx)."}), 400

    # A planilha de RH (GESTÃO DE HEADCOUNT, com aba ATIVOS) tem dezenas de
    # abas e a primeira não é a de ativos: por aqui ela apagaria a base e
    # subiria a aba errada. Ela tem botão próprio (importar_rh_ativos).
    if (arquivo.filename or "").lower().endswith((".xlsx", ".xlsm", ".xls")):
        try:
            arquivo.seek(0)
            abas = pd.ExcelFile(arquivo).sheet_names
        except Exception:
            abas = []
        if len(abas) > 1 and any(_normalizar(a) == "ativos" for a in abas):
            return jsonify({"erro": (
                "Esta é a planilha de RH (tem a aba ATIVOS). Use o botão "
                "'Atualizar base RH (ATIVOS)' - o Importar CSV/Excel leria a "
                "primeira aba e apagaria a base."
            )}), 400

    try:
        df = _read_planilha_upload(arquivo)
    except Exception as e:
        return jsonify({"erro": f"Erro ao ler o arquivo: {str(e)}"}), 400

    # "Title" cobre exports crus de lista do SharePoint, onde a coluna de nome
    # vem com esse cabecalho em vez de "Nome Completo".
    col_nome = _find_col(df, "nome") or _find_col(df, "title")
    col_login = _find_col(df, "login")
    col_cargo = _find_col(df, "cargo")
    col_area = _find_col(df, "area")
    col_turno = _find_col(df, "turno")
    col_presente = _find_col(df, "presente") or _find_col(df, "chamada") or _find_col(df, "fc")
    col_job = _find_col(df, "job") or _find_col(df, "processo")
    col_he = _find_col(df, "hora extra") or _find_col(df, "he turno") or _find_col(df, "turno extra")
    col_previsao = _find_col(df, "previsao") or _find_col(df, "previs")
    col_descricao = _find_col(df, "descri")
    col_status_lib = _find_col(df, "libera")
    col_status = None
    for c in df.columns:
        norm = _normalizar(c)
        if norm == "status":
            col_status = c
            break
    if not col_status:
        col_status = _find_col(df, "status")

    if not col_nome:
        return jsonify({"erro": "Coluna 'Nome Completo' (ou 'Title') não encontrada no arquivo."}), 400

    STATUS_MAP = {
        "operacional": "OPERACIONAL",
        "treinamento": "Treinamento",
        "off": "OFF",
        "licenca": "Licença",
        "licença": "Licença",
        "ferias": "Férias",
        "férias": "Férias",
        "desligado": "Desligado",
    }

    jobs_por_login, jobs_por_nome = _mapear_jobs_existentes()

    # Apaga todos os colaboradores existentes antes de inserir os novos
    HCGig2.query.delete()

    inseridos = 0
    processos_preservados = 0
    erros = []
    logins_vistos = set()

    for idx, row in df.iterrows():
        try:
            nome = str(row.get(col_nome, "")).strip() if col_nome else ""
            if not nome or nome.lower() == "nan":
                continue

            login = str(row.get(col_login, "")).strip() if col_login else ""
            login = None if login.lower() in ("nan", "none", "") else login

            # Se login duplicado no CSV, sobe o colaborador sem login para não violar unique constraint
            if login and login in logins_vistos:
                erros.append(f"⚠️ Linha {idx + 2}: login '{login}' duplicado no CSV — '{nome}' foi inserido SEM login. Corrija manualmente.")
                login = None
            elif login:
                logins_vistos.add(login)

            cargo_bruto_csv = row.get(col_cargo, "") if col_cargo else ""
            cargo = _formatar_cargo(cargo_bruto_csv)
            pit_trainee_csv = _cargo_normalizado(cargo_bruto_csv) == "PIT TRAINEE"

            area = str(row.get(col_area, "")).strip() if col_area else ""
            area = None if area.lower() in ("nan", "none", "") else area

            turno = str(row.get(col_turno, "")).strip() if col_turno else ""
            turno = None if turno.lower() in ("nan", "none", "") else turno

            presente_fc = _parse_bool(row.get(col_presente), default=True) if col_presente else True
            job = _formatar_job(row.get(col_job, "")) if col_job else None
            job, preservou_job = _job_importado_ou_preservado(job, login, nome, jobs_por_login, jobs_por_nome)
            if preservou_job:
                processos_preservados += 1
            hora_extra_turno = _formatar_turno_extra(row.get(col_he, "")) if col_he else None

            raw_status = str(row.get(col_status, "operacional")).strip() if col_status else "operacional"
            status = STATUS_MAP.get(_normalizar(raw_status), "OPERACIONAL")

            previsao_raw = str(row.get(col_previsao, "não")).strip() if col_previsao else "não"
            previsao = _normalizar(previsao_raw) in ("sim", "true", "1", "yes")

            causa = str(row.get(col_descricao, "")).strip() if col_descricao else ""
            causa = None if causa.lower() in ("nan", "none", "") else causa or None

            status_lib = str(row.get(col_status_lib, "")).strip() if col_status_lib else ""
            status_lib = None if status_lib.lower() in ("nan", "none", "") else status_lib or None

            item = HCGig2()
            db.session.add(item)
            inseridos += 1

            item.nome_completo = nome
            item.login = login
            item.cargo = cargo or ""
            item.pit_trainee = pit_trainee_csv
            item.area = area
            item.turno = _turno_inicial(turno) if status == "Treinamento" else turno
            item.status = status
            item.presente_fc = presente_fc
            item.presenca_manual = bool(col_presente)
            item.job = job
            item.hora_extra_turno = hora_extra_turno
            item.previsao_afastamento = previsao
            item.causa_afastamento = causa
            item.status_liberacao = status_lib
            item.aplicar_status_por_data()

        except Exception as e:
            erros.append(f"Linha {idx + 2}: {str(e)}")

    db.session.commit()
    result = {
        "mensagem": "Base renovada com sucesso.",
        "inseridos": inseridos,
        "processos_preservados": processos_preservados,
    }
    if erros:
        result["erros"] = erros
    return jsonify(result)


@hc_bp.route("/api/hc/import-agencias", methods=["POST"])
@login_required
def importar_agencias():
    """Carga em massa da coluna Agência: planilha com Login (coluna A) e
    Agência (coluna B) - atualiza só o campo agencia de quem já existe no
    LIST, casando por login. Diferente do "Importar CSV/Excel" (que renova a
    base inteira), este é aditivo: quem não está na planilha não é tocado."""
    if not current_user.can_edit_dados_cadastrais:
        return jsonify({"erro": "Sem permissão para importar agências."}), 403

    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie um arquivo CSV ou Excel (.xlsx)."}), 400

    try:
        df = _read_planilha_upload(arquivo)
    except Exception as e:
        return jsonify({"erro": f"Erro ao ler o arquivo: {str(e)}"}), 400

    col_login = _find_col(df, "login")
    col_agencia = _find_col(df, "agencia")
    if not col_login or not col_agencia:
        # Sem cabeçalho reconhecível, assume a ordem literal pedida: A = login, B = agência.
        colunas = list(df.columns)
        if len(colunas) >= 2:
            col_login, col_agencia = colunas[0], colunas[1]
        else:
            return jsonify({"erro": "Planilha precisa ter duas colunas: Login (A) e Agência (B)."}), 400

    atualizados = 0
    sem_mudanca = 0
    nao_encontrados = []

    for idx, row in df.iterrows():
        login_bruto = str(row.get(col_login, "")).strip()
        if not login_bruto or login_bruto.lower() in ("nan", "none"):
            continue

        agencia_bruta = str(row.get(col_agencia, "")).strip()
        agencia = None if agencia_bruta.lower() in ("nan", "none", "") else agencia_bruta

        colaborador = HCGig2.query.filter(
            db.func.lower(db.func.trim(HCGig2.login)) == login_bruto.lower()
        ).first()
        if not colaborador:
            nao_encontrados.append(login_bruto)
            continue

        if colaborador.agencia != agencia:
            colaborador.agencia = agencia
            atualizados += 1
        else:
            sem_mudanca += 1

    db.session.commit()

    return jsonify({
        "mensagem": f"{atualizados} colaborador(es) com agência atualizada.",
        "atualizados": atualizados,
        "sem_mudanca": sem_mudanca,
        "nao_encontrados": nao_encontrados[:50],
        "total_nao_encontrados": len(nao_encontrados),
    })


# ── Planilha de RH (aba ATIVOS) - só CWB1 ─────────────────────
# Modelo "GESTÃO DE HEADCOUNT - RH": AGENCIA | EMPLOYEE ID | NOME | NOME SOCIAL |
# CPF | TELEFONE | LOGIN | CARGO ID LOGISTICS | CARGO AMAZON | ADMISSAO |
# ESCALA REV04 | AREA QUE ATUA REV04 | GESTOR | GENERO | TEMPO DE CASA |
# NACIONALIDADE | DATA DE NASCIMENTO | STATUS.
# Só os campos que o HC já tem são usados (nome, login, cargo, área, turno,
# agência). CPF, telefone, nascimento etc. NÃO são gravados.
RH_ATIVOS_FCS = {"CWB1"}
# Status de alocação temporária: a planilha de RH não sabe deles, então área e
# turno não são sobrescritos enquanto estiverem ativos.
_STATUS_ALOCACAO_TEMPORARIA = {"LS", "VTE"}
# CARGO AMAZON -> cargo do HC (o que conta na capacidade/Dashboard). Cargo fora
# desta lista entra como veio da planilha.
_CARGO_AMAZON_HC = {
    "FC ASSOCIATE": "Associado",
    "FC ASSOCIATE I": "Associado",
    "FC ASSOCIATE II": "Associado",
    "ASSOCIATE": "Associado",
    "PA": "PA",
    "PIT": "PIT",
    "SHIFT MANAGER": "Supervisor",
    "TEAM LEADER": "Líder",
    "COORDINATOR": "Coordenador",
    "GERENTE": "Gerente",
    "SITE MANAGER": "Gerente",
    "FACILITIES TECHNICIAN": "Técnico",
    "FACILITY MAINTENANCE SERVICES": "Fiscal",
}


def _cargo_rh(cargo_amazon, cargo_idl):
    bruto = cargo_amazon or cargo_idl
    chave = " ".join(_normalizar(bruto).upper().split())
    return _CARGO_AMAZON_HC.get(chave) or _formatar_cargo(bruto)


def _col_rh(df, *nomes):
    """Coluna cujo cabeçalho normalizado é exatamente um dos nomes (para não
    confundir NOME com NOME SOCIAL, CARGO AMAZON com CARGO ID LOGISTICS)."""
    alvos = {_normalizar(n) for n in nomes}
    for col in df.columns:
        if _normalizar(col) in alvos:
            return col
    return None


def _read_rh_ativos_upload(arquivo):
    """Lê a aba ATIVOS da planilha de RH, achando a linha do cabeçalho
    (a que tem LOGIN e NOME). CSV também é aceito (já seria a própria aba)."""
    nome_arquivo = (arquivo.filename or "").lower()
    if not nome_arquivo.endswith((".xlsx", ".xlsm", ".xls")):
        return _read_csv_upload(arquivo)

    arquivo.seek(0)
    xls = pd.ExcelFile(arquivo)
    abas = xls.sheet_names
    aba = next((a for a in abas if _normalizar(a) == "ativos"), None)
    aba = aba or next((a for a in abas if "ativo" in _normalizar(a)), None)
    if aba is None:
        if len(abas) == 1:
            aba = abas[0]
        else:
            raise ValueError(f"Aba 'ATIVOS' não encontrada. Abas na planilha: {', '.join(abas)}.")

    preview = pd.read_excel(xls, sheet_name=aba, header=None, dtype=str, nrows=30)
    header_row = None
    for idx, row in preview.iterrows():
        colunas = {_normalizar(v) for v in row if _clean_excel_value(v)}
        if "login" in colunas and "nome" in colunas:
            header_row = idx
            break
    if header_row is None:
        raise ValueError(f"Cabeçalho (LOGIN, NOME...) não encontrado na aba '{aba}'.")
    return pd.read_excel(xls, sheet_name=aba, header=header_row, dtype=str)


def _valor_rh(row, col):
    return _clean_excel_value(row.get(col)) if col else ""


@hc_bp.route("/api/hc/import-rh-ativos", methods=["POST"])
@login_required
def importar_rh_ativos():
    """Atualiza a base do FC (hoje só CWB1) pela aba ATIVOS da planilha de RH.

    - Casa por login (sem login, pelo nome). Quem está na planilha e não existe
      no HC é cadastrado como OPERACIONAL.
    - Atualiza nome (NOME SOCIAL quando preenchido, senão NOME), cargo (CARGO
      AMAZON, senão CARGO ID LOGISTICS), área, turno (ESCALA REV04) e agência.
    - Não mexe no status de quem já existe (LS, férias, licença... são do HC) e
      não sobrescreve área/turno durante LS/VTE.
    - Quem está no HC e não está na planilha NÃO é apagado: só é listado -
      a não ser que venha remover_ausentes=1 (exige permissão de excluir).
      Desligados nunca são removidos por aqui.
    - simular=1 devolve a prévia sem gravar nada.
    """
    if not current_user.can_edit_dados_cadastrais:
        return jsonify({"erro": "Sem permissão para importar a base."}), 403
    fc = get_current_fc()
    if fc not in RH_ATIVOS_FCS:
        return jsonify({"erro": "A planilha de RH (ATIVOS) só está liberada para o CWB1."}), 400

    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie a planilha de RH (.xlsx)."}), 400
    simular = _parse_bool(request.form.get("simular") or request.args.get("simular"), default=False)
    remover_ausentes = _parse_bool(request.form.get("remover_ausentes"), default=False)
    if remover_ausentes and not simular and not getattr(current_user, "can_delete", False):
        return jsonify({"erro": "Sem permissão para remover colaboradores."}), 403

    try:
        df = _read_rh_ativos_upload(arquivo)
    except Exception as e:
        return jsonify({"erro": f"Erro ao ler a planilha: {str(e)}"}), 400

    col_nome = _col_rh(df, "nome", "nome completo")
    col_nome_social = _col_rh(df, "nome social")
    col_login = _col_rh(df, "login")
    col_cargo_amz = _col_rh(df, "cargo amazon")
    col_cargo_idl = _col_rh(df, "cargo id logistics", "cargo")
    col_escala = _col_rh(df, "escala rev04", "escala", "turno")
    col_area = _col_rh(df, "area que atua rev04", "area que atua", "area")
    col_agencia = _col_rh(df, "agencia")
    if not col_nome or not col_login:
        return jsonify({"erro": "Colunas NOME e LOGIN são obrigatórias na aba ATIVOS."}), 400

    registros = HCGig2.query.all()
    por_login = {}
    por_nome = {}
    nomes_repetidos = set()
    for r in registros:
        if r.login:
            por_login[r.login.strip().lower()] = r
        chave = _normalizar(r.nome_completo or "")
        if chave:
            if chave in por_nome:
                nomes_repetidos.add(chave)
            por_nome[chave] = r
    for chave in nomes_repetidos:
        por_nome.pop(chave, None)

    inseridos, atualizados, alteracoes = [], [], []
    sem_mudanca = 0
    avisos = []
    vistos_ids = set()
    logins_planilha = set()

    for idx, row in df.iterrows():
        linha = idx + 2
        nome_civil = _valor_rh(row, col_nome)
        nome = _valor_rh(row, col_nome_social) or nome_civil
        login = _valor_rh(row, col_login).lower() or None
        if not nome and not login:
            continue
        if not nome:
            avisos.append(f"Linha {linha}: login '{login}' sem nome - ignorado.")
            continue
        if login:
            if login in logins_planilha:
                avisos.append(f"Linha {linha}: login '{login}' repetido na planilha - usada só a primeira linha.")
                continue
            logins_planilha.add(login)

        cargo_bruto = _valor_rh(row, col_cargo_amz) or _valor_rh(row, col_cargo_idl)
        cargo = _cargo_rh(_valor_rh(row, col_cargo_amz), _valor_rh(row, col_cargo_idl))
        area_bruta = _valor_rh(row, col_area)
        area = (_match_valor_conhecido(area_bruta, AREAS) or area_bruta.upper()) if area_bruta else None
        turno_bruto = _valor_rh(row, col_escala)
        turno = (_match_valor_conhecido(turno_bruto, TURNOS) or turno_bruto.upper()) if turno_bruto else None
        agencia = _valor_rh(row, col_agencia).upper() or None

        item = por_login.get(login) if login else None
        if item is None:
            candidato = por_nome.get(_normalizar(nome_civil)) or por_nome.get(_normalizar(nome))
            # Pelo nome só vale se o cadastro não tem outro login.
            if candidato and (not candidato.login or not login):
                item = candidato
        if item is not None and item.id in vistos_ids:
            avisos.append(f"Linha {linha}: '{nome}' casou com um cadastro já atualizado por outra linha - ignorado.")
            continue

        if item is None:
            novo = HCGig2(
                nome_completo=nome,
                login=login,
                cargo=cargo or "",
                pit_trainee=_cargo_normalizado(cargo_bruto) == "PIT TRAINEE",
                area=area,
                turno=turno,
                agencia=agencia,
                status="OPERACIONAL",
                presente_fc=True,
            )
            db.session.add(novo)
            inseridos.append(novo)
            if not cargo:
                avisos.append(f"Linha {linha}: '{nome}' cadastrado sem cargo (CARGO AMAZON vazio).")
            continue

        vistos_ids.add(item.id)
        novos = {"nome_completo": nome, "login": login or item.login, "agencia": agencia}
        if cargo:
            novos["cargo"] = cargo
        temporario = item.status in _STATUS_ALOCACAO_TEMPORARIA or bool(item.ls_retorno_data)
        if not temporario:
            if area:
                novos["area"] = area
            if turno:
                novos["turno"] = turno
        mudou = {
            campo: (getattr(item, campo) or "", valor or "")
            for campo, valor in novos.items()
            if (getattr(item, campo) or "") != (valor or "")
        }
        if item.status == "Desligado":
            avisos.append(f"'{item.nome_completo}' ({item.login or 'sem login'}) está Desligado no HC mas aparece em ATIVOS no RH - status não alterado.")
        if not mudou:
            sem_mudanca += 1
            continue

        alteracoes.append({
            "nome": nome,
            "login": novos["login"] or "",
            "campos": {c: {"de": de, "para": para} for c, (de, para) in mudou.items()},
        })
        if not simular:
            _registrar(
                "edicao",
                item,
                "Atualizado pela planilha de RH (ATIVOS): " + ", ".join(mudou.keys()),
                json.dumps({c: de for c, (de, _) in mudou.items()}, ensure_ascii=False),
                json.dumps({c: para for c, (_, para) in mudou.items()}, ensure_ascii=False),
            )
        for campo, (_, valor) in mudou.items():
            setattr(item, campo, valor if campo == "cargo" else (valor or None))
        atualizados.append(item)

    ausentes = [r for r in registros if r.id not in vistos_ids and r.status != "Desligado"]
    fora_da_planilha = [
        {"nome": r.nome_completo, "login": r.login or "", "status": r.status}
        for r in ausentes
    ]

    resumo = {
        "simulacao": simular,
        "inseridos": len(inseridos),
        "atualizados": len(atualizados),
        "sem_mudanca": sem_mudanca,
        "novos": [{"nome": n.nome_completo, "login": n.login or "", "cargo": n.cargo,
                   "area": n.area or "", "turno": n.turno or ""} for n in inseridos][:200],
        "alteracoes": alteracoes[:300],
        "total_alteracoes": len(alteracoes),
        "fora_da_planilha": sorted(fora_da_planilha, key=lambda x: _normalizar(x["nome"]))[:300],
        "total_fora_da_planilha": len(fora_da_planilha),
        "avisos": avisos[:100],
        "remover_ausentes": remover_ausentes,
        "removidos": len(ausentes) if remover_ausentes else 0,
    }

    if simular:
        db.session.rollback()
        resumo["mensagem"] = "Prévia da planilha de RH - nada foi gravado."
        return jsonify(resumo)

    try:
        db.session.flush()
        for novo in inseridos:
            _registrar("adicao", novo, "Cadastrado pela planilha de RH (ATIVOS)")
        if remover_ausentes:
            for r in ausentes:
                _registrar(
                    "exclusao",
                    r,
                    f"Removido pela planilha de RH (fora de ATIVOS): {r.nome_completo}",
                    dados_ant=json.dumps(r.to_dict(), ensure_ascii=False),
                )
                db.session.delete(r)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({"erro": f"Erro ao gravar: {str(e)}"}), 500

    resumo["mensagem"] = (
        f"Base {fc} atualizada pela planilha de RH: {len(inseridos)} novo(s), "
        f"{len(atualizados)} atualizado(s)"
        + (f", {len(ausentes)} removido(s) (fora de ATIVOS)." if remover_ausentes else ".")
    )
    return jsonify(resumo)


@hc_bp.route("/api/hc/import", methods=["POST"])
@login_required
def importar_excel():
    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie um arquivo Excel."}), 400

    df = pd.read_excel(arquivo)
    colunas_esperadas = ["nome_completo", "login", "cargo", "area", "turno", "status",
                         "previsao_afastamento", "data_afastamento", "causa_afastamento"]

    normalizadas = {c.lower().strip(): c for c in df.columns}
    faltando = [c for c in colunas_esperadas if c not in normalizadas]
    if faltando:
        return jsonify({"erro": f"Colunas ausentes: {', '.join(faltando)}"}), 400

    inseridos = 0
    atualizados = 0
    processos_preservados = 0

    for _, row in df.iterrows():
        login = str(row[normalizadas["login"]]).strip()
        if not login or login.lower() == "nan":
            login = None

        data_afastamento = None
        raw_date = row[normalizadas["data_afastamento"]]
        if pd.notna(raw_date):
            if isinstance(raw_date, pd.Timestamp):
                data_afastamento = raw_date.date()
            else:
                try:
                    data_afastamento = pd.to_datetime(raw_date).date()
                except Exception:
                    data_afastamento = None

        previsao = row[normalizadas["previsao_afastamento"]]
        previsao_bool = str(previsao).strip().lower() in ["true", "1", "sim", "yes"]

        item = HCGig2.query.filter_by(login=login).first() if login else None
        if not item:
            item = HCGig2(login=login)
            db.session.add(item)
            inseridos += 1
        else:
            atualizados += 1

        job_existente = _formatar_job(item.job)
        item.nome_completo = str(row[normalizadas["nome_completo"]]).strip()
        item.cargo = _formatar_cargo(row[normalizadas["cargo"]])
        item.area = str(row[normalizadas["area"]]).strip() or None
        turno = str(row[normalizadas["turno"]]).strip() or None
        item.status = str(row[normalizadas["status"]]).strip() or "OPERACIONAL"
        item.turno = _turno_inicial(turno) if item.status == "Treinamento" else turno
        col_presente = (
            normalizadas.get("presente_fc")
            or normalizadas.get("presente fc")
            or normalizadas.get("presenca")
            or normalizadas.get("presença")
            or normalizadas.get("chamada")
        )
        col_job = normalizadas.get("job") or normalizadas.get("processo")
        col_he = normalizadas.get("hora_extra_turno") or normalizadas.get("hora extra") or normalizadas.get("he turno") or normalizadas.get("turno extra")
        item.presente_fc = _parse_bool(row[col_presente], default=True) if col_presente else True
        item.presenca_manual = bool(col_presente)
        job_importado = _formatar_job(row[col_job]) if col_job else None
        item.job = job_importado or job_existente
        if not job_importado and job_existente:
            processos_preservados += 1
        item.hora_extra_turno = _formatar_turno_extra(row[col_he]) if col_he else None
        item.previsao_afastamento = previsao_bool
        item.data_afastamento = data_afastamento
        causa = row[normalizadas["causa_afastamento"]]
        item.causa_afastamento = None if pd.isna(causa) else str(causa).strip()
        item.aplicar_status_por_data()

    db.session.commit()
    return jsonify({"mensagem": "Importação concluída.", "inseridos": inseridos, "atualizados": atualizados})


@hc_bp.route("/api/hc/export", methods=["GET"])
@login_required
def exportar_excel():
    registros = HCGig2.query.order_by(HCGig2.nome_completo.asc()).all()
    _aplicar_regra_hc_atual(registros)

    nome = request.args.get("nome", "").strip().lower()
    login = request.args.get("login", "").strip().lower()
    cargo = request.args.get("cargo", "").strip()
    area = request.args.get("area", "").strip()
    turno = request.args.get("turno", "").strip()
    status = request.args.get("status", "").strip()
    agencia = request.args.get("agencia", "").strip()

    registros = [
        r for r in registros
        if (not nome or nome in (r.nome_completo or "").lower())
        and (not login or login in (r.login or "").lower())
        and (not cargo or (r.cargo or "") == cargo)
        and (not area or (r.area or "") == area)
        and (not turno or (r.turno or "") == turno)
        and (not status or (r.status or "") == status)
        and (not agencia or (r.agencia or "") == agencia)
    ]

    dados = []
    for r in registros:
        d = r.to_dict()
        dados.append({
            "ID": d["id"],
            "Nome Completo": d["nome_completo"],
            "Login": d["login"],
            "Cargo": d["cargo"],
            "Area": d["area"],
            "Turno": d["turno"],
            "Agência": d["agencia"],
            "Status": d["status"],
            "Chamada": "SIM" if d["presente_fc"] else "NAO",
            "Job": d["job"],
            "Hora Extra Turno": d["hora_extra_turno"],
            "Status Liberação": d["status_liberacao"],
            "Previsão Afastamento": "SIM" if d["previsao_afastamento"] else "NÃO",
            "Data Afastamento": d["data_afastamento"] or "",
            "Descrição": d["causa_afastamento"] or "",
            "Criado em": d["created_at"] or "",
            "Atualizado em": d["updated_at"] or "",
        })

    df = pd.DataFrame(dados)

    fc_exportacao = _identificador_fc_exportacao()
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=f"HC_{fc_exportacao.upper()}")
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name=f"hc_{fc_exportacao}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@hc_bp.route("/api/lc", methods=["GET"])
@login_required
def listar_lc():
    termo = request.args.get("q", "").strip().lower()
    f_login = request.args.get("login", "").strip().lower()
    f_process = request.args.get("process_name", request.args.get("process", "")).strip()
    f_level = request.args.get("lc_level", request.args.get("level", "")).strip()
    f_area = request.args.get("area", "").strip()
    f_turno = request.args.get("turno", "").strip()
    f_status = request.args.get("status", "").strip()
    f_cargo = request.args.get("cargo", "").strip()
    f_produtividade = request.args.get("produtividade", "").strip().upper()

    hc_por_login = {
        (r.login or "").strip().lower(): r
        for r in HCGig2.query.all()
        if (r.login or "").strip()
    }

    registros = LCAtual.query.order_by(LCAtual.login.asc(), LCAtual.process_name.asc()).all()
    registros = [r for r in registros if (r.login or "").strip().lower() in hc_por_login]
    logins_produtivos = {(r.login or "").strip().lower() for r in registros if (r.login or "").strip()}
    hc_aa_operacionais = {
        login_key: hc_ref for login_key, hc_ref in hc_por_login.items()
        if hc_ref.status == "OPERACIONAL" and _cargo_eh(hc_ref.cargo, "AA", "Associado")
    }
    total_produtivos = len(set(hc_aa_operacionais) & logins_produtivos)
    total_improdutivos = len(set(hc_aa_operacionais) - logins_produtivos)
    dados = []

    for r in registros:
        login_key = (r.login or "").strip().lower()
        hc_ref = hc_por_login.get(login_key)

        if f_login and f_login not in login_key:
            continue
        if f_process and r.process_name != f_process:
            continue
        if f_level and r.lc_level != f_level:
            continue
        if f_area and ((hc_ref.area if hc_ref else "") or "") != f_area:
            continue
        if f_turno and ((hc_ref.turno if hc_ref else "") or "") != f_turno:
            continue
        if f_status and ((hc_ref.status if hc_ref else "") or "") != f_status:
            continue
        if f_cargo and ((hc_ref.cargo if hc_ref else "") or "") != f_cargo:
            continue

        item = {
            **r.to_dict(),
            "nome_completo": hc_ref.nome_completo if hc_ref else "",
            "cargo": hc_ref.cargo if hc_ref else "",
            "area": hc_ref.area if hc_ref else "",
            "turno": hc_ref.turno if hc_ref else "",
            "status": hc_ref.status if hc_ref else "",
            "hc_encontrado": bool(hc_ref),
            "produtividade": "PRODUTIVO",
        }

        if f_produtividade == "IMPRODUTIVO":
            continue

        if termo:
            haystack = " ".join([
                item["login"],
                item["process_name"],
                item["lc_level"],
                item["nome_completo"],
                item["cargo"],
                item["area"],
                item["turno"],
                item["status"],
            ]).lower()
            if termo not in haystack:
                continue

        dados.append(item)

    # AA/Associado operacional no HC e ausente da base atual de LC.
    if f_produtividade != "PRODUTIVO":
        for login_key, hc_ref in hc_por_login.items():
            if login_key in logins_produtivos:
                continue
            if hc_ref.status != "OPERACIONAL" or not _cargo_eh(hc_ref.cargo, "AA", "Associado"):
                continue
            item = {
                "id": None,
                "login": hc_ref.login or "",
                "process_name": "",
                "lc_level": "",
                "created_at": None,
                "updated_at": None,
                "nome_completo": hc_ref.nome_completo or "",
                "cargo": hc_ref.cargo or "",
                "area": hc_ref.area or "",
                "turno": hc_ref.turno or "",
                "status": hc_ref.status or "",
                "hc_encontrado": True,
                "produtividade": "IMPRODUTIVO",
            }
            if f_process or f_level:
                continue
            if f_login and f_login not in login_key:
                continue
            if f_area and (hc_ref.area or "") != f_area:
                continue
            if f_turno and (hc_ref.turno or "") != f_turno:
                continue
            if f_status and (hc_ref.status or "") != f_status:
                continue
            if f_cargo and (hc_ref.cargo or "") != f_cargo:
                continue
            if termo and termo not in " ".join(str(v) for v in item.values()).lower():
                continue
            dados.append(item)

    filtros = {
        "processos": sorted({r.process_name for r in registros if r.process_name}),
        "levels": sorted({r.lc_level for r in registros if r.lc_level}),
        "areas": sorted({r.area for r in hc_por_login.values() if r.area}),
        "turnos": sorted({r.turno for r in hc_por_login.values() if r.turno}),
        "status": sorted({r.status for r in hc_por_login.values() if r.status}),
        "cargos": ["Associado", "PIT"],
    }

    return jsonify({
        "registros": dados,
        "total": len(dados),
        "resumo": {
            "produtivos": total_produtivos,
            "improdutivos": total_improdutivos,
        },
        "filtros": filtros,
    })


@hc_bp.route("/api/lc/import", methods=["POST"])
@login_required
def importar_lc_excel():
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissao para importar LC."}), 403

    arquivo = request.files.get("arquivo")
    if not arquivo:
        return jsonify({"erro": "Envie um arquivo Excel."}), 400

    try:
        df = _read_lc_upload(arquivo)
    except Exception as e:
        return jsonify({"erro": f"Erro ao ler Excel de LC: {str(e)}"}), 400

    col_login = _find_col(df, "login")
    col_process = _find_col(df, "process name") or _find_col(df, "process")
    col_lc_level = _find_col(df, "lc level") or _find_col(df, "level")
    col_employee_id = _find_col(df, "employee id")
    col_job_title = _find_col(df, "job title")
    formato_horas = bool(col_login and col_employee_id and col_job_title and not (col_process and col_lc_level))

    if not formato_horas:
        if not col_login and len(df.columns) > 1:
            col_login = df.columns[1]
        faltando = []
        if not col_login:
            faltando.append("Login")
        if not col_process:
            faltando.append("Process Name")
        if not col_lc_level:
            faltando.append("LC Level")
        if faltando:
            return jsonify({"erro": f"Colunas ausentes: {', '.join(faltando)}"}), 400

    try:
        hc_por_login = {
            (item.login or "").strip().lower(): item
            for item in HCGig2.query.all()
            if (item.login or "").strip()
        }
        if formato_horas:
            logins_planilha = {
                _clean_excel_value(valor).lower()
                for valor in df[col_login].tolist()
                if _clean_excel_value(valor)
            }
            logins_atualizados = sorted(logins_planilha & set(hc_por_login))
            if logins_atualizados:
                LCAtual.query.filter(
                    db.func.lower(db.func.trim(LCAtual.login)).in_(logins_atualizados)
                ).delete(synchronize_session=False)
        else:
            LCAtual.query.delete()

        inseridos = 0
        ignorados = 0
        descartados_sem_hc = 0
        erros = []
        colaboradores_importados = set()
        if formato_horas:
            metadados = {"employee id", "login", "manager", "job title"}
            colunas_processos = [
                coluna for coluna in df.columns
                if _normalizar(coluna) not in metadados
                and not _normalizar(coluna).startswith("total")
            ]
            for idx, row in df.iterrows():
                login = _clean_excel_value(row.get(col_login))
                if not login:
                    ignorados += 1
                    continue
                hc = hc_por_login.get(login.lower())
                if not hc:
                    descartados_sem_hc += 1
                    continue

                registros_login = 0
                for coluna_processo in colunas_processos:
                    valor_bruto = row.get(coluna_processo)
                    horas = _horas_float(valor_bruto)
                    if horas is None:
                        continue
                    db.session.add(LCAtual(
                        login=login,
                        process_name=str(coluna_processo).strip(),
                        horas_processo=horas,
                        lc_level=_lc_por_horas(horas),
                    ))
                    inseridos += 1
                    registros_login += 1

                if registros_login:
                    colaboradores_importados.add(login.lower())
                else:
                    ignorados += 1
        else:
            for idx, row in df.iterrows():
                try:
                    login = _clean_excel_value(row.get(col_login))
                    process_name = _clean_excel_value(row.get(col_process))
                    lc_level = _clean_excel_value(row.get(col_lc_level))

                    if not login and not process_name and not lc_level:
                        ignorados += 1
                        continue

                    if not login or not process_name or not lc_level:
                        erros.append(f"Linha {idx + 2}: login, Process Name e LC Level sao obrigatorios.")
                        continue

                    if login.lower() not in hc_por_login:
                        descartados_sem_hc += 1
                        continue

                    db.session.add(LCAtual(
                        login=login,
                        process_name=process_name,
                        lc_level=lc_level,
                    ))
                    inseridos += 1
                    colaboradores_importados.add(login.lower())
                except Exception as e:
                    erros.append(f"Linha {idx + 2}: {str(e)}")

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({"erro": f"Erro ao gravar LC no banco: {str(e)}"}), 500

    result = {
        "mensagem": "Horas e níveis de LC atualizados com sucesso." if formato_horas else "Base de LC renovada com sucesso.",
        "inseridos": inseridos,
        "colaboradores_atualizados": len(colaboradores_importados),
        "ignorados": ignorados,
        "descartados_sem_hc": descartados_sem_hc,
        "formato": "horas_por_processo" if formato_horas else "lc_tradicional",
    }
    if erros:
        result["erros"] = erros
    return jsonify(result)


@hc_bp.route("/api/lc/export", methods=["GET"])
@login_required
def exportar_lc_excel():
    registros = LCAtual.query.order_by(LCAtual.login.asc(), LCAtual.process_name.asc()).all()
    logins_hc = {
        (item.login or "").strip().lower()
        for item in HCGig2.query.all()
        if (item.login or "").strip()
    }
    registros = [r for r in registros if (r.login or "").strip().lower() in logins_hc]
    dados = [{
        "Login": r.login,
        "Process Name": r.process_name,
        "Horas no Processo": r.horas_processo,
        "LC Level": r.lc_level,
    } for r in registros]

    df = pd.DataFrame(dados)

    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="LC_ATUAL")
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="lc_atual.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ── API: Tickets RH (VTO / VTE) ──────────────────────────────


def _inicio_status_ticket_rh(ticket, data_inicio=None):
    """Converte a data local do ticket para UTC; hoje/passado inicia imediatamente."""
    agora_utc = datetime.utcnow()
    hoje_local = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    inicio_data = _parse_date(data_inicio) or ticket.work_date
    if not inicio_data or inicio_data <= hoje_local:
        return agora_utc
    inicio_local = datetime.combine(inicio_data, datetime.min.time()).replace(
        tzinfo=ZoneInfo("America/Sao_Paulo")
    )
    return inicio_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _destino_vte(ticket, hc):
    area = _match_valor_conhecido(ticket.sector_key, AREAS)
    if not area:
        area = (ticket.sector_key or "").strip().upper()

    candidatos_turno = (ticket.shift_key, ticket.shift_name)
    turno = next(
        (_match_valor_conhecido(valor, TURNOS) for valor in candidatos_turno if _match_valor_conhecido(valor, TURNOS)),
        "",
    )
    if not turno:
        parcial = next(
            (_turno_normalizado(valor) for valor in candidatos_turno if _turno_normalizado(valor) in ("day", "night")),
            "",
        )
        origem = _turno_normalizado(hc.turno)
        cor = "BLUE" if origem.startswith("blue") else "RED" if origem.startswith("red") else ""
        if parcial and cor:
            turno = f"{cor} {parcial.upper()}"
        elif ticket.shift_name or ticket.shift_key:
            turno = (ticket.shift_name or ticket.shift_key).strip().upper()
    return area, turno


def _dados_status_temporario(hc):
    return {
        "cargo": hc.cargo or "",
        "area": hc.area or "",
        "turno": hc.turno or "",
        "status": hc.status,
        "status_agendado": hc.status_agendado or "",
        "status_temporario_inicio": hc.status_temporario_inicio.isoformat() if hc.status_temporario_inicio else "",
        "status_temporario_fim": hc.status_temporario_fim.isoformat() if hc.status_temporario_fim else "",
    }


@hc_bp.route("/api/rh-tickets", methods=["GET"])
@login_required
def listar_rh_tickets():
    from models.portal_ticket_claims import CLAIM_TYPES, PortalTicketClaim
    try:
        tickets = (
            PortalTicketClaim.query
            .filter(
                PortalTicketClaim.premise_type.in_(CLAIM_TYPES),
                PortalTicketClaim.cancelled_at.is_(None),
                db.or_(
                    PortalTicketClaim.hcview_resolvido.is_(None),
                    PortalTicketClaim.hcview_resolvido == False,  # noqa: E712
                ),
                db.func.lower(PortalTicketClaim.status) == "ativo",
            )
            .order_by(PortalTicketClaim.created_at.asc())
            .all()
        )
    except Exception:
        db.session.rollback()
        return jsonify([])

    # Enriquece com dados do HC pelo associado_id
    hc_por_id = {
        r.id: r for r in HCGig2.query.all()
    }

    resultado = []
    for t in tickets:
        item = t.to_dict()
        hc = hc_por_id.get(t.associado_id)
        item["solicitante_nome"] = hc.nome_completo if hc else f"ID {t.associado_id}"
        item["solicitante_login"] = hc.login or "" if hc else ""
        item["solicitante_cargo"] = hc.cargo or "" if hc else ""
        item["solicitante_area"] = hc.area or "" if hc else ""
        item["solicitante_turno"] = hc.turno or "" if hc else ""
        # RME responsável: busca pelo setor_key do ticket
        rme = HCGig2.query.filter(
            HCGig2.area == "RME",
            HCGig2.status == "OPERACIONAL",
        ).first()
        item["rme_responsavel_nome"] = rme.nome_completo if rme else ""
        item["rme_responsavel_login"] = rme.login or "" if rme else ""
        # URL para resolver pendência direto no login
        item["resolver_url"] = f"/atualizar?login={item['solicitante_login']}" if item["solicitante_login"] else "/atualizar"
        resultado.append(item)

    # Filtra por RME se não for admin
    if not current_user.is_admin:
        login_atual = (current_user.login or "").strip().lower()
        resultado = [
            item for item in resultado
            if (item["rme_responsavel_login"] or "").strip().lower() == login_atual
        ]

    return jsonify(resultado)


@hc_bp.route("/api/rh-tickets/<int:ticket_id>/resolver", methods=["POST"])
@login_required
def resolver_rh_ticket(ticket_id):
    from models.portal_ticket_claims import PortalTicketClaim
    try:
        ticket = PortalTicketClaim.query.get_or_404(ticket_id)
    except Exception:
        db.session.rollback()
        return jsonify({"erro": "Tabela portal_ticket_claims indisponível."}), 503

    if ticket.hcview_resolvido:
        return jsonify({"erro": "Ticket já resolvido."}), 409
    if ticket.cancelled_at:
        return jsonify({"erro": "Ticket cancelado pela ferramenta de origem."}), 409

    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissão para validar tickets RH."}), 403

    hc = HCGig2.query.get(ticket.associado_id) if ticket.associado_id else None
    data = request.get_json() or {}
    acao = (data.get("acao") or "resolver").lower()

    if acao == "rejeitar":
        ticket.hcview_resolvido = True
        ticket.hcview_resolvido_em = datetime.utcnow()
        ticket.hcview_resolvido_por_login = current_user.login
        ticket.hcview_resolvido_por_nome = current_user.nome
        ticket.hcview_observacao = f"[REJEITADO] {data.get('observacao') or ''}"
        db.session.commit()
        return jsonify({"mensagem": "Ticket rejeitado.", "item": ticket.to_dict()})

    # ── Aplicar regras de negócio ──────────────────────────────────────────
    tipo = (ticket.premise_type or "").upper()
    if tipo not in ("VTE", "VTO"):
        return jsonify({"erro": f"Tipo de ticket RH não suportado: {tipo or 'vazio'}."}), 422
    if not hc:
        return jsonify({"erro": "Colaborador do ticket não foi localizado no HC Overview."}), 404
    if hc.status in ("VTE", "VTO") or hc.status_agendado in ("VTE", "VTO"):
        return jsonify({"erro": "O colaborador já possui um VTE/VTO ativo ou agendado."}), 409

    inicio = _inicio_status_ticket_rh(ticket, data.get("data_inicio"))
    fim = inicio + timedelta(hours=12)
    agora = datetime.utcnow()
    agendado = inicio > agora
    dados_ant = json.dumps(_dados_status_temporario(hc))

    hc.status_temporario_inicio = inicio
    hc.status_temporario_fim = fim
    hc.status_agendado = tipo if agendado else None

    if tipo == "VTE":
        area_destino, turno_destino = _destino_vte(ticket, hc)
        if not area_destino or not turno_destino:
            return jsonify({"erro": "O ticket VTE não possui setor e escala de destino válidos."}), 422
        ticket.hcview_area_origem = hc.area
        ticket.hcview_turno_origem = hc.turno
        ticket.hcview_vte_revertido = False
        hc.vte_area_origem = hc.area
        hc.vte_turno_origem = hc.turno
        hc.vte_area_destino = area_destino
        hc.vte_turno_destino = turno_destino
        if not agendado:
            hc.area = area_destino
            hc.turno = turno_destino
    else:
        hc.vte_area_origem = None
        hc.vte_turno_origem = None
        hc.vte_area_destino = None
        hc.vte_turno_destino = None

    if not agendado:
        hc.status = tipo

    dados_nov = json.dumps(_dados_status_temporario(hc))
    inicio_local = inicio.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Sao_Paulo"))
    fim_local = fim.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Sao_Paulo"))
    if agendado:
        descricao = f"Ticket RH {tipo} #{ticket.id} agendado para {inicio_local.strftime('%d/%m/%Y %H:%M')}"
        if tipo == "VTE":
            descricao += (
                f"; setor/escala: {hc.vte_area_origem or '-'} / {hc.vte_turno_origem or '-'}"
                f" → {hc.vte_area_destino or '-'} / {hc.vte_turno_destino or '-'}"
            )
    else:
        descricao = f"Ticket RH {tipo} #{ticket.id} aplicado: status → {tipo}"
        if tipo == "VTE":
            descricao += (
                f"; setor/escala: {hc.vte_area_origem or '-'} / {hc.vte_turno_origem or '-'}"
                f" → {hc.area or '-'} / {hc.turno or '-'}"
            )
    descricao += f"; retorno automático para OPERACIONAL em {fim_local.strftime('%d/%m/%Y %H:%M')}"
    _registrar("edicao_status", hc, descricao, dados_ant=dados_ant, dados_nov=dados_nov)

    ticket.hcview_resolvido = True
    ticket.hcview_resolvido_em = datetime.utcnow()
    ticket.hcview_resolvido_por_login = current_user.login
    ticket.hcview_resolvido_por_nome = current_user.nome
    ticket.hcview_observacao = data.get("observacao") or ""
    db.session.commit()
    acao_label = "agendado" if agendado else "aplicado"
    return jsonify({
        "mensagem": f"Ticket {tipo} validado e {acao_label}. Retorno automático configurado para 12h.",
        "item": ticket.to_dict(),
        "colaborador": hc.to_dict(),
    })


@hc_bp.route("/api/hc/<int:item_id>/auditoria-fclm/aplicar", methods=["POST"])
@login_required
def aplicar_status_auditoria_fclm(item_id):
    """Aplica VTO (falta confirmada) ou VTE (HE confirmada) a partir da auditoria
    do FCLM no Tree. Mesma regra do ticket de RH: começa agora e volta sozinho
    para OPERACIONAL em 12h (VTE restaura setor/escala de origem)."""
    if not current_user.can_edit:
        return jsonify({"erro": "Sem permissão para aplicar status."}), 403
    hc = HCGig2.query.get_or_404(item_id)
    data = request.get_json() or {}
    tipo = (data.get("acao") or "").strip().upper()
    if tipo not in ("VTE", "VTO"):
        return jsonify({"erro": "Ação inválida (use VTE ou VTO)."}), 400
    # VTE pode entrar em cima de um LS do mesmo site (HE + emprestado no dia):
    # o LS fica guardado e volta quando o VTE acabar. VTO em LS continua bloqueado.
    ls_por_baixo = tipo == "VTE" and hc.status == "LS" and not getattr(hc, "ls_site_origem", None)
    if not ls_por_baixo and (hc.status in ("LS", "Licença", "Férias", "Desligado") or getattr(hc, "ls_site_origem", None)):
        return jsonify({"erro": f"{hc.nome_completo} está com status {hc.status}; ajuste no List antes."}), 409
    if hc.status in ("VTE", "VTO") or hc.status_agendado in ("VTE", "VTO"):
        return jsonify({"erro": "O colaborador já possui um VTE/VTO ativo ou agendado."}), 409

    area_destino = turno_destino = None
    if tipo == "VTE":
        area_destino = _match_valor_conhecido(data.get("area") or "", AREAS) or hc.area
        turno_destino = _match_valor_conhecido(data.get("turno") or "", TURNOS)
        if not turno_destino:
            return jsonify({"erro": "Informe o turno em que a HE foi feita."}), 422

    inicio = datetime.utcnow()
    fim = inicio + timedelta(hours=12)
    dados_ant = json.dumps(_dados_status_temporario(hc))
    hc.status_temporario_inicio = inicio
    hc.status_temporario_fim = fim
    hc.status_agendado = None
    hc.data_inicio_ausencia = None
    if tipo == "VTE":
        hc.vte_area_origem = hc.area
        hc.vte_turno_origem = hc.turno
        hc.vte_area_destino = area_destino
        hc.vte_turno_destino = turno_destino
        hc.area = area_destino
        hc.turno = turno_destino
    else:
        hc.vte_area_origem = None
        hc.vte_turno_origem = None
        hc.vte_area_destino = None
        hc.vte_turno_destino = None
    hc.status = tipo

    fim_local = fim.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Sao_Paulo"))
    descricao = f"Auditoria FCLM: status → {tipo}"
    if tipo == "VTE":
        descricao += (f"; setor/escala: {hc.vte_area_origem or '-'} / {hc.vte_turno_origem or '-'}"
                      f" → {hc.area or '-'} / {hc.turno or '-'}")
    volta = "LS" if ls_por_baixo else "OPERACIONAL"
    if ls_por_baixo:
        descricao += f"; em cima do LS (origem {hc.ls_area_origem or '-'} / {hc.ls_turno_origem or '-'})"
    descricao += f"; retorno automático para {volta} em {fim_local.strftime('%d/%m/%Y %H:%M')}"
    _registrar("edicao_status", hc, descricao, dados_ant=dados_ant,
               dados_nov=json.dumps(_dados_status_temporario(hc)))
    db.session.commit()
    return jsonify({"mensagem": f"{tipo} aplicado para {hc.nome_completo}"
                                f"{' (continua em LS por baixo)' if ls_por_baixo else ''}. Volta para {volta} em "
                                f"{fim_local.strftime('%d/%m %H:%M')}.", "colaborador": hc.to_dict()})


# ── API: Dashboard ─────────────────────────────────────────────

CARGOS_DASHBOARD = ("AA", "Associado", "PIT", "PIT Trainee")
# Setores da operação (pedido do usuário, 18/12/2026): o Tree e o quadro ao
# vivo do Dashboard só mostram estes. FACILITIES, INSUMOS, LP, RME etc. ficam fora.
AREAS_OPERACIONAIS = ("INBOUND", "OUTBOUND", "TRANSFER IN", "TRANSFER OUT", "ICQA", "C-RET")


def _area_operacional(area):
    return (area or "").strip().upper() in AREAS_OPERACIONAIS


class _VistaQuadro:
    """Le o registro do HC trocando só setor/escala/status - nunca grava nada."""

    def __init__(self, base, **troca):
        self._base = base
        self.__dict__.update(troca)

    def __getattr__(self, nome):
        return getattr(self._base, nome)


def _emprestado_ls(r):
    """Está em LS agora (inclusive LS guardado por baixo de um VTE) e sabemos a origem."""
    return bool(r.ls_area_origem) and (r.status == "LS" or r.ls_por_baixo())


def _quadro_por_origem(registros):
    """Quadro "sem LS" (filtro LS desligado): quem foi emprestado volta a contar
    no setor de origem, como OPERACIONAL; quem veio emprestado de outro setor sai
    do setor onde está. Exemplo do usuário: OUTBOUND tem 30, emprestou 2 -> sem
    LS continua 30; com LS ligado vira 28 (e 32 se tivesse recebido 2).
    Empréstimo vindo de outro site (ls_site_origem) não é deste quadro."""
    vista = []
    for r in registros:
        if r.status == "LS" and r.ls_area_origem:
            if r.ls_site_origem:
                continue
            vista.append(_VistaQuadro(
                r, area=r.ls_area_origem, turno=r.ls_turno_origem or r.turno, status="OPERACIONAL",
            ))
        else:
            vista.append(r)
    return vista


def quadro_ao_vivo(registros, turno=None, areas=None):
    """Quem está alocado em cada setor operacional AGORA: operacionais do próprio
    setor + LS que entrou + VTE (HE) alocado. ls_saiu mostra quem o setor emprestou."""
    setores = {a: {"setor": a, "operacional": 0, "ls": 0, "vte": 0, "ls_saiu": 0}
               for a in AREAS_OPERACIONAIS if not areas or a in areas}
    for r in registros:
        area = (r.area or "").strip().upper()
        no_turno = not turno or (r.turno or "").strip().upper() == turno
        if area in setores and no_turno:
            if r.status == "OPERACIONAL":
                setores[area]["operacional"] += 1
            elif r.status == "LS":
                setores[area]["ls"] += 1
            elif r.status == "VTE":
                setores[area]["vte"] += 1
        if _emprestado_ls(r):
            origem = (r.ls_area_origem or "").strip().upper()
            turno_origem = (r.ls_turno_origem or r.turno or "").strip().upper()
            if origem in setores and (not turno or turno_origem == turno) and not r.ls_site_origem:
                setores[origem]["ls_saiu"] += 1
    linhas = list(setores.values())
    for l in linhas:
        l["total"] = l["operacional"] + l["ls"] + l["vte"]
    return linhas


@hc_bp.route("/api/hc/dashboard/quadro-ao-vivo", methods=["GET"])
@login_required
def dashboard_quadro_ao_vivo():
    turno = (request.args.get("turno") or "").strip().upper()
    if turno not in TURNOS:
        turno = ""
    f_cargo = _parse_multi_filtro(request.args.get("cargo", ""))
    todos = HCGig2.query.all()
    _aplicar_regra_hc_atual(todos)
    todos = [r for r in todos if _cargo_eh(r.cargo, *CARGOS_DASHBOARD)]
    if f_cargo:
        todos = [r for r in todos if r.cargo in f_cargo]
    setores = quadro_ao_vivo(todos, turno or None)
    return jsonify({
        "turno": turno,
        "setores": setores,
        "total": {k: sum(s[k] for s in setores) for k in ("operacional", "ls", "vte", "ls_saiu", "total")},
        "atualizado_em": datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%H:%M:%S"),
    })


@hc_bp.route("/api/hc/dashboard", methods=["GET"])
@login_required
def dashboard_data():
    # Cada filtro aceita múltiplos valores separados por vírgula (multi-filtro via Ctrl+clique no front).
    f_area    = _parse_multi_filtro(request.args.get("area", ""))
    f_turno   = _parse_multi_filtro(request.args.get("turno", ""))
    f_status  = _parse_multi_filtro(request.args.get("status", ""))
    f_cargo   = _parse_multi_filtro(request.args.get("cargo", ""))
    f_agencia = _parse_multi_filtro(request.args.get("agencia", ""))

    todos = HCGig2.query.all()
    _aplicar_regra_hc_atual(todos)
    # Pedido do usuário (17/12/2026): o Dashboard é só de AA e PIT (inclui PIT
    # Trainee, que é gravado como PIT). Analista e demais cargos ficam fora de
    # tudo aqui - cards, gráficos, filtros e LC.
    todos = [r for r in todos if _cargo_eh(r.cargo, *CARGOS_DASHBOARD)]

    # Filtro LS (pedido do usuário, 18/12/2026): ligado = quadro real de agora
    # (emprestado sai da origem e entra no destino); desligado = quadro de
    # origem, sem empréstimo nenhum.
    ls_ligado = "LS" in f_status
    registros = todos if ls_ligado else _quadro_por_origem(todos)
    if f_area:
        registros = [r for r in registros if (r.area or "") in f_area]
    if f_turno:
        registros = [r for r in registros if (r.turno or "") in f_turno]
    if f_status:
        registros = [r for r in registros if r.status in f_status]
    if f_cargo:
        registros = [r for r in registros if r.cargo in f_cargo]
    if f_agencia:
        registros = [r for r in registros if (r.agencia or "") in f_agencia]

    total      = len(registros)
    operacional = sum(1 for r in registros if r.status == "OPERACIONAL")
    off        = sum(1 for r in registros if r.status == "OFF")
    treinamento = sum(1 for r in registros if r.status == "Treinamento")
    ausencia   = sum(1 for r in registros if r.status in ("Ausência", "Ausencia"))
    licenca    = sum(1 for r in registros if r.status == "Licença")
    ferias     = sum(1 for r in registros if r.status == "Férias")
    vte        = sum(1 for r in registros if r.status == "VTE")
    vto        = sum(1 for r in registros if r.status == "VTO")
    ls         = sum(1 for r in registros if r.status == "LS")

    outbound_areas = {"OUTBOUND", "TRANSFER OUT", "INSUMOS", "LP"}
    inbound_areas  = {"INBOUND", "TRANSFER IN", "TRANSFERIN", "C-RET"}
    icqa_areas     = {"ICQA"}

    por_area  = {}
    por_cargo = {}
    por_turno = {}

    def _conta_no_turno(registro, turno):
        return registro.turno == turno

    for r in registros:
        por_area[r.area or "—"]   = por_area.get(r.area or "—", 0) + 1
        # cargo_exibicao separa PIT Trainee do PIT normal só aqui (visual) - todo o
        # resto (capacidade, tickets, filtros de cargo) continua olhando r.cargo puro.
        por_cargo[r.cargo_exibicao()] = por_cargo.get(r.cargo_exibicao(), 0) + 1
        por_turno[r.turno or "—"] = por_turno.get(r.turno or "—", 0) + 1

    por_area  = dict(sorted(por_area.items(),  key=lambda x: x[1], reverse=True))
    por_cargo = dict(sorted(por_cargo.items(), key=lambda x: x[1], reverse=True))

    pct_outbound = round((sum(v for k, v in por_area.items() if k in outbound_areas) / total) * 100, 1) if total else 0
    pct_inbound  = round((sum(v for k, v in por_area.items() if k in inbound_areas)  / total) * 100, 1) if total else 0
    pct_icqa     = round((sum(v for k, v in por_area.items() if k in icqa_areas)     / total) * 100, 1) if total else 0

    associados_e_pits = {}
    for turno in TURNOS:
        associados_e_pits[turno] = {
            "Associado": sum(1 for r in registros if _conta_no_turno(r, turno) and _cargo_eh(r.cargo, "AA", "Associado")),
            "PIT":       sum(1 for r in registros if _conta_no_turno(r, turno) and _cargo_eh(r.cargo, "PIT")),
        }

    operacional_por_turno = {}
    for turno in TURNOS:
        if turno == "ADM":
            continue
        operacional_por_turno[turno] = {
            "Associado": sum(1 for r in registros if _conta_no_turno(r, turno) and _cargo_eh(r.cargo, "AA", "Associado") and r.status == "OPERACIONAL"),
            "PIT":       sum(1 for r in registros if _conta_no_turno(r, turno) and _cargo_eh(r.cargo, "PIT")             and r.status == "OPERACIONAL"),
        }

    areas_disponiveis    = sorted({r.area  or "" for r in todos if r.area})
    turnos_disponiveis   = sorted({r.turno for r in todos if r.turno})
    status_disponiveis   = sorted({r.status for r in todos})
    agencias_disponiveis = sorted({r.agencia or "" for r in todos if r.agencia})

    hc_por_login = {
        (r.login or "").strip().lower(): r
        for r in todos
        if (r.login or "").strip()
    }

    lc_todos = LCAtual.query.all()
    lc_registros = []
    lc_logins = {(lc.login or "").strip().lower() for lc in lc_todos if (lc.login or "").strip()}

    for lc in lc_todos:
        hc_ref = hc_por_login.get((lc.login or "").strip().lower())
        if not hc_ref:
            continue

        if f_area and (hc_ref.area or "") not in f_area:
            continue
        if f_turno and (hc_ref.turno or "") not in f_turno:
            continue
        if f_status and hc_ref.status not in f_status:
            continue
        if f_cargo and hc_ref.cargo not in f_cargo:
            continue

        lc_registros.append((lc, hc_ref))

    def _count_dict(items):
        resultado = {}
        for item in items:
            chave = item or "Sem informacao"
            resultado[chave] = resultado.get(chave, 0) + 1
        return dict(sorted(resultado.items(), key=lambda x: x[1], reverse=True))

    def _unique_people_count(pares):
        return len({(lc.login or "").strip().lower() for lc, _ in pares if (lc.login or "").strip()})

    lc_por_processo = _count_dict([lc.process_name for lc, _ in lc_registros])
    lc_por_level = _count_dict([lc.lc_level for lc, _ in lc_registros])
    lc_por_turno = _count_dict([(hc_ref.turno if hc_ref else None) for _, hc_ref in lc_registros])
    lc_por_area = _count_dict([(hc_ref.area if hc_ref else None) for _, hc_ref in lc_registros])
    lc_por_cargo = _count_dict([(hc_ref.cargo if hc_ref else None) for _, hc_ref in lc_registros])
    lc_por_status = _count_dict([(hc_ref.status if hc_ref else None) for _, hc_ref in lc_registros])

    lc_processo_level = {}
    for lc, _ in lc_registros:
        processo = lc.process_name or "Sem informacao"
        level = lc.lc_level or "Sem informacao"
        lc_processo_level.setdefault(processo, {})
        lc_processo_level[processo][level] = lc_processo_level[processo].get(level, 0) + 1
    lc_processo_level = dict(
        sorted(lc_processo_level.items(), key=lambda x: sum(x[1].values()), reverse=True)[:12]
    )

    lc_turno_level = {}
    for lc, hc_ref in lc_registros:
        turno = (hc_ref.turno if hc_ref else None) or "Sem informacao"
        level = lc.lc_level or "Sem informacao"
        lc_turno_level.setdefault(turno, {})
        lc_turno_level[turno][level] = lc_turno_level[turno].get(level, 0) + 1

    lc_top_login = _count_dict([lc.login for lc, _ in lc_registros])
    lc_top_login = dict(list(lc_top_login.items())[:15])
    lc_improdutivos = sum(
        1 for r in registros
        if r.status == "OPERACIONAL"
        and _cargo_eh(r.cargo, "AA", "Associado")
        and (r.login or "").strip().lower() not in lc_logins
    )

    return jsonify({
        "cards": {
            "hc_total": total,
            "hc_operacional": operacional,
            "pct_outbound": pct_outbound,
            "pct_inbound":  pct_inbound,
            "pct_icqa":     pct_icqa,
        },
        "por_area":  por_area,
        "por_cargo": por_cargo,
        "por_turno": por_turno,
        "status": {"OPERACIONAL": operacional, "LS": ls, "VTE": vte, "VTO": vto, "Treinamento": treinamento, "Ausência": ausencia, "Licença": licenca, "Férias": ferias, "OFF": off},
        "associados_e_pits": associados_e_pits,
        "operacional_por_turno": operacional_por_turno,
        "filtros_disponiveis": {
            "areas":    areas_disponiveis,
            "turnos":   turnos_disponiveis,
            "status":   status_disponiveis,
            "cargos":   ["Associado", "PIT"],
            "agencias": agencias_disponiveis,
        },
        "visao_ls": "real" if ls_ligado else "origem",
        "filtros_ativos": {"area": f_area, "turno": f_turno, "status": f_status, "cargo": f_cargo, "agencia": f_agencia},
        "lc": {
            "cards": {
                "total_registros": len(lc_registros),
                "pessoas_com_lc": _unique_people_count(lc_registros),
                "processos": len(lc_por_processo),
                "sem_hc": lc_improdutivos,
            },
            "por_processo": lc_por_processo,
            "por_level": lc_por_level,
            "por_turno": lc_por_turno,
            "por_area": lc_por_area,
            "por_cargo": lc_por_cargo,
            "por_status": lc_por_status,
            "processo_level": lc_processo_level,
            "turno_level": lc_turno_level,
            "top_login": lc_top_login,
        },
    })
