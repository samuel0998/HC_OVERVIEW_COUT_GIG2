/* Learning Creation: catalogo, validador de processo (trilha de aptidao), conclusoes e cadastro em massa. */
(() => {
  const LP = window.LP, { $, $$, esc } = LP;
  const st = { treinamentos: [], processos: [], proc: '', trail: [], editTrein: null };

  // ---------- abas por hash ----------
  function showTab() {
    const tabs = $$('[data-tab]').map((a) => a.dataset.tab);
    const tab = tabs.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'validador';
    $$('[data-tab]').forEach((a) => a.setAttribute('aria-selected', String(a.dataset.tab === tab)));
    $$('[data-view]').forEach((s) => { s.hidden = s.dataset.view !== tab; });
    if (tab === 'conclusoes') loadConclusoes();
  }
  window.addEventListener('hashchange', showTab);

  // ---------- catalogo ----------
  async function loadTreinamentos() {
    const { treinamentos } = await LP.request('/treinamentos');
    st.treinamentos = treinamentos;
    const ativos = treinamentos.filter((t) => t.ativo);
    const opts = ativos.map((t) => `<option value="${t.id}">${esc(t.nome)}${t.codigo ? ' · ' + esc(t.codigo) : ''}</option>`).join('');
    const c = $('#cTrein'); if (c) c.innerHTML = '<option value="">Selecione</option>' + opts;
    const procs = [...new Set(treinamentos.map((t) => t.processo).filter(Boolean))];
    $('#dlProcCat').innerHTML = procs.map((p) => `<option value="${esc(p)}">`).join('');
    renderCatalogo(); renderTrail();
  }

  function renderCatalogo() {
    const q = ($('#catQ').value || '').trim().toLowerCase();
    const rows = st.treinamentos.filter((t) => !q || [t.nome, t.codigo, t.processo].join(' ').toLowerCase().includes(q));
    $('#catMeta').textContent = `${rows.length} de ${st.treinamentos.length} treinamentos`;
    $('#catRows').innerHTML = rows.length ? rows.map((t) => `<tr>
      <td>${t.codigo ? `<span class="mono">${esc(t.codigo)}</span>` : LP.dash}</td>
      <td><span class="who">${esc(t.nome)}</span>${t.ativo ? '' : ' ' + LP.pill('Inativo')}</td>
      <td data-l="Processo">${t.processo ? esc(t.processo) : LP.dash}</td>
      <td data-l="">${esc(t.categoria)} · ${esc(t.modalidade)}</td>
      <td class="n" data-l="Carga">${t.carga_horas != null ? `${LP.num(t.carga_horas, 1)} h` : LP.dash}</td>
      <td class="n" data-l="Validade">${t.validade_dias ? `${t.validade_dias} d` : LP.dash}</td>
      <td class="n" data-l="Vagas">${t.capacidade_padrao ?? '—'}</td>
      <td class="actions">${LP.canEdit ? `<button class="btn ghost sm" type="button" data-edit-trein="${t.id}">Editar</button>` : ''}</td></tr>`).join('')
      : `<tr><td colspan="8"><div class="empty">${st.treinamentos.length ? 'Nenhum treinamento com essa busca.' : 'Catálogo vazio. Cadastre o primeiro treinamento ou importe a planilha.'}</div></td></tr>`;
  }

  function abrirTrein(t = null) {
    const f = $('#formTrein'); f.reset(); $('#trErro').hidden = true;
    st.editTrein = t ? t.id : null;
    $('#dtrTitle').textContent = t ? 'Editar treinamento' : 'Novo treinamento';
    $('#trExcluir').hidden = !t;
    if (t) for (const k of ['codigo', 'nome', 'processo', 'categoria', 'modalidade', 'carga_horas', 'validade_dias', 'capacidade_padrao', 'descricao']) f.elements[k].value = t[k] ?? '';
    LP.openDialog('dlgTrein');
  }
  $('#formTrein').addEventListener('submit', async (e) => {
    e.preventDefault();
    const body = LP.formData(e.target);
    try {
      if (st.editTrein) await LP.request(`/treinamentos/${st.editTrein}`, { method: 'PUT', body });
      else await LP.request('/treinamentos', { method: 'POST', body });
      $('#dlgTrein').close(); LP.toast('Treinamento salvo.'); loadTreinamentos();
    } catch (err) { $('#trErro').textContent = err.message; $('#trErro').hidden = false; }
  });
  $('#trExcluir').addEventListener('click', async () => {
    const t = st.treinamentos.find((x) => x.id === st.editTrein);
    if (!confirm(`Excluir "${t.nome}"? Se estiver numa trilha de processo ele só é desativado.`)) return;
    try { const r = await LP.request(`/treinamentos/${t.id}`, { method: 'DELETE' }); $('#dlgTrein').close(); LP.toast(r.mensagem); loadTreinamentos(); }
    catch (err) { LP.toast(err.message, true); }
  });

  // ---------- validador: trilhas ----------
  async function loadProcessos() {
    const { processos } = await LP.request('/requisitos');
    st.processos = processos;
    $('#finding').innerHTML = processos.length
      ? `<strong>${processos.length} processo(s)</strong> com trilha de aptidão definida.`
      : 'Nenhum processo tem trilha de aptidão ainda. Comece por um: ex. Each Receive = Day 1 + Day 2.';
    $('#procList').innerHTML = processos.length ? processos.map((p) => `
      <div class="row" role="button" tabindex="0" data-proc="${esc(p.processo)}" aria-selected="${p.processo === st.proc}">
        <span class="who">${esc(p.processo)}</span><span class="meta-line num">${p.requisitos.length} etapa(s)</span></div>`).join('')
      : '<p class="meta-line">Nenhuma trilha ainda.</p>';
    if (!st.proc && processos.length) selecionarProc(processos[0].processo);
  }

  function selecionarProc(nome) {
    st.proc = nome;
    const p = st.processos.find((x) => x.processo.toLowerCase() === nome.toLowerCase());
    st.trail = p ? p.requisitos.map((r) => ({ treinamento_id: r.treinamento_id, intervalo_min_dias: r.intervalo_min_dias })) : [];
    $('#trailProc').value = nome;
    $$('#procList [data-proc]').forEach((r) => r.setAttribute('aria-selected', String(r.dataset.proc === nome)));
    renderTrail();
    if (p) validar();
  }

  function renderTrail() {
    const nome = $('#trailProc').value.trim();
    $('#trailTitle').textContent = nome ? `Para ser apto em ${nome}` : 'Trilha do processo';
    $('#trailMeta').textContent = st.trail.length ? `${st.trail.length} treinamento(s), nesta ordem` : '';
    const ativos = st.treinamentos.filter((t) => t.ativo);
    const ed = LP.canEdit;
    $('#trail').innerHTML = st.trail.length ? st.trail.map((r, i) => `
      ${i ? `<div class="trail-arrow">${r.intervalo_min_dias ? `depois de ${r.intervalo_min_dias} dia(s)` : 'depois'}</div>` : ''}
      <div class="trail-item" data-i="${i}">
        <span class="ord">${i + 1}</span>
        ${ed ? `<select data-f="treinamento_id" aria-label="Treinamento da etapa ${i + 1}"><option value="">Selecione</option>${ativos.map((t) => `<option value="${t.id}" ${t.id === +r.treinamento_id ? 'selected' : ''}>${esc(t.nome)}</option>`).join('')}</select>`
          : `<span class="who">${esc((st.treinamentos.find((t) => t.id === +r.treinamento_id) || {}).nome || '—')}</span>`}
        ${ed ? `<input type="number" min="0" data-f="intervalo_min_dias" value="${r.intervalo_min_dias || 0}" aria-label="Dias mínimos após a etapa anterior" title="Dias mínimos após a etapa anterior" ${i === 0 ? 'disabled' : ''}>` : `<span class="meta-line">${i ? `+${r.intervalo_min_dias || 0} d` : ''}</span>`}
        ${ed ? `<span style="display:flex;gap:4px">
          <button class="btn ghost sm icon-btn" type="button" data-mv="-1" aria-label="Subir etapa" ${i === 0 ? 'disabled' : ''}>↑</button>
          <button class="btn ghost sm icon-btn" type="button" data-mv="1" aria-label="Descer etapa" ${i === st.trail.length - 1 ? 'disabled' : ''}>↓</button>
          <button class="btn ghost sm" type="button" data-rm aria-label="Remover etapa">Remover</button></span>` : ''}
      </div>`).join('') : `<div class="empty">${ed ? 'Sem treinamentos nesta trilha. Adicione o primeiro.' : 'Sem trilha definida.'}</div>`;
  }

  $('#trail').addEventListener('change', (e) => {
    const item = e.target.closest('[data-i]'); if (!item) return;
    st.trail[+item.dataset.i][e.target.dataset.f] = e.target.value;
    if (e.target.dataset.f === 'intervalo_min_dias') renderTrail();
  });
  $('#trail').addEventListener('click', (e) => {
    const item = e.target.closest('[data-i]'); if (!item) return; const i = +item.dataset.i;
    if (e.target.closest('[data-rm]')) st.trail.splice(i, 1);
    const mv = e.target.closest('[data-mv]');
    if (mv) { const j = i + +mv.dataset.mv; [st.trail[i], st.trail[j]] = [st.trail[j], st.trail[i]]; }
    renderTrail();
  });
  $('#addReq')?.addEventListener('click', () => { st.trail.push({ treinamento_id: '', intervalo_min_dias: 0 }); renderTrail(); });
  $('#trailProc').addEventListener('change', () => {
    const nome = $('#trailProc').value.trim();
    if (st.processos.some((p) => p.processo.toLowerCase() === nome.toLowerCase())) selecionarProc(nome); else { st.proc = nome; renderTrail(); }
  });
  $('#btnNovoProc')?.addEventListener('click', () => { st.proc = ''; st.trail = []; $('#trailProc').value = ''; renderTrail(); $('#trailProc').focus(); });
  $('#saveTrail')?.addEventListener('click', async () => {
    const processo = $('#trailProc').value.trim();
    if (!processo) { LP.toast('Informe o nome do processo.', true); return; }
    const requisitos = st.trail.filter((r) => r.treinamento_id).map((r, i) => ({ treinamento_id: +r.treinamento_id, ordem: i + 1, intervalo_min_dias: i ? +r.intervalo_min_dias || 0 : 0 }));
    if (!requisitos.length && !confirm(`Salvar "${processo}" sem nenhum treinamento remove a trilha. Continuar?`)) return;
    try {
      await LP.request('/requisitos', { method: 'POST', body: { processo, requisitos } });
      LP.toast('Trilha salva.'); st.proc = processo; await loadProcessos(); selecionarProc(processo);
    } catch (err) { LP.toast(err.message, true); }
  });

  // ---------- validador: quem esta apto ----------
  async function validar() {
    const processo = $('#trailProc').value.trim(); if (!processo) return;
    const p = new URLSearchParams({ processo });
    if ($('#valLogin').value.trim()) p.set('login', $('#valLogin').value.trim());
    if ($('#valSit').value) p.set('situacao', $('#valSit').value);
    $('#valRows').innerHTML = '<tr><td colspan="5"><div class="skeleton" style="height:132px"></div></td></tr>';
    try {
      const d = await LP.request(`/validador?${p}`);
      $('#valTitle').innerHTML = `Quem está apto em ${esc(processo)} <span class="meta-line num">· ${d.resumo.aptos} de ${d.resumo.total}</span>`;
      if (!d.requisitos.length) { $('#valRows').innerHTML = '<tr><td colspan="5"><div class="empty">Este processo ainda não tem trilha: ninguém pode ser validado.</div></td></tr>'; return; }
      $('#valRows').innerHTML = d.resultados.length ? d.resultados.map((a) => {
        const pct = a.total ? (a.concluidos / a.total) * 100 : 0;
        return `<tr>
          <td><span class="who">${esc(a.nome)}</span><span class="sub mono">${esc(a.login)}</span></td>
          <td data-l="">${esc(a.area || '—')} · ${esc(a.turno || '—')}</td>
          <td data-l=""><span class="steps">${a.itens.map((it) => `<span class="step ${it.situacao === 'Concluído' ? 'ok' : it.situacao === 'Vencido' ? 'venc' : ''}" title="${esc(it.situacao)}${it.vence_em ? ' · vence ' + LP.br(it.vence_em) : ''}">${esc(it.treinamento)}</span>`).join('')}</span></td>
          <td data-l=""><span class="progress"><span class="track ${a.apto ? 'ok' : ''}"><i style="width:${pct}%"></i></span><span class="num">${a.concluidos}/${a.total}</span></span></td>
          <td data-l="">${a.apto ? LP.pill('Apto', 'pos') : esc(a.proximo ? `${a.proximo.treinamento}${a.proximo.situacao === 'Vencido' ? ' (vencido)' : ''}` : '—')}</td></tr>`;
      }).join('') : '<tr><td colspan="5"><div class="empty">Ninguém nesta situação.</div></td></tr>';
    } catch (err) { $('#valRows').innerHTML = `<tr><td colspan="5"><div class="empty">${esc(err.message)}</div></td></tr>`; }
  }
  $('#runVal').addEventListener('click', validar);
  $('#valSit').addEventListener('change', validar);

  // ---------- conclusoes ----------
  async function loadConclusoes() {
    const l = $('#concLogin').value.trim();
    try {
      const { conclusoes } = await LP.request(`/conclusoes${l ? `?login=${encodeURIComponent(l)}` : ''}`);
      $('#concRows').innerHTML = conclusoes.length ? conclusoes.map((c) => `<tr>
        <td><span class="who">${esc(c.nome || c.login)}</span><span class="sub mono">${esc(c.login)}</span></td>
        <td data-l="">${esc(c.treinamento)}</td>
        <td class="n" data-l="Concluído">${LP.br(c.data_conclusao)}</td>
        <td class="n" data-l="Vence">${c.vence_em ? LP.br(c.vence_em) : LP.dash}</td>
        <td data-l="">${LP.pill(c.resultado, c.resultado === 'Aprovado' ? 'pos' : 'neg')}</td>
        <td data-l="Origem">${esc(c.origem)}</td></tr>`).join('')
        : '<tr><td colspan="6"><div class="empty">Nenhuma conclusão registrada.</div></td></tr>';
    } catch (err) { $('#concRows').innerHTML = `<tr><td colspan="6"><div class="empty">${esc(err.message)}</div></td></tr>`; }
  }
  let tc; $('#concLogin').addEventListener('input', () => { clearTimeout(tc); tc = setTimeout(loadConclusoes, 300); });
  $('#formConc')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await LP.request('/conclusoes', { method: 'POST', body: LP.formData(e.target) });
      LP.toast('Conclusão registrada.'); e.target.reset(); e.target.elements.data_conclusao.value = LP.iso(new Date()); loadConclusoes();
    } catch (err) { LP.toast(err.message, true); }
  });

  // ---------- upload em massa ----------
  $$('form[data-up]').forEach((f) => {
    const input = f.querySelector('input[type=file]'), drop = f.querySelector('.drop'), label = drop.querySelector('span');
    input.addEventListener('change', () => { if (input.files[0]) label.textContent = input.files[0].name; });
    drop.addEventListener('dragover', (e) => { e.preventDefault(); drop.classList.add('over'); });
    drop.addEventListener('dragleave', () => drop.classList.remove('over'));
    drop.addEventListener('drop', (e) => { e.preventDefault(); drop.classList.remove('over'); input.files = e.dataTransfer.files; label.textContent = input.files[0]?.name || label.textContent; });
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!input.files[0]) { LP.toast('Escolha a planilha primeiro.', true); return; }
      const out = f.querySelector('.result'); const btn = f.querySelector('button[type=submit]'); btn.disabled = true;
      try {
        const r = await LP.request(f.dataset.up, { method: 'POST', form: new FormData(f) });
        out.innerHTML = `<div class="notice ${r.erros && r.erros.length ? 'warn' : 'pos'}">${esc(r.mensagem)}${r.ignorados ? ` ${r.ignorados} linha(s) sem nome ignorada(s).` : ''}${r.erros && r.erros.length ? `<ul>${r.erros.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>` : ''}</div>`;
        loadTreinamentos();
      } catch (err) { out.innerHTML = `<div class="notice neg">${esc(err.message)}</div>`; }
      finally { btn.disabled = false; }
    });
  });

  document.addEventListener('click', (e) => {
    const p = e.target.closest('[data-proc]'); if (p && p.closest('#procList')) return selecionarProc(p.dataset.proc);
    const t = e.target.closest('[data-edit-trein]'); if (t) abrirTrein(st.treinamentos.find((x) => x.id === +t.dataset.editTrein));
  });
  $('#procList').addEventListener('keydown', (e) => { const p = e.target.closest('[data-proc]'); if (p && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); selecionarProc(p.dataset.proc); } });
  $('#catQ').addEventListener('input', renderCatalogo);
  $('#btnNovoTrein')?.addEventListener('click', () => abrirTrein());
  const cl = $('#cLogin'); if (cl) LP.attachColabSearch(cl);
  const vl = $('#valLogin'); LP.attachColabSearch(vl);
  const cd = $('#cData'); if (cd) cd.value = LP.iso(new Date());

  showTab();
  loadTreinamentos().then(loadProcessos).catch((e) => LP.toast(e.message, true));
})();
