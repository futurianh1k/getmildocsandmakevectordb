// 대화 기록 탭: 저장된 질문·답변 목록, 검색, 상세(답변·근거·실행 조건), 삭제. 사용자 글은 textContent 로 넣는다.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const PAGE = 30;
  const STATUS = {answered: '답변함', not_found: '자료 없음', error: '실패'};
  const TYPE_KO = {text: '본문', table: '표', figure: '도표'};
  const time = value => new Date(value).toLocaleString('ko-KR', {timeZone: 'Asia/Seoul', hour12: false});
  let offset = 0, total = 0, openId = null;

  async function api(path, method = 'GET') {
    const response = await fetch(path, {method});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
    return data;
  }

  function flags(t) {
    const out = [];
    if (t.n_unverified) out.push(`확인 안 된 수치 ${t.n_unverified}`);
    if (t.n_weak) out.push(`약한 인용 ${t.n_weak}`);
    if (t.truncated) out.push('길이 상한에서 끊김');
    if ((t.uncited || []).length) out.push(`근거 번호 없는 문장 ${t.uncited.length}`);
    if ((t.speculative || []).length) out.push(`짐작 표현 ${t.speculative.length}`);
    if (t.context_trimmed && t.context_trimmed.dropped) out.push(`문맥에 맞추려고 근거 ${t.context_trimmed.dropped}개 뺌`);
    if (t.refusal === 'low_relevance') out.push('관련 근거가 없어 답하지 않음');
    if (t.refusal === 'uncited') out.push('근거 번호 없는 답이라 보류함');
    if (t.rating === 1) out.push('검수: 좋은 답');
    if (t.rating === -1) out.push(t.corrected || t.corrected_answer ? '검수: 아쉬운 답(고친 답 있음)' : '검수: 아쉬운 답');
    // 질문한 사람의 평가는 관리자 검수와 따로 남는다. 검수 전이면 이것을 보고 고칠 답을 고른다.
    if (t.user_rating === 1) out.push('질문자: 좋은 답');
    if (t.user_rating === -1) out.push('질문자: 아쉬운 답');
    return out;
  }

  async function loadStats() {
    try {
      const s = await api('/api/history/stats');
      if (!s.total) { el('historyStats').textContent = s.recording ? '아직 기록이 없습니다. 질의응답 탭에서 질문하면 여기에 쌓입니다.' : '기록이 꺼져 있습니다(CHAT_HISTORY=off).'; return; }
      const by = s.by_status;
      el('historyStats').textContent = `전체 ${s.total.toLocaleString()}건 (답변함 ${by.answered || 0} · 자료 없음 ${by.not_found || 0} · 실패 ${by.error || 0})` +
        ` · 대화 묶음 ${s.sessions}개 · 평균 ${s.average_seconds ?? '-'}초` +
        ` · 확인 안 된 수치가 있는 답 ${s.with_unverified_numbers}건 · 끊긴 답 ${s.truncated}건` +
        ` · 좋은 답 ${s.rated_up} · 아쉬운 답 ${s.rated_down} · 고친 답 ${s.corrected}` +
        ` (질문자 평가 좋음 ${s.user_rated_up ?? 0} · 아쉬움 ${s.user_rated_down ?? 0})` + (s.recording ? '' : ' · 지금은 기록이 꺼져 있습니다');
    } catch (e) { el('historyStats').textContent = `통계를 불러오지 못했습니다: ${e.message}`; }
  }

  async function loadList() {
    const params = new URLSearchParams({limit: PAGE, offset, q: el('historySearch').value.trim(), status: el('historyStatus').value,
                                        rating: el('historyRating').value});
    try {
      const page = await api(`/api/history?${params}`);
      total = page.total;
      el('historyList').replaceChildren(...page.items.map(t => {
        const row = n('button', null, 'turnRow' + (t.id === openId ? ' open' : ''));
        row.type = 'button';
        row.append(n('b', t.question), n('span', STATUS[t.status] || t.status, `badge ${t.status}`));
        const facts = [time(t.created_at), t.username, (t.model || '').split('/').pop(), t.seconds != null ? `${t.seconds}초` : '',
                       t.n_sources ? `근거 ${t.n_sources}개 중 ${t.n_cited}개 인용` : '', ...flags(t)].filter(Boolean);
        row.append(n('p', facts.join(' · '), 'hint'));
        row.onclick = () => openTurn(t.id);
        return row;
      }));
      if (!page.items.length) el('historyList').append(n('p', total ? '이 쪽에는 기록이 없습니다.' : '조건에 맞는 기록이 없습니다.', 'hint'));
      el('historyPage').textContent = total ? `${offset + 1}–${Math.min(offset + PAGE, total)} / ${total.toLocaleString()}건` : '';
      el('historyPrev').disabled = offset === 0;
      el('historyNext').disabled = offset + PAGE >= total;
    } catch (e) { el('historyList').replaceChildren(n('p', `기록을 불러오지 못했습니다: ${e.message}`, 'hint error')); }
  }

  async function openTurn(id) {
    const box = el('historyDetail');
    try {
      const t = await api(`/api/history/${id}`);
      openId = id;
      box.hidden = false;
      const head = n('div', null, 'sectionHead');
      const remove = n('button', '이 기록 삭제', 'secondary');
      remove.onclick = async () => {
        if (!window.confirm('이 기록을 삭제할까요? 되돌릴 수 없습니다.')) return;
        try { await api(`/api/history/${id}`, 'DELETE'); openId = null; box.hidden = true; await refresh(); }
        catch (e) { remove.after(n('p', e.message, 'error')); }
      };
      head.append(n('h2', '기록 상세'), remove);
      const r = t.runtime || {};
      const facts = [time(t.created_at), t.username && `질문한 계정 ${t.username}`, STATUS[t.status] || t.status, t.style === 'brief' ? '간결' : '보고서', t.year ? `${t.year}년판 지정` : '',
                     r.chat_model && `답변 ${r.chat_model}`, r.embedding_model && `임베딩 ${r.embedding_model}`, r.reranker && `리랭커 ${r.reranker}`,
                     r.database && `DB ${r.database.split('/').pop()}`, t.timing && `검색 ${t.timing.search}초 · 생성 ${t.timing.generate}초`,
                     t.session_id && `묶음 ${t.session_id.slice(0, 8)}`].filter(Boolean);
      const answer = n('div', null, 'answer');
      if (t.answer) window.renderMarkdown(answer, t.answer); else answer.textContent = t.error || '답변이 없습니다.';
      box.replaceChildren(head, n('p', t.question, 'turnQuestion'), n('p', facts.join(' · '), 'hint'), answer);
      const notes = [...flags(t), ...(t.unverified || []).length ? [`근거에서 찾지 못한 수치: ${t.unverified.join(', ')}`] : []];
      if (notes.length) box.append(n('div', `확인 필요 — ${notes.join(' · ')}`, 'verifyWarn'));
      if (t.user_note) box.append(n('p', `질문자 의견: ${t.user_note}`, 'hint'));
      if (t.withheld) {   // 근거 번호가 없어 사용자에게 보이지 않은 모델의 원래 답(검토용)
        const held = n('details', null, 'withheld');
        held.append(n('summary', '보류한 원래 답 보기'), n('pre', t.withheld));
        box.append(held);
      }
      box.append(window.feedbackWidget(t, saved => { Object.assign(t, saved); loadStats(); loadList(); }));
      // 평가셋: 이 질문과 답(고친 답이 있으면 그것)을 기준으로 두고, 설정을 바꾼 뒤 다시 물어 비교한다.
      const promote = n('button', t.eval_case_id ? '평가셋의 기준 답을 지금 것으로 갱신' : '평가셋에 추가', 'secondary');
      const promoted = n('span', t.eval_case_id ? '평가셋에 들어 있습니다.' : '', 'hint');
      promote.onclick = async () => {
        promote.disabled = true;
        try {
          const r = await fetch('/api/eval/cases', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({turn_id: id})});
          const data = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${r.status}`);
          promote.textContent = '평가셋의 기준 답을 지금 것으로 갱신';
          promoted.textContent = '평가셋에 넣었습니다. 평가 탭에서 다시 실행할 수 있습니다.';
        } catch (e) { promoted.textContent = e.message; }
        finally { promote.disabled = false; }
      };
      const evalRow = n('div', null, 'actions');
      evalRow.append(promote, promoted);
      box.append(evalRow);
      if ((t.sources || []).length) {
        const list = n('ol', null, 'sources turnSources');
        for (const s of t.sources) {
          const li = n('li', null, (t.cited || []).includes(s.n) ? 'cited' : '');
          const pages = s.page_end && s.page_end !== s.page_start ? `${s.page_start}-${s.page_end}` : s.page_start;
          const title = n('div', null, 'srcHead');
          title.append(n('span', s.n, 'srcNum'), n('span', TYPE_KO[s.content_type] || s.content_type, `badge ${s.content_type}`),
                       n('span', `${s.title} ${s.edition || ''} · p.${pages}`, 'srcTitle'));
          li.append(title, n('div', s.text, 'srcText'));
          list.append(li);
        }
        box.append(n('h3', '그때 쓴 근거 자료'), list);
      }
      box.scrollIntoView({behavior: 'smooth', block: 'start'});
      await loadList();
    } catch (e) { box.hidden = false; box.replaceChildren(n('p', `기록을 열지 못했습니다: ${e.message}`, 'hint error')); }
  }

  async function refresh() { await Promise.all([loadStats(), loadList()]); }
  let typing = null;
  el('historySearch').oninput = () => { clearTimeout(typing); typing = setTimeout(() => { offset = 0; loadList(); }, 300); };
  el('historyStatus').onchange = () => { offset = 0; loadList(); };
  el('historyRating').onchange = () => { offset = 0; loadList(); };
  el('historyPrev').onclick = () => { offset = Math.max(0, offset - PAGE); loadList(); };
  el('historyNext').onclick = () => { offset += PAGE; loadList(); };
  el('refreshHistory').onclick = refresh;
  document.querySelector('[data-tab="history"]').addEventListener('click', refresh);
  if (!el('tab-history').hidden) refresh();   // ?tab=history 로 바로 연 경우
})();
