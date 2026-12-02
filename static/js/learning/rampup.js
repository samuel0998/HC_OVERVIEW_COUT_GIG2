/* LC Ramp up: curvas atuais (LC Atual), distribuicao por nivel e planos com ajuste. */
(() => {
  const LP = window.LP, { $, esc } = LP;
  const st = { data: null, plano: null, filtrosProntos: false };
  const RITMO = { atrasado: ['Atrasado', 'neg'], adiantado: ['Adiantado', 'pos'], atingido: ['Atingido', 'pos'], 'no ritmo': ['No ritmo', ''], 'sem dado': ['Sem dado', ''] };

  async function load() {
    const p = new URLSearchParams();
    if ($('#fQ').value.trim()) p.set('q', $('#fQ').value.trim());
    if ($('#fProc').value) p.set('processo', $('#fProc').value);
    if ($('#fNivel').value) p.set('lc_level', $('#fNivel').value);
    if ($('#fArea').value) p.set('area', $('#fArea').value);
    try { st.data = await LP.request(`/rampup?${p}`); render(); }
    catch (e) { $('#planos').innerHTML = `<tr><td colspan="8"><div class="empty">Não foi possível carregar o ramp up. ${esc(e.message)}</div></td></tr>`; }
  }

  function render() {
    const d = st.data, r = d.resumo;
    $('#kCurvas').textContent = LP.num(r.total_curvas);
    $('#kIniciais').textContent = LP.num(r.em_rampup_inicial);
    $('#kAtivos').textContent = LP.num(r.planos_ativos);
    $('#kAtraso').innerHTML = r.planos_atrasados ? `<span style="color:var(--negative)">${LP.num(r.planos_atrasados)}</span>` : '0';
    $('#finding').innerHTML = r.planos_atrasados
      ? `<strong>${r.planos_atrasados} plano(s) atrasado(s)</strong> contra a curva planejada · ${LP.num(r.em_rampup_inicial)} curvas ainda em LC1 a LC3.`
      : `${LP.num(r.em_rampup_inicial)} curvas em LC1 a LC3 · nenhum plano ativo atrasado.`;

    if (!st.filtrosProntos) {
      $('#fProc').insertAdjacentHTML('beforeend', d.filtros.processos.map((x) => `<option>${esc(x)}</option>`).join(''));
      $('#fArea').insertAdjacentHTML('beforeend', d.filtros.areas.map((x) => `<option>${esc(x)}</option>`).join(''));
      $('#dlProcessos').innerHTML = d.filtros.processos.map((x) => `<option value="${esc(x)}">`).join('');
      st.filtrosProntos = true;
    }

    // planos: atrasados primeiro, depois ativos
    const ordem = { atrasado: 0, 'no ritmo': 1, adiantado: 2, 'sem dado': 3, atingido: 4 };
    const planos = [...d.planos].sort((a, b) => (a.status !== 'Ativo') - (b.status !== 'Ativo') || (ordem[a.projecao.ritmo] ?? 9) - (ordem[b.projecao.ritmo] ?? 9));
    $('#planosMeta').textContent = `${planos.length} plano(s)`;
    $('#planos').innerHTML = planos.length ? planos.map((p) => {
      const pr = p.projecao, [rt, rk] = RITMO[pr.ritmo] || [pr.ritmo, ''];
      const status = p.status !== 'Ativo' ? LP.pill(p.status) : LP.pill(rt, rk);
      return `<tr>
        <td><span class="who">${esc(p.nome || p.login)}</span><span class="sub mono">${esc(p.login)}</span></td>
        <td data-l="Processo">${esc(p.processo)}</td>
        <td data-l="LC"><span class="lvl">${esc(pr.nivel_atual || p.nivel_inicio)}<span class="arrow">→</span>${esc(p.nivel_alvo)}</span></td>
        <td class="n" data-l="Horas hoje">${LP.num(pr.horas_atual, 1)}</td>
        <td class="n" data-l="Plano hoje">${LP.num(pr.esperado_hoje, 1)}</td>
        <td data-l="">${status}</td>
        <td class="n" data-l="Data alvo">${LP.br(pr.data_alvo)}</td>
        <td class="actions"><button class="btn sm" type="button" data-plano="${p.id}">${LP.canEdit ? 'Ajustar' : 'Ver curva'}</button></td></tr>`;
    }).join('') : `<tr><td colspan="8"><div class="empty">Nenhum plano de ramp up ainda. Crie um a partir de uma curva abaixo.</div></td></tr>`;

    // distribuicao por nivel: barras no hue principal
    const dist = d.distribuicao_lc;
    $('#distMeta').textContent = `${LP.num(r.total_curvas)} curvas`;
    Charts.bars($('#distChart'), { labels: dist.map((x) => x.nivel.replace('(VET)', '')), values: dist.map((x) => x.quantidade), height: 220, highlight: dist.map((_, i) => i), format: (v) => LP.num(v, Number.isInteger(v) ? 0 : 1) });

    $('#curvasMeta').textContent = d.curvas.length >= 250 ? 'primeiras 250 · use os filtros' : `${d.curvas.length} curvas`;
    $('#curvas').innerHTML = d.curvas.length ? d.curvas.map((c) => `<tr>
        <td><span class="who">${esc(c.nome)}</span><span class="sub mono">${esc(c.login)}</span></td>
        <td data-l="">${esc(c.area || '—')} · ${esc(c.turno || '—')}</td>
        <td data-l="Processo">${esc(c.process_name)}</td>
        <td data-l="LC"><span class="lvl">${esc(c.lc_level)}</span></td>
        <td class="n" data-l="Horas">${LP.num(c.horas_processo, 1)}</td>
        <td class="n" data-l="Rate">${c.rate_na_lc ? esc(c.rate_na_lc) : LP.dash}</td>
        <td class="n" data-l="Semana">${c.week ? esc(c.week) : LP.dash}</td>
        <td class="actions">${LP.canEdit ? `<button class="btn ghost sm" type="button" data-curva="${esc(c.login)}" data-proc="${esc(c.process_name)}" data-horas="${c.horas_processo}">Criar plano</button>` : ''}</td></tr>`).join('')
      : `<tr><td colspan="8"><div class="empty">Nenhuma curva encontrada com esses filtros. A LC atual vem da importação em HC Overview › LC Atual.</div></td></tr>`;
  }

  // ---------- novo plano ----------
  function abrirNovo(preset = {}) {
    const f = $('#formPlano'); f.reset(); $('#pErro').hidden = true;
    f.elements.data_inicio.value = LP.iso(new Date());
    for (const [k, v] of Object.entries(preset)) if (f.elements[k] && v != null) f.elements[k].value = v;
    LP.openDialog('dlgPlano');
  }
  $('#formPlano').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await LP.request('/rampup/planos', { method: 'POST', body: LP.formData(e.target) });
      $('#dlgPlano').close(); LP.toast('Plano de ramp up criado.'); load();
    } catch (err) { $('#pErro').textContent = err.message; $('#pErro').hidden = false; }
  });

  // ---------- detalhe / ajuste ----------
  function abrirPlano(id) {
    const p = st.data.planos.find((x) => x.id === +id); if (!p) return;
    st.plano = p; const pr = p.projecao;
    $('#ddTitle').textContent = `${p.nome || p.login} · ${p.processo}`;
    $('#ddMeta').textContent = `Início ${LP.br(p.data_inicio)} em ${LP.num(p.horas_inicio, 1)} h (${p.nivel_inicio}) · ${LP.num(p.horas_semana, 1)} h/semana · ${p.ajustes} ajuste(s)${p.ticket_id ? ' · Ticket ' + p.ticket_id : ''}`;
    let finding = '';
    if (pr.ritmo === 'atrasado') {
      finding = `<div class="notice neg"><strong>${LP.num(Math.abs(pr.desvio_horas), 1)} h abaixo do plano hoje</strong> (${LP.num(pr.horas_atual, 1)} h contra ${LP.num(pr.esperado_hoje, 1)} h planejadas).`
        + (pr.horas_semana_ajustada ? ` Para chegar em ${p.nivel_alvo} em ${LP.br(pr.data_alvo)}, o AA precisa de ${LP.num(pr.horas_semana_ajustada, 1)} h/semana no processo.` : '')
        + (pr.nova_data_alvo ? ` No ritmo atual chega em ${p.nivel_alvo} em ${LP.br(pr.nova_data_alvo)}.` : '') + '</div>';
    } else if (pr.ritmo === 'adiantado') {
      finding = `<div class="notice pos">${LP.num(pr.desvio_horas, 1)} h acima do plano hoje.${pr.horas_semana_ajustada ? ` Mantendo a data alvo, bastam ${LP.num(pr.horas_semana_ajustada, 1)} h/semana.` : ''}</div>`;
    } else if (pr.ritmo === 'atingido') {
      finding = `<div class="notice pos">Já passou de ${pr.meta_horas} h: está em ${pr.nivel_atual}. O plano pode ser concluído.</div>`;
    }
    $('#ddFinding').innerHTML = finding;

    const sug = $('#ddSugestao');
    if (sug) { sug.hidden = !pr.horas_semana_ajustada; sug.textContent = `Usar ${LP.num(pr.horas_semana_ajustada, 1)} h/semana`; }
    const f = $('#formAjuste');
    if (f) { f.elements.horas_semana.value = p.horas_semana; f.elements.nivel_alvo.value = p.nivel_alvo; f.elements.data_alvo.value = p.data_alvo || ''; f.elements.status.value = p.status; f.elements.ajuste_motivo.value = p.ajuste_motivo; }

    LP.openDialog('dlgDetalhe');
    desenharCurva(p);
  }

  function desenharCurva(p) {
    const pr = p.projecao, el = $('#ddChart');
    if (!pr.curva.length) { el.innerHTML = '<div class="empty">Sem horas por semana definidas, não há curva para desenhar.</div>'; return; }
    const hojeIso = LP.iso(new Date());
    let idx = pr.curva.findIndex((c) => c.data > hojeIso); idx = idx < 0 ? pr.curva.length - 1 : Math.max(idx - 1, 0);
    Charts.line(el, {
      labels: pr.curva.map((c) => LP.br(c.data).slice(0, 5)),
      series: [{ name: 'Plano (h)', values: pr.curva.map((c) => c.horas) }],
      reference: { value: pr.meta_horas, label: `${p.nivel_alvo} a partir de ${pr.meta_horas} h` },
      annotations: pr.horas_atual != null ? [{ at: idx, label: `Hoje: ${LP.num(pr.horas_atual, 1)} h (plano ${LP.num(pr.esperado_hoje, 1)} h)`, short: `Hoje ${LP.num(pr.horas_atual, 1)} h` }] : [],
      height: 220, format: (v) => `${LP.num(v, 1)} h`,
    });
    $('#ddLegend').textContent = `${pr.semanas ?? '—'} semanas até ${p.nivel_alvo}`;
  }

  async function salvar(extra = {}) {
    const body = Object.assign(LP.formData($('#formAjuste')), extra);
    try {
      await LP.request(`/rampup/planos/${st.plano.id}`, { method: 'PUT', body });
      $('#dlgDetalhe').close(); LP.toast('Plano ajustado.'); load();
    } catch (err) { LP.toast(err.message, true); }
  }
  $('#ddSalvar')?.addEventListener('click', () => salvar());
  $('#ddSugestao')?.addEventListener('click', () => {
    const hs = st.plano.projecao.horas_semana_ajustada;
    $('#formAjuste').elements.horas_semana.value = hs;
    if (!$('#formAjuste').elements.ajuste_motivo.value) $('#formAjuste').elements.ajuste_motivo.value = `Ritmo ajustado para ${hs} h/semana para manter a data alvo.`;
  });
  $('#ddExcluir')?.addEventListener('click', async () => {
    const p = st.plano;
    if (!confirm(`Excluir o plano de ramp up de ${p.nome || p.login} em ${p.processo}? Não dá para desfazer.`)) return;
    try { await LP.request(`/rampup/planos/${p.id}`, { method: 'DELETE' }); $('#dlgDetalhe').close(); LP.toast('Plano excluído.'); load(); }
    catch (err) { LP.toast(err.message, true); }
  });

  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-plano]'); if (b) return abrirPlano(b.dataset.plano);
    const c = e.target.closest('[data-curva]'); if (c) abrirNovo({ login: c.dataset.curva, processo: c.dataset.proc, horas_inicio: c.dataset.horas });
  });
  $('#btnNovo')?.addEventListener('click', () => abrirNovo());
  LP.attachColabSearch($('#pLogin'));
  let t; $('#fQ').addEventListener('input', () => { clearTimeout(t); t = setTimeout(load, 300); });
  ['#fProc', '#fNivel', '#fArea'].forEach((s) => $(s).addEventListener('change', load));

  load().then(() => {
    const tk = LP.query.get('ticket');
    if (tk && LP.canEdit) abrirNovo({ ticket_id: tk, login: LP.query.get('login') || '', processo: LP.query.get('processo') || '' });
  });
})();
