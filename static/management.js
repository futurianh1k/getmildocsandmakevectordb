// Persisted operation, crawl and vector index history. All user text uses textContent.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const time = value => !value ? '미기록' : !/(Z|[+-]\d{2}:\d{2})$/i.test(value) ? `${value.replace('T', ' ')} (시간대 미기록)` : new Date(value).toLocaleString('ko-KR', {timeZone: 'Asia/Seoul', hour12: false});
  const num = value => value == null ? '미보고' : Number(value).toLocaleString('ko-KR', {maximumFractionDigits: 2});
  const kind = {download: '모델 다운로드', index: 'VectorDB 생성', ocr: 'OCR', test: '연결 검사', settings: '모델 설정 변경', activate: 'DB 사용 버전 변경'};
  const state = {queued: '대기', running: '진행 중', complete: '완료', ready: '준비 완료', building: '생성 중', failed: '실패', cancelled: '중지', interrupted: '서버 재시작으로 중단', invalid: '메타데이터 불일치', missing: '색인 파일 없음', RUNNING: '진행 중', QUEUED: '대기', COMPLETED: '완료', FAILED: '실패', STOPPED: '중지', INTERRUPTED: '서버 재시작으로 중단', IMPORTED: '이전 기록 (완료 상태 미기록)'};
  let tasks = [], crawls = [], datasets = [], vectors = [], taskId = null, vectorId = null, selectedCrawl = null;
  async function api(path, body, method = 'POST') {
    const response = await fetch(path, body === undefined ? {} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : (data.detail || []).map(x => x.msg).join(' · ') || `HTTP ${response.status}`);
    return data;
  }
  function button(text, fn) { const b = n('button', text, 'secondary'); b.onclick = async () => { b.disabled = true; try { await fn(); } catch (e) { b.after(n('p', e.message, 'error')); } finally { b.disabled = false; } }; return b; }
  function link(text, url) { const a = n('a', text); a.href = url; return a; }
  function editor(container, record, path, after) {
    const form = n('form', null, 'historyEditor'); const name = n('input'), notes = n('textarea'); name.value = record.name || ''; name.maxLength = 200; notes.value = record.notes || ''; notes.maxLength = 4000; notes.rows = 3;
    const a = n('label', '기록 이름'), b = n('label', '메모'); a.append(name); b.append(notes);
    const save = n('button', '이름·메모 저장'), message = n('span'); save.type = 'submit'; form.append(a, b, save, message);
    form.onsubmit = async event => { event.preventDefault(); save.disabled = true; try { await api(path, {name: name.value, notes: notes.value}, 'PATCH'); message.textContent = '저장했습니다.'; await after(); } catch (e) { message.textContent = e.message; } finally { save.disabled = false; } };
    container.append(form);
  }
  function details(container, title, record) {
    container.hidden = false; container.replaceChildren(n('h3', title));
    const dl = n('dl', null, 'recordFacts');
    for (const [key, value] of record) { dl.append(n('dt', key), n('dd', value ?? '미기록')); }
    container.append(dl);
  }
  function matches(record, text) { return JSON.stringify(record).toLowerCase().includes(text.toLowerCase()); }
  function renderTasks() {
    const filtered = tasks.filter(j => (!el('taskKind').value || j.kind === el('taskKind').value) && (!el('taskStatus').value || j.status === el('taskStatus').value) && matches(j, el('taskSearch').value));
    el('modelJobs').replaceChildren(...filtered.map(j => {
      const row = n('div', null, 'jobRow'); row.append(n('b', `${j.name || kind[j.kind] || j.kind} · ${state[j.status] || j.status}`),
        n('p', `시작 ${time(j.started_at || j.created_at)} · 종료 ${time(j.finished_at)} · ${num(j.resources?.wall_seconds)}초`, 'hint'),
        n('p', `모델 ${j.model_id} · ${j.inputs?.document || j.document || j.inputs?.dataset?.name || ''}`, 'hint'), n('p', j.error || j.progress, j.error ? 'hint error' : 'hint'));
      row.append(button('상세·메모', () => openTask(j.id)));
      if (j.kind === 'ocr') row.append(button('원문·OCR 비교', () => window.showOCRJob(j.id)));
      if (['queued', 'running'].includes(j.status) && j.cancellable) row.append(button('중지 요청', async () => { await api(`/api/models/jobs/${j.id}/stop`, {}); await window.refreshModelJobs(); }));
      if (j.total_bytes) { const p = n('progress'); p.max = j.total_bytes; p.value = j.completed_bytes || 0; p.setAttribute('aria-label', '모델 다운로드 진행'); row.append(p); }
      return row;
    }));
    if (!filtered.length) el('modelJobs').append(n('p', '조건에 맞는 작업 기록이 없습니다.', 'hint'));
    el('ocrHistory').replaceChildren(...tasks.filter(j => j.kind === 'ocr').map(j => {
      const row = n('div', null, 'jobRow'); row.append(n('b', `${j.name || j.document || j.inputs?.document || 'OCR'} · ${state[j.status] || j.status}`),
        n('p', `${time(j.started_at || j.created_at)} · ${j.model_id} · ${num(j.resources?.wall_seconds)}초`, 'hint'), button('원문·결과 보기', () => window.showOCRJob(j.id))); return row;
    }));
    if (!el('ocrHistory').children.length) el('ocrHistory').append(n('p', 'OCR 실험 기록이 없습니다.', 'hint'));
  }
  async function openTask(id) {
    taskId = id; const j = await api(`/api/models/jobs/${id}`); const box = el('taskDetail');
    details(box, `${kind[j.kind] || j.kind} 상세`, [['작업 ID', j.id], ['등록', time(j.created_at)], ['시작', time(j.started_at)], ['종료', time(j.finished_at)], ['상태', state[j.status] || j.status], ['모델', j.model_id], ['소요 시간', `${num(j.resources?.wall_seconds)}초`], ['결과 폴더', j.output || j.database || j.inputs?.database], ['오류', j.error || '없음']]);
    const raw = n('details'); raw.append(n('summary', '입력·성능 상세'), n('pre', JSON.stringify({inputs: j.inputs, result: j.result, resources: j.resources, child_process: j.child_process, usage: j.api_usage || j.stats?.api_usage}, null, 2))); box.append(raw);
    box.append(n('h3', '작업 로그'), n('pre', (j.logs || []).map(x => `${time(x.time)} ${x.message}`).join('\n') || j.progress), link('작업 보고서 JSON 다운로드', `/api/models/jobs/${id}/report`));
    editor(box, j, `/api/models/jobs/${id}`, () => window.refreshModelJobs());
  }
  window.taskHistory = {render: data => { tasks = data; renderTasks(); }};
  for (const id of ['taskKind', 'taskStatus', 'taskSearch']) el(id).addEventListener('input', renderTasks);

  function renderCrawls() {
    el('crawlHistory').replaceChildren(...crawls.filter(j => (!el('crawlHistoryStatus').value || j.status === el('crawlHistoryStatus').value) && matches(j, el('crawlHistorySearch').value)).map(j => {
      const tr = n('tr'); const c = j.config; const description = `${j.name || c.category} · ${c.year_start ? `${c.year_start}~${c.year_end}년` : '전체 기간'}`;
      tr.append(n('td', time(j.started_at || j.created_at)), n('td', description), n('td', state[j.status] || j.status), n('td', `${num(j.progress.processed || 0)} / ${num(j.progress.attachments || 0)}`));
      const actions = n('td'); actions.append(button('기록 보기', () => openCrawl(j.job_id))); tr.append(actions); return tr;
    }));
  }
  async function refreshCrawls() { crawls = await api('/api/jobs'); renderCrawls(); }
  async function openCrawl(id) {
    selectedCrawl = id; const j = await api(`/api/jobs/${id}`); const box = el('crawlHistoryDetail');
    details(box, '수집 기록 상세', [['작업 ID', id], ['시작', time(j.started_at || j.created_at)], ['종료', time(j.finished_at)], ['상태', state[j.status] || j.status], ['출력 폴더', j.job_dir], ['메타데이터 모델', j.config.use_llm ? j.config.llm_model : '미사용'], ['오류', j.error || '없음']]);
    const actions = n('div', null, 'actions'); actions.append(button('결과·로그 보기', () => window.selectCrawlJob(j)), button('설정 불러오기', () => { window.loadCrawlConfig(j.config); el('start_url').scrollIntoView({behavior: 'smooth'}); }), link('수집 기록 JSON', `/api/jobs/${id}/artifact/job_status.json`));
    box.append(actions); editor(box, j, `/api/jobs/${id}`, refreshCrawls);
    const p = n('details'); p.append(n('summary', '수집 설정·처리 건수'), n('pre', JSON.stringify({config: j.config, progress: j.progress}, null, 2))); box.append(p);
  }
  for (const id of ['crawlHistorySearch', 'crawlHistoryStatus']) el(id).addEventListener('input', renderCrawls);
  el('refreshCrawlHistory').onclick = refreshCrawls;
  window.refreshCrawlHistory = refreshCrawls;

  function renderVectorModels(view) {
    if (!view) return;
    const select = el('vectorModel'), selected = select.value;
    if (document.activeElement === select) return;
    select.replaceChildren(...view.entries.filter(e => e.roles.includes('embedding') && (view.settings.mode !== 'api' || e.provider === 'api') && (view.settings.mode !== 'local' || e.provider !== 'api')).map(e => {
      const option = new Option(`${e.provider} · ${e.model} · ${e.ready ? '준비됨' : '미준비'}`, e.id); option.disabled = !e.ready || e.fits_hardware === false; return option;
    }));
    select.value = [...select.options].some(o => o.value === selected) ? selected : view.effective.embedding?.id || '';
  }
  function datasetInfo() {
    const d = datasets.find(d => d.id === el('vectorDataset').value);
    el('vectorDatasetInfo').textContent = d ? `${num(d.documents)}개 문서 · ${num(d.chunks)}개 청크 · 데이터셋 버전 ${d.version} · SHA256 ${d.sha256}` : '등록된 데이터셋 chunks.jsonl이 없습니다.';
    el('createVector').disabled = !d;
  }
  function renderVectors() {
    el('vectorVersions').replaceChildren(...vectors.filter(v => matches(v, el('vectorSearch').value)).map(v => {
      const row = n('div', null, 'jobRow'); row.append(n('b', `${v.name} · ${state[v.status] || v.status}${v.in_use ? ' · 검색에 사용 중' : v.active ? ' · 해당 모델의 선택 버전' : ''}`),
        n('p', `${v.embedding.model} · ${v.dataset.name} · 데이터 ${v.dataset.version || v.dataset.sha256?.slice(0, 12) || '미확인'}`, 'hint'),
        n('p', `${time(v.created_at)} · ${num(v.points)}개 청크 · ${num(v.dimension)}차원 · DB 버전 ${v.version}`, 'hint'), button('상세·메모', () => openVector(v.id)));
      if (v.status === 'ready') row.append(button('이 버전 사용', async () => {
        const current = window.modelControlView?.effective.embedding;
        if (current?.model !== v.embedding.model || current?.endpoint !== v.embedding.endpoint) throw new Error('장비·모델 탭에서 이 DB와 동일한 임베딩 모델·서버를 먼저 적용하세요.');
        await api(`/api/vector/versions/${v.id}/activate`, {}); el('vectorMessage').textContent = `${v.name}을 검색에 사용합니다.`; await refreshVectors(); await window.refreshModels(); window.reloadRagStatus?.();
      })); return row;
    }));
    if (!el('vectorVersions').children.length) el('vectorVersions').append(n('p', '조건에 맞는 VectorDB 버전이 없습니다.', 'hint'));
  }
  async function openVector(id) {
    vectorId = id; const v = vectors.find(v => v.id === id); const box = el('vectorDetail');
    details(box, 'VectorDB 버전 상세', [['DB 버전', v.version], ['이름', v.name], ['생성 시작', time(v.created_at)], ['종료', time(v.finished_at)], ['모델', v.embedding.model], ['서버', v.embedding.endpoint], ['모델 리비전', v.model_revision || '이전 기록 또는 공급자 미보고'], ['차원', v.dimension], ['데이터셋', v.dataset.name], ['데이터셋 경로', v.dataset.path], ['고정 스냅샷', v.dataset.snapshot_path], ['데이터셋 SHA256', v.dataset.sha256], ['부모 DB 버전', v.parent_id], ['DB 경로', v.path]]);
    const p = n('details'); p.append(n('summary', '모델·데이터·성능 정보'), n('pre', JSON.stringify(v, null, 2))); box.append(p);
    if (v.job_id) box.append(button('생성 작업 보기', async () => { document.querySelector('[data-tab="models"]').click(); await openTask(v.job_id); }));
    editor(box, v, `/api/vector/versions/${id}`, refreshVectors);
  }
  async function refreshVectors() {
    try {
      [datasets, vectors] = await Promise.all([api('/api/vector/datasets'), api('/api/vector/versions')]);
      const old = el('vectorDataset').value; el('vectorDataset').replaceChildren(...datasets.map(d => new Option(`${d.name} · ${d.version} · ${num(d.chunks)} 청크`, d.id)));
      if (datasets.some(d => d.id === old)) el('vectorDataset').value = old;
      renderVectorModels(window.modelControlView); datasetInfo(); renderVectors();
    } catch (e) { el('vectorMessage').textContent = e.message; }
  }
  el('createVector').onclick = async () => {
    const d = datasets.find(d => d.id === el('vectorDataset').value); if (!d) return;
    el('createVector').disabled = true;
    try {
      const job = await api('/api/models/index', {model_id: el('vectorModel').value, dataset_id: d.id, dataset_sha256: d.sha256, name: el('vectorName').value, notes: el('vectorNotes').value});
      el('vectorMessage').textContent = `새 DB 버전 생성 시작 · 작업 ${job.id}`; await refreshVectors(); await window.refreshModelJobs();
    } catch (e) { el('vectorMessage').textContent = e.message; } finally { el('createVector').disabled = false; }
  };
  el('vectorDataset').onchange = datasetInfo; el('vectorSearch').oninput = renderVectors; el('refreshVector').onclick = refreshVectors;
  window.addEventListener('modelview', event => renderVectorModels(event.detail));
  document.querySelector('[data-tab="vector"]').addEventListener('click', refreshVectors);
  refreshCrawls().catch(e => { el('crawlHistory').append(n('tr', e.message)); }); refreshVectors();
  setInterval(() => { if (!document.hidden) { refreshCrawls().catch(console.error); if (!el('tab-vector').hidden) refreshVectors(); } }, 5000);
})();
