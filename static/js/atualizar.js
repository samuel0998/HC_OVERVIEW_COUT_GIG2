// ── Elementos ────────────────────────────────────────────────────
const tabela          = document.getElementById("tabelaHC");
const buscaNome       = document.getElementById("buscaNome");
const buscaLogin      = document.getElementById("buscaLogin");
const filtroCargo     = document.getElementById("filtroCargo");
const filtroArea      = document.getElementById("filtroArea");
const filtroTurno     = document.getElementById("filtroTurno");
const filtroStatus    = document.getElementById("filtroStatus");
const filtroAgencia   = document.getElementById("filtroAgencia");
const mensagem        = document.getElementById("mensagem");
const formEditar      = document.getElementById("formEditar");
const modal           = document.getElementById("modalEdicao");
const modalExcluir    = document.getElementById("modalExcluir");
const fecharModal     = document.getElementById("fecharModal");
const btnExportar     = document.getElementById("btnExportar");
const arquivoImport   = document.getElementById("arquivoImport");
const arquivoImportAgencias = document.getElementById("arquivoImportAgencias");
const btnExportarLC   = document.getElementById("btnExportarLC");
const arquivoImportLC = document.getElementById("arquivoImportLC");
const listaAgencias   = document.getElementById("listaAgencias");
const totalRegistros  = document.getElementById("totalRegistros");
const modalStatus     = document.getElementById("modalStatus");
const btnPedirData    = document.getElementById("btnPedirData");
const lsTipoSite             = document.getElementById("lsTipoSite");
const avisoTransferenciaSite = document.getElementById("avisoTransferenciaSite");
const avisoEmprestimoSite    = document.getElementById("avisoEmprestimoSite");
const camposLSNormal         = document.getElementById("camposLSNormal");

let cache = [];
let excluirId = null;

// ── URL params (vindos do dashboard ou links externos) ───────────
const _p = new URLSearchParams(window.location.search);
const ticketId = _p.get("ticket_id");
if (_p.get("status")) filtroStatus.value = _p.get("status");
if (_p.get("area"))   filtroArea.value   = _p.get("area");
if (_p.get("turno"))  filtroTurno.value  = _p.get("turno");
if (_p.get("cargo"))  filtroCargo.value  = _p.get("cargo");
if (_p.get("login"))  buscaLogin.value   = _p.get("login");
// Agência só tem as opções preenchidas depois que a tabela carrega (lista
// dinâmica, sem enum fixo) - aplica o valor vindo da URL só nesse momento.
const _agenciaFiltroInicial = _p.get("agencia") || "";

// ── Cola da pendência (aparece quando veio de "Resolver Pendência") ──
function _esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function carregarColaPendencia() {
  if (!ticketId) return;
  const box = document.getElementById("colaPendencia");
  try {
    const res = await fetch(`/api/hc/tickets/${encodeURIComponent(ticketId)}/cola`);
    if (!res.ok) return;
    const c = await res.json();

    const rota = c.is_transferencia && c.origem
      ? `<span class="cola-lado">${_esc(c.origem.label)}</span><span class="cola-seta">→</span><span class="cola-lado">${_esc(c.destino.label)}</span>`
      : `<span class="cola-lado">${_esc(c.destino.label)}</span>`;

    const passos = (c.passos || []).map(p => `<li>${_esc(p)}</li>`).join("");
    const comentario = c.comentario
      ? `<div class="cola-comentario"><strong>💬 Comentário da premissa:</strong> ${_esc(c.comentario)}</div>`
      : "";

    box.innerHTML = `
      <div class="cola-head">
        <strong>📋 Cola da pendência — ${_esc(c.tipo_label)}</strong>
        <span class="cola-badge${c.vencido ? " vencido" : ""}">${c.progresso}/${c.quantidade} feito · prazo ${_esc(c.prazo || "—")}</span>
      </div>
      <p class="cola-instrucao">${_esc(c.instrucao)}</p>
      ${comentario}
      <div class="cola-rota">${rota}</div>
      <ol class="cola-passos">${passos}</ol>
      <p class="cola-obs">A validação confere <strong>cargo, setor, escala e turno</strong>. Se algum não bater com o pedido, a pendência não é dada como resolvida.</p>
    `;
    box.classList.remove("hidden");
  } catch (e) {
    /* sem cola, segue a vida */
  }
}
carregarColaPendencia();

// ── Mensagem ─────────────────────────────────────────────────────
function showMessage(text, isError = false) {
  mensagem.textContent = text;
  mensagem.style.color      = isError ? "#b91c1c" : "#166534";
  mensagem.style.background = isError ? "#fde2e2" : "#dcfce7";
  mensagem.style.padding    = "10px 14px";
  mensagem.style.borderRadius = "8px";
  setTimeout(() => {
    mensagem.textContent = "";
    mensagem.style.background = mensagem.style.padding = "";
  }, 7000);
}

const STATUS_CLASS = {
  "OPERACIONAL": "operacional",
  "LS":          "ls",
  "VTE":         "vte",
  "VTO":         "vto",
  "Treinamento": "treinamento",
  "Ausência":    "ausencia",
  "OFF":         "off",
  "Licença":     "licenca",
  "Férias":      "ferias",
  "Desligado":   "desligado",
};

// ── Carregar todos os dados ───────────────────────────────────────
async function carregarTabela() {
  const res = await fetch("/api/hc");
  cache = await res.json();
  atualizarOpcoesAgencia();
  renderTabela();
}

// Agência não tem lista fixa (vem da planilha importada) - monta as opções do
// filtro e do autocomplete do modal a partir do que já existe nos cadastros.
function atualizarOpcoesAgencia() {
  const agenciasExistentes = [...new Set(cache.map(item => item.agencia).filter(Boolean))].sort();

  const valorAtual = filtroAgencia.value || _agenciaFiltroInicial;
  filtroAgencia.innerHTML = '<option value="">Todas as agências</option>' +
    agenciasExistentes.map(a => `<option value="${_esc(a)}">${_esc(a)}</option>`).join("");
  if (valorAtual && agenciasExistentes.includes(valorAtual)) filtroAgencia.value = valorAtual;

  listaAgencias.innerHTML = agenciasExistentes.map(a => `<option value="${_esc(a)}">`).join("");
}

// ── Datas agendadas (Férias/Licença/Desligado marcados para o futuro) ─────
function formatarDataBR(iso) {
  if (!iso) return "";
  const [data, hora] = iso.split("T");
  const [ano, mes, dia] = data.split("-");
  return `${dia}/${mes}/${ano}${hora ? ` ${hora.slice(0, 5)}` : ""}`;
}

// ── Renderizar com filtros locais ─────────────────────────────────
function renderTabela() {
  const qNome  = buscaNome.value.toLowerCase();
  const qLogin = buscaLogin.value.toLowerCase();
  const fCargo   = filtroCargo.value;
  const fArea    = filtroArea.value;
  const fTurno   = filtroTurno.value;
  const fStatus  = filtroStatus.value;
  const fAgencia = filtroAgencia.value;

  const filtrado = cache.filter(item => {
    if (qNome  && !item.nome_completo.toLowerCase().includes(qNome))  return false;
    if (qLogin && !(item.login || "").toLowerCase().includes(qLogin)) return false;
    if (fCargo   && item.cargo                 !== fCargo)   return false;
    if (fAgencia && (item.agencia || "")       !== fAgencia) return false;
    if (fArea   && (item.area  || "")      !== fArea)   return false;
    if (fTurno  && (item.turno || "")      !== fTurno)  return false;
    if (fStatus && item.status             !== fStatus) return false;
    return true;
  });

  tabela.innerHTML = "";
  filtrado.forEach((item, idx) => {
    const sc  = STATUS_CLASS[item.status] || "off";
    const comentario = item.causa_afastamento
      ? `<span title="${item.causa_afastamento}" class="comment-cell">${item.causa_afastamento}</span>`
      : `<span class="comment-empty">—</span>`;
    let agendado = "";
    if (item.status_agendado) {
      const dataRef = (item.status_agendado === "VTE" || item.status_agendado === "VTO")
        ? item.status_temporario_inicio
        : (item.status_agendado === "Desligado" ? item.data_desligamento : item.data_inicio_licenca);
      agendado = `<div class="scheduled-note">🕐 ${item.status_agendado} agendado(a) para ${formatarDataBR(dataRef) || "data indefinida"}</div>`;
    } else if ((item.status === "VTE" || item.status === "VTO") && item.status_temporario_fim) {
      agendado = `<div class="scheduled-note">🕐 Retorno automático${item.status_extra ? " para " + item.status_extra : ""}: ${formatarDataBR(item.status_temporario_fim)}</div>`;
    }
    if (item.ls_retorno_data) {
      const retorno = formatarDataBR(item.ls_retorno_em || item.ls_retorno_data);
      agendado += `<div class="scheduled-note">↩ Retorno LS #${item.ls_ticket_id || "manual"}: ${retorno} para ${item.ls_area_origem || "—"} / ${item.ls_turno_origem || "—"}
        <button type="button" class="link-btn" onclick="retornarLS(${item.id})">Retornar agora</button>
      </div>`;
    }
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${idx + 1}</td>
      <td>${item.nome_completo}</td>
      <td>${item.login || "-"}</td>
      <td>${item.cargo_exibicao || item.cargo}</td>
      <td>${item.area  || "-"}</td>
      <td>${item.turno || "-"}</td>
      <td>${item.agencia || "-"}</td>
      <td><span class="badge ${sc}">${item.status}</span>${item.status_extra ? ` <span class="badge ${String(item.status_extra).toLowerCase()}" title="${item.status_extra} continua por baixo: volta quando o ${item.status} acabar">${item.status_extra}</span>` : ""}${agendado}</td>
      <td class="td-comment">${comentario}</td>
      <td>
        <button class="btn btn-sm" onclick="abrirEdicao(${item.id})">Editar</button>
        <button class="btn btn-sm danger" onclick="confirmarExcluir(${item.id}, '${item.nome_completo.replace(/'/g,"\\'")}')">Excluir</button>
      </td>
    `;
    tabela.appendChild(tr);
  });

  totalRegistros.textContent = `Total: ${filtrado.length} colaborador${filtrado.length !== 1 ? "es" : ""}`;
}

// ── Bloco de status dinâmico ──────────────────────────────────────
function atualizarBlocoStatus() {
  const val = modalStatus.value;
  document.getElementById("blocoLicenca").classList.add("hidden");
  document.getElementById("blocoDesligado").classList.add("hidden");
  document.getElementById("blocoLS").classList.add("hidden");
  document.getElementById("blocoOperacional").classList.add("hidden");

  if (val === "LS") {
    document.getElementById("blocoLS").classList.remove("hidden");
  } else if (val === "Licença" || val === "Férias") {
    document.getElementById("blocoLicenca").classList.remove("hidden");
    document.getElementById("labelLicenca").textContent = `Dados da ${val}`;
  } else if (val === "Desligado") {
    document.getElementById("blocoDesligado").classList.remove("hidden");
  } else {
    let info = "Colaborador consta na operação normalmente.";
    if (val === "Treinamento") {
      info = "Colaborador em treinamento; ainda não conta como capacidade operacional.";
    } else if (val === "Ausência") {
      info = "Ausência: sai da capacidade operacional e volta a OPERACIONAL automaticamente na próxima troca de turno (não precisa esperar o dia seguinte).";
    } else if (val === "VTE") {
      info = "VTE aplicado por ticket RH: retorna ao setor/escala de origem e ao status OPERACIONAL após 12h.";
    } else if (val === "VTO") {
      info = "VTO aplicado por ticket RH: retorna ao status OPERACIONAL após 12h.";
    }
    document.querySelector("#blocoOperacional .op-info").textContent = info;
    document.getElementById("blocoOperacional").classList.remove("hidden");
  }
}

modalStatus.addEventListener("change", atualizarBlocoStatus);

// ── Empréstimo/transferência entre sites (CNF2 <-> IXD - CNF2), dentro do bloco LS ──
function atualizarTipoLSSite() {
  if (!lsTipoSite) return;
  const tipo = lsTipoSite.value;
  const definitivo = tipo === "definitivo";
  const emprestimo = tipo === "emprestimo";
  // O empréstimo cruzado usa os MESMOS campos do LS normal (setor + data de
  // retorno) - só a transferência definitiva não tem retorno, então esconde.
  if (camposLSNormal) camposLSNormal.classList.toggle("hidden", definitivo);
  if (avisoTransferenciaSite) avisoTransferenciaSite.style.display = definitivo ? "" : "none";
  if (avisoEmprestimoSite) avisoEmprestimoSite.style.display = emprestimo ? "" : "none";
}
if (lsTipoSite) {
  lsTipoSite.addEventListener("change", atualizarTipoLSSite);
}

// Checkboxes sem data
document.getElementById("semDataInicio").addEventListener("change", function () {
  document.getElementById("dataInicioLicenca").disabled = this.checked;
  if (this.checked) document.getElementById("dataInicioLicenca").value = "";
});
document.getElementById("semDataFim").addEventListener("change", function () {
  document.getElementById("dataFimLicenca").disabled = this.checked;
  if (this.checked) document.getElementById("dataFimLicenca").value = "";
});

// ── Abrir edição ──────────────────────────────────────────────────
window.abrirEdicao = function (id) {
  const item = cache.find(x => x.id === id);
  if (!item) return;

  formEditar.id.value             = item.id;
  formEditar.nome_completo.value  = item.nome_completo;
  formEditar.login.value          = item.login || "";
  // "PIT Trainee" é só rótulo visual (grava/computa como "PIT" - ver
  // models/hc_gig2.py:cargo_exibicao); usa o rótulo aqui pra reabrir a edição
  // já com "PIT Trainee" selecionado quando for o caso, em vez de resetar
  // pra "PIT" puro a cada edição.
  formEditar.cargo.value          = item.cargo_exibicao || item.cargo;
  formEditar.area.value           = item.area  || "";
  formEditar.turno.value          = item.turno || "";
  formEditar.agencia.value        = item.agencia || "";
  formEditar.status.value         = item.status;

  // LC5: só o status é editável (o backend também ignora os demais campos).
  if (formEditar.dataset.soStatus === "true") {
    ["nome_completo", "login", "cargo", "area", "turno", "agencia"].forEach(n => {
      if (formEditar[n]) formEditar[n].disabled = true;
    });
  }

  // Reset checkboxes
  document.getElementById("semDataInicio").checked = false;
  document.getElementById("semDataFim").checked    = false;
  document.getElementById("dataInicioLicenca").disabled = false;
  document.getElementById("dataFimLicenca").disabled    = false;

  // Preenche campos de licença/férias
  document.getElementById("dataInicioLicenca").value  = item.data_inicio_licenca || "";
  document.getElementById("dataFimLicenca").value     = item.data_fim_licenca    || "";
  document.getElementById("descricaoLicenca").value   = item.causa_afastamento  || "";

  // Preenche campos de desligamento
  document.getElementById("dataDesligamento").value      = item.data_desligamento || "";
  document.getElementById("descricaoDesligamento").value = item.causa_afastamento || "";

  // Em LS ativo, a área atual é o destino; em qualquer outro status ela serve
  // apenas como sugestão inicial para o novo empréstimo.
  document.getElementById("lsAreaDestino").value = item.area || "";
  document.getElementById("lsRetornoData").value = item.ls_retorno_data || "";

  if (lsTipoSite) lsTipoSite.value = "local";
  atualizarTipoLSSite();

  atualizarBlocoStatus();
  modal.classList.remove("hidden");
};

// ── Salvar edição ─────────────────────────────────────────────────
formEditar.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id     = formEditar.id.value;
  const status = formEditar.status.value;

  // Transferência definitiva de site: rota própria, sem os campos normais de LS.
  if (status === "LS" && lsTipoSite && lsTipoSite.value === "definitivo") {
    const nome = formEditar.nome_completo.value;
    const destinoLabel = lsTipoSite.dataset.destinoLabel;
    const confirmado = confirm(
      `Confirma a transferência DEFINITIVA de "${nome}" para ${destinoLabel}?\n\n` +
      `Ele sai daqui agora e é recriado lá sem setor definido (fica em Pendências até alguém preencher a área). ` +
      `Essa ação não pode ser desfeita por aqui.`
    );
    if (!confirmado) return;

    const res = await fetch(`/api/hc/${id}/transferencia-site`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ destino_fc: lsTipoSite.dataset.destinoFc }),
    });
    const result = await res.json();
    if (!res.ok) return showMessage(result.erro || "Erro ao transferir.", true);

    modal.classList.add("hidden");
    showMessage(result.mensagem);
    carregarTabela();
    return;
  }

  // Empréstimo (LS) cruzado: mesmos campos do LS normal, rota própria porque
  // precisa migrar o cadastro pro banco do site de destino.
  if (status === "LS" && lsTipoSite && lsTipoSite.value === "emprestimo") {
    const nome = formEditar.nome_completo.value;
    const destinoLabel = lsTipoSite.dataset.destinoLabel;
    const areaDestino = document.getElementById("lsAreaDestino").value;
    const retornoData = document.getElementById("lsRetornoData").value;
    if (!areaDestino) return showMessage("Selecione o setor de destino do empréstimo.", true);
    if (!retornoData) return showMessage("Informe a data de retorno do empréstimo.", true);

    const confirmado = confirm(
      `Confirma o empréstimo de "${nome}" para ${destinoLabel} / ${areaDestino}, ` +
      `com retorno previsto para ${formatarDataBR(retornoData)}?`
    );
    if (!confirmado) return;

    const res = await fetch(`/api/hc/${id}/emprestimo-site`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        destino_fc: lsTipoSite.dataset.destinoFc,
        area_destino: areaDestino,
        ls_retorno_data: retornoData,
      }),
    });
    const result = await res.json();
    if (!res.ok) return showMessage(result.erro || "Erro ao emprestar.", true);

    modal.classList.add("hidden");
    showMessage(result.mensagem);
    carregarTabela();
    return;
  }

  const payload = {
    nome_completo: formEditar.nome_completo.value,
    login:  formEditar.login.value,
    cargo:  formEditar.cargo.value,
    area:   formEditar.area.value,
    turno:  formEditar.turno.value,
    agencia: formEditar.agencia.value,
    status,
  };

  if (status === "Licença" || status === "Férias") {
    payload.data_inicio_licenca = document.getElementById("dataInicioLicenca").value || null;
    payload.data_fim_licenca    = document.getElementById("dataFimLicenca").value    || null;
    payload.causa_afastamento   = document.getElementById("descricaoLicenca").value;
  } else if (status === "Desligado") {
    payload.data_desligamento = document.getElementById("dataDesligamento").value || null;
    payload.causa_afastamento = document.getElementById("descricaoDesligamento").value;
  } else if (status === "LS") {
    payload.ls_area_destino = document.getElementById("lsAreaDestino").value;
    payload.ls_retorno_data = document.getElementById("lsRetornoData").value || null;
  }

  const res = await fetch(`/api/hc/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });

  const result = await res.json();
  if (!res.ok) return showMessage(result.erro || "Erro ao atualizar.", true);

  let ticketMensagem = "";
  if (ticketId) {
    try {
      const validacaoRes = await fetch(`/api/hc/tickets/${encodeURIComponent(ticketId)}/resolver`, { method: "POST" });
      const validacao = await validacaoRes.json();
      ticketMensagem = validacaoRes.ok
        ? ` ${validacao.mensagem}`
        : ` Ticket ainda pendente: ${validacao.erro || "ação não validada."}`;
    } catch (erro) {
      ticketMensagem = " A alteração foi salva, mas não foi possível validar o ticket agora.";
    }
  }

  modal.classList.add("hidden");
  showMessage(`${result.mensagem}${ticketMensagem}`);
  carregarTabela();
});

// ── Retornar de LS antes do prazo ("puxar de volta" quem emprestou) ────────
window.retornarLS = async function (id) {
  const item = cache.find(x => x.id === id);
  if (!item) return;

  const destino = `${item.ls_area_origem || "—"} / ${item.ls_turno_origem || "—"}`;
  const confirmado = confirm(
    `Retornar "${item.nome_completo}" do LS agora, antes do prazo?\n\n` +
    `Ele volta pro setor/escala de origem (${destino}) e o status volta pra OPERACIONAL.`
  );
  if (!confirmado) return;

  const res = await fetch(`/api/hc/${id}/retornar-ls`, { method: "POST" });
  const result = await res.json();
  if (!res.ok) return showMessage(result.erro || "Erro ao retornar do LS.", true);

  showMessage(result.mensagem);
  carregarTabela();
};

// ── Exclusão ─────────────────────────────────────────────────────
window.confirmarExcluir = function (id, nome) {
  excluirId = id;
  document.getElementById("textoExcluir").textContent =
    `Tem certeza que deseja excluir "${nome}"? Esta ação não pode ser desfeita.`;
  modalExcluir.classList.remove("hidden");
};

document.getElementById("btnConfirmarExcluir").addEventListener("click", async () => {
  if (!excluirId) return;
  const res = await fetch(`/api/hc/${excluirId}`, { method: "DELETE" });
  const result = await res.json();
  modalExcluir.classList.add("hidden");
  excluirId = null;
  if (!res.ok) return showMessage(result.erro || "Erro ao excluir.", true);
  showMessage(result.mensagem);
  carregarTabela();
});

document.getElementById("btnCancelarExcluir").addEventListener("click", () => {
  modalExcluir.classList.add("hidden");
  excluirId = null;
});

// ── Pedir data ao RH ──────────────────────────────────────────────
btnPedirData.addEventListener("click", async () => {
  const id = formEditar.id.value;
  if (!id) return;

  const res    = await fetch(`/api/hc/${id}/pedir-data-desligamento`, { method: "POST" });
  const result = await res.json();

  if (result.mailto) {
    window.location.href = result.mailto;
    return;
  }
  if (!res.ok) return showMessage(result.erro || "Erro ao enviar e-mail.", true);
  showMessage(result.mensagem);
});

// ── Listeners de filtro ───────────────────────────────────────────
fecharModal.addEventListener("click", () => modal.classList.add("hidden"));
buscaNome.addEventListener("input",    renderTabela);
buscaLogin.addEventListener("input",   renderTabela);
filtroCargo.addEventListener("change", renderTabela);
filtroArea.addEventListener("change",  renderTabela);
filtroTurno.addEventListener("change", renderTabela);
filtroStatus.addEventListener("change", renderTabela);
filtroAgencia.addEventListener("change", renderTabela);

// ── Exportar ──────────────────────────────────────────────────────
btnExportar.addEventListener("click", () => {
  const params = new URLSearchParams();
  const filtros = {
    nome: buscaNome.value.trim(),
    login: buscaLogin.value.trim(),
    cargo: filtroCargo.value,
    area: filtroArea.value,
    turno: filtroTurno.value,
    status: filtroStatus.value,
    agencia: filtroAgencia.value,
  };

  Object.entries(filtros).forEach(([chave, valor]) => {
    if (valor) params.set(chave, valor);
  });

  const query = params.toString();
  window.location.href = `/api/hc/export${query ? `?${query}` : ""}`;
});
btnExportarLC.addEventListener("click", () => { window.location.href = "/api/lc/export"; });

// ── Importar CSV ──────────────────────────────────────────────────
arquivoImport?.addEventListener("change", async () => {
  const file = arquivoImport.files[0];
  if (!file) return;
  const formData = new FormData();
  formData.append("arquivo", file);
  showMessage("Importando...");
  const res  = await fetch("/api/hc/import-csv", { method: "POST", body: formData });
  const data = await res.json();
  if (!res.ok) return showMessage(data.erro || "Erro na importação.", true);

  let msg = `${data.mensagem} Inseridos: ${data.inseridos}`;
  if (data.processos_preservados) {
    msg += ` | Processos preservados: ${data.processos_preservados}`;
  }
  showMessage(msg);

  if (data.erros && data.erros.length) {
    const container = document.getElementById("erros-import");
    if (container) {
      container.innerHTML = `
        <div style="margin-top:12px;padding:12px 16px;background:#fff7ed;border:2px solid #f97316;border-radius:8px;">
          <strong style="color:#c2410c;">⚠️ ${data.erros.length} problema(s) encontrado(s) — corrija manualmente:</strong>
          <ul style="margin:8px 0 0 0;padding-left:18px;color:#7c2d12;font-size:13px;">
            ${data.erros.map(e => `<li>${e}</li>`).join("")}
          </ul>
        </div>`;
      container.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  } else {
    const container = document.getElementById("erros-import");
    if (container) container.innerHTML = "";
  }

  carregarTabela();
  arquivoImport.value = "";
});

// ── Importar Agências (planilha: coluna A = login, coluna B = agência) ────
arquivoImportAgencias?.addEventListener("change", async () => {
  const file = arquivoImportAgencias.files[0];
  if (!file) return;
  const formData = new FormData();
  formData.append("arquivo", file);
  showMessage("Importando agências...");
  const res  = await fetch("/api/hc/import-agencias", { method: "POST", body: formData });
  const data = await res.json();
  if (!res.ok) return showMessage(data.erro || "Erro na importação de agências.", true);

  let msg = data.mensagem;
  if (data.sem_mudanca) msg += ` | Sem mudança: ${data.sem_mudanca}`;
  if (data.total_nao_encontrados) msg += ` | Login(s) não encontrado(s): ${data.total_nao_encontrados}`;
  showMessage(msg);

  const container = document.getElementById("erros-import-agencias");
  if (container) {
    if (data.nao_encontrados && data.nao_encontrados.length) {
      container.innerHTML = `
        <div style="margin-top:12px;padding:12px 16px;background:#fff7ed;border:2px solid #f97316;border-radius:8px;">
          <strong style="color:#c2410c;">⚠️ ${data.total_nao_encontrados} login(s) da planilha não encontrado(s) no LIST:</strong>
          <p style="margin:8px 0 0 0;color:#7c2d12;font-size:13px;">${data.nao_encontrados.map(_esc).join(", ")}${data.total_nao_encontrados > data.nao_encontrados.length ? "…" : ""}</p>
        </div>`;
      container.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } else {
      container.innerHTML = "";
    }
  }

  carregarTabela();
  arquivoImportAgencias.value = "";
});

// ── Planilha de RH (aba ATIVOS) - só CWB1: prévia, confirmação, grava ────
const arquivoImportRH = document.getElementById("arquivoImportRH");
const CAMPO_RH_LABEL = { nome_completo: "Nome", login: "Login", cargo: "Cargo", area: "Área", turno: "Turno", agencia: "Agência" };

async function _enviarPlanilhaRH(file, simular, removerAusentes = false) {
  const formData = new FormData();
  formData.append("arquivo", file);
  formData.append("simular", simular ? "1" : "0");
  formData.append("remover_ausentes", removerAusentes ? "1" : "0");
  const res = await fetch("/api/hc/import-rh-ativos", { method: "POST", body: formData });
  const data = await res.json().catch(() => ({ erro: "Resposta inválida do servidor." }));
  return { ok: res.ok, data };
}

function _renderRelatorioRH(data) {
  const container = document.getElementById("relatorio-import-rh");
  if (!container) return;
  const bloco = (titulo, itens, total, cor) => itens && itens.length ? `
    <details style="margin-top:8px"><summary style="cursor:pointer;color:${cor};font-weight:600">${titulo} (${total ?? itens.length})</summary>
      <ul style="margin:6px 0 0 0;padding-left:18px;font-size:13px;max-height:260px;overflow:auto">${itens.join("")}</ul>
    </details>` : "";
  const novos = (data.novos || []).map(n =>
    `<li>${_esc(n.nome)} (${_esc(n.login || "sem login")}) - ${_esc(n.cargo)} · ${_esc(n.area)} · ${_esc(n.turno)}</li>`);
  const alteracoes = (data.alteracoes || []).map(a =>
    `<li>${_esc(a.nome)} (${_esc(a.login || "sem login")}): ${Object.entries(a.campos).map(([c, v]) =>
      `${CAMPO_RH_LABEL[c] || c} <s>${_esc(v.de || "vazio")}</s> → <b>${_esc(v.para || "vazio")}</b>`).join("; ")}</li>`);
  const fora = (data.fora_da_planilha || []).map(f =>
    `<li>${_esc(f.nome)} (${_esc(f.login || "sem login")}) - ${_esc(f.status)}</li>`);
  const avisos = (data.avisos || []).map(a => `<li>${_esc(a)}</li>`);
  container.innerHTML = `
    <div style="margin-top:12px;padding:12px 16px;background:#eff6ff;border:2px solid #3b82f6;border-radius:8px;">
      <strong style="color:#1d4ed8;">${_esc(data.mensagem || "")}</strong>
      ${bloco("Novos cadastros", novos, data.inseridos, "#15803d")}
      ${bloco("Alterações", alteracoes, data.total_alteracoes, "#1d4ed8")}
      ${bloco(data.remover_ausentes && !data.simulacao
          ? "Removidos (estavam no HC e fora de ATIVOS)"
          : "No HC mas fora da planilha de RH", fora, data.total_fora_da_planilha, "#c2410c")}
      ${bloco("Avisos", avisos, avisos.length, "#7c2d12")}
    </div>`;
}

arquivoImportRH?.addEventListener("change", async () => {
  const file = arquivoImportRH.files[0];
  if (!file) return;
  if (file.size > 15 * 1024 * 1024) {
    arquivoImportRH.value = "";
    return showMessage(
      `Arquivo muito grande (${Math.round(file.size / 1048576)} MB) - o servidor não consegue ler a tempo. ` +
      "No Excel, copie só a aba ATIVOS para uma pasta de trabalho nova (colar valores) e envie esse arquivo.", true);
  }
  try {
    showMessage("Lendo a planilha de RH (prévia, nada é gravado ainda)...");
    const previa = await _enviarPlanilhaRH(file, true);
    if (!previa.ok) return showMessage(previa.data.erro || "Erro ao ler a planilha de RH.", true);
    _renderRelatorioRH(previa.data);

    const d = previa.data;
    const confirmou = confirm(
      `Planilha de RH (ATIVOS):\n\n` +
      `• ${d.inseridos} novo(s) cadastro(s)\n` +
      `• ${d.atualizados} colaborador(es) com alteração\n` +
      `• ${d.sem_mudanca} sem mudança\n` +
      `• ${d.total_fora_da_planilha} no HC e fora da planilha\n\n` +
      `Confira o detalhe abaixo da barra. Gravar as mudanças?`
    );
    if (!confirmou) return showMessage("Importação da planilha de RH cancelada - nada foi gravado.");

    let removerAusentes = false;
    if (d.total_fora_da_planilha > 0) {
      removerAusentes = confirm(
        `Remover também os ${d.total_fora_da_planilha} cadastro(s) que estão no HC e NÃO estão na aba ATIVOS?\n\n` +
        `(Desligados não são removidos. A lista está em "No HC mas fora da planilha de RH".)\n\n` +
        `OK = remover  |  Cancelar = manter e só atualizar`
      );
    }

    showMessage("Gravando a planilha de RH...");
    const final = await _enviarPlanilhaRH(file, false, removerAusentes);
    if (!final.ok) return showMessage(final.data.erro || "Erro ao gravar a planilha de RH.", true);
    _renderRelatorioRH(final.data);
    showMessage(final.data.mensagem);
    carregarTabela();
  } finally {
    arquivoImportRH.value = "";
  }
});

// Importar LC Excel
arquivoImportLC.addEventListener("change", async () => {
  const file = arquivoImportLC.files[0];
  if (!file) return;

  const formData = new FormData();
  formData.append("arquivo", file);
  showMessage("Importando LC...");

  const res = await fetch("/api/lc/import", { method: "POST", body: formData });
  const data = await res.json();
  if (!res.ok) return showMessage(data.erro || "Erro na importacao de LC.", true);

  let msg = `${data.mensagem} Registros de processo: ${data.inseridos}`;
  if (data.colaboradores_atualizados !== undefined) {
    msg += ` | Colaboradores atualizados: ${data.colaboradores_atualizados}`;
  }
  msg += ` | Fora do HC descartados: ${data.descartados_sem_hc || 0}`;
  showMessage(msg);

  const container = document.getElementById("erros-import-lc");
  if (container && data.erros && data.erros.length) {
    container.innerHTML = `
      <div style="margin-top:12px;padding:12px 16px;background:#fff7ed;border:2px solid #f97316;border-radius:8px;">
        <strong style="color:#c2410c;">${data.erros.length} problema(s) encontrado(s) na LC:</strong>
        <ul style="margin:8px 0 0 0;padding-left:18px;color:#7c2d12;font-size:13px;">
          ${data.erros.map(e => `<li>${e}</li>`).join("")}
        </ul>
      </div>`;
    container.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } else if (container) {
    container.innerHTML = "";
  }

  arquivoImportLC.value = "";
});

carregarTabela();
