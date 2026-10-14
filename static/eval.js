// 평가 탭: 평가셋(기준 답이 있는 질문 모음), 지금 설정으로 다시 실행, 기준 답과 새 답 비교. 사용자 글은 textContent 로 넣는다.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const time = value => value ? new Date(value).toLocaleString('ko-KR', {timeZone: 'Asia/Seoul', hour12: false}) : '';
  const pct = value => value == null ? '-' : `${Math.round(value * 100)}%`;
  const RUN_STATE = {running: '진행 중', complete: '완료', failed: '실패', interrupted: '서버 재시작으로 중단'};
  const STATUS = {answered: '답변함', not_found: '자료 없음', error: '실패'};
  const KIND = {history: '대화 기록', text: '본문', table: '표', figure: '도표', out_of_scope: '범위 밖', not_in_sources: '자료에 없음',
                false_premise: '틀린 전제', opinion: '의견 요청'};
  let openRun = null, timer = null;

  async function api(path, method = 'GET', body) {
    const response = await fetch(path, body === undefined ? {method} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
    return data;
  }
  const button = (text, fn, cls = 'secondary') => {
    const b = n('button', text, cls);
    b.onclick = async () => { b.disabled = true; try { await fn(); } catch (e) { el('evalMessage').textContent = e.message; } finally { b.disabled = false; } };
    return b;
  };

  async function loadCases() {
    const cases = await api('/api/eval/cases');
    el('evalCaseCount').textContent = cases.length ? `평가 항목 ${cases.length}개` : '평가셋이 비어 있습니다. 대화 기록 탭에서 기록을 열어 "평가셋에 추가"를 누르세요.';
    el('startEvalRun').disabled = !cases.length;
    el('evalCases').replaceChildren(...cases.map(c => {
      const row = n('div', null, 'jobRow');
      row.append(n('b', c.question), n('p', `기준 답: ${c.reference_answer.replace(/\s+/g, ' ').slice(0, 140)}${c.reference_answer.length > 140 ? '…' : ''}`, 'hint'),
                 n('p', [KIND[c.kind] || c.kind, c.expect === 'refuse' ? '답하지 않아야 함' : '', c.year ? `${c.year}년판 지정` : '',
                         c.style === 'brief' ? '간결' : '보고서', `기준 근거 ${c.reference_sources.length}곳`, `추가 ${time(c.created_at)}`,
                         c.approved_by && `승인 ${c.approved_by}`].filter(Boolean).join(' · '), 'hint'),
                 button('평가셋에서 빼기', async () => { if (window.confirm('이 항목을 평가셋에서 뺄까요? 지난 실행 결과는 남습니다.')) { await api(`/api/eval/cases/${c.id}`, 'DELETE'); await loadCases(); } }));
      return row;
    }));
  }

  window.reloadEvalCases = () => loadCases().catch(() => {});   // 후보를 승인하면 목록을 다시 그린다(candidates.js)

  function summaryText(run) {
    const s = run.summary || {};
    if (run.status === 'running') return `진행 중 — ${run.done ?? 0}번째 항목까지 마침`;
    if (!s.total) return RUN_STATE[run.status] || run.status;
    return `${s.total}개 중 확인 필요 ${s.check}개 · 답변함 ${s.answered} · 자료 없음 ${s.not_found} · 실패 ${s.error}` +
      ` · 기준 수치 재현 ${pct(s.number_recall)} · 기준 근거 재검색 ${pct(s.source_recall)} · 평균 ${s.average_seconds ?? '-'}초` +
      (s.refuse_total ? ` · 답하지 않아야 할 질문 ${s.refuse_total}개 중 ${s.refused}개 거부` : '');
  }

  async function loadRuns() {
    const runs = await api('/api/eval/runs');
    el('evalRuns').replaceChildren(...runs.map(r => {
      const row = n('div', null, 'jobRow' + (r.id === openRun ? ' open' : ''));
      const rt = r.runtime || {};
      row.append(n('b', `${r.name} · ${RUN_STATE[r.status] || r.status}`), n('p', summaryText(r), 'hint'),
                 n('p', [time(r.created_at), rt.chat_model && `답변 ${rt.chat_model}`, rt.embedding_model && `임베딩 ${rt.embedding_model}`,
                         rt.reranker && `리랭커 ${rt.reranker}`, rt.database && `DB ${rt.database.split('/').pop()}`].filter(Boolean).join(' · '), 'hint'),
                 button('결과 보기', () => showRun(r.id)));
      if (r.status !== 'running') row.append(button('삭제', async () => {
        if (!window.confirm('이 실행 결과를 지울까요?')) return;
        await api(`/api/eval/runs/${r.id}`, 'DELETE');
        if (openRun === r.id) { openRun = null; el('evalRunDetail').hidden = true; }
        await loadRuns();
      }));
      return row;
    }));
    if (!runs.length) el('evalRuns').append(n('p', '아직 실행 기록이 없습니다.', 'hint'));
    return runs;
  }

  function resultRow(r) {
    const item = n('details', null, 'evalResult');
    const head = n('summary');
    head.append(n('span', r.verdict === 'check' ? '확인 필요' : '기준과 같음', `badge ${r.verdict === 'check' ? 'error' : 'answered'}`), n('b', r.question));
    const facts = [STATUS[r.status] || r.status, `기준 수치 재현 ${pct(r.number_recall)}`, `기준 근거 재검색 ${pct(r.source_recall)}`,
                   r.seconds != null ? `${r.seconds}초` : '', (r.missing_numbers || []).length ? `새 답에 없는 기준 수치: ${r.missing_numbers.join(', ')}` : '',
                   (r.unverified || []).length ? `근거에서 찾지 못한 수치: ${r.unverified.join(', ')}` : '', r.truncated ? '길이 상한에서 끊김' : ''].filter(Boolean);
    head.append(n('p', facts.join(' · '), 'hint'));
    const grid = n('div', null, 'ocrComparison');
    const left = n('div'), right = n('div'), ref = n('div', null, 'answer'), now = n('div', null, 'answer');
    window.renderMarkdown(ref, r.reference_answer);
    if (r.answer) window.renderMarkdown(now, r.answer); else now.textContent = r.error || '답변이 없습니다.';
    const pages = list => (list || []).map(s => `${s.title} p.${s.page_start}`).join(' / ') || '없음';
    left.append(n('h3', '기준 답'), ref, n('p', `기준 근거: ${pages(r.reference_sources)}`, 'hint'));
    right.append(n('h3', '이번 답'), now, n('p', `인용한 근거: ${pages((r.sources || []).filter(s => (r.cited || []).includes(s.n)))}`, 'hint'));
    grid.append(left, right);
    item.append(head, grid);
    return item;
  }

  async function showRun(id) {
    const run = await api(`/api/eval/runs/${id}`);
    openRun = id;
    const box = el('evalRunDetail');
    box.hidden = false;
    const checks = run.results.filter(r => r.verdict === 'check'), fine = run.results.filter(r => r.verdict !== 'check');
    box.replaceChildren(n('h2', `실행 결과 — ${run.name}`), n('p', summaryText(run), 'hint'),
      n('p', '기준 답의 수치가 이번 답에도 있는지, 기준 답이 인용한 문서·쪽이 다시 검색됐는지를 글자로 견준 값입니다. 이번 답이 옳은지는 펼쳐서 직접 확인하세요.', 'hint'),
      ...checks.map(resultRow), ...fine.map(resultRow));
    clearTimeout(timer);
    if (run.status === 'running') timer = setTimeout(() => refresh().then(() => showRun(id)).catch(() => {}), 2000);
    return run;
  }

  async function refresh() {
    el('evalMessage').textContent = '';
    try { await Promise.all([loadCases(), loadRuns()]); } catch (e) { el('evalMessage').textContent = `불러오지 못했습니다: ${e.message}`; }
  }

  el('startEvalRun').onclick = async () => {
    el('startEvalRun').disabled = true;
    try {
      const started = await api('/api/eval/runs', 'POST', {name: el('evalRunName').value.trim()});
      el('evalRunName').value = '';
      await refresh();
      await showRun(started.id);
    } catch (e) { el('evalMessage').textContent = e.message; }
    finally { el('startEvalRun').disabled = false; }
  };
  el('refreshEval').onclick = refresh;
  document.querySelector('[data-tab="eval"]').addEventListener('click', refresh);
  if (!el('tab-eval').hidden) refresh();
})();
