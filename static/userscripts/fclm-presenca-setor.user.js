// ==UserScript==
// @name         FCLM Presença ao vivo por setor (CNF2)
// @namespace    fclm-presenca-setor
// @version      1.7.2
// @description  Página única no FCLM: quem está presente agora no FC, separado por setor (Inbound, Outbound, Transfer Out, Transfer In, C-RET), onde cada um está logado, e ao clicar: último processo/função, rate do momento e último item bipado (Activity Details). Envia o retrato ao HC Overview para a auditoria do Tree.
// @match        https://fclm-portal.amazon.com/*
// @match        https://*.hcoverviewcout.online/*
// @match        https://hcoverviewcout.online/*
// @match        https://hcoverviewcoutgig2-production.up.railway.app/*
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_xmlhttpRequest
// @grant        GM_addValueChangeListener
// @grant        GM_removeValueChangeListener
// @connect      hcoverviewcout.online
// @connect      fclm-portal.amazon.com
// @connect      amazon.com
// @updateURL    https://software.hcoverviewcout.online/static/userscripts/fclm-presenca-setor.user.js
// @downloadURL  https://software.hcoverviewcout.online/static/userscripts/fclm-presenca-setor.user.js
// @run-at       document-idle
// ==/UserScript==

(function () {
  'use strict';

  // ===========================================================================
  // COMUM (aba do FCLM e aba do HC): leitura de Time Details / Activity Details
  // ===========================================================================
  const BASE = 'https://fclm-portal.amazon.com';
  const TZ_OFFSET = '-0300'; // horario do site (America/Sao_Paulo)
  const pad = (n) => String(n).padStart(2, '0');
  const num = (s) => { const v = parseFloat(String(s == null ? '' : s).replace(/[,\s%]/g, '')); return isFinite(v) ? v : 0; };
  const pareceLoginFCLM = (t) => /<html/i.test(t.slice(0, 400)) && /midway|sign[ -]?in/i.test(t.slice(0, 4000)) && /<form/i.test(t);
  function parseCSV(text) {
    const rows = []; let row = [], f = '', q = false;
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (q) { if (c === '"') { if (text[i + 1] === '"') { f += '"'; i++; } else q = false; } else f += c; }
      else if (c === '"') q = true;
      else if (c === ',') { row.push(f); f = ''; }
      else if (c === '\n' || c === '\r') { if (c === '\r' && text[i + 1] === '\n') i++; row.push(f); rows.push(row); row = []; f = ''; }
      else f += c;
    }
    if (f !== '' || row.length) { row.push(f); rows.push(row); }
    const R = rows.filter((r) => r.some((x) => String(x).trim() !== ''));
    if (!R.length) return [];
    const H = R[0].map((h) => h.trim());
    return R.slice(1).map((r) => { const o = {}; H.forEach((h, i) => { o[h] = (r[i] == null ? '' : String(r[i]).trim()); }); return o; });
  }
  function dayRange() {
    const d = new Date(); const s = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const n = new Date(d.getTime() + 86400000); const e = `${n.getFullYear()}-${pad(n.getMonth() + 1)}-${pad(n.getDate())}`;
    return { start: `${s}T00:00:00${TZ_OFFSET}`, end: `${e}T00:00:00${TZ_OFFSET}` };
  }
  // Ultimas N horas (cobre turno da noite que passa da meia-noite).
  const isoLocal = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:00${TZ_OFFSET}`;
  function lastHoursRange(h) { const now = new Date(); return { start: isoLocal(new Date(now.getTime() - h * 3600000)), end: isoLocal(new Date(now.getTime() + 3600000)) }; }
  const evTime = (s) => { const m = String(s).match(/(\d{4})\/(\d\d)\/(\d\d) (\d\d):(\d\d):(\d\d)/); return m ? new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) : null; };
  const tdUrl = (wh, id, r) => `${BASE}/employee/timeDetails?employeeId=${encodeURIComponent(id)}&warehouseId=${encodeURIComponent(wh)}&startTime=${encodeURIComponent(r.start)}&endTime=${encodeURIComponent(r.end)}`;
  const adUrl = (wh, id, r, fmt) => `${BASE}/employee/activityDetails?employeeId=${encodeURIComponent(id)}&warehouseId=${encodeURIComponent(wh)}&startTime=${encodeURIComponent(r.start)}&endTime=${encodeURIComponent(r.end)}&reportFormat=${fmt}`;
  function parseTimeDetails(html) {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const segs = [];
    doc.querySelectorAll('table.ganttChart tr').forEach((tr) => {
      const cls = tr.className || '';
      if (!/function-seg|clock-seg/.test(cls)) return;
      const tds = Array.from(tr.querySelectorAll('td'));
      if (tds.length < 4) return;
      let title = tds[0].textContent.replace(/\s+/g, ' ').trim();
      // Sessão de job (linha recuada "I Pack Water Spider", do "Toggle Job
      // Sessions"): repete o tempo da função de cima - não é processo nem parada.
      const job = /job/i.test(cls) || /^[I|│¦]\s+\S/.test(title);
      if (job) title = title.replace(/^[I|│¦]\s+/, '');
      const [proc, fn] = title.split('♦').map((x) => (x || '').trim());
      segs.push({ type: /clock-seg/.test(cls) ? 'clock' : job ? 'job' : 'function', cls, proc, fn: fn || '', start: tds[1].textContent.trim(), end: tds[2].textContent.trim(), dur: tds[3].textContent.trim(), direct: /\bdirect\b/.test(cls) });
    });
    const tot = (doc.querySelector('.totSummary th:last-child') || {}).textContent || '';
    // Foto: o FCLM não tem endereço fixo documentado; usa a 1ª imagem da página que pareça foto/crachá.
    const img = Array.from(doc.querySelectorAll('img')).map((i) => i.getAttribute('src') || '').find((src) => /badge|photo|picture|avatar|employee/i.test(src));
    let foto = '';
    if (img) { try { foto = new URL(img, BASE).href; } catch (e) { foto = ''; } }
    // Consultado pelo login, a página ainda cita o ID numérico do FCLM nos links (employeeId=...).
    // A página também cita o ID de quem está logado no FCLM; fica o que mais se repete.
    const cont = {};
    for (const m of html.matchAll(/employeeId=(\d{5,})/g)) cont[m[1]] = (cont[m[1]] || 0) + 1;
    const empIds = Object.keys(cont).sort((a, b) => cont[b] - cont[a]);
    return { segs, tot: tot.replace(/\s+/g, ' ').trim(), foto, empId: empIds[0] || '', empIds };
  }
  // Time ON / Time OFF (regra do usuário, 19/12/2026): dentro de um processo
  // DIRETO, mais de 10 min sem bipe = tempo improdutivo (Time OFF); o resto do
  // tempo no processo direto é o ciclo produtivo (Time ON). Trecho que o
  // próprio FCLM já pinta como indireto dentro de um processo direto (o Pick
  // azul no Time Details) também é Time OFF.
  const LIMITE_PARADO_MIN = 10;
  function segTime(s, ref) {
    const m = String(s || '').match(/(\d{1,2})\/(\d{1,2})-(\d{1,2}):(\d\d)(?::(\d\d))?/);
    if (!m) return null;
    const d = new Date(ref.getFullYear(), +m[1] - 1, +m[2], +m[3], +m[4], +(m[5] || 0));
    if (d - ref > 86400000) d.setFullYear(d.getFullYear() - 1);
    return d;
  }
  const hhmm = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  // Ciclo produtivo = função direta que gera bipe (Pick, Pack Singles, Stow...).
  // Suporte (Water Spider, Pack Support, Problem Solve, Admin...) é tempo de
  // apoio: não entra nem no ON nem no OFF (pedido do usuário, 21/12/2026).
  const SUPORTE = /support|suporte|spider|water|problem\s*solv|admin|training|treinamento|learning|ambassador|\blead\b|\bpa\b|\b5s\b|indirect|clerk|coach/i;
  function tempoOnOff(fsegs, evs, now) {
    const limite = LIMITE_PARADO_MIN * 60000;
    const segs = fsegs.map((s) => {
      const a = segTime(s.start, now); const b = s.end ? segTime(s.end, now) : now;
      return Object.assign({}, s, { a, b, suporte: SUPORTE.test(`${s.proc} ${s.fn}`) });
    }).filter((s) => s.a && s.b && s.b > s.a);
    // Processos do ciclo produtivo: os que têm função direta que não é suporte.
    const procCiclo = new Set(segs.filter((s) => s.direct && !s.suporte).map((s) => s.proc));
    let on = 0, off = 0, sup = 0;
    const trechos = [], paradas = [];
    const marcar = (a, b, tipo, proc, fonte) => {
      if (b <= a) return;
      if (tipo === 'on') on += b - a;
      else if (tipo === 'sup') sup += b - a;
      else { off += b - a; paradas.push({ inicio: hhmm(a), fim: hhmm(b), min: Math.round((b - a) / 60000), processo: proc, fonte }); }
      const ult = trechos[trechos.length - 1];
      if (ult && ult.tipo === tipo && ult.b.getTime() === a.getTime()) ult.b = b; else trechos.push({ a, b, tipo });
    };
    segs.forEach((s) => {
      if (s.suporte) {
        // Suporte só aparece na barra (cinza) se for direto ou de um processo do ciclo.
        if (s.direct || procCiclo.has(s.proc)) marcar(s.a, s.b, 'sup', s.proc, '');
        return;
      }
      if (!procCiclo.has(s.proc)) return;
      // Trecho que o FCLM marca como indireto dentro do ciclo: só é parada acima do limite.
      if (!s.direct) { marcar(s.a, s.b, (s.b - s.a) > limite ? 'off' : 'on', `${s.proc}${s.fn ? ' ♦ ' + s.fn : ''}`, 'parado no ciclo produtivo (FCLM: indireto)'); return; }
      let cur = s.a;
      evs.filter((e) => e._t > s.a && e._t <= s.b).map((e) => e._t).concat([s.b]).forEach((t) => {
        marcar(cur, t, (t - cur) > limite ? 'off' : 'on', `${s.proc}${s.fn ? ' ♦ ' + s.fn : ''}`, `sem bipe > ${LIMITE_PARADO_MIN} min`);
        cur = t;
      });
    });
    if (!trechos.length) return null;
    trechos.sort((x, y) => x.a - y.a);
    const ini = trechos[0].a, fim = trechos.reduce((m, t) => (t.b > m ? t.b : m), trechos[0].b), total = Math.max(fim - ini, 1);
    // Paradas seguidas do mesmo processo viram uma só na lista.
    const lista = [];
    paradas.forEach((p) => { const u = lista[lista.length - 1]; if (u && u.fim === p.inicio && u.processo === p.processo) { u.fim = p.fim; u.min += p.min; } else lista.push(Object.assign({}, p)); });
    return {
      on_min: Math.round(on / 60000), off_min: Math.round(off / 60000), suporte_min: Math.round(sup / 60000),
      pct_on: on + off ? Math.round((on / (on + off)) * 1000) / 10 : 0,
      limite_min: LIMITE_PARADO_MIN, inicio: hhmm(ini), fim: hhmm(fim),
      paradas: lista.slice(-15).reverse(),
      linha: trechos.map((t) => ({ tipo: t.tipo, de: hhmm(t.a), ate: hhmm(t.b), x: Math.round(((t.a - ini) / total) * 1000) / 10, w: Math.round(((t.b - t.a) / total) * 1000) / 10 })),
    };
  }
  // Ficha do Tree: tudo o que o script sabe de UMA pessoa, já resumido.
  // fetchText(url) -> texto; fetchFoto(url) -> dataURL ('' se não der).
  async function montarDetalhe(fetchText, fetchFoto, wh, id, rateMin) {
    const r = dayRange();
    // Bipes nas mesmas 14 h dos segmentos: turno da noite passa da meia-noite.
    const [html, csv] = await Promise.all([fetchText(tdUrl(wh, id, lastHoursRange(14))), fetchText(adUrl(wh, id, lastHoursRange(14), 'CSV'))]);
    const td = parseTimeDetails(html);
    const fsegs = td.segs.filter((s) => s.type === 'function');
    const clock = td.segs.filter((s) => s.type === 'clock');
    const lastClock = clock[clock.length - 1];
    const now = new Date(); const lim = new Date(now.getTime() - rateMin * 60000);
    const evs = parseCSV(csv).filter((e) => e['Event Date/Time'])
      .map((e) => Object.assign(e, { _t: evTime(e['Event Date/Time']) })).filter((e) => e._t).sort((a, b) => a._t - b._t);
    const last = evs[evs.length - 1];
    const recent = evs.filter((e) => e._t >= lim && /^each$/i.test(e['Unit Type'] || ''));
    const byJA = {}; recent.forEach((e) => { byJA[e['Job Action']] = (byJA[e['Job Action']] || 0) + num(e['Qty']); });
    const mainJA = Object.entries(byJA).sort((a, b) => b[1] - a[1])[0];
    const spanH = recent.length ? Math.max((now - recent[0]._t) / 3600000, 1 / 60) : 0;
    const ev = (e) => ({ hora: e['Event Date/Time'] || '', acao: e['Job Action'] || '', unidade: `${e['Unit Type'] || ''} ${e['Size'] || ''}`.trim(), qtd: e['Qty'] || '', item: e['FCSKU/ASIN'] || '', ferramenta: e['Client ID'] || e['Tool'] || '', classe: e['Unit Class'] || '' });
    let foto = '';
    if (td.foto && fetchFoto) { try { foto = await fetchFoto(td.foto); } catch (e) { foto = ''; } }
    return {
      no_relogio: !!(lastClock && /on-clock/.test(lastClock.cls)),
      ultimo_processo: fsegs.length ? fsegs[fsegs.length - 1] : null,
      funcoes: fsegs.slice(-10).reverse().map((s) => ({ processo: s.proc, funcao: s.fn, inicio: s.start, fim: s.end, duracao: s.dur, direto: s.direct })),
      time_on_task: td.tot,
      time_on_off: tempoOnOff(fsegs, evs, now),
      ultimo_bipe: last ? Object.assign(ev(last), { min_atras: Math.round((now - last._t) / 60000) }) : null,
      bipes: evs.slice(-10).reverse().map(ev),
      rate: mainJA ? { por_hora: Math.round((mainJA[1] / spanH) * 10) / 10, acao: mainJA[0], unidades: mainJA[1], minutos: rateMin } : null,
      foto,
      links: { time_details: tdUrl(wh, id, r), activity_details: adUrl(wh, id, r, 'HTML') },
    };
  }
  const idSeguro = (s) => /^[A-Za-z0-9_.-]{1,40}$/.test(String(s || ''));

  // ===========================================================================
  // PONTE NA ABA DO HC: o navegador (ex.: Firefox) pode não mandar o cookie do
  // HC numa chamada feita a partir do FCLM. Esta parte roda na aba do HC já
  // logada: recebe o pedido pelo armazenamento do Tampermonkey (compartilhado
  // entre abas), chama a API do HC com a sessão dela e devolve a resposta.
  // ===========================================================================
  // Aba do HC: domínio próprio ou o endereço do Railway.
  if (/(^|\.)hcoverviewcout\.online$|^hcoverviewcoutgig2-production\.up\.railway\.app$/i.test(location.hostname)) {
    GM_addValueChangeListener('fclmPonte_req', async (_k, _old, req, remote) => {
      if (!remote || !req || !req.id) return;
      // Só a API da auditoria FCLM passa pela ponte.
      if (!/^\/api\/fclm\//.test(String(req.path || ''))) return;
      // Várias abas do HC abertas: espera um pouco e só atende se nenhuma outra atendeu.
      await new Promise((r) => setTimeout(r, Math.random() * 400));
      if ((GM_getValue('fclmPonte_atendido', '') || '') === req.id) return;
      GM_setValue('fclmPonte_atendido', req.id);
      let res;
      try {
        const r = await fetch(req.path, {
          method: req.method || 'GET', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: req.body ? JSON.stringify(req.body) : undefined,
        });
        let data = {}; try { data = await r.json(); } catch (e) { /* sem JSON */ }
        res = { id: req.id, status: r.status, data };
      } catch (e) { res = { id: req.id, status: 0, data: { erro: e.message } }; }
      GM_setValue('fclmPonte_res', res);
    });

    // FICHA DO TREE: a página do HC pede o detalhe ao vivo de uma pessoa.
    // 1º tenta direto no FCLM (cookie da Amazon neste navegador); se o FCLM
    // pedir login, pede para uma aba do FCLM aberta (ponte inversa).
    const gmGet = (url, tipo) => new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method: 'GET', url, responseType: tipo || 'text', timeout: 30000, anonymous: false,
        onload: (r) => (r.status >= 200 && r.status < 300 ? resolve(r) : reject(new Error('FCLM HTTP ' + r.status))),
        onerror: () => reject(new Error('Sem conexão com o FCLM.')),
        ontimeout: () => reject(new Error('FCLM não respondeu em 30 s.')),
      });
    });
    const textoDireto = async (url) => {
      const r = await gmGet(url);
      const t = r.responseText || '';
      if (pareceLoginFCLM(t)) throw new Error('LOGIN_FCLM');
      return t;
    };
    const fotoDireta = async (url) => {
      const r = await gmGet(url, 'blob');
      if (!r.response || !/^image\//.test(r.response.type || '')) return '';
      return await new Promise((ok) => { const fr = new FileReader(); fr.onload = () => ok(fr.result); fr.onerror = () => ok(''); fr.readAsDataURL(r.response); });
    };
    const viaAbaFCLM = (pedido) => new Promise((resolve) => {
      const id = Date.now() + '-' + Math.random().toString(36).slice(2);
      let fim = false;
      const ouvinte = GM_addValueChangeListener('fclmDet_res', (_k, _o, res) => {
        if (fim || !res || res.id !== id) return;
        fim = true; clearTimeout(t);
        if (typeof GM_removeValueChangeListener === 'function') GM_removeValueChangeListener(ouvinte);
        resolve(res);
      });
      const t = setTimeout(() => {
        if (fim) return; fim = true;
        if (typeof GM_removeValueChangeListener === 'function') GM_removeValueChangeListener(ouvinte);
        resolve({ ok: false, erro: 'O FCLM pediu login e nenhuma aba do FCLM respondeu. Abra o fclm-portal.amazon.com logado (com este script) e tente de novo.' });
      }, 45000);
      GM_setValue('fclmDet_req', Object.assign({ id, ts: Date.now() }, pedido));
    });
    async function atenderFicha(m, responder) {
      const ids = [m.fclm_id, m.login].filter(idSeguro);
      const wh = idSeguro(m.warehouse) ? m.warehouse : '';
      if (!ids.length || !wh) return responder({ ok: false, erro: 'Sem login/ID do FCLM para consultar.' });
      try {
        const dados = await montarDetalhe(textoDireto, fotoDireta, wh, ids[0], 60);
        return responder({ ok: true, via: 'direto', dados });
      } catch (e) {
        if (e.message !== 'LOGIN_FCLM' && !/HTTP 40[13]|conexão/i.test(e.message)) return responder({ ok: false, erro: e.message });
      }
      responder(await viaAbaFCLM({ wh, empId: ids[0] }));
    }
    const versao = (typeof GM_info !== 'undefined' && GM_info.script && GM_info.script.version) || '1.6.2';
    // Canal pela própria página (DOM), que funciona igual no Firefox e no Chrome:
    // marca no <html> que o script está aqui + eventos com JSON em texto (texto
    // atravessa o isolamento do Tampermonkey sem problema; objetos não).
    const marcar = () => { try { document.documentElement.setAttribute('data-hc-fclm-script', versao); } catch (e) { /* sem DOM */ } };
    marcar();
    document.addEventListener('hc-fclm-req', (ev) => {
      let m; try { m = JSON.parse(String(ev.detail || '')); } catch (e) { return; }
      if (!m || m.tipo !== 'hc-fclm-detalhe' || !m.pedido) return;
      atenderFicha(m, (res) => document.dispatchEvent(new CustomEvent('hc-fclm-res', { detail: JSON.stringify({ pedido: m.pedido, res }) })));
    });
    // Canal antigo (postMessage), mantido para páginas já abertas.
    window.addEventListener('message', (ev) => {
      if (ev.origin !== location.origin) return;
      const m = ev.data || {};
      if (m.tipo === 'hc-fclm-ping') { marcar(); window.postMessage({ tipo: 'hc-fclm-pong', versao }, location.origin); return; }
      if (m.tipo !== 'hc-fclm-detalhe' || !m.pedido) return;
      atenderFicha(m, (res) => window.postMessage({ tipo: 'hc-fclm-detalhe-res', pedido: m.pedido, res }, location.origin));
    });
    return;
  }

  // ===========================================================================
  // CONFIG
  // ===========================================================================
  const LS = 'fclmPresenca_v1';
  const MAX_PAR = 3;        // consultas simultaneas ao FCLM (mais que isso gera HTTP 429)
  const GAP_MS = 150;       // pausa entre consultas de cada fila
  const HC_FCS = ['GIG2', 'CNF2', 'CWB1', 'IXD_CNF2']; // chaves de FC do HC Overview
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  // [processId, nome, setor] — lista de labor processes do FCLM (CNF2). Ajuste o setor se precisar.
  const PROCS = [["1785143578969", "20lb Sort", "Transfer Out"], ["1785143554504", "5lb Sort", "Transfer Out"], ["1712180722696", "AHS Support", "Indireto / Suporte"], ["1002961", "AMTRAN In", "Transfer In"], ["1003175", "AMTRAN In Support", "Transfer In"], ["1002962", "AMTRAN Out", "Transfer Out"], ["1003176", "AMTRAN Out Support", "Transfer Out"], ["1002963", "AMTRAN Sort", "Transfer Out"], ["1003177", "AMTRAN Sort Support", "Transfer Out"], ["1771411591820", "AR Support", "Inbound"], ["1002960", "Admin/HR/IT", "Indireto / Suporte"], ["1720696397064", "Auto Containerize", "Outbound"], ["1002964", "Auto SLAM", "Outbound"], ["1568397323456", "Auto Small PA", "Inbound"], ["1003066", "Box on Demand", "Outbound"], ["1002965", "Burn on Demand", "Outbound"], ["1003026", "C-Returns Processed", "C-RET"], ["1003055", "C-Returns Stow", "C-RET"], ["1003058", "C-Returns Support", "C-RET"], ["1660755963423", "C2C Merge", "Outbound"], ["1002967", "Case Replenishment", "Inbound"], ["1002968", "Case Stow To Reserve", "Inbound"], ["1003035", "Case Transfer In", "Transfer In"], ["1003025", "Case-Receive", "Inbound"], ["1002969", "Chuting", "Outbound"], ["1731079507691", "Clean Decant Direct", "Inbound"], ["1731080902984", "Clean Decant Support", "Inbound"], ["1720696420654", "Container Build", "Outbound"], ["1624558853037", "Container Build Ind", "Outbound"], ["1720696466399", "Container Load", "Outbound"], ["1720696440847", "Container Move", "Outbound"], ["1565194099996", "Containerization", "Outbound"], ["1002970", "Create Your Own Ring", "Outbound"], ["1002971", "Cubiscan", "Inbound"], ["1002972", "Custom Packaging", "Outbound"], ["1787832011644", "Cycle Count", "Indireto / Suporte"], ["1603145306247", "Destination Support", "Indireto / Suporte"], ["1003045", "Disc on Demand", "Outbound"], ["1002976", "Each Transfer In", "Transfer In"], ["1003063", "Each to Bin", "Inbound"], ["1003027", "Each-Receive", "Inbound"], ["1721905592476", "EcoPac", "Outbound"], ["1785143602512", "Euro Sort", "Transfer Out"], ["1003054", "External Repair", "C-RET"], ["1003062", "ExtrnlRepair Support", "C-RET"], ["1615918172849", "FC Amnesty", "Indireto / Suporte"], ["1786983340111", "FC Escalation", "Indireto / Suporte"], ["1003028", "Facility", "Indireto / Suporte"], ["1720696361503", "Fluid Load", "Outbound"], ["1003029", "Gift-Wrap", "Outbound"], ["1595974146937", "Hardcover POD", "Outbound"], ["1002980", "IB Problem Solve", "Inbound"], ["1003030", "IC-QA-CS", "Indireto / Suporte"], ["1002982", "Inbound Lead/PA", "Inbound"], ["1720696278899", "Induct", "Outbound"], ["1003053", "Kindle", "Outbound"], ["1003031", "LP-Receive", "Inbound"], ["1002983", "Library Services", "Outbound"], ["1785143512767", "Manual Sort", "Transfer Out"], ["1660755907256", "Merge to Trailer", "Outbound"], ["1003047", "Non FC Controllable", "Indireto / Suporte"], ["1554357105314", "OB Prob Solve LeadPA", "Outbound"], ["1002985", "OB Problem Solve", "Outbound"], ["1002986", "On Boarding", "Indireto / Suporte"], ["1002987", "Outbound Lead/PA", "Outbound"], ["1002989", "Pack - Lev/Autofold", "Outbound"], ["1002990", "Pack Autofold", "Outbound"], ["1002991", "Pack Multis", "Outbound"], ["1002993", "Pack Singles", "Outbound"], ["1002994", "Pack Support", "Outbound"], ["1002995", "Pack-Autobox", "Outbound"], ["1663344750251", "Pallet CV", "Indireto / Suporte"], ["1663340221230", "Pallet CV", "Indireto / Suporte"], ["1663345861037", "Pallet CV", "Indireto / Suporte"], ["1663342635018", "Pallet CV", "Indireto / Suporte"], ["1002997", "Pallet Replenishment", "Inbound"], ["1002999", "Pallet Stow-Reserve", "Inbound"], ["1003041", "Pallet Transfer In", "Transfer In"], ["1003032", "Pallet-Receive", "Inbound"], ["1003000", "Partner Prep", "Inbound"], ["1003001", "Pick", "Outbound"], ["1003049", "Pick Support", "Outbound"], ["1776766652062", "PickToBagPPR", "Outbound"], ["1712599845366", "Pod Empty Support", "Inbound"], ["1634143224322", "Pod Transfers", "Inbound"], ["1003002", "Prep Recorder", "Inbound"], ["1003048", "Prep Support", "Inbound"], ["1003003", "Print on Demand", "Outbound"], ["1003004", "RC Case Stow", "Transfer Out"], ["1003005", "RC Pallet Stow", "Transfer Out"], ["1003006", "RC Pick Library", "Transfer Out"], ["1003007", "RC Pick Pallet Rack", "Transfer Out"], ["1003008", "RC Presort", "Transfer Out"], ["1003009", "RC Sort", "Transfer Out"], ["1785143618796", "RC Sort Support", "Transfer Out"], ["1003012", "RSR Support", "Inbound"], ["1785143494852", "Receive Decant", "Inbound"], ["1003010", "Receive Dock", "Inbound"], ["1003033", "Receive-Support", "Inbound"], ["1003013", "Sample Center", "Inbound"], ["1003014", "Ship Dock", "Outbound"], ["1720696516084", "Ship Dock Lead/PA", "Outbound"], ["1720696536911", "Ship Dock Support", "Outbound"], ["1720696490798", "Ship Problem Solve", "Outbound"], ["1787831999428", "Simple Bin Count", "Indireto / Suporte"], ["1595973741495", "Softcover POD", "Outbound"], ["1003050", "Sort Support", "Outbound"], ["1003015", "Sort-Batch", "Outbound"], ["1003051", "Sort-Flow", "Outbound"], ["1767907913492", "Sortation Training", "Outbound"], ["1003016", "Stow to Prime", "Inbound"], ["1003017", "Stow to Prime Spt", "Inbound"], ["1712323468692", "TASRS Consolidate", "Inbound"], ["1785143661476", "TO Fluid Load", "Transfer Out"], ["1790095697782", "TO Pallet Verify", "Transfer Out"], ["1785143645486", "TO Palletize", "Transfer Out"], ["1785143680335", "TO RWC", "Transfer Out"], ["1786012132072", "TOM Andons", "Indireto / Suporte"], ["1786012114027", "TOM Yard Audits", "Indireto / Suporte"], ["1786012140360", "TOMHostling", "Indireto / Suporte"], ["1762427661294", "Temporary Light Duty", "Indireto / Suporte"], ["1712588860917", "Tote Stow to Prime", "Inbound"], ["1712588834329", "Tote Transfer In", "Transfer In"], ["1547081091035", "Tote to Bin", "Inbound"], ["1712323495222", "ToteASRS SparrowCons", "Inbound"], ["1003052", "Trade In", "C-RET"], ["1003061", "Trade In Support", "C-RET"], ["1003046", "Training", "Indireto / Suporte"], ["1003018", "Trans Out Prob Solve", "Transfer Out"], ["1555460022606", "Transfer In Decant", "Transfer In"], ["1003019", "Transfer In Dock", "Transfer In"], ["1003020", "Transfer In Support", "Transfer In"], ["1003021", "Transfer Out", "Transfer Out"], ["1003022", "Transfer Out Dock", "Transfer Out"], ["1003023", "Transfer Out Lead/PA", "Transfer Out"], ["1003065", "Transfer Out Pick", "Transfer Out"], ["1785144518570", "Transfer Out Support", "Transfer Out"], ["1721905612484", "URL", "Outbound"], ["1003056", "V-Returns Pack", "C-RET"], ["1003034", "V-Returns Pick", "C-RET"], ["1554845756026", "V-Returns RVR", "C-RET"], ["1003059", "V-Returns Support", "C-RET"], ["1003064", "Vendor Flex", "Inbound"], ["1002979", "WHD Grading", "C-RET"], ["1003060", "WHD Grading Support", "C-RET"], ["1003057", "WHD SpecialtyGrading", "C-RET"], ["1554703703773", "XL Processing", "Inbound"]];
  const SETORES = ['Inbound', 'Outbound', 'Transfer Out', 'Transfer In', 'C-RET', 'Indireto / Suporte'];
  const COR = { 'Inbound': '#1a73e8', 'Outbound': '#e8710a', 'Transfer Out': '#9334e6', 'Transfer In': '#12b5cb', 'C-RET': '#d93025', 'Indireto / Suporte': '#5f6368', 'Sem lançamento': '#9aa0a6' };

  const whUrl = (location.search.match(/warehouseId=([A-Z0-9]+)/i) || [])[1] || 'CNF2';
  let cfg = Object.assign({
    wh: whUrl, presMin: 30, rateMin: 60, refreshMin: 5,
    hcUrl: 'https://software.hcoverviewcout.online', hcFc: HC_FCS.includes(whUrl.toUpperCase()) ? whUrl.toUpperCase() : 'CNF2', hcKey: '', hcAuto: true, hcTurno: '',
  }, safe(GM_getValue(LS, null)));
  // 1.2.0 apontava para o dominio raiz, que nao existe: corrige config ja salva.
  if (/^https?:\/\/(www\.)?hcoverviewcout\.online\/?$/i.test(cfg.hcUrl || '')) cfg.hcUrl = 'https://software.hcoverviewcout.online';
  // O HC recebe sempre o mesmo FC que o script le no FCLM (config antiga podia ter GIG2 no FCLM e CNF2 no HC).
  const fcHcDe = (w) => { w = String(w || '').trim().toUpperCase(); return HC_FCS.includes(w) ? w : null; };
  if (fcHcDe(cfg.wh)) cfg.hcFc = fcHcDe(cfg.wh);
  function safe(x) { try { return typeof x === 'string' ? JSON.parse(x) : (x || {}); } catch (e) { return {}; } }
  const saveCfg = () => GM_setValue(LS, JSON.stringify(cfg));

  // ===========================================================================
  // UTIL
  // ===========================================================================
  const fD =(d) => `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())}`;
  const fHM = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const f1 =(v) => (Math.round(v * 10) / 10).toLocaleString('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const f0 = (v) => Math.round(v).toLocaleString('pt-BR');
  function floor15(d) { const x = new Date(d); x.setSeconds(0, 0); x.setMinutes(Math.floor(x.getMinutes() / 15) * 15); return x; }
  // janela intraday do FCLM (blocos de 15 min). Relogio do PC precisa estar no fuso do site.
  function win(minutes) {
    const end = floor15(new Date());
    const start = new Date(end.getTime() - Math.max(15, minutes) * 60000);
    return { start, end };
  }
  function intraParams(w, extra) {
    return new URLSearchParams(Object.assign({
      warehouseId: cfg.wh, spanType: 'Intraday', maxIntradayDays: '1',
      startDateIntraday: fD(w.start), startHourIntraday: String(w.start.getHours()), startMinuteIntraday: String(w.start.getMinutes()),
      endDateIntraday: fD(w.end), endHourIntraday: String(w.end.getHours()), endMinuteIntraday: String(w.end.getMinutes()),
    }, extra || {})).toString();
  }
  // HTTP 429 / 503 = FCLM limitando: espera e tenta de novo (ate 5 vezes)
  async function getText(url) {
    for (let a = 0; a < 5; a++) {
      const r = await fetch(url, { credentials: 'include' });
      if (r.status === 429 || r.status === 503) {
        const ra = Number(r.headers.get('Retry-After'));
        await sleep((ra > 0 ? ra * 1000 : 1500 * Math.pow(2, a)) + Math.random() * 500);
        continue;
      }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const t = await r.text();
      if (pareceLoginFCLM(t)) throw new Error('Sessão do FCLM expirada: recarregue a página');
      return t;
    }
    throw new Error('HTTP 429 depois de 5 tentativas (FCLM limitou as consultas)');
  }
  async function pool(items, worker, onp, par) {
    const out = new Array(items.length); let i = 0, done = 0;
    const run = async () => { while (i < items.length) { const k = i++; try { out[k] = await worker(items[k]); } catch (e) { out[k] = { error: e.message }; } done++; onp && onp(done, items.length); await sleep(GAP_MS); } };
    await Promise.all(Array.from({ length: Math.min(par || MAX_PAR, items.length) }, run));
    return out;
  }
  const SEC_BY_NAME = {}; PROCS.forEach(([, n, sec]) => { SEC_BY_NAME[n] = sec; });
  // login do colaborador, se o CSV trouxer (o HC casa por login antes de tentar pelo nome)
  const loginDe = (r) => { const k = Object.keys(r).find((h) => /^(login|user ?id|employee login|alias)$/i.test(h)); return k ? r[k] : ''; };

  // ===========================================================================
  // DADOS
  // ===========================================================================
  // 1) Presentes = quem tem tempo pago no Time On Task da janela de presença
  async function loadPresent(w) {
    const t = await getText(`${BASE}/reports/timeOnTask?${intraParams(w, { reportFormat: 'CSV' })}`);
    return parseCSV(t).filter((r) => num(r['Total Time']) > 0).map((r) => ({
      id: r['Employee ID'], name: r['Employee Name'], login: loginDe(r), mgr: r['Manager'], tot: num(r['Time On Task']), total: num(r['Total Time']), pct: num(r['Percent Time on Task']),
    }));
  }
  // 2) Onde está logado = função com mais horas na janela de presença (Function Rollup de cada processo)
  async function loadAlloc(w, onp) {
    const res = await pool(PROCS, async ([pid, pname, sec]) => {
      const t = await getText(`${BASE}/reports/functionRollup?${intraParams(w, { reportFormat: 'CSV', processId: pid })}`);
      const rows = parseCSV(t); const seen = new Map();
      rows.forEach((r) => {
        const id = r['Employee Id']; if (!id) return;
        const fn = r['Function Name'] || ''; const k = id + '|' + fn;
        const h = num(r['Paid Hours-Total(function,employee)']);
        if (!seen.has(k)) seen.set(k, { id, pid, proc: r['Process Name'] || pname, fn, sec, hrs: h, units: 0, ja: {} });
        const e = seen.get(k);
        if ((r['Size'] || '') === 'Total') { const ja = (r['Job Action'] || '') + '|' + (r['Unit Type'] || ''); e.ja[ja] = Math.max(e.ja[ja] || 0, num(r['Units'])); }
      });
      return Array.from(seen.values()).map((e) => { const u = Math.max(0, ...Object.values(e.ja)); return Object.assign(e, { units: u, uph: e.hrs > 0 ? u / e.hrs : 0 }); });
    }, onp);
    const all = []; const errs = [];
    res.forEach((r, i) => { if (r && r.error) errs.push(`${PROCS[i][1]}: ${r.error}`); else if (r) all.push(...r); });
    return { all, errs };
  }

  // Detalhe da pessoa: Time Details (segmentos) + Activity Details (bipes)
  async function loadSegments(id, range) {
    return parseTimeDetails(await getText(tdUrl(cfg.wh, id, range || dayRange())));
  }
  async function loadEvents(id) {
    const t = await getText(adUrl(cfg.wh, id, dayRange(), 'CSV'));
    return parseCSV(t).filter((e) => e['Event Date/Time']);
  }

  // PONTE INVERSA: a aba do HC (ficha do Tree) pede o detalhe de uma pessoa e
  // esta aba do FCLM, que tem a sessão da Amazon, busca e devolve.
  async function fotoNaAbaFCLM(url) {
    const r = await fetch(url, { credentials: 'include' });
    if (!r.ok) return '';
    const b = await r.blob();
    if (!/^image\//.test(b.type || '')) return '';
    return await new Promise((ok) => { const fr = new FileReader(); fr.onload = () => ok(fr.result); fr.onerror = () => ok(''); fr.readAsDataURL(b); });
  }
  GM_addValueChangeListener('fclmDet_req', async (_k, _o, req, remote) => {
    if (!remote || !req || !req.id || Date.now() - (req.ts || 0) > 60000) return;
    if (!idSeguro(req.wh) || !idSeguro(req.empId)) return;
    await sleep(Math.random() * 400); // várias abas do FCLM: só uma atende
    if ((GM_getValue('fclmDet_atendido', '') || '') === req.id) return;
    GM_setValue('fclmDet_atendido', req.id);
    let res;
    try { res = { id: req.id, ok: true, via: 'aba do FCLM', dados: await montarDetalhe(getText, fotoNaAbaFCLM, req.wh, req.empId, 60) }; }
    catch (e) { res = { id: req.id, ok: false, erro: e.message }; }
    GM_setValue('fclmDet_res', res);
  });

  // ===========================================================================
  // ENVIO AO HC OVERVIEW (auditoria do Tree; o HC não altera status com isso)
  // ===========================================================================
  function enviarHC() {
    return new Promise((resolve, reject) => {
      if (!state) return reject(new Error('Atualize a presença antes de enviar.'));
      const body = {
        fc: cfg.hcFc, warehouse: cfg.wh, janela: state.wTxt.replace(/<[^>]+>/g, ''),
        pessoas: state.people.map((p) => ({
          fclm_id: p.id, nome: p.name, login: p.login || '', gestor: p.mgr, setor: p.sec, processo: p.proc, funcao: p.fn,
          uph: p.units > 0 && p.hrs > 0 ? Math.round(p.uph * 10) / 10 : null, horas: Math.round(p.hrs * 100) / 100,
        })),
      };
      GM_xmlhttpRequest({
        method: 'POST', url: cfg.hcUrl.replace(/\/+$/, '') + '/api/fclm/presenca', data: JSON.stringify(body),
        // Chave opcional: o HC só a exige se FCLM_EXIGE_CHAVE estiver ligado no servidor.
        headers: Object.assign({ 'Content-Type': 'application/json' }, cfg.hcKey ? { Authorization: 'Bearer ' + cfg.hcKey } : {}), timeout: 30000,
        onload: (r) => {
          let d = {}; try { d = JSON.parse(r.responseText); } catch (e) { /* resposta sem JSON */ }
          if (r.status >= 200 && r.status < 300) resolve(d.mensagem || 'Enviado ao HC.');
          else reject(new Error(d.erro || ('HC respondeu HTTP ' + r.status)));
        },
        onerror: () => reject(new Error('Sem conexão com o HC (' + cfg.hcUrl + ').')),
        ontimeout: () => reject(new Error('HC não respondeu em 30 s.')),
      });
    });
  }

  // ===========================================================================
  // VERIFICAÇÃO DO TURNO: o HC manda os logins do turno atual, o script
  // consulta cada um no Time Details e devolve quem teve atividade.
  // Usa a sessão do HC deste navegador (precisa estar logado no HC).
  // ===========================================================================
  // 1º tenta direto; se o HC disser "não logado" (cookie não foi junto), usa a
  // ponte pela aba do HC aberta e logada neste navegador.
  async function hcRequest(method, path, body) {
    const direto = await new Promise((resolve) => {
      GM_xmlhttpRequest({
        method, url: cfg.hcUrl.replace(/\/+$/, '') + path, data: body ? JSON.stringify(body) : undefined,
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, timeout: 30000,
        onload: (r) => { let d = {}; try { d = JSON.parse(r.responseText); } catch (e) { /* sem JSON */ } resolve({ status: r.status, data: d }); },
        onerror: () => resolve({ status: 0, data: { erro: 'Sem conexão com o HC (' + cfg.hcUrl + ').' } }),
        ontimeout: () => resolve({ status: 0, data: { erro: 'HC não respondeu em 30 s.' } }),
      });
    });
    const r = (direto.status === 401 || direto.status === 0) ? await hcViaAba(method, path, body) : direto;
    if (r.status >= 200 && r.status < 300) return r.data;
    if (r.status === 401) throw new Error('O HC não reconheceu o login. Deixe uma aba do HC Overview aberta e logada e recarregue essa aba (F5) depois de atualizar o script.');
    throw new Error((r.data && r.data.erro) || ('HC respondeu HTTP ' + r.status));
  }
  function hcViaAba(method, path, body) {
    return new Promise((resolve) => {
      const id = Date.now() + '-' + Math.random().toString(36).slice(2);
      let fim = false;
      const listener = GM_addValueChangeListener('fclmPonte_res', (_k, _old, res) => {
        if (fim || !res || res.id !== id) return;
        fim = true; clearTimeout(t);
        if (typeof GM_removeValueChangeListener === 'function') GM_removeValueChangeListener(listener);
        resolve(res);
      });
      const t = setTimeout(() => {
        if (fim) return; fim = true;
        if (typeof GM_removeValueChangeListener === 'function') GM_removeValueChangeListener(listener);
        resolve({ status: 401, data: {} });
      }, 25000);
      GM_setValue('fclmPonte_req', { id, method, path, body: body || null, ts: Date.now() });
    });
  }
  let verif = null; // último resultado da verificação (mostrado no painel)
  async function verificarTurno() {
    if (busy) return; busy = true;
    try {
      hcMsg = 'Pedindo ao HC a lista do turno…'; mostrarStatus();
      const q = `/api/fclm/turno-atual?fc=${encodeURIComponent(cfg.hcFc)}${cfg.hcTurno ? '&turno=' + encodeURIComponent(cfg.hcTurno) : ''}`;
      const lista = await hcRequest('GET', q);
      const colabs = lista.colaboradores || [];
      // Fora do AA/PIT: consultados só para casar o ID do FCLM com o login (não contam falta).
      const mapear = (lista.mapear || []).map((c) => Object.assign({}, c, { mapeamento: true }));
      const todos = colabs.concat(mapear);
      const range = lastHoursRange(14);
      const res = await pool(todos, async (c) => {
        const td = await loadSegments(c.login, range);
        const fs = td.segs.filter((x) => x.type === 'function');
        const ck = td.segs.filter((x) => x.type === 'clock');
        const last = fs[fs.length - 1];
        const lastClock = ck[ck.length - 1];
        return {
          hc_id: c.hc_id, login: c.login, fclm_id: td.empId || '', empIds: td.empIds || [], mapeamento: !!c.mapeamento, presente: fs.length > 0 || ck.length > 0,
          no_relogio: !!(lastClock && /on-clock/.test(lastClock.cls)),
          setor: last ? (SEC_BY_NAME[last.proc] || 'Indireto / Suporte') : '', processo: last ? last.proc : '', funcao: last ? last.fn : '', ultimo_fim: last ? last.end : '',
        };
      }, (d, n) => { hcMsg = `Verificando ${lista.turno} no FCLM… ${d}/${n} logins`; mostrarStatus(); });
      const resultados = res.map((r, i) => (r && r.error) ? { hc_id: todos[i].hc_id, login: todos[i].login, mapeamento: !!todos[i].mapeamento, presente: false, erro: r.error } : r);
      // ID que aparece na página de vários logins não é da pessoa (é de quem está
      // logado no FCLM): ignora e fica com o próximo ID da página; repetido = vazio.
      const paginas = {};
      resultados.forEach((r) => (r.empIds || []).forEach((x) => { paginas[x] = (paginas[x] || 0) + 1; }));
      resultados.forEach((r) => { r.fclm_id = (r.empIds || []).find((x) => paginas[x] === 1) || ''; delete r.empIds; });
      // Regra do HC: de outro turno no FC só é HE/VTE se bipou hoje. Conta os
      // bipes do dia (Activity Details) só desses - quem tem função lançada e é
      // de outro turno. Sem ID do FCLM confiável não consulta (não pesa).
      const turnoDe = {}; todos.forEach((c) => { turnoDe[c.hc_id] = (c.turno || '').toUpperCase(); });
      const candidatos = resultados.filter((r) => r.mapeamento && r.presente && !r.erro && r.processo && r.fclm_id
        && turnoDe[r.hc_id] && turnoDe[r.hc_id] !== String(lista.turno || '').toUpperCase());
      if (candidatos.length) {
        await pool(candidatos, async (r) => {
          const evs = await loadEvents(r.fclm_id);
          r.bipes_hoje = evs.length;
        }, (d, n) => { hcMsg = `Contando os bipes de hoje de quem é de outro turno… ${d}/${n}`; mostrarStatus(); }, 2);
      }
      const ok = await hcRequest('POST', '/api/fclm/verificacao', { fc: cfg.hcFc, turno: lista.turno, resultados });
      // O painel só mostra os AA/PIT; os de mapeamento serviram para casar o ID.
      verif = { turno: lista.turno, fonte: lista.turno_fonte, colabs, resultados: resultados.filter((r) => !r.mapeamento), semLogin: lista.sem_login || 0, at: new Date(),
        ids: resultados.filter((r) => r.fclm_id).length, total: resultados.length };
      hcMsg = `<span class="ok">HC: ${esc(ok.mensagem)}</span>`;
      renderVerif();
    } catch (e) { hcMsg = `<span class="bad">Verificação: ${esc(e.message)}</span>`; }
    finally { busy = false; mostrarStatus(); }
  }
  // ===========================================================================
  // TURNOS PASSADOS (attendance retroativo): para cada dia e turno que
  // trabalhou pela escala, lê o Time On Task da janela do turno (1 consulta) e
  // confirma pelo login (Time Details) só quem não apareceu. O HC aplica as
  // regras (sem batida e sem processo = falta) e grava no controle de HC diário.
  // ===========================================================================
  const TURNOS_HC = ['BLUE DAY', 'BLUE NIGHT', 'RED DAY', 'RED NIGHT'];
  const dataLocal = (s) => { const m = String(s).match(/(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)/); return m ? new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]) : null; };
  const ymd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  // O CSV do Time On Task não diz a unidade: num turno de 12 h, horas ficam
  // abaixo de ~13, minutos abaixo de ~800 e segundos acima disso.
  function fatorHoras(linhas) {
    const max = Math.max(0, ...linhas.map((p) => p.total || 0));
    return max > 1000 ? 1 / 3600 : max > 24 ? 1 / 60 : 1;
  }
  async function attendanceRetroativo() {
    if (busy) return;
    const hoje = new Date();
    const de = prompt('Turnos passados: data INICIAL (AAAA-MM-DD)', ymd(new Date(hoje.getTime() - 7 * 86400000)));
    if (!de) return;
    const ate = prompt('Data FINAL (AAAA-MM-DD)', ymd(new Date(hoje.getTime() - 86400000)));
    if (!ate) return;
    const forcar = confirm('Regravar também os turnos que o HC já gravou no fechamento?\n\nOK = regravar tudo · Cancelar = só os que faltam');
    const dias = [];
    for (let d = new Date(de + 'T12:00:00'); d <= new Date(ate + 'T12:00:00'); d = new Date(d.getTime() + 86400000)) dias.push(ymd(d));
    if (!dias.length) { hcMsg = '<span class="bad">Período inválido.</span>'; mostrarStatus(); return; }
    busy = true;
    const feitos = []; let pulados = 0;
    try {
      for (const dia of dias) {
        for (const turno of TURNOS_HC) {
          const rotulo = `${turno} ${dia.slice(8)}/${dia.slice(5, 7)}`;
          hcMsg = `Turnos passados: ${rotulo} · pedindo a lista ao HC…`; mostrarStatus();
          const lista = await hcRequest('GET', `/api/fclm/attendance-retroativo/lista?fc=${encodeURIComponent(cfg.hcFc)}&turno=${encodeURIComponent(turno)}&data=${dia}`);
          if (lista.folga) continue;
          if (lista.ja_gravado && /^(automatico|manual)$/.test(lista.ja_gravado) && !forcar) { pulados++; continue; }
          const w = { start: dataLocal(lista.inicio), end: dataLocal(lista.fim) };
          hcMsg = `Turnos passados: ${rotulo} · lendo o Time On Task ${fHM(w.start)}–${fHM(w.end)}…`; mostrarStatus();
          const pres = await loadPresent(w);
          const k = fatorHoras(pres);
          const tot = pres.map((p) => ({ fclm_id: p.id, nome: p.name, login: p.login || '', horas_tot: Math.round(p.tot * k * 100) / 100, horas_total: Math.round(p.total * k * 100) / 100 }));
          const base = { fc: cfg.hcFc, turno, data: dia, tot };
          const { pendentes } = await hcRequest('POST', '/api/fclm/attendance-retroativo', base);
          const range = { start: isoLocal(w.start), end: isoLocal(w.end) };
          const res = await pool(pendentes || [], async (c) => {
            const td = await loadSegments(c.login, range);
            return { hc_id: c.hc_id, login: c.login, presente: td.segs.some((x) => x.type === 'function' || x.type === 'clock') };
          }, (d, n) => { hcMsg = `Turnos passados: ${rotulo} · confirmando pelo login quem não apareceu… ${d}/${n}`; mostrarStatus(); });
          const verificacao = res.map((r, i) => (r && r.error) ? { hc_id: pendentes[i].hc_id, login: pendentes[i].login, presente: false, erro: r.error } : r);
          const ok = await hcRequest('POST', '/api/fclm/attendance-retroativo', Object.assign({}, base, { verificacao, gravar: true, forcar }));
          feitos.push(ok.mensagem);
        }
      }
      hcMsg = `<span class="ok">Turnos passados gravados: ${feitos.length}${pulados ? ` · ${pulados} já gravado(s) no fechamento, mantido(s)` : ''}</span>`
        + (feitos.length ? `<br>${feitos.map(esc).join('<br>')}` : '');
    } catch (e) {
      hcMsg = `<span class="bad">Turnos passados: ${esc(e.message)}</span>${feitos.length ? `<br>Já gravados: ${feitos.map(esc).join('<br>')}` : ''}`;
    } finally { busy = false; mostrarStatus(); }
  }
  function renderVerif() {
    if (!verif) return;
    const byId = {}; verif.colabs.forEach((c) => { byId[c.hc_id] = c; });
    const faltas = verif.resultados.filter((r) => !r.presente && !r.erro);
    const erros = verif.resultados.filter((r) => r.erro);
    // Sem sessão no HC a lista vem só com login (sem nome/área).
    const linha = (r) => { const c = byId[r.hc_id] || {}; return `<div class="p"><span class="n" title="${esc(c.area || '')}">${c.nome ? esc(c.nome) + ' · ' : ''}${esc(r.login)}</span><span class="r">${esc(c.area || '')}</span></div>`; };
    let h = `<div class="col" id="fps-verif"><h3 style="background:#0b6b3a"><span>Verificação ${esc(verif.turno)} (${fHM(verif.at)})</span><span>${verif.resultados.length - faltas.length - erros.length}/${verif.resultados.length}</span></h3>`;
    h += `<div class="proc" style="font-weight:400">Turno: ${esc(verif.fonte)}. Sem atividade no FCLM nas últimas 14 h = possível falta (ou login diferente no FCLM). ID do FCLM achado em ${verif.ids} de ${verif.total} login(s) consultados.</div>`;
    h += `<div class="proc"><span>Sem atividade no FCLM</span><span>${faltas.length}</span></div>` + faltas.map(linha).join('');
    if (erros.length) h += `<div class="proc"><span>Erro na consulta (não conta como falta)</span><span>${erros.length}</span></div>` + erros.map(linha).join('');
    const semLogin = Array.isArray(verif.semLogin) ? verif.semLogin : [];
    const qtdSemLogin = Array.isArray(verif.semLogin) ? verif.semLogin.length : (Number(verif.semLogin) || 0);
    if (qtdSemLogin) h += `<div class="proc"><span>Sem login no HC (não verificados)</span><span>${qtdSemLogin}</span></div>${semLogin.length ? `<div class="proc" style="font-weight:400">${semLogin.map(esc).join('<br>')}</div>` : ''}`;
    h += '</div>';
    const old = P.querySelector('#fps-verif'); if (old) old.remove();
    $('#fps-cols').insertAdjacentHTML('afterbegin', h);
  }

  // ===========================================================================
  // UI
  // ===========================================================================
  const CSS = `
  #fps-btn{position:fixed;right:18px;bottom:70px;z-index:2147483646;background:#0b6b3a;color:#fff;border:0;border-radius:22px;padding:10px 16px;font:600 13px Arial;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.35)}
  #fps{position:fixed;inset:0;z-index:2147483647;background:#f4f6f8;color:#111;font:13px Arial,Helvetica,sans-serif;display:none;flex-direction:column}
  #fps header{background:#232f3e;color:#fff;padding:10px 14px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  #fps header b{font-size:17px;margin-right:8px}
  #fps header input,#fps header select{font:12px Arial;padding:3px 5px}
  #fps header button{font:600 12px Arial;padding:5px 11px;cursor:pointer;border-radius:5px;border:1px solid #888}
  #fps .hc{display:inline-flex;gap:6px;align-items:center;padding-left:8px;border-left:1px solid #556}
  #fps .st{padding:5px 14px;font-size:12px;color:#444;background:#fff;border-bottom:1px solid #ddd}
  #fps .body{flex:1;overflow:auto;padding:12px 14px;display:flex;gap:12px}
  #fps .cols{flex:1;display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:12px;align-content:start}
  #fps .col{background:#fff;border:1px solid #d5d9d9;border-radius:9px;overflow:hidden}
  #fps .col h3{margin:0;padding:8px 10px;color:#fff;font-size:14px;display:flex;justify-content:space-between}
  #fps .proc{padding:5px 10px;background:#f7f7f7;border-top:1px solid #eee;font-weight:700;font-size:12px;display:flex;justify-content:space-between}
  #fps .p{padding:4px 10px;border-top:1px solid #f0f0f0;cursor:pointer;display:flex;justify-content:space-between;gap:6px}
  #fps .p:hover{background:#eef4fb}
  #fps .p.sel{background:#dbe9fb}
  #fps .p .n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  #fps .p .r{color:#555;white-space:nowrap;font-size:12px}
  #fps .det{width:440px;max-width:44vw;background:#fff;border:1px solid #d5d9d9;border-radius:9px;padding:12px;overflow:auto;display:none}
  #fps .det h4{margin:0 0 6px;font-size:15px}
  #fps .det table{border-collapse:collapse;width:100%;margin:6px 0 10px;font-size:12px}
  #fps .det td,#fps .det th{border:1px solid #e3e6e6;padding:3px 5px;text-align:left}
  #fps .det th{background:#f0f2f2}
  #fps .kv{display:grid;grid-template-columns:150px 1fr;gap:3px 8px;font-size:12px;margin:6px 0}
  #fps .kv div:nth-child(odd){color:#555}
  #fps .tag{display:inline-block;padding:1px 6px;border-radius:9px;color:#fff;font-size:11px}
  #fps .ok{color:#067d62;font-weight:700}#fps .warn{color:#b7791f;font-weight:700}#fps .bad{color:#c40000;font-weight:700}
  `;
  const st = document.createElement('style'); st.textContent = CSS; document.head.appendChild(st);
  const btn = document.createElement('button'); btn.id = 'fps-btn'; btn.textContent = '👥 Presença por setor'; document.body.appendChild(btn);
  const P = document.createElement('div'); P.id = 'fps';
  P.innerHTML = `<header><b>👥 Presença ao vivo por setor</b>
    FC <input id="fps-wh" size="6">
    Presente = tempo pago nos últimos <select id="fps-pres"><option>15</option><option>30</option><option>45</option><option>60</option></select> min
    Rate da pessoa: últimos <select id="fps-rate"><option>30</option><option>60</option><option>120</option></select> min
    Refresh <select id="fps-ref"><option value="0">off</option><option value="2">2 min</option><option value="5">5 min</option><option value="10">10 min</option></select>
    Busca <input id="fps-q" size="16" placeholder="nome / ID / gestor">
    <button id="fps-go">Atualizar</button>
    <span class="hc">HC <select id="fps-hcfc">${HC_FCS.map((f) => `<option>${f}</option>`).join('')}</select>
      <label title="Envia ao HC a cada atualização"><input type="checkbox" id="fps-hcauto"> auto</label>
      <button id="fps-hcsend">Enviar ao HC</button><button id="fps-hckey">Chave HC</button>
      Turno <select id="fps-hcturno"><option value="">auto</option><option>BLUE DAY</option><option>BLUE NIGHT</option><option>RED DAY</option><option>RED NIGHT</option></select>
      <button id="fps-verif-btn" title="O HC manda os logins do turno e o script consulta cada um no FCLM">Verificar turno (HC)</button>
      <button id="fps-retro-btn" title="Recalcula o attendance de turnos passados no FCLM e grava no controle de HC diário">Turnos passados (HC)</button></span>
    <button id="fps-x">✕ Fechar</button></header>
    <div class="st" id="fps-st">Clique em Atualizar.</div>
    <div class="body"><div class="cols" id="fps-cols"></div><div class="det" id="fps-det"></div></div>`;
  document.body.appendChild(P);
  const $ = (s) => P.querySelector(s);
  $('#fps-wh').value = cfg.wh; $('#fps-pres').value = String(cfg.presMin); $('#fps-rate').value = String(cfg.rateMin); $('#fps-ref').value = String(cfg.refreshMin);
  $('#fps-hcfc').value = cfg.hcFc; $('#fps-hcauto').checked = !!cfg.hcAuto; $('#fps-hcturno').value = cfg.hcTurno || '';

  let state = null, busy = false, timer = null, selId = null, hcMsg = '';
  btn.onclick = () => { P.style.display = 'flex'; if (!state) refresh(); };
  $('#fps-x').onclick = () => { P.style.display = 'none'; };
  $('#fps-go').onclick = () => { readCfg(); refresh(); };
  $('#fps-q').oninput = render;
  $('#fps-verif-btn').onclick = () => { readCfg(); P.style.display = 'flex'; verificarTurno(); };
  $('#fps-retro-btn').onclick = () => { readCfg(); P.style.display = 'flex'; attendanceRetroativo(); };
  ['#fps-wh', '#fps-pres', '#fps-rate', '#fps-ref', '#fps-hcfc', '#fps-hcauto', '#fps-hcturno'].forEach((s) => { $(s).onchange = () => { readCfg(); schedule(); }; });
  // Trocar o FC do FCLM leva junto o FC do HC: senao o retrato do GIG2 ia para a base do CNF2.
  $('#fps-wh').onchange = () => {
    const w = ($('#fps-wh').value || '').trim().toUpperCase();
    if (HC_FCS.includes(w)) $('#fps-hcfc').value = w;
    readCfg(); schedule(); refresh();
  };
  $('#fps-hckey').onclick = () => {
    const k = prompt('Chave OPCIONAL da aplicação "fclm-presenca" (só precisa se o HC estiver exigindo chave). Deixe vazio para apagar:', '');
    if (k === null) return;
    cfg.hcKey = k.trim(); saveCfg();
    hcMsg = cfg.hcKey ? 'Chave do HC salva.' : 'Chave do HC apagada.'; mostrarStatus();
  };
  $('#fps-hcsend').onclick = () => enviarComStatus();
  if (/[#&]presenca/i.test(location.hash)) { P.style.display = 'flex'; refresh(); }

  function readCfg() {
    cfg.wh = ($('#fps-wh').value || 'CNF2').trim().toUpperCase(); cfg.presMin = +$('#fps-pres').value; cfg.rateMin = +$('#fps-rate').value; cfg.refreshMin = +$('#fps-ref').value;
    cfg.hcFc = fcHcDe(cfg.wh) || $('#fps-hcfc').value; $('#fps-hcfc').value = cfg.hcFc; cfg.hcAuto = $('#fps-hcauto').checked; cfg.hcTurno = $('#fps-hcturno').value; saveCfg();
  }
  function schedule() { if (timer) clearInterval(timer); if (cfg.refreshMin > 0) timer = setInterval(() => { if (P.style.display === 'flex') refresh(); }, cfg.refreshMin * 60000); }
  const setSt = (h) => { $('#fps-st').innerHTML = h; };
  let stBase = '';
  function mostrarStatus() { setSt(stBase + (hcMsg ? ` · ${hcMsg}` : '')); }
  async function enviarComStatus() {
    hcMsg = `Enviando ao HC (${esc(cfg.hcFc)})…`; mostrarStatus();
    try { hcMsg = `<span class="ok">HC: ${esc(await enviarHC())}</span>`; }
    catch (e) { hcMsg = `<span class="bad">HC: ${esc(e.message)}</span>`; }
    mostrarStatus();
  }

  async function refresh() {
    if (busy) return; busy = true;
    const w = win(cfg.presMin);
    const wTxt = `${esc(cfg.wh)} · janela ${fHM(w.start)}–${fHM(w.end)} (+15 min, fecha em blocos de 15 min)`;
    try {
      setSt(`Lendo quem está presente… ${wTxt}`);
      const present = await loadPresent(w);
      const { all, errs } = await loadAlloc(w, (d, n) => setSt(`Lendo onde cada um está logado… ${d}/${n} processos · ${wTxt}`));
      // por pessoa: funcao com mais horas na janela = onde esta logado agora
      const byId = {};
      all.forEach((a) => { (byId[a.id] = byId[a.id] || []).push(a); });
      const people = present.map((p) => {
        const L = (byId[p.id] || []).sort((x, y) => y.hrs - x.hrs);
        const top = L[0];
        return Object.assign({}, p, { sec: top ? top.sec : 'Sem lançamento', proc: top ? top.proc : '(sem função lançada na janela)', fn: top ? top.fn : '', hrs: top ? top.hrs : 0, uph: top ? top.uph : 0, units: top ? top.units : 0, others: L.slice(1) });
      });
      // quem ficou sem funcao na janela: le o Time Details e usa o ULTIMO segmento de funcao do dia
      const sem = people.filter((p) => p.sec === 'Sem lançamento');
      if (sem.length) {
        await pool(sem, async (p) => {
          const td = await loadSegments(p.id);
          const fs = td.segs.filter((x) => x.type === 'function');
          const last = fs[fs.length - 1];
          if (last) { p.sec = SEC_BY_NAME[last.proc] || 'Indireto / Suporte'; p.proc = last.proc; p.fn = last.fn; p.viaTD = last.end; }
        }, (d, n) => setSt(`Buscando o último processo de quem não tem função na janela… ${d}/${n} · ${wTxt}`), 2);
      }
      state = { people, errs, at: new Date(), wTxt };
      stBase = `<b>${f0(people.length)}</b> presentes · atualizado ${fHM(state.at)} · ${wTxt} · coluna = função com mais horas na janela (“últ. seg.” = último segmento do Time Details) · clique na pessoa para o último processo${errs.length ? ` · <span class="bad">${errs.length} processo(s) com erro</span>` : ''}`;
      mostrarStatus();
      render();
      if (selId) showDetail(selId);
      if (cfg.hcAuto) enviarComStatus();
    } catch (e) { setSt(`<span class="bad">Erro: ${esc(e.message)}</span> · ${wTxt}`); }
    finally { busy = false; }
    verificacaoAutomatica();
  }
  // Com o envio automatico ligado, roda o "Verificar turno" (login a login) a
  // cada VERIF_AUTO_MIN: falta so' vale no HC se for confirmada pelo login - o
  // nome do retrato as vezes nao casa e a pessoa esta processando.
  const VERIF_AUTO_MIN = 30;
  function verificacaoAutomatica() {
    if (!cfg.hcAuto || busy) return;
    const ultima = Number(GM_getValue('fclmVerifAutoUltima', 0)) || 0;
    if (Date.now() - ultima < VERIF_AUTO_MIN * 60000) return;
    GM_setValue('fclmVerifAutoUltima', Date.now());
    verificarTurno();
  }

  function render() {
    if (!state) return;
    const q = ($('#fps-q').value || '').trim().toLowerCase();
    const list = state.people.filter((p) => !q || `${p.id} ${p.name} ${p.mgr}`.toLowerCase().includes(q));
    const order = [...SETORES, 'Sem lançamento'];
    let h = '';
    order.forEach((sec) => {
      const ps = list.filter((p) => p.sec === sec); if (!ps.length) return;
      const byProc = {}; ps.forEach((p) => { const k = p.proc + (p.fn ? ' ♦ ' + p.fn : ''); (byProc[k] = byProc[k] || []).push(p); });
      h += `<div class="col"><h3 style="background:${COR[sec]}"><span>${esc(sec)}</span><span>${ps.length}</span></h3>`;
      Object.entries(byProc).sort((a, b) => b[1].length - a[1].length).forEach(([proc, arr]) => {
        h += `<div class="proc"><span>${esc(proc)}</span><span>${arr.length}</span></div>`;
        arr.sort((a, b) => a.name.localeCompare(b.name)).forEach((p) => {
          h += `<div class="p${p.id === selId ? ' sel' : ''}" data-id="${esc(p.id)}"><span class="n" title="${esc(p.mgr)}">${esc(p.name)}</span><span class="r">${p.viaTD ? 'últ. seg. ' + esc(String(p.viaTD).replace(/^\d\d\/\d\d-/, '').slice(0, 5)) : (p.hrs > 0 && p.units > 0 ? f1(p.uph) + ' UPH' : '')}</span></div>`;
        });
      });
      h += '</div>';
    });
    if (state.errs.length) h += `<div class="col"><h3 style="background:#c40000"><span>Erros</span><span>${state.errs.length}</span></h3><div class="proc" style="font-weight:400">${state.errs.map(esc).join('<br>')}</div></div>`;
    $('#fps-cols').innerHTML = h || '<div>Ninguém presente na janela.</div>';
    P.querySelectorAll('.p').forEach((el) => { el.onclick = () => { selId = el.dataset.id; render(); showDetail(selId); }; });
    renderVerif();
  }

  async function showDetail(id) {
    const p = state && state.people.find((x) => x.id === id); if (!p) return;
    const box = $('#fps-det'); box.style.display = 'block';
    box.innerHTML = `<h4>${esc(p.name)}</h4><div style="color:#555">${esc(p.id)} · ${esc(p.mgr)}</div><div style="margin-top:8px">Carregando Time Details e Activity Details…</div>`;
    try {
      const [td, ev] = await Promise.all([loadSegments(id), loadEvents(id)]);
      const fsegs = td.segs.filter((s) => s.type === 'function');
      const lastF = fsegs[fsegs.length - 1];
      const clock = td.segs.filter((s) => s.type === 'clock');
      const lastClock = clock[clock.length - 1];
      const onClock = lastClock && /on-clock/.test(lastClock.cls);
      // rate do momento: eventos EACH (Size != Total, Unit Type EACH) nos ultimos N minutos
      const now = new Date(); const lim = new Date(now.getTime() - cfg.rateMin * 60000);
      const evs = ev.map((e) => Object.assign(e, { _t: evTime(e['Event Date/Time']) })).filter((e) => e._t).sort((a, b) => a._t - b._t);
      const last = evs[evs.length - 1];
      const recent = evs.filter((e) => e._t >= lim && /^each$/i.test(e['Unit Type'] || ''));
      const byJA = {}; recent.forEach((e) => { byJA[e['Job Action']] = (byJA[e['Job Action']] || 0) + num(e['Qty']); });
      const mainJA = Object.entries(byJA).sort((a, b) => b[1] - a[1])[0];
      const firstRecent = recent.length ? recent[0]._t : null;
      const spanH = firstRecent ? Math.max((now - firstRecent) / 3600000, 1 / 60) : 0;
      const minSince = last ? Math.round((now - last._t) / 60000) : null;
      const idle = minSince == null ? '' : minSince <= 5 ? 'ok' : minSince <= 15 ? 'warn' : 'bad';
      const r = dayRange();
      const tdLink = `${BASE}/employee/timeDetails?employeeId=${encodeURIComponent(id)}&warehouseId=${cfg.wh}&startTime=${encodeURIComponent(r.start)}&endTime=${encodeURIComponent(r.end)}`;
      const adLink = `${BASE}/employee/activityDetails?employeeId=${encodeURIComponent(id)}&warehouseId=${cfg.wh}&startTime=${encodeURIComponent(r.start)}&endTime=${encodeURIComponent(r.end)}&reportFormat=HTML`;
      let h = `<h4>${esc(p.name)}</h4><div style="color:#555">${esc(p.id)} · ${esc(p.mgr)}</div>
      <div style="margin:6px 0"><span class="tag" style="background:${COR[p.sec]}">${esc(p.sec)}</span> ${onClock ? '<span class="ok">no relógio</span>' : '<span class="bad">fora do relógio</span>'}</div>
      <div class="kv">
        <div>Último processo (Time Details)</div><div><b>${esc(lastF ? lastF.proc : '—')}</b>${lastF && lastF.fn ? ' ♦ ' + esc(lastF.fn) : ''}</div>
        <div>Desde / até</div><div>${esc(lastF ? lastF.start + ' → ' + lastF.end : '')} ${lastF ? (lastF.direct ? '(direto)' : '(indireto)') : ''}</div>
        <div>Logado na janela de presença</div><div>${esc(p.proc)}${p.fn ? ' ♦ ' + esc(p.fn) : ''} · ${f1(p.hrs * 60)} min</div>
        <div>Rate na janela (Function Rollup)</div><div>${p.hrs > 0 && p.units > 0 ? `<b>${f1(p.uph)} UPH</b> (${f0(p.units)} un em ${f1(p.hrs * 60)} min)` : '—'}</div>
        <div>Rate últimos ${cfg.rateMin} min (bipes)</div><div>${mainJA ? `<b>${f1(mainJA[1] / spanH)} un/h</b> · ${esc(mainJA[0])} (${f0(mainJA[1])} un)` : 'sem bipes EACH no período'}</div>
        <div>Último bipe</div><div>${last ? `<span class="${idle}">${esc(last['Event Date/Time'])} · há ${minSince} min</span>` : '<span class="bad">nenhum bipe hoje</span>'}</div>
        <div>Ação / unidade</div><div>${last ? `${esc(last['Job Action'])} · ${esc(last['Unit Type'])} ${esc(last['Size'])} · qtd ${esc(last['Qty'])}` : ''}</div>
        <div>Item / ferramenta</div><div>${last ? `${esc(last['FCSKU/ASIN'])} · ${esc(last['Client ID'] || last['Tool'])} · ${esc(last['Unit Class'])}` : ''}</div>
        <div>Time on Task hoje</div><div>${esc(td.tot)}</div>
      </div>
      <div><a href="${tdLink}" target="_blank">Abrir Time Details</a> · <a href="${adLink}" target="_blank">Abrir Activity Details</a></div>`;
      h += '<h4 style="margin-top:10px">Últimas funções de hoje</h4><table><tr><th>Processo ♦ Função</th><th>Início</th><th>Fim</th><th>Dur.</th></tr>';
      fsegs.slice(-8).reverse().forEach((s) => { h += `<tr><td>${esc(s.proc)}${s.fn ? ' ♦ ' + esc(s.fn) : ''}</td><td>${esc(s.start)}</td><td>${esc(s.end)}</td><td>${esc(s.dur)}</td></tr>`; });
      h += '</table><h4>Últimos bipes</h4><table><tr><th>Hora</th><th>Ação</th><th>Unid.</th><th>Qtd</th><th>Item</th></tr>';
      evs.slice(-10).reverse().forEach((e) => { h += `<tr><td>${esc((e['Event Date/Time'] || '').replace(/^\d{4}\/\d\d\/\d\d /, '').replace(/ GMT.*$/, ''))}</td><td>${esc(e['Job Action'])}</td><td>${esc(e['Unit Type'])} ${esc(e['Size'])}</td><td>${esc(e['Qty'])}</td><td>${esc(e['FCSKU/ASIN'])}</td></tr>`; });
      h += '</table>';
      if (p.others && p.others.length) h += `<div style="color:#555;font-size:12px">Também lançado na janela: ${p.others.map((o) => `${esc(o.proc)} ♦ ${esc(o.fn)} (${f1(o.hrs * 60)} min)`).join('; ')}</div>`;
      box.innerHTML = h;
    } catch (e) { box.innerHTML += `<div class="bad">Erro: ${esc(e.message)}</div>`; }
  }
  schedule();
})();
