// ── Paleta ───────────────────────────────────────────────────────
// Uma cor de dado só (o azul do app) e seus tons; vermelho/âmbar só onde é
// falta ou alerta. Séries diferentes = tons do mesmo azul, nunca arco-íris.
const AZUL = "#0a4c78";
const TONS = ["#0a4c78", "#4f7fa3", "#93b2cb", "#c9d9e6", "#5b6472", "#9aa3ae"];
const PALETTE = { blue: AZUL, navy: "#062f4b", pink: "#93b2cb", slate: "#9aa3ae" };
const STATUS_COLORS = { "OPERACIONAL": AZUL, "Ausência": "#c4242a", "OFF": "#9aa3ae" };
// Turno: DAY = tom claro, NIGHT = tom escuro da cor da escala.
const TURNO_CORES = {
  "BLUE DAY":   { cor: "#8bb8e8", texto: "#0b2a47" },
  "BLUE NIGHT": { cor: "#1f4e79", texto: "#ffffff" },
  "RED DAY":    { cor: "#f19a9a", texto: "#4a0d0d" },
  "RED NIGHT":  { cor: "#9b1c1c", texto: "#ffffff" },
  "ADM":        { cor: "#b8c0ca", texto: "#111827" },
};
const corTurno = (t) => (TURNO_CORES[(t || "").toUpperCase()] || { cor: "#4f7fa3" }).cor;
// Mesma cor com transparência (PIT ao lado do Associado no mesmo turno).
const corTurnoClara = (t) => corTurno(t) + "8c";
const LC_LEVEL_COLORS = { "LC1": "#c9d9e6", "LC3": "#93b2cb", "LC5": "#4f7fa3", "EXPERT": "#0a4c78", "Sem informacao": "#dfe4ea" };

if (window.Chart) {
  Chart.defaults.font.family = "Arial, Helvetica, sans-serif";
  Chart.defaults.font.size = 12;
  Chart.defaults.color = "#5b6472";
  Chart.defaults.borderColor = "#eef1f5";
}

// ── Estado dos filtros ───────────────────────────────────────────
// Cada campo guarda uma lista de valores selecionados (OR entre eles).
// Clique normal = seleção única | Ctrl/Cmd+clique = modo multi-filtro.
const filtros = { area: [], turno: [], status: [], cargo: [], agencia: [] };
const charts  = {};

// ── Utilitários ──────────────────────────────────────────────────
function appendFiltros(p) {
  if (filtros.area.length)    p.set("area",    filtros.area.join(","));
  if (filtros.turno.length)   p.set("turno",   filtros.turno.join(","));
  if (filtros.status.length)  p.set("status",  filtros.status.join(","));
  if (filtros.cargo.length)   p.set("cargo",   filtros.cargo.join(","));
  if (filtros.agencia.length) p.set("agencia", filtros.agencia.join(","));
}

function buildUrl() {
  const p = new URLSearchParams();
  appendFiltros(p);
  return `/api/hc/dashboard?${p.toString()}`;
}

function listUrl(extra = {}) {
  const p = new URLSearchParams();
  appendFiltros(p);
  Object.entries(extra).forEach(([k, v]) => { if (v) p.set(k, v); });
  return `/atualizar?${p.toString()}`;
}

function lcListUrl(extra = {}) {
  const p = new URLSearchParams();
  appendFiltros(p);
  Object.entries(extra).forEach(([k, v]) => { if (v) p.set(k, v); });
  return `/lc?${p.toString()}`;
}

function destroyChart(id) {
  if (charts[id]) { charts[id].destroy(); delete charts[id]; }
}

function datalabelsPlugin() {
  return {
    id: "datalabels_inline",
    afterDatasetsDraw(chart) {
      const ctx = chart.ctx;
      const horizontal = chart.options.indexAxis === "y";
      chart.data.datasets.forEach((ds, di) => {
        const meta = chart.getDatasetMeta(di);
        meta.data.forEach((bar, i) => {
          const val = ds.data[i];
          if (!val) return;
          ctx.save();
          ctx.font = "600 12px Arial";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          const { x, y } = bar.tooltipPosition();
          const text = Number(val).toLocaleString("pt-BR");
          const width = ctx.measureText(text).width;

          if (horizontal) {
            let labelX = x + width / 2 + 8;
            let fillStyle = "#111827";
            if (labelX + width / 2 > chart.chartArea.right) {
              labelX = x - width / 2 - 8;
              fillStyle = "#fff";
            }
            ctx.fillStyle = fillStyle;
            ctx.fillText(text, labelX, y);
          } else {
            let labelY = y - 10;
            let fillStyle = "#111827";
            if (labelY < chart.chartArea.top + 8) {
              labelY = y + 14;
              fillStyle = "#fff";
            }
            ctx.fillStyle = fillStyle;
            ctx.fillText(text, x, labelY);
          }
          ctx.restore();
        });
      });
    }
  };
}

function maxValue(values) {
  return values.length ? Math.max(...values.map(v => Number(v) || 0)) : 0;
}

function paddedMax(values) {
  const max = maxValue(values);
  if (!max) return 5;
  return Math.ceil(max * 1.18);
}

// ── Render gráfico de barras horizontal (com rótulos externos) ───
function renderBarH(id, labels, values, colors, clickFn) {
  destroyChart(id);
  const ctx = document.getElementById(id);
  charts[id] = new Chart(ctx, {
    type: "bar",
    plugins: [datalabelsPlugin()],
    data: {
      labels,
      datasets: [{
        label: "Quantidade",
        data: values,
        backgroundColor: colors || PALETTE.blue,
        borderRadius: 3, maxBarThickness: 36,
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      indexAxis: "y",
      layout: { padding: { right: 26, top: 8, bottom: 4 } },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: ctx => ` ${ctx.parsed.x}` } }
      },
      scales: {
        x: { suggestedMax: paddedMax(values), grid: { color: "#eef1f5" }, ticks: { color: "#5b6472" } },
        y: { grid: { display: false }, ticks: { color: "#5b6472", font: { size: 11 }, autoSkip: false } }
      },
      onClick(evt, elements) {
        if (!elements.length) return;
        const label = labels[elements[0].index];
        if (clickFn) clickFn(label);
      }
    }
  });
}

// ── Render gráfico de barras vertical ────────────────────────────
function renderBarV(id, labels, values, colors, clickFn) {
  destroyChart(id);
  const ctx = document.getElementById(id);
  charts[id] = new Chart(ctx, {
    type: "bar",
    plugins: [datalabelsPlugin()],
    data: {
      labels,
      datasets: [{
        label: "Quantidade",
        data: values,
        backgroundColor: colors || PALETTE.blue,
        borderRadius: 3, maxBarThickness: 36,
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      layout: { padding: { top: 20, right: 8 } },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: ctx => ` ${ctx.parsed.y}` } }
      },
      scales: {
        y: { suggestedMax: paddedMax(values), grid: { color: "#eef1f5" }, ticks: { color: "#5b6472" } },
        x: { grid: { display: false }, ticks: { color: "#5b6472", font: { size: 11 } } }
      },
      onClick(evt, elements) {
        if (!elements.length) return;
        const label = labels[elements[0].index];
        if (clickFn) clickFn(label);
      }
    }
  });
}

// ── Render doughnut ───────────────────────────────────────────────
function renderDoughnut(id, labels, values, colors, clickFn) {
  destroyChart(id);
  const ctx = document.getElementById(id);
  charts[id] = new Chart(ctx, {
    type: "doughnut",
    data: {
      labels,
      datasets: [{
        data: values,
        backgroundColor: colors,
        borderWidth: 2,
        borderColor: "#fff",
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: "55%",
      plugins: {
        legend: {
          position: "bottom",
          labels: { boxWidth: 14, padding: 10, font: { size: 11 } }
        },
        tooltip: { callbacks: { label: ctx => ` ${ctx.label}: ${ctx.parsed}` } }
      },
      onClick(evt, elements) {
        if (!elements.length) return;
        const label = labels[elements[0].index];
        if (clickFn) clickFn(label);
      }
    }
  });
}

// ── Render grouped bars ───────────────────────────────────────────
function renderGrouped(id, mapa, series, serieColors, clickFn) {
  destroyChart(id);
  const labels   = Object.keys(mapa);
  const datasets = series.map((name, i) => ({
    label: name,
    data: labels.map(l => mapa[l][name] || 0),
    backgroundColor: typeof serieColors[i] === "function" ? labels.map(serieColors[i]) : serieColors[i],
    borderRadius: 3, maxBarThickness: 28,
  }));

  const ctx = document.getElementById(id);
  const allValues = datasets.flatMap(ds => ds.data);
  charts[id] = new Chart(ctx, {
    type: "bar",
    plugins: [datalabelsPlugin()],
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      layout: { padding: { top: 20, right: 8 } },
      plugins: {
        legend: { position: "top", align: "end", labels: { boxWidth: 10, boxHeight: 10, font: { size: 12 },
          generateLabels(chart) {
            return chart.data.datasets.map((ds, i) => {
              const bg = Array.isArray(ds.backgroundColor) ? ds.backgroundColor[0] : ds.backgroundColor;
              const porTurno = typeof serieColors[i] === "function";
              const amostra = porTurno ? (serieColors[i] === corTurnoClara ? "#5b647280" : (serieColors[i] === corTurno ? "#5b6472" : bg)) : bg;
              return { text: ds.label, fillStyle: amostra, strokeStyle: amostra, lineWidth: 0, hidden: !chart.isDatasetVisible(i), datasetIndex: i };
            });
          } } }
      },
      scales: {
        y: { suggestedMax: paddedMax(allValues), grid: { color: "#eef1f5" }, ticks: { color: "#5b6472" } },
        x: { grid: { display: false }, ticks: { color: "#5b6472", font: { size: 11 } } }
      },
      onClick(evt, elements) {
        if (!elements.length) return;
        const label   = labels[elements[0].index];
        const serie   = series[elements[0].datasetIndex];
        if (clickFn) clickFn(label, serie);
      }
    }
  });
}

// ── Renderiza pills de filtro ─────────────────────────────────────
function renderPills(containerId, valores, campo) {
  const el = document.getElementById(containerId);
  el.innerHTML = "";
  valores.forEach(v => {
    const btn = document.createElement("button");
    btn.className = "filter-pill" + (filtros[campo].includes(v) ? " active" : "");
    btn.textContent = v;
    if (campo === "turno" && TURNO_CORES[v]) {
      const dot = document.createElement("i");
      dot.className = "db-dot"; dot.style.background = corTurno(v);
      btn.prepend(dot);
    }
    btn.title = "Ctrl+clique para selecionar vários";
    btn.onclick = (e) => {
      const multi = e.ctrlKey || e.metaKey;
      const selecionados = filtros[campo];
      const jaSelecionado = selecionados.includes(v);

      if (multi) {
        // Modo multi-filtro: adiciona/remove este valor sem mexer nos demais.
        filtros[campo] = jaSelecionado
          ? selecionados.filter(x => x !== v)
          : [...selecionados, v];
      } else {
        // Clique normal: seleção única (clicar de novo limpa).
        filtros[campo] = (jaSelecionado && selecionados.length === 1) ? [] : [v];
      }
      carregarDashboard();
      if (campo === "cargo") carregarQuadroVivo();
    };
    el.appendChild(btn);
  });
}

function topEntries(obj, limit = 12) {
  return Object.fromEntries(Object.entries(obj || {}).slice(0, limit));
}

function seriesFromMap(mapa) {
  const found = new Set();
  Object.values(mapa || {}).forEach(row => {
    Object.keys(row || {}).forEach(k => found.add(k));
  });
  const preferred = ["LC1", "LC3", "LC5", "EXPERT", "Sem informacao"];
  return [
    ...preferred.filter(k => found.has(k)),
    ...Array.from(found).filter(k => !preferred.includes(k)).sort(),
  ];
}

function colorsForSeries(series) {
  return series.map((name, i) => LC_LEVEL_COLORS[name] || TONS[i % TONS.length]);
}

// ── Carregar e renderizar tudo ────────────────────────────────────
async function carregarDashboard() {
  const res  = await fetch(buildUrl());
  const data = await res.json();

  // Cards
  document.getElementById("hcTotal").textContent       = fmtN(data.cards.hc_total);
  document.getElementById("hcOperacional").textContent = fmtN(data.cards.hc_operacional);
  document.getElementById("pctOutbound").textContent   = fmtPct(data.cards.pct_outbound);
  document.getElementById("pctInbound").textContent    = fmtPct(data.cards.pct_inbound);
  document.getElementById("pctIcqa").textContent       = fmtPct(data.cards.pct_icqa);

  // Pills de filtro
  renderPills("filterArea",    data.filtros_disponiveis.areas,    "area");
  renderPills("filterTurno",   data.filtros_disponiveis.turnos,   "turno");
  renderPills("filterStatus",  data.filtros_disponiveis.status,   "status");
  renderPills("filterCargo",   data.filtros_disponiveis.cargos,   "cargo");
  renderPills("filterAgencia", data.filtros_disponiveis.agencias, "agencia");

  // Como o filtro LS está contando o quadro (ver _quadro_por_origem no backend).
  document.getElementById("dbVisaoLS").innerHTML = data.visao_ls === "real"
    ? "<b>LS ligado · quadro real de agora:</b> quem foi emprestado sai do setor de origem e conta no setor onde está; quem chegou emprestado entra na conta."
    : "<b>LS desligado · quadro de origem:</b> quem foi emprestado continua contando no setor dele; quem chegou emprestado não entra. Clique em LS para ver o quadro real.";

  // ── HC por Área (horizontal) ────────────────────────────────
  const areaLabels = Object.keys(data.por_area);
  const areaVals   = Object.values(data.por_area);
  const areaCores  = AZUL;
  renderBarH("chartArea", areaLabels, areaVals, areaCores, (label) => {
    window.location.href = listUrl({ area: label });
  });

  // ── HC por Cargo (vertical) ─────────────────────────────────
  const cargoLabels = Object.keys(data.por_cargo);
  const cargoVals   = Object.values(data.por_cargo);
  const cargoCores  = AZUL;
  renderBarV("chartCargo", cargoLabels, cargoVals, cargoCores, (label) => {
    // No LIST o cargo gravado é sempre "PIT" (o filtro não tem opção "PIT Trainee" -
    // é só um rótulo visual aqui e lá, ver models/hc_gig2.py:cargo_exibicao).
    window.location.href = listUrl({ cargo: label === "PIT Trainee" ? "PIT" : label });
  });

  // ── Associados e PITs por turno ─────────────────────────────
  renderGrouped("chartAssociados", data.associados_e_pits,
    ["Associado", "PIT"],
    [corTurno, corTurnoClara],
    (turno, cargo) => {
      window.location.href = listUrl({ turno, cargo });
    }
  );

  // ── HC por Turno (doughnut) ─────────────────────────────────
  const turnoLabels = Object.keys(data.por_turno);
  const turnoVals   = Object.values(data.por_turno);
  renderBarV("chartTurno", turnoLabels, turnoVals, turnoLabels.map(corTurno), (label) => {
    window.location.href = listUrl({ turno: label });
  });

  // ── Status (horizontal) ─────────────────────────────────────
  const statusLabels = Object.keys(data.status);
  const statusVals   = Object.values(data.status);
  const statusCores  = statusLabels.map(l => STATUS_COLORS[l] || "#4f7fa3");
  renderBarH("chartStatus", statusLabels, statusVals, statusCores, (label) => {
    window.location.href = listUrl({ status: label });
  });

  // ── HC Operacional por Turno (grouped) ──────────────────────
  renderGrouped("chartOperacionalTurno", data.operacional_por_turno,
    ["Associado", "PIT"],
    [corTurno, corTurnoClara],
    (turno, cargo) => {
      window.location.href = listUrl({ turno, cargo, status: "OPERACIONAL" });
    }
  );

  const lc = data.lc || {};
  const lcCards = lc.cards || {};
  document.getElementById("lcTotalRegistros").textContent = fmtN(lcCards.total_registros);
  document.getElementById("lcPessoas").textContent = fmtN(lcCards.pessoas_com_lc);
  document.getElementById("lcProcessos").textContent = fmtN(lcCards.processos);
  document.getElementById("lcSemHc").textContent = fmtN(lcCards.sem_hc);

  const lcProcesso = topEntries(lc.por_processo, 15);
  const lcProcessoLabels = Object.keys(lcProcesso);
  const lcProcessoVals = Object.values(lcProcesso);
  renderBarH("chartLCProcesso", lcProcessoLabels, lcProcessoVals,
    AZUL,
    (label) => { window.location.href = lcListUrl({ process_name: label }); }
  );

  const lcLevelLabels = Object.keys(lc.por_level || {});
  const lcLevelVals = Object.values(lc.por_level || {});
  renderBarV("chartLCLevel", lcLevelLabels, lcLevelVals,
    lcLevelLabels.map((l, i) => LC_LEVEL_COLORS[l] || TONS[i % TONS.length]),
    (label) => { window.location.href = lcListUrl({ lc_level: label }); }
  );

  const lcTurnoLabels = Object.keys(lc.por_turno || {});
  const lcTurnoVals = Object.values(lc.por_turno || {});
  renderBarV("chartLCTurno", lcTurnoLabels, lcTurnoVals,
    lcTurnoLabels.map(corTurno),
    (label) => { window.location.href = lcListUrl({ turno: label }); }
  );

  const lcArea = topEntries(lc.por_area, 12);
  const lcAreaLabels = Object.keys(lcArea);
  renderBarH("chartLCArea", lcAreaLabels, Object.values(lcArea),
    AZUL,
    (label) => { window.location.href = lcListUrl({ area: label }); }
  );

  const lcCargo = topEntries(lc.por_cargo, 12);
  const lcCargoLabels = Object.keys(lcCargo);
  renderBarV("chartLCCargo", lcCargoLabels, Object.values(lcCargo),
    AZUL,
    (label) => { window.location.href = lcListUrl({ cargo: label }); }
  );

  const lcStatusLabels = Object.keys(lc.por_status || {});
  renderBarH("chartLCStatus", lcStatusLabels, Object.values(lc.por_status || {}),
    lcStatusLabels.map(l => STATUS_COLORS[l] || "#4f7fa3"),
    (label) => { window.location.href = lcListUrl({ status: label }); }
  );

  const processoLevel = lc.processo_level || {};
  const processoSeries = seriesFromMap(processoLevel);
  renderGrouped("chartLCProcessoLevel", processoLevel, processoSeries, colorsForSeries(processoSeries),
    (process_name, lc_level) => { window.location.href = lcListUrl({ process_name, lc_level }); }
  );

  const turnoLevel = lc.turno_level || {};
  const turnoSeries = seriesFromMap(turnoLevel);
  renderGrouped("chartLCTurnoLevel", turnoLevel, turnoSeries, colorsForSeries(turnoSeries),
    (turno, lc_level) => { window.location.href = lcListUrl({ turno, lc_level }); }
  );

  const topLogin = topEntries(lc.top_login, 15);
  const topLoginLabels = Object.keys(topLogin);
  renderBarH("chartLCTopLogin", topLoginLabels, Object.values(topLogin),
    AZUL,
    (login) => { window.location.href = lcListUrl({ login }); }
  );
}


// ── Presença do turno (mesmos dados validados da Auditoria FCLM do Tree) ──
let turnoPresenca = "";

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtPct = (v) => v === null || v === undefined ? "–" : `${Number(v).toLocaleString("pt-BR", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
const fmtN = (v) => Number(v || 0).toLocaleString("pt-BR");
const plural = (n, um, varios) => `${fmtN(n)} ${n === 1 ? um : varios}`;

function idadeTexto(min) {
  if (min === null || min === undefined) return "";
  if (min < 1) return "agora";
  if (min < 60) return `há ${min} min`;
  const h = Math.floor(min / 60);
  return `há ${h} h${min % 60 ? ` ${min % 60} min` : ""}`;
}

function renderTurnos(turnos, atual) {
  const el = document.getElementById("dbTurnos");
  el.innerHTML = turnos.map(t => {
    const c = TURNO_CORES[t] || { cor: AZUL, texto: "#fff" };
    return `<button type="button" aria-pressed="${t === atual}" data-turno="${esc(t)}" style="--t-cor:${c.cor};--t-texto:${c.texto}"><i class="db-dot"></i>${esc(t)}</button>`;
  }).join("");
  el.querySelectorAll("button").forEach(b => b.addEventListener("click", () => {
    if (b.dataset.turno !== turnoPresenca) carregarPresenca(b.dataset.turno);
  }));
}

function barraHtml(valor, max) {
  const w = max ? Math.max(0, Math.min(100, (valor / max) * 100)) : 0;
  return `<div class="db-barra" aria-hidden="true"><span style="width:${w}%"></span></div>`;
}

function celulaNum(v, classe) {
  return v ? `<td class="num ${classe || ""}">${fmtN(v)}</td>` : `<td class="num db-zero">0</td>`;
}

function linhaSetor(s, total) {
  const att = s.attendance;
  const mov = [];
  if (s.ls_entrou) mov.push(`+${s.ls_entrou} LS`);
  if (s.he) mov.push(`+${s.he} HE`);
  const pessoas = s.pessoas || [];
  const abre = !total && pessoas.length;
  const faltas = s.faltas
    ? `<td class="num db-falta">${fmtN(s.faltas)}${s.ausencias ? `<span class="db-mov">${fmtN(s.ausencias)} Ausência</span>` : ""}</td>`
    : `<td class="num db-zero">0</td>`;
  const linha = `<tr class="${abre ? "db-linha-abre" : ""}" ${abre ? `tabindex="0" role="button" aria-expanded="false" data-setor="${esc(s.setor)}" title="Ver quem são os escalados"` : ""}>
    <td>${abre ? `<span class="db-seta" aria-hidden="true"></span>` : ""}${esc(s.setor)}</td>
    <td class="num">${fmtN(s.escalados)}</td>
    <td class="num">${fmtN(s.presentes)}</td>
    ${faltas}
    ${celulaNum(s.a_confirmar, "db-alerta")}
    <td><div class="db-att-cel">${barraHtml(att || 0, 100)}<b>${fmtPct(att)}</b></div></td>
    <td class="num">${fmtN(s.efetivo)}${mov.length ? `<span class="db-mov">${esc(mov.join(" · "))}</span>` : ""}</td>
  </tr>`;
  if (!abre) return linha;
  const cls = { "presente": "", "Ausência aplicada": "db-falta", "falta pelo login": "db-falta", "a confirmar": "db-alerta" };
  const nomes = pessoas.map(p => `<li><span class="${cls[p.situacao] || ""}">${esc(p.situacao)}</span> ${esc(p.nome_completo)} <small>· ${esc(p.login || "sem login")} · ${esc(p.cargo)}</small></li>`).join("");
  return linha + `<tr class="db-detalhe" hidden><td colspan="7"><ul>${nomes}</ul></td></tr>`;
}

function ligarLinhasSetor() {
  document.querySelectorAll("#dbSetores .db-linha-abre").forEach(tr => {
    const alternar = () => {
      const det = tr.nextElementSibling;
      const aberto = tr.getAttribute("aria-expanded") === "true";
      tr.setAttribute("aria-expanded", String(!aberto));
      det.hidden = aberto;
    };
    tr.addEventListener("click", alternar);
    tr.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); alternar(); } });
  });
}

function itemPessoa(p, extra) {
  return `<li>${esc(p.nome_completo)} <span>· ${esc(p.login || "sem login")} · ${esc(p.area || "sem setor")}${extra ? ` · ${esc(extra)}` : ""}</span></li>`;
}

function renderPresenca(d) {
  const vazio = document.getElementById("dbPresencaVazia");
  const corpo = document.getElementById("dbPresenca");
  const achado = document.getElementById("dbAchado");
  const fonte = document.getElementById("dbFonte");
  renderTurnos(d.turnos || [], d.turno);

  if (!d.disponivel) {
    vazio.hidden = false; corpo.hidden = true; fonte.textContent = "";
    achado.textContent = `${d.turno}: sem retrato do FCLM nas últimas 14 h.`;
    return;
  }
  vazio.hidden = true; corpo.hidden = false;

  const idades = [];
  if (d.verificacao_em) idades.push(`verificação por login ${idadeTexto(d.verificacao_idade_min)}`);
  if (d.retrato_em) idades.push(`retrato do FCLM ${idadeTexto(d.retrato_idade_min)}`);
  const velho = Math.min(...[d.verificacao_idade_min, d.retrato_idade_min].filter(v => v !== null && v !== undefined)) > 60;
  fonte.innerHTML = `Dados validados do Tree: <span class="${velho ? "db-velho" : ""}">${esc(idades.join(" · "))}</span>`;

  const t = d.turno_total;
  document.getElementById("dbAttTurno").textContent = fmtPct(t.attendance);
  document.getElementById("dbAttBarra").style.width = `${t.attendance || 0}%`;
  const partes = [`<b>${fmtN(t.presentes)}</b> de ${plural(t.escalados, "escalado", "escalados")} presentes`];
  partes.push(t.faltas ? `<span class="db-falta">${plural(t.faltas, "falta confirmada", "faltas confirmadas")}</span>` : "nenhuma falta confirmada");
  if (t.a_confirmar) partes.push(`<span class="db-alerta">${fmtN(t.a_confirmar)} a confirmar</span>`);
  const fora = Object.entries(t.fora || {}).map(([st, n]) => `${fmtN(n)} ${["VTO", "LS", "OFF"].includes(st) ? st : st.toLowerCase()}`);
  if (fora.length) partes.push(`fora da conta: ${esc(fora.join(", "))}`);
  document.getElementById("dbAttDetalhe").innerHTML = partes.join(" · ");

  const p = d.presentes;
  document.getElementById("dbAA").textContent = fmtN(p.AA);
  document.getElementById("dbPIT").textContent = fmtN(p.PIT);
  document.getElementById("dbAASub").textContent = p.he_aa ? `+${fmtN(p.he_aa)} em HE` : "do turno";
  document.getElementById("dbPITSub").textContent = p.he_pit ? `+${fmtN(p.he_pit)} em HE` : "do turno";
  document.getElementById("dbHE").textContent = fmtN(d.he.total);
  document.getElementById("dbLS").textContent = fmtN(d.ls.total);

  // Achado: a frase do topo diz o que precisa de atenção agora.
  const piores = d.setores.filter(s => s.escalados && (s.faltas || s.a_confirmar))
    .sort((a, b) => (a.attendance ?? 100) - (b.attendance ?? 100));
  let frase = `${esc(d.turno)}: attendance de ${fmtPct(t.attendance)}`;
  if (t.faltas || t.a_confirmar) {
    frase += ` com <b>${plural(t.faltas + t.a_confirmar, "ausente", "ausentes")}</b>`;
    if (piores.length) frase += `; o setor mais desfalcado é ${esc(piores[0].setor)} (${fmtPct(piores[0].attendance)})`;
    if (t.a_confirmar) frase += `. ${fmtN(t.a_confirmar)} ainda a confirmar no Tree`;
  } else {
    frase += ", ninguém faltando";
  }
  achado.innerHTML = frase + ".";

  document.getElementById("dbSetores").innerHTML = d.setores.length
    ? d.setores.map(s => linhaSetor(s)).join("")
    : `<tr><td colspan="7" class="db-zero">Nenhum AA ou PIT escalado neste turno.</td></tr>`;
  ligarLinhasSetor();
  const efetivo = d.setores.reduce((a, s) => a + s.efetivo, 0);
  document.getElementById("dbSetoresTotal").innerHTML = linhaSetor({
    setor: "Turno", escalados: t.escalados, presentes: t.presentes, faltas: t.faltas,
    a_confirmar: t.a_confirmar, attendance: t.attendance, efetivo, ls_saiu: 0, ls_entrou: 0, he: 0,
    ausencias: d.setores.reduce((a, s) => a + (s.ausencias || 0), 0),
  }, true);

  const faltas = d.faltas || [], conf = d.a_confirmar || [];
  document.getElementById("dbFaltasN").textContent = fmtN(faltas.length);
  document.getElementById("dbFaltasLista").innerHTML = faltas.map(f => itemPessoa(f, f.motivo)).join("") || `<li><span>Nenhuma.</span></li>`;
  document.getElementById("dbConfirmarN").textContent = fmtN(conf.length);
  document.getElementById("dbConfirmarLista").innerHTML = conf.map(f => itemPessoa(f, f.motivo)).join("") || `<li><span>Nenhuma.</span></li>`;

  const maxLs = Math.max(0, ...d.ls.por_destino.map(x => x.total));
  document.getElementById("dbLSSetores").innerHTML = d.ls.por_destino.length
    ? d.ls.por_destino.map(x => {
        const origens = Object.entries(x.origens).map(([o, n]) => `${n} de ${o}`).join(" · ");
        return `<li><span>${esc(x.setor)}</span><strong>${fmtN(x.total)}</strong>${barraHtml(x.total, maxLs)}<small>${esc(origens)}</small></li>`;
      }).join("")
    : `<li><span class="db-nada">Ninguém emprestado neste turno.</span></li>`;

  const heSet = Object.entries(d.he.por_setor || {});
  const maxHe = Math.max(0, ...heSet.map(([, n]) => n));
  document.getElementById("dbHESetores").innerHTML = heSet.length
    ? heSet.map(([setor, n]) => `<li><span>${esc(setor)}</span><strong>${fmtN(n)}</strong>${barraHtml(n, maxHe)}</li>`).join("")
    : `<li><span class="db-nada">Nenhum VTE confirmado neste turno.</span></li>`;
  document.getElementById("dbHEN").textContent = fmtN(d.he.lista.length);
  document.getElementById("dbHELista").innerHTML = d.he.lista.map(h => itemPessoa(h,
    `${h.agendado ? "agendado" : "VTE"}${h.turno_origem ? ` · de ${h.turno_origem}` : ""}`)).join("") || `<li><span>Ninguém.</span></li>`;
}

async function carregarPresenca(turno) {
  const url = `/api/hc/dashboard/presenca${turno ? `?turno=${encodeURIComponent(turno)}` : ""}`;
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const d = await res.json();
    turnoPresenca = d.turno;
    renderPresenca(d);
    carregarQuadroVivo();
  } catch (e) {
    document.getElementById("dbAchado").textContent = "Não deu para carregar a presença do turno. Tente atualizar a página.";
    carregarQuadroVivo();
  }
}

document.getElementById("btnLimparFiltros").addEventListener("click", () => {
  filtros.area = []; filtros.turno = []; filtros.status = []; filtros.cargo = []; filtros.agencia = [];
  carregarDashboard();
  carregarQuadroVivo();
});

// ── Quadro ao vivo: operacional + LS que chegou + VTE, por setor ──────
const VIVO_CORES = { operacional: "#0a4c78", ls: "#6fa3d0", vte: "#d97706" };

function totalNaPontaPlugin() {
  return {
    id: "total_na_ponta",
    afterDatasetsDraw(chart) {
      const { ctx } = chart;
      const ultimo = chart.getDatasetMeta(chart.data.datasets.length - 1);
      const totais = chart.$totais || [];
      ultimo.data.forEach((bar, i) => {
        ctx.save();
        ctx.font = "700 13px Arial";
        ctx.fillStyle = "#111827";
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(fmtN(totais[i]), bar.x + 8, bar.y);
        ctx.restore();
      });
    }
  };
}

function renderQuadroVivo(d) {
  const linhas = d.setores || [];
  const labels = linhas.map(l => l.setor);
  const series = [
    ["operacional", "Operacionais"], ["ls", "LS que chegou"], ["vte", "VTE (HE)"],
  ];
  const datasets = series.map(([k, nome]) => ({
    label: nome, data: linhas.map(l => l[k]), backgroundColor: VIVO_CORES[k],
    borderRadius: 2, maxBarThickness: 34, stack: "agora",
  }));
  const id = "chartQuadroVivo";
  if (charts[id]) {
    // Atualiza no lugar (sem piscar a cada minuto).
    charts[id].data.labels = labels;
    charts[id].data.datasets.forEach((ds, i) => { ds.data = datasets[i].data; });
    charts[id].$totais = linhas.map(l => l.total);
    charts[id].$linhas = linhas;
    charts[id].update();
    return;
  }
  charts[id] = new Chart(document.getElementById(id), {
    type: "bar",
    plugins: [totalNaPontaPlugin()],
    data: { labels, datasets },
    options: {
      responsive: true, maintainAspectRatio: false, indexAxis: "y",
      layout: { padding: { right: 40 } },
      plugins: {
        legend: { position: "bottom", labels: { boxWidth: 12, boxHeight: 12 } },
        tooltip: {
          callbacks: {
            footer(items) {
              const l = (charts[id].$linhas || [])[items[0].dataIndex];
              if (!l) return "";
              return `Alocados agora: ${l.total}` + (l.ls_saiu ? `\nEmprestados para outro setor: ${l.ls_saiu}` : "");
            }
          }
        }
      },
      scales: {
        x: { stacked: true, grid: { color: "#eef1f5" }, ticks: { precision: 0 } },
        y: { stacked: true, grid: { display: false }, ticks: { font: { size: 12, weight: "600" }, color: "#111827" } }
      },
      onClick(evt, elements) {
        if (!elements.length) return;
        const setor = labels[elements[0].index];
        window.location.href = listUrl({ area: setor, turno: turnoPresenca || "" });
      }
    }
  });
  charts[id].$totais = linhas.map(l => l.total);
  charts[id].$linhas = linhas;
}

async function carregarQuadroVivo() {
  const p = new URLSearchParams();
  if (turnoPresenca) p.set("turno", turnoPresenca);
  if (filtros.cargo.length) p.set("cargo", filtros.cargo.join(","));
  const aviso = document.querySelector(".db-vivo");
  try {
    const res = await fetch(`/api/hc/dashboard/quadro-ao-vivo?${p.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const d = await res.json();
    document.getElementById("dbVivoTurno").textContent = d.turno || "todos";
    document.getElementById("dbVivoTotal").textContent = fmtN(d.total.total);
    document.getElementById("dbVivoOper").textContent = fmtN(d.total.operacional);
    document.getElementById("dbVivoLS").textContent = fmtN(d.total.ls);
    document.getElementById("dbVivoVTE").textContent = fmtN(d.total.vte);
    document.getElementById("dbVivoSaiu").textContent = fmtN(d.total.ls_saiu);
    document.getElementById("dbVivoHora").textContent = `Ao vivo · atualizado às ${d.atualizado_em}`;
    aviso.classList.remove("db-vivo-erro");
    renderQuadroVivo(d);
  } catch (e) {
    aviso.classList.add("db-vivo-erro");
    document.getElementById("dbVivoHora").textContent = "Sem conexão · tentando de novo";
  }
}
setInterval(() => { if (!document.hidden) carregarQuadroVivo(); }, 60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) carregarQuadroVivo(); });

carregarDashboard();
carregarPresenca();
