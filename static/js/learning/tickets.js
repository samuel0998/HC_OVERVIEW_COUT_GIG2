/* Learning Ticket: premissas e pedidos do Maestro (onboarding, treinamento, ramp up). */
(() => {
  const LP = window.LP, { $, $$, esc } = LP;
  const st = { todos: [], cat: '', status: '', q: '', atual: null };
  const PILL = { Novo: 'warn', 'Em planejamento': '', Agendado: '', 'Concluído': 'pos', Recusado: 'neg' };

  async function load() {
    try {
      const d = await LP.request('/tickets?todos=1');
      st.todos = d.tickets;
      $('#stamp').textContent = `Atualizado ${new Date().toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' })}`;
      render();
    } catch (e) {
      $('#tickets').innerHTML = `<tr><td colspan="7"><div class="empty">Não foi possível ler os tickets do Maestro. ${esc(e.message)}</div></td></tr>`;
    }
  }

  function noView(t) {
    if (st.cat ? t.learning_categoria !== st.cat : t.learning_categoria === 'Outro') return false;
    if (st.q) {
      const hay = [t.premise_id, t.ticket_id, t.tipo_label, t.sector_key, t.process_name, t.colaborador, t.colaborador_login, t.nota, t.owner_nome].join(' ').toLowerCase();
      if (!hay.includes(st.q)) return false;
    }
    return true;
  }

  function render() {
    const view = st.todos.filter(noView);
    const conta = (s) => view.filter((t) => t.learning_status === s).length;
    $('#kTotal').textContent = LP.num(view.length);
    $('#kNovo').textContent = LP.num(conta('Novo'));
    $('#kPlan').textContent = LP.num(conta('Em planejamento'));
    $('#kAg').textContent = LP.num(conta('Agendado'));
    $('#kConc').textContent = LP.num(conta('Concluído'));
    const porCat = (c) => st.todos.filter((t) => t.learning_categoria === c).length;
    $('#cOn').textContent = porCat('Onboarding'); $('#cTr').textContent = porCat('Treinamento'); $('#cRu').textContent = porCat('Ramp up');

    const novos = st.todos.filter((t) => t.learning_categoria !== 'Outro' && t.learning_status === 'Novo');
    const maisAntigo = novos.map((t) => t.work_date).filter(Boolean).sort()[0];
    $('#finding').innerHTML = novos.length
      ? `<strong>${novos.length} pedido(s) novo(s)</strong> esperando o Learning${maisAntigo ? `, o mais antigo para ${LP.br(maisAntigo)}` : ''}.`
      : 'Nenhum pedido novo esperando o Learning.';

    const linhas = view.filter((t) => !st.status || t.learning_status === st.status);
    $('#tickets').innerHTML = linhas.length ? linhas.map((t) => `<tr>
        <td><span class="mono">#${esc(t.learning_ticket_id)}</span><span class="sub">${esc(t.tipo_label || t.premise_type)}</span></td>
        <td data-l="Pedido">${esc(t.learning_categoria)}</td>
        <td data-l="AA">${t.colaborador ? `<span class="who">${esc(t.colaborador)}</span><span class="sub mono">${esc(t.colaborador_login)}</span>` : LP.dash}</td>
        <td data-l="">${esc(t.process_name || '—')}<span class="sub">${esc(t.sector_key || '')}${t.turno ? ' · ' + esc(t.turno) : ''}</span></td>
        <td class="n" data-l="Data">${LP.br(t.work_date)}</td>
        <td data-l="">${LP.pill(t.learning_status, PILL[t.learning_status] || '')}</td>
        <td class="actions"><button class="btn sm" type="button" data-tk="${esc(t.learning_ticket_id)}">${LP.canEdit ? 'Tratar' : 'Ver'}</button></td></tr>`).join('')
      : `<tr><td colspan="7"><div class="empty">Nenhum ticket ${st.status ? `com status ${esc(st.status)}` : ''} neste filtro.</div></td></tr>`;
  }

  function linkAcao(t) {
    const base = { ticket: t.learning_ticket_id, processo: t.process_name || '', turno: t.turno || '', data: t.work_date || '' };
    if (t.learning_categoria === 'Onboarding') return [LP.pages.onboarding, { ...base, titulo: `Onboarding ${t.colaborador || ''}`.trim() }, 'Agendar sessão de onboarding'];
    if (t.learning_categoria === 'Treinamento') return [LP.pages.training, { ...base, titulo: t.process_name ? `Treinamento ${t.process_name}` : '' }, 'Agendar treinamento'];
    if (t.learning_categoria === 'Ramp up') return [LP.pages.rampup, { ticket: t.learning_ticket_id, login: t.colaborador_login || '', processo: t.process_name || '' }, 'Criar plano de ramp up'];
    return null;
  }

  function abrir(id) {
    const t = st.todos.find((x) => String(x.learning_ticket_id) === String(id)); if (!t) return;
    st.atual = t;
    $('#dtTitle').textContent = `Ticket #${t.learning_ticket_id} · ${t.tipo_label || t.premise_type}`;
    $('#dtMeta').textContent = [t.colaborador && `${t.colaborador} (${t.colaborador_login})`, t.process_name, t.sector_key, t.turno, t.work_date && `para ${LP.br(t.work_date)}`, t.owner_nome && `aberto por ${t.owner_nome}`].filter(Boolean).join(' · ');
    $('#dtNota').innerHTML = t.nota ? `<div class="notice" style="background:var(--raised)">${esc(t.nota)}</div>` : '';
    const acao = linkAcao(t);
    const vinculo = t.learning_sessao_id ? `Sessão vinculada #${t.learning_sessao_id}.` : t.learning_rampup_id ? `Plano de ramp up vinculado #${t.learning_rampup_id}.` : '';
    $('#dtAcao').innerHTML = (acao && LP.canEdit ? `<a class="btn" href="${acao[0]}?${new URLSearchParams(acao[1])}">${acao[2]}</a> ` : '') + (vinculo ? `<span class="meta-line">${vinculo}</span>` : '');
    const f = $('#formTicket');
    if (f) { f.elements.categoria.value = t.learning_categoria; f.elements.status.value = t.learning_status; f.elements.responsavel_login.value = t.learning_responsavel; f.elements.observacao.value = t.learning_observacao; }
    LP.openDialog('dlgTicket');
  }

  $('#dtSalvar')?.addEventListener('click', async () => {
    try {
      await LP.request(`/tickets/${st.atual.learning_ticket_id}/acompanhamento`, { method: 'PUT', body: LP.formData($('#formTicket')) });
      $('#dlgTicket').close(); LP.toast('Acompanhamento salvo.'); load();
    } catch (err) { LP.toast(err.message, true); }
  });

  document.addEventListener('click', (e) => { const b = e.target.closest('[data-tk]'); if (b) abrir(b.dataset.tk); });
  $$('[data-cat]').forEach((b) => b.addEventListener('click', () => {
    st.cat = b.dataset.cat; $$('[data-cat]').forEach((x) => x.setAttribute('aria-pressed', String(x === b))); render();
  }));
  const tabs = $$('[data-status]');
  const pick = (k) => { st.status = k.dataset.status; tabs.forEach((x) => x.setAttribute('aria-selected', String(x === k))); render(); };
  tabs.forEach((k) => { k.addEventListener('click', () => pick(k)); k.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(k); } }); });
  let tm; $('#fQ').addEventListener('input', (e) => { clearTimeout(tm); tm = setTimeout(() => { st.q = e.target.value.trim().toLowerCase(); render(); }, 200); });
  load();
})();
