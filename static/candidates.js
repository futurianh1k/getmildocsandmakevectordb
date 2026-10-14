// 평가 탭의 후보 검토: 로컬 모델이 만든 질문·답 후보를 근거 원문과 대조해 고쳐 승인하거나 버린다. 정답은 사람이 확인한다.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const KIND = {text: '본문', table: '표', figure: '도표', out_of_scope: '범위 밖', not_in_sources: '자료에 없음',
                false_premise: '틀린 전제', opinion: '의견 요청'};
  let timer = null;

  async function api(path, method = 'GET', body) {
    const response = await fetch(path, body === undefined ? {method} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
    return data;
  }
  const say = (text, error) => { el('candidateMessage').textContent = text; el('candidateMessage').className = error ? 'hint error' : 'hint'; };

  function evidence(c) {
    if (!c.sources.length) return n('p', '근거 없음 — 이 질문에는 "제공된 자료에서 확인할 수 없습니다"라고 답해야 통과합니다.', 'hint');
    const s = c.sources[0];
    const box = n('details', null, 'candidateEvidence');
    box.open = true;
    box.append(n('summary', `근거: ${s.title} ${s.edition || ''} · p.${s.page_start} · ${KIND[s.content_type] || s.content_type}`), n('div', s.text, 'srcText'));
    return box;
  }

  function row(c) {
    const item = n('div', null, 'jobRow candidate');
    const expect = c.expect === 'refuse' ? '답하지 않아야 함' : '답해야 함';
    item.append(n('p', `${KIND[c.kind] || c.kind} · ${expect} · 만든 곳 ${c.generator}`, 'hint'));
    // 1차 검토(사람이 확정하기 전의 권장). 확정은 아래 승인·버리기 단추나 '1차 검토대로 처리'로 한다.
    if (c.suggestion) item.append(n('p', `1차 검토: ${c.suggestion === 'approve' ? '승인 권장' : '버림 권장'} — ${c.suggestion_note}`,
                                    `candidateSuggestion ${c.suggestion}`));
    const q = n('input'); q.value = c.question; q.maxLength = 500;
    const a = n('textarea'); a.value = c.answer; a.rows = c.expect === 'refuse' ? 1 : 3; a.maxLength = 20000;
    const note = n('input'); note.maxLength = 2000; note.placeholder = '버리는 이유나 메모 (선택)';
    if (c.suggestion === 'reject') note.value = c.suggestion_note;
    const ql = n('label', '질문'), al = n('label', '정답 (근거와 대조해 고친 뒤 승인)'), nl = n('label', '메모');
    ql.append(q); al.append(a); nl.append(note);
    const ok = n('button', '승인'), no = n('button', '버리기', 'secondary'), actions = n('div', null, 'actions');
    const act = async (action) => {
      ok.disabled = no.disabled = true;
      try {
        await api(`/api/eval/candidates/${c.id}`, 'PUT', {action, question: q.value.trim(), answer: a.value.trim(), note: note.value.trim()});
        item.remove();
        say(action === 'approve' ? '승인했습니다. 평가셋에 들어갔습니다.' : '버렸습니다.');
        await counts();
        if (window.reloadEvalCases) window.reloadEvalCases();
      } catch (e) { say(e.message, true); ok.disabled = no.disabled = false; }
    };
    ok.onclick = () => act('approve');
    no.onclick = () => act('reject');
    actions.append(ok, no);
    item.append(ql, evidence(c), al, nl, actions);
    return item;
  }

  function progress(g) {
    if (g.running) return `후보를 만드는 중… ${g.done}/${g.total}`;
    if (g.error) return `후보 만들기 실패: ${g.error}`;
    if (g.report) return `만든 후보 ${g.report.made}개 · 근거와 맞지 않아 버린 것 ${g.report.skipped}개 · 답하지 말아야 할 질문 ${g.report.refusals}개 추가`;
    return '';
  }

  async function counts() {
    const data = await api('/api/eval/candidates?status=pending');
    const c = data.counts;
    el('candidateCounts').textContent = `검토 대기 ${c.pending}개 · 승인 ${c.approved}개 · 버림 ${c.rejected}개`;
    el('candidateProgress').textContent = progress(data.generation);
    el('generateCandidates').disabled = data.generation.running;
    return data;
  }

  // 1차 검토 권장을 사람이 확인한 뒤 한 번에 처리한다. 처리한 사람은 지금 로그인한 관리자로 남는다.
  async function applySuggestions(items) {
    const todo = items.filter(c => c.suggestion);
    const approve = todo.filter(c => c.suggestion === 'approve').length;
    if (!todo.length || !window.confirm(`1차 검토대로 처리할까요? 승인 ${approve}개 · 버림 ${todo.length - approve}개. 각 후보의 질문·정답·이유를 확인했을 때만 누르세요.`)) return;
    let done = 0;
    for (const c of todo) {
      try {
        await api(`/api/eval/candidates/${c.id}`, 'PUT', {action: c.suggestion, question: c.question, answer: c.answer,
                                                         note: c.suggestion === 'reject' ? c.suggestion_note : `1차 검토: ${c.suggestion_note}`});
        done += 1;
      } catch (e) { say(`${c.question.slice(0, 30)}: ${e.message}`, true); }
    }
    say(`1차 검토대로 ${done}개를 처리했습니다.`);
    if (window.reloadEvalCases) window.reloadEvalCases();
    await load();
  }

  async function load() {
    try {
      const data = await counts();
      const suggested = data.items.filter(c => c.suggestion).length;
      el('applySuggestions').hidden = !suggested;
      el('applySuggestions').textContent = `1차 검토대로 처리 (${suggested}개)`;
      el('applySuggestions').onclick = () => applySuggestions(data.items);
      el('candidateList').replaceChildren(...data.items.slice(0, 20).map(row));
      if (data.items.length > 20) el('candidateList').append(n('p', `나머지 ${data.items.length - 20}개는 이것을 검토한 뒤 보입니다.`, 'hint'));
      clearTimeout(timer);
      if (data.generation.running) timer = setTimeout(load, 3000);
    } catch (e) { say(e.message, true); }
  }

  el('generateCandidates').onclick = async () => {
    el('generateCandidates').disabled = true;
    try { await api('/api/eval/candidates/generate', 'POST', {n: Number(el('candidateCount').value) || 60, refusals: true}); say(''); }
    catch (e) { say(e.message, true); }
    await load();
  };
  document.querySelector('[data-tab="eval"]').addEventListener('click', load);
  if (!el('tab-eval').hidden) load();
})();
