// 내 기록 탭(계정으로 로그인한 사람): 내가 한 질문과 받은 답, 근거, 내 평가. 관리자의 검수 내용은 보이지 않는다.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const PAGE = 30;
  const STATUS = {answered: '답변함', not_found: '자료 없음', error: '실패'};
  const MINE = {1: '좋은 답으로 평가함', '-1': '아쉬운 답으로 평가함'};
  const TYPE_KO = {text: '본문', table: '표', figure: '도표'};
  const time = value => new Date(value).toLocaleString('ko-KR', {timeZone: 'Asia/Seoul', hour12: false});
  let offset = 0, total = 0, openId = null;

  async function api(path) {
    const response = await fetch(path);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
    return data;
  }

  async function loadList() {
    try {
      const q = encodeURIComponent(el('mineSearch').value.trim());
      const data = await api(`/api/my/history?limit=${PAGE}&offset=${offset}&q=${q}`);
      total = data.total;
      el('mineList').replaceChildren(...(data.items.length ? data.items.map(t => {
        const row = n('button', null, 'turnRow' + (t.id === openId ? ' open' : ''));
        row.type = 'button';
        row.append(n('b', t.question), n('span', STATUS[t.status] || t.status, `badge ${t.status}`));
        row.append(n('p', [time(t.created_at), MINE[t.user_rating]].filter(Boolean).join(' · '), 'hint'));
        row.onclick = () => openTurn(t.id);
        return row;
      }) : [n('p', q ? '찾는 말이 들어 있는 질문이 없습니다.' : '아직 질문한 기록이 없습니다. 질의응답 탭에서 질문하면 여기에 쌓입니다.', 'hint')]));
      el('minePage').textContent = total ? `${offset + 1}–${Math.min(offset + PAGE, total)} / ${total}건` : '';
      el('minePrev').disabled = offset === 0;
      el('mineNext').disabled = offset + PAGE >= total;
    } catch (e) { el('mineList').replaceChildren(n('p', `기록을 불러오지 못했습니다: ${e.message}`, 'hint error')); }
  }

  function sources(t) {
    const list = n('ol', null, 'sources turnSources');
    for (const s of t.sources || []) {
      const li = n('li', null, (t.cited || []).includes(s.n) ? 'cited' : '');
      const pages = s.page_end && s.page_end !== s.page_start ? `${s.page_start}-${s.page_end}` : s.page_start;
      const title = n('div', null, 'srcHead');
      title.append(n('span', s.n, 'srcNum'), n('span', TYPE_KO[s.content_type] || s.content_type, `badge ${s.content_type}`),
                   n('span', `${s.title} ${s.edition || ''} · p.${pages}`, 'srcTitle'));
      li.append(title, n('div', s.text, 'srcText'));
      list.append(li);
    }
    return list;
  }

  async function openTurn(id) {
    const box = el('mineDetail');
    try {
      const t = await api(`/api/my/history/${encodeURIComponent(id)}`);
      openId = id;
      box.hidden = false;
      const answer = n('div', null, 'answer');
      if (t.answer) window.renderMarkdown(answer, t.answer); else answer.textContent = '답변이 없습니다.';
      const facts = [time(t.created_at), STATUS[t.status] || t.status, t.style === 'brief' ? '간결' : '보고서', t.year ? `${t.year}년판 지정` : ''].filter(Boolean);
      box.replaceChildren(n('h2', '내 질문'), n('p', t.question, 'turnQuestion'), n('p', facts.join(' · '), 'hint'), answer);
      // 평가 위젯은 내 평가(user_rating·user_note)를 보여 주고 바꾼다. 서버도 일반 유저의 평가는 질문자 평가 칸에만 쓴다.
      box.append(window.feedbackWidget({id: t.id, answer: t.answer, rating: t.user_rating, feedback_note: t.user_note}, () => loadList()));
      if ((t.sources || []).length) box.append(n('h3', '근거 자료'), sources(t));
      box.scrollIntoView({behavior: 'smooth', block: 'start'});
      await loadList();
    } catch (e) { box.hidden = false; box.replaceChildren(n('p', `기록을 열지 못했습니다: ${e.message}`, 'hint error')); }
  }

  let typing = null;
  el('mineSearch').oninput = () => { clearTimeout(typing); typing = setTimeout(() => { offset = 0; loadList(); }, 300); };
  el('minePrev').onclick = () => { offset = Math.max(0, offset - PAGE); loadList(); };
  el('mineNext').onclick = () => { offset += PAGE; loadList(); };
  document.querySelector('[data-tab="mine"]').addEventListener('click', () => { offset = 0; loadList(); });
  if (!el('tab-mine').hidden) loadList();
})();
