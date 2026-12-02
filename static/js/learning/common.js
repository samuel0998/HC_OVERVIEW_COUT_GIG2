/* Learning Portal - utilidades compartilhadas pelas telas. */
(() => {
  const LP = window.LP;

  LP.esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  LP.$ = (sel, root = document) => root.querySelector(sel);
  LP.$$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  LP.request = async (path, { method = 'GET', body, form } = {}) => {
    const opts = { method, headers: { Accept: 'application/json' }, credentials: 'same-origin' };
    if (form) opts.body = form;
    else if (body !== undefined) { opts.body = JSON.stringify(body); opts.headers['Content-Type'] = 'application/json'; }
    const res = await fetch(LP.api + path, opts);
    let data = {};
    try { data = await res.json(); } catch (_) { /* resposta sem JSON */ }
    if (!res.ok) { const err = new Error(data.erro || `Falha (${res.status}).`); err.data = data; throw err; }
    return data;
  };

  let toastTimer;
  LP.toast = (msg, err = false) => {
    const t = document.getElementById('lpToast');
    t.textContent = msg; t.classList.toggle('err', !!err); t.classList.add('show');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), 3200);
  };

  // datas: o backend fala ISO (YYYY-MM-DD); a tela mostra dd/mm/aaaa
  LP.iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  LP.parseIso = (s) => { if (!s) return null; const [y, m, d] = s.slice(0, 10).split('-').map(Number); return new Date(y, m - 1, d); };
  LP.br = (s) => { if (!s) return '—'; const [y, m, d] = s.slice(0, 10).split('-'); return `${d}/${m}/${y}`; };
  LP.MESES = ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto', 'setembro', 'outubro', 'novembro', 'dezembro'];
  LP.num = (v, d = 0) => (v == null || v === '' ? '—' : Number(v).toLocaleString('pt-BR', { minimumFractionDigits: d, maximumFractionDigits: d }));
  LP.dash = '<span class="dash">—</span>';

  // cor de identidade por pessoa: tom palido e estavel derivado do login
  LP.avatar = (login, nome) => {
    let h = 0; for (const c of login || '') h = (h * 31 + c.charCodeAt(0)) % 360;
    const ini = (nome || login || '?').split(/[\s.]+/).filter(Boolean).slice(0, 2).map((p) => p[0].toUpperCase()).join('');
    return `<span class="avatar" style="background:hsl(${h} 45% 88%)" aria-hidden="true">${LP.esc(ini)}</span>`;
  };

  LP.pill = (txt, kind = '') => `<span class="pill ${kind}">${LP.esc(txt)}</span>`;

  // formulario -> objeto
  LP.formData = (form) => Object.fromEntries(new FormData(form).entries());

  // dialogo: abre e devolve o elemento; fecha com [data-close]
  LP.openDialog = (id) => { const d = document.getElementById(id); if (!d.open) d.showModal(); return d; };
  document.addEventListener('click', (e) => {
    const c = e.target.closest('[data-close]');
    if (c) c.closest('dialog')?.close();
  });

  // autocomplete de colaborador (HC do site) num <input list>
  LP.attachColabSearch = (input) => {
    const listId = `dl-${Math.random().toString(36).slice(2)}`;
    const dl = document.createElement('datalist'); dl.id = listId; document.body.appendChild(dl);
    input.setAttribute('list', listId); input.setAttribute('autocomplete', 'off');
    let timer;
    input.addEventListener('input', () => {
      clearTimeout(timer);
      const q = input.value.trim(); if (q.length < 2) return;
      timer = setTimeout(async () => {
        try {
          const itens = await LP.request(`/colaboradores?q=${encodeURIComponent(q)}`);
          dl.innerHTML = itens.map((c) => `<option value="${LP.esc(c.login)}">${LP.esc(c.nome)} · ${LP.esc(c.area)} · ${LP.esc(c.turno)}</option>`).join('');
        } catch (_) { /* a busca e um atalho; sem ela o login digitado vale */ }
      }, 220);
    });
  };

  // barra: regra de 1px quando o conteudo rola por baixo; menu no celular
  const bar = document.getElementById('lpBar');
  const onScroll = () => bar.classList.toggle('scrolled', window.scrollY > 4);
  window.addEventListener('scroll', onScroll, { passive: true }); onScroll();
  const menuBtn = document.getElementById('lpMenuBtn');
  menuBtn?.addEventListener('click', () => {
    const open = bar.classList.toggle('open');
    menuBtn.setAttribute('aria-expanded', String(open));
  });

  LP.query = new URLSearchParams(location.search);
})();
