/* Planning Onboarding / Planning Training: calendario mensal, visao anual e sessoes. */
(() => {
  const LP = window.LP, { $, $$, esc } = LP;
  const TIPO = LP.tipo;
  const NOME = TIPO === 'ONBOARDING' ? 'onboarding' : 'treinamento';
  const hoje = new Date(); hoje.setHours(0, 0, 0, 0);
  const st = { view: 'mes', ano: hoje.getFullYear(), mes: hoje.getMonth() + 1, data: null, sessoes: [], atual: null, editId: null, treinamentos: [] };

  // ---------- carga ----------
  async function load() {
    const p = new URLSearchParams({ tipo: TIPO, ano: st.ano });
    if (st.view === 'mes') p.set('mes', st.mes);
    if ($('#fTurno').value) p.set('turno', $('#fTurno').value);
    if ($('#fStatus').value) p.set('status', $('#fStatus').value);
    $('#calBody').innerHTML = '<div class="skeleton" style="height:480px"></div>';
    try {
      st.data = await LP.request(`/sessoes?${p}`);
      st.sessoes = st.data.sessoes;
      render();
    } catch (e) {
      $('#calBody').innerHTML = `<div class="empty">Não foi possível carregar as sessões. ${esc(e.message)} <button class="card-link" type="button" id="retry">Tentar de novo</button></div>`;
      $('#retry').onclick = load;
    }
  }

  function render() {
    const r = st.data.resumo;
    $('#kSess').textContent = LP.num(r.total_sessoes);
    $('#kVagas').textContent = LP.num(r.vagas_disponiveis);
    $('#kInsc').innerHTML = `${LP.num(r.inscritos_total)}<small>/ ${LP.num(r.capacidade_total)}</small>`;
    $('#kOcup').innerHTML = `${LP.num(r.ocupacao_pct, 1)}<small>%</small>`;
    const per = st.view === 'mes' ? `${LP.MESES[st.mes - 1]} de ${st.ano}` : String(st.ano);
    $('#periodo').textContent = per.charAt(0).toUpperCase() + per.slice(1);
    $('#finding').innerHTML = r.total_sessoes
      ? `<strong>${LP.num(r.vagas_disponiveis)} vagas abertas</strong> de ${NOME} em ${esc(per)}, em ${LP.num(r.total_sessoes)} sessões.`
      : `Nenhuma sessão de ${NOME} planejada em ${esc(per)}.`;
    if (st.view === 'mes') renderMes(); else renderAno();
    renderProximas();
    renderTurnos();
  }

  // vagas e ocupacao por turno no periodo: onde ainda cabe gente
  function renderTurnos() {
    const ativas = st.sessoes.filter((s) => s.status !== 'Cancelada');
    const por = {};
    ativas.forEach((s) => { const k = s.turno || 'Sem turno'; (por[k] ||= { cap: 0, ins: 0, vagas: 0 }); por[k].cap += s.capacidade; por[k].ins += s.inscritos; por[k].vagas += s.vagas; });
    const linhas = Object.entries(por).sort((a, b) => b[1].vagas - a[1].vagas);
    $('#turnos').innerHTML = linhas.length ? linhas.map(([t, v]) => `
      <div class="row" style="display:grid;gap:6px">
        <span style="display:flex;justify-content:space-between;gap:8px"><span class="who">${esc(t)}</span><span class="num">${v.vagas}<span class="meta-line"> vagas</span></span></span>
        <span class="progress"><span class="track"><i style="width:${v.cap ? (v.ins / v.cap) * 100 : 0}%"></i></span><span class="meta-line num">${v.ins}/${v.cap}</span></span>
      </div>`).join('') : '<p class="meta-line">Sem sessões no período.</p>';
  }

  function sessChip(s) {
    const pct = s.capacidade ? Math.min(100, (s.inscritos / s.capacidade) * 100) : 0;
    const cls = s.status === 'Cancelada' ? 'cancel' : s.status === 'Realizada' ? 'done' : s.vagas === 0 ? 'full' : '';
    const hora = s.hora_inicio ? s.hora_inicio : (s.turno || '');
    return `<button type="button" class="sess ${cls}" data-id="${s.id}" title="${esc(s.titulo)} · ${esc(s.status)}">
      <span class="t">${esc(s.titulo)}</span>
      <span class="m"><span>${esc(hora)}</span><span>${s.inscritos}/${s.capacidade}</span></span>
      <span class="bar" aria-hidden="true"><i style="width:${pct}%"></i></span></button>`;
  }

  function renderMes() {
    const first = new Date(st.ano, st.mes - 1, 1);
    const start = new Date(first); start.setDate(1 - ((first.getDay() + 6) % 7)); // semana comeca na segunda
    const porDia = {};
    st.sessoes.forEach((s) => (porDia[s.data] ||= []).push(s));
    const dows = ['seg', 'ter', 'qua', 'qui', 'sex', 'sáb', 'dom'];
    let html = '<div class="cal" role="grid">' + dows.map((d) => `<div class="dow" role="columnheader">${d}</div>`).join('');
    const d = new Date(start);
    for (let i = 0; i < 42; i++) {
      const key = LP.iso(d), out = d.getMonth() !== st.mes - 1;
      if (i >= 35 && out) break;
      const cls = [out && 'out', (d.getDay() === 0 || d.getDay() === 6) && 'weekend', +d === +hoje && 'today'].filter(Boolean).join(' ');
      const lista = (porDia[key] || []);
      html += `<div class="day ${cls}" role="gridcell" aria-label="${d.getDate()} de ${LP.MESES[d.getMonth()]}">
        <div class="dnum"><span>${d.getDate()}</span>${LP.canEdit && !out ? `<button class="add-day" type="button" data-add="${key}" aria-label="Nova sessão em ${LP.br(key)}">+</button>` : ''}</div>
        ${lista.map(sessChip).join('')}</div>`;
      d.setDate(d.getDate() + 1);
    }
    $('#calBody').innerHTML = html + '</div>';
  }

  function renderAno() {
    const meses = st.data.resumo_anual;
    const atual = hoje.getFullYear() === st.ano ? hoje.getMonth() + 1 : null;
    $('#calBody').innerHTML = `<div class="year-grid">${meses.map((m) => `
      <button type="button" data-mes="${m.mes}" class="${m.mes === atual ? 'cur' : ''}">
        <span class="mname">${LP.MESES[m.mes - 1]}</span>
        <span class="mval">${LP.num(m.vagas)}</span>
        <span class="msub">vagas · ${m.inscritos}/${m.capacidade} · ${m.sessoes} sess.</span>
      </button>`).join('')}</div>
      <div class="chart-head" style="margin-top:20px"><h3>Vagas abertas por mês</h3><span class="meta">${st.ano}</span></div>
      <div class="chart" id="anoChart"></div>`;
    Charts.bars($('#anoChart'), {
      labels: meses.map((m) => LP.MESES[m.mes - 1].slice(0, 3)),
      values: meses.map((m) => m.vagas),
      highlight: atual ? atual - 1 : null,
      height: 180, format: (v) => LP.num(v, Number.isInteger(v) ? 0 : 1),
    });
  }

  function renderProximas() {
    const futuras = st.sessoes.filter((s) => LP.parseIso(s.data) >= hoje && !['Cancelada', 'Realizada'].includes(s.status)).slice(0, TIPO === 'TREINAMENTO' ? 3 : 5);
    $('#proxMeta').textContent = futuras.length ? `${futuras.length} no período` : '';
    $('#proximas').innerHTML = futuras.length ? futuras.map((s) => `
      <button type="button" class="row" data-id="${s.id}" style="border-left:0;border-right:0;border-bottom:0;background:none;width:100%;text-align:left;cursor:pointer">
        <span style="flex:1;min-width:0"><span class="who truncate" style="display:block">${esc(s.titulo)}</span>
        <span class="meta-line">${LP.br(s.data)}${s.hora_inicio ? ' · ' + esc(s.hora_inicio) : ''}${s.turno ? ' · ' + esc(s.turno) : ''}</span></span>
        <span class="num" style="text-align:right">${s.vagas}<span class="meta-line"> vagas</span></span>
      </button>`).join('') : `<p class="meta-line">Nenhuma sessão futura neste período.</p>`;
  }

  // ---------- regras de treinamento (lado direito do Planning Training) ----------
  async function loadRegras() {
    const el = $('#regras'); if (!el) return;
    try {
      const { processos } = await LP.request('/requisitos');
      el.innerHTML = processos.length ? processos.slice(0, 6).map((p) => `
        <div class="row" style="display:grid;gap:6px">
          <span class="who">Apto em ${esc(p.processo)}</span>
          <span class="steps">${p.requisitos.map((r) => `<span class="step">${esc(r.treinamento)}${r.intervalo_min_dias ? ` · +${r.intervalo_min_dias}d` : ''}</span>`).join('')}</span>
        </div>`).join('') : `<p class="meta-line">Nenhuma trilha cadastrada. Monte a primeira no validador de processo.</p>`;
    } catch (_) { el.innerHTML = '<p class="meta-line">Não foi possível carregar as regras.</p>'; }
  }

  async function loadTreinamentos() {
    try {
      const { treinamentos } = await LP.request('/treinamentos?ativos=1');
      st.treinamentos = treinamentos;
      const sel = $('#sTrein');
      sel.insertAdjacentHTML('beforeend', treinamentos.map((t) => `<option value="${t.id}" data-proc="${esc(t.processo)}" data-cap="${t.capacidade_padrao || ''}">${esc(t.nome)}${t.processo ? ' — ' + esc(t.processo) : ''}</option>`).join(''));
    } catch (_) { /* sem catalogo a sessao ainda pode ser criada */ }
  }

  // ---------- formulario ----------
  function abrirForm(s = null, preset = {}) {
    const f = $('#formSessao'); f.reset(); $('#formErro').hidden = true;
    st.editId = s ? s.id : null;
    $('#dlgFormTitle').textContent = s ? 'Editar sessão' : `Nova sessão de ${NOME}`;
    const v = s || preset;
    for (const [k, val] of Object.entries(v)) { const el = f.elements[k]; if (el && val != null) el.value = val; }
    if (!s && !preset.titulo && TIPO === 'ONBOARDING') f.elements.titulo.value = 'Onboarding';
    LP.openDialog('dlgForm');
  }

  $('#sTrein').addEventListener('change', (e) => {
    const o = e.target.selectedOptions[0]; const f = $('#formSessao');
    if (o?.dataset.proc && !f.elements.processo.value) f.elements.processo.value = o.dataset.proc;
    if (o?.dataset.cap) f.elements.capacidade.value = o.dataset.cap;
    if (o?.value && !f.elements.titulo.value) f.elements.titulo.value = o.textContent.split(' — ')[0];
  });

  $('#formSessao').addEventListener('submit', async (e) => {
    e.preventDefault();
    const body = LP.formData(e.target); body.tipo = TIPO;
    try {
      if (st.editId) await LP.request(`/sessoes/${st.editId}`, { method: 'PUT', body });
      else await LP.request('/sessoes', { method: 'POST', body });
      $('#dlgForm').close(); LP.toast('Sessão salva.');
      const dt = LP.parseIso(body.data); if (dt && st.view === 'mes') { st.ano = dt.getFullYear(); st.mes = dt.getMonth() + 1; }
      await load();
      if (st.atual) abrirSessao(st.atual.id);
    } catch (err) { $('#formErro').textContent = err.message; $('#formErro').hidden = false; }
  });

  // ---------- detalhe / participantes ----------
  function renderSessao(s) {
    st.atual = s;
    $('#dsTitulo').textContent = s.titulo;
    $('#dsMeta').textContent = [LP.br(s.data), s.hora_inicio && s.hora_fim ? `${s.hora_inicio}–${s.hora_fim}` : s.hora_inicio, s.turno, s.area, s.local, s.instrutor && `Instrutor: ${s.instrutor}`, s.processo, s.status, s.ticket_id && `Ticket ${s.ticket_id}`].filter(Boolean).join(' · ');
    const vg = $('#dsVagas'); if (vg) vg.textContent = `${s.inscritos}/${s.capacidade} inscritos · ${s.vagas} vagas`;
    const fechada = ['Realizada', 'Cancelada'].includes(s.status);
    $$('#formInscricao input, #formInscricao button').forEach((el) => { el.disabled = fechada; });
    const conc = $('#dsConcluir'); if (conc) { conc.disabled = fechada; conc.title = fechada ? `Sessão ${s.status.toLowerCase()}` : ''; }
    $('#dsParts').innerHTML = s.participantes.length ? s.participantes.map((p) => `
      <div class="part">
        ${LP.avatar(p.login, p.nome)}
        <span style="min-width:0"><span class="who truncate" style="display:block">${esc(p.nome)}</span><span class="meta-line mono">${esc(p.login)}</span></span>
        ${LP.canEdit && s.status !== 'Realizada' ? `<select data-pres="${p.id}" aria-label="Presença de ${esc(p.nome)}">${['Pendente', 'Presente', 'Falta'].map((o) => `<option ${o === p.presenca ? 'selected' : ''}>${o}</option>`).join('')}</select>`
          : LP.pill(p.presenca, p.presenca === 'Presente' ? 'pos' : p.presenca === 'Falta' ? 'neg' : '')}
        ${LP.canEdit && s.status !== 'Realizada' ? `<button class="btn ghost sm" type="button" data-rm="${p.id}" aria-label="Remover ${esc(p.nome)}">Remover</button>` : '<span></span>'}
      </div>`).join('') : `<div class="empty">Ninguém inscrito ainda. ${s.capacidade} vagas abertas.</div>`;
  }

  async function abrirSessao(id) {
    const s = st.sessoes.find((x) => x.id === +id);
    if (!s) return;
    $('#insValidacao') && ($('#insValidacao').innerHTML = '');
    renderSessao(s);
    LP.openDialog('dlgSessao');
  }

  function atualizarLocal(item) {
    const i = st.sessoes.findIndex((x) => x.id === item.id);
    if (i >= 0) st.sessoes[i] = item;
    renderSessao(item);
  }

  $('#formInscricao')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const login = $('#insLogin').value.trim(); if (!login) return;
    const box = $('#insValidacao');
    try {
      const r = await LP.request(`/sessoes/${st.atual.id}/participantes`, { method: 'POST', body: { login } });
      $('#insLogin').value = '';
      atualizarLocal(r.item);
      box.innerHTML = r.validacao.avisos.length ? `<div class="notice warn">Inscrito, com aviso:<ul>${r.validacao.avisos.map((a) => `<li>${esc(a)}</li>`).join('')}</ul></div>` : '';
      LP.toast(`${login} inscrito.`);
      load();
    } catch (err) {
      const b = err.data?.validacao?.bloqueios;
      box.innerHTML = `<div class="notice neg">Inscrição bloqueada pelas regras:${b ? `<ul>${b.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>` : ' ' + esc(err.message)}</div>`;
    }
  });

  $('#dsParts').addEventListener('change', async (e) => {
    const id = e.target.dataset.pres; if (!id) return;
    try { const r = await LP.request(`/sessoes/${st.atual.id}/participantes/${id}`, { method: 'PUT', body: { presenca: e.target.value } }); atualizarLocal(r.item); }
    catch (err) { LP.toast(err.message, true); }
  });
  $('#dsParts').addEventListener('click', async (e) => {
    const id = e.target.dataset.rm; if (!id) return;
    try { const r = await LP.request(`/sessoes/${st.atual.id}/participantes/${id}`, { method: 'DELETE' }); atualizarLocal(r.item); load(); }
    catch (err) { LP.toast(err.message, true); }
  });

  $('#dsEditar')?.addEventListener('click', () => { abrirForm(st.atual); });
  $('#dsExcluir')?.addEventListener('click', async () => {
    const s = st.atual;
    if (!confirm(`Excluir a sessão "${s.titulo}" de ${LP.br(s.data)} e suas ${s.inscritos} inscrições? Não dá para desfazer.`)) return;
    try { await LP.request(`/sessoes/${s.id}`, { method: 'DELETE' }); $('#dlgSessao').close(); st.atual = null; LP.toast('Sessão excluída.'); load(); }
    catch (err) { LP.toast(err.message, true); }
  });
  $('#dsConcluir')?.addEventListener('click', async () => {
    const s = st.atual;
    const presentes = s.participantes.filter((p) => p.presenca === 'Presente').length;
    const pend = s.participantes.filter((p) => p.presenca === 'Pendente').length;
    const msg = `Concluir "${s.titulo}"? ${presentes} presente(s) recebem a conclusão do treinamento.` + (pend ? ` ${pend} ainda estão como Pendente e não recebem.` : '');
    if (!confirm(msg)) return;
    try {
      const r = await LP.request(`/sessoes/${s.id}/concluir`, { method: 'POST' });
      atualizarLocal(r.item); LP.toast(`Sessão concluída: ${r.conclusoes_geradas} conclusão(ões) registrada(s).`); load();
    } catch (err) { LP.toast(err.message, true); }
  });

  // ---------- navegacao ----------
  document.addEventListener('click', (e) => {
    const chip = e.target.closest('[data-id]');
    if (chip && (chip.classList.contains('sess') || chip.closest('#proximas'))) return abrirSessao(chip.dataset.id);
    const add = e.target.closest('[data-add]'); if (add) return abrirForm(null, { data: add.dataset.add });
    const m = e.target.closest('[data-mes]'); if (m) { st.mes = +m.dataset.mes; setView('mes'); }
  });
  function setView(v) {
    st.view = v;
    $$('[data-view]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.view === v)));
    load();
  }
  $$('[data-view]').forEach((b) => b.addEventListener('click', () => setView(b.dataset.view)));
  $('#prev').onclick = () => { if (st.view === 'ano') st.ano--; else if (--st.mes < 1) { st.mes = 12; st.ano--; } load(); };
  $('#next').onclick = () => { if (st.view === 'ano') st.ano++; else if (++st.mes > 12) { st.mes = 1; st.ano++; } load(); };
  $('#hoje').onclick = () => { st.ano = hoje.getFullYear(); st.mes = hoje.getMonth() + 1; load(); };
  $('#fTurno').onchange = load; $('#fStatus').onchange = load;
  $('#btnNova')?.addEventListener('click', () => abrirForm());
  const ins = $('#insLogin'); if (ins) LP.attachColabSearch(ins);

  // vindo de um ticket do Maestro: abre o formulario ja preenchido
  loadTreinamentos().then(() => {
    const tk = LP.query.get('ticket');
    if (tk && LP.canEdit) abrirForm(null, {
      ticket_id: tk, titulo: LP.query.get('titulo') || '', processo: LP.query.get('processo') || '',
      turno: LP.query.get('turno') || '', data: LP.query.get('data') || '',
    });
  });
  loadRegras();
  load();
})();
