// Live host telemetry, durable role selection and OCR workbench.
(() => {
  const el = id => document.getElementById(id);
  const roles = {chat: 'LLM · 텍스트 답변', vision: 'VLM · 도표 이미지 답변', embedding: '문서·질문 임베딩', ocr: 'OCR · 스캔 문서 인식'};
  const statuses = {configured: 'API 설정됨', key_required: '서버 API 키 필요', downloaded: '다운로드 완료', download_required: '다운로드 필요', server_offline: '서버 미연결', installed: '설치됨', ready: '준비됨'};
  const providers = {api: 'API', ollama: 'Ollama', vllm: 'vLLM', paddle: 'Paddle GPU', transformers: '로컬 서버'};
  let view, dirty = false, initialized = false, fetching = false, offline = false, ocrJob = null, pdfs = [];
  const POLL_MS = 5000, POLL_TIMEOUT_MS = 20000;
  const number = n => n == null ? '미보고' : Number(n).toLocaleString('ko-KR', {maximumFractionDigits: 1});
  function node(tag, text, cls) { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; }
  function message(text, error = false) { el('modelMessage').textContent = text; el('modelMessage').className = error ? 'error' : 'okmsg'; }
  // fetch 가 던지는 TypeError("Failed to fetch")·TimeoutError 를 사용자가 읽을 수 있는 말로 바꾼다.
  function connectionError(e) {
    if (e.name === 'TimeoutError') return '서버 응답이 늦습니다';
    if (e instanceof TypeError) return '서버에 연결할 수 없습니다 (재시작 중이거나 꺼져 있음)';
    return e.message;
  }
  async function request(path, body, method = 'POST', timeoutMs) {
    const options = body === undefined ? {} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
    if (timeoutMs) options.signal = AbortSignal.timeout(timeoutMs);
    const response = await fetch(path, options).catch(e => { throw new Error(connectionError(e)); });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
    return data;
  }
  function renderHardware(host) {
    const gpu = host.gpu.devices;
    el('hardwareStrip').replaceChildren(node('span', `CPU ${number(host.cpu.utilization_percent)}%`), node('span', `RAM ${number(host.memory.used_gib)} / ${number(host.memory.total_gib)} GiB`), ...gpu.map(g => node('span', `GPU ${g.index} · ${number(g.utilization_percent)}% · VRAM ${number(g.memory_used_mib / 1024)} / ${number(g.memory_total_mib / 1024)} GiB`, 'gpuOnline')));
    if (!gpu.length) el('hardwareStrip').append(node('span', 'GPU 미감지 · AI는 API만 사용'));
    el('hostSummary').textContent = `${host.hostname} · ${host.cpu.name} · ${host.cpu.physical_cores ?? '-'}코어 / ${host.cpu.logical_cores}스레드`;
    const boxes = [['CPU 사용률', `${number(host.cpu.utilization_percent)}%`], ['메모리 사용', `${number(host.memory.used_gib)} / ${number(host.memory.total_gib)} GiB`], ['저장 공간 여유', `${number(host.disk.free_gib)} GiB`]];
    el('hostMetrics').replaceChildren(...boxes.map(([title, value]) => { const b = node('div', null, 'metricBox'); b.append(node('span', title), node('b', value)); return b; }));
    el('gpuCards').replaceChildren(...gpu.map(g => {
      const card = node('div', null, 'gpuCard'); card.append(node('h3', `GPU ${g.index} · ${g.name}`));
      for (const [title, value, max] of [['사용률', g.utilization_percent, 100], ['VRAM (MiB)', g.memory_used_mib, g.memory_total_mib]]) {
        const row = node('div', null, 'gpuMeasures'); row.append(node('span', title), node('span', `${number(value)} / ${number(max)}`));
        const bar = document.createElement('progress'); bar.max = max || 100; bar.value = value || 0; bar.setAttribute('aria-label', `GPU ${g.index} ${title}`); card.append(row, bar);
      }
      card.append(node('p', `온도 ${number(g.temperature_c)}°C · 전력 ${number(g.power_watts)} / ${number(g.power_limit_watts)} W · 드라이버 ${g.driver}`)); return card;
    }));
    el('hardwarePolicy').textContent = host.local_ai_allowed ? '로컬 AI 사용 가능 · 장비 상태는 5초마다 갱신합니다.' : host.gpu.message;
    el('executionMode').querySelector('[value="local"]').disabled = !host.local_ai_allowed;
  }
  function permitted(entry) {
    const mode = el('executionMode').value;
    if (mode === 'api' || !view.hardware.local_ai_allowed) return entry.provider === 'api';
    return mode !== 'local' || entry.provider !== 'api';
  }
  function renderRoles(choices = {}) {
    el('modelRoles').replaceChildren();
    for (const [role, label] of Object.entries(roles)) {
      const row = node('div', null, 'modelRole'); const field = node('label', label);
      const select = document.createElement('select'); select.id = `model-${role}`;
      for (const entry of view.entries.filter(e => e.roles.includes(role) && permitted(e))) {
        const option = new Option(`${providers[entry.provider]} · ${entry.label}${entry.server ? ` (${entry.server === 'existing' ? '기존 서버' : entry.server})` : ''} · ${statuses[entry.status] || entry.status}`, entry.id);
        const max = Math.max(0, ...view.hardware.gpu.devices.map(g => g.memory_total_mib || 0));
        option.disabled = entry.fits_hardware === false || (entry.provider !== 'api' && max < entry.min_gpu_mib);
        select.append(option);
      }
      if (Array.from(select.options).some(o => o.value === choices[role] && !o.disabled)) select.value = choices[role];
      const hint = node('span', '', 'hint');
      const buttons = node('div', null, 'actions');
      const prepare = node('button', '다운로드', 'secondary'); const test = node('button', '연결 검사', 'secondary');
      function selected() { return view.entries.find(e => e.id === select.value); }
      function update() {
        const entry = selected(); if (!entry) return;
        hint.textContent = `${providers[entry.provider]} · ${entry.model_details?.parameter_size || entry.quantization || ''} · ${entry.endpoint || '로컬 GPU'}`;
        prepare.disabled = entry.provider !== 'ollama' || Boolean(entry.downloaded);
        test.disabled = !entry.ready;
      }
      select.onchange = () => { dirty = true; update(); message('선택을 바꿨습니다. 변경 적용을 눌러 저장하세요.'); };
      prepare.onclick = async () => { prepare.disabled = true; try { const job = await request('/api/models/prepare', {model_id: select.value}); message(`다운로드 시작 · ${job.id.slice(0, 8)}`); await jobs(); } catch (e) { message(e.message, true); } finally { update(); } };
      test.onclick = async () => { test.disabled = true; message('모델 연결과 GPU 로딩 확인 중…'); try { const r = await request('/api/models/test', {model_id: select.value}); message(`${r.model} 확인 · ${r.dimension ? `${r.dimension}차원` : r.answer || r.message} · ${number(r.resources?.wall_seconds)}초`); await refresh(); } catch (e) { message(e.message, true); } finally { update(); } };
      field.append(select, hint); buttons.append(prepare, test); row.append(field, buttons); el('modelRoles').append(row); update();
    }
  }
  // 리랭커는 끌 수 있는 선택 항목이다. 실행 방식에 따라 고를 수 있는 위치(API/로컬)가 달라진다.
  function renderRerank(choice) {
    const select = el('modelRerank');
    const options = [new Option('사용 안 함', '')];
    for (const entry of view.entries.filter(e => e.roles.includes('rerank') && permitted(e))) {
      const option = new Option(`${entry.provider === 'api' ? 'API' : '로컬'} · ${entry.label} · ${statuses[entry.status] || entry.status}`, entry.id);
      option.disabled = entry.fits_hardware === false;
      options.push(option);
    }
    select.replaceChildren(...options);
    select.value = options.some(o => o.value === choice && !o.disabled) ? choice : '';
    updateRerankHint();
  }
  function updateRerankHint() {
    const entry = view.entries.find(e => e.id === el('modelRerank').value);
    el('testRerank').disabled = !entry?.ready;
    if (!entry) { el('rerankHint').textContent = '검색 결과를 벡터+키워드 점수 순서 그대로 씁니다.'; return; }
    el('rerankHint').textContent = entry.provider === 'api'
      ? `${entry.model} · ${entry.endpoint} · 질문과 후보 문서가 외부 API로 전송됩니다.`
      : `${entry.model} · ${entry.endpoint}` + (entry.ready ? ' · 로컬 GPU에서 처리합니다.' : ' · 서버를 먼저 시작하세요: ./scripts/server.sh start rerank');
  }
  function renderRuntime() {
    el('runtimeServers').replaceChildren(...view.servers.map(server => {
      const box = node('div', null, 'runtimeRow'); box.append(node('b', `${server.name} · ${providers[server.provider]} ${server.version || ''} · ${server.online ? '연결됨' : '미연결'}`), node('p', server.endpoint));
      if (!server.loaded.length) box.append(node('p', server.provider === 'vllm' ? 'VRAM 사용량은 위 장비 상태에서 확인합니다.' : '현재 GPU에 로딩된 모델 없음'));
      for (const model of server.loaded) {
        const ratio = model.size ? 100 * (model.size_vram || 0) / model.size : null;
        box.append(node('p', `${model.name} · GPU ${number(ratio)}% · ${number((model.size_vram || 0) / 2**30)} GiB · context ${number(model.context_length)}`));
      }
      return box;
    }));
    const db = view.database;
    el('modelDatabase').textContent = db.ready ? `준비 완료 · ${number(db.points)}개 청크 · ${number(db.dimension)}차원` : '이 임베딩 모델의 DB가 아직 없습니다. 모델 준비 후 색인을 생성하세요.';
    el('buildModelIndex').disabled = !view.effective.embedding?.ready;
    el('activeModels').textContent = Object.entries(view.effective).filter(([r]) => r !== 'ocr').map(([r, e]) => `${roles[r]}: ${e.model || e.error}`).join(' · ')
      + ` · 리랭킹: ${view.rerank ? (view.rerank.model || view.rerank.error) : '사용 안 함'}`;
    el('ocrModelSummary').textContent = `OCR 모델: ${view.effective.ocr?.model || view.effective.ocr?.error} · ${providers[view.effective.ocr?.provider] || ''}`;
    el('recommendation').textContent = view.recommendation.placements.length ? view.recommendation.placements.map(p => `GPU ${p.gpu}: ${p.models.join(' + ')}`).join(' / ') : view.recommendation.message;
  }
  async function refresh(force = false) {
    if (fetching) return;
    fetching = true;
    try {
      const previousReady = view?.database.ready;
      // 응답이 오지 않는 요청이 fetching 을 붙잡아 갱신이 영영 멈추지 않도록 시간 제한을 둔다.
      view = await request(`/api/models${force ? '?refresh=true' : ''}`, undefined, 'GET', POLL_TIMEOUT_MS);
      if (offline) { offline = false; message('서버 연결이 복구되었습니다.'); }
      window.modelControlView = view;
      window.dispatchEvent(new CustomEvent('modelview', {detail: view}));
      renderHardware(view.hardware); renderRuntime();
      if (!initialized || (!dirty && !el('modelRoles').contains(document.activeElement))) {
        el('executionMode').value = view.settings.mode;
        renderRerank(view.settings.rerank);
        renderRoles(Object.fromEntries(Object.entries(view.effective).map(([r, e]) => [r, e.id])));
        initialized = true;
      } else if (!dirty) updateRerankHint();
      if (previousReady !== view.database.ready && window.reloadRagStatus) window.reloadRagStatus();
    } catch (e) {
      offline = true;
      el('hardwareStrip').textContent = '장비 상태 조회 실패 · 다시 시도 중…';
      message(`${e.message} · ${POLL_MS / 1000}초마다 다시 시도합니다.`, true);
    }
    finally { fetching = false; }
  }
  el('executionMode').onchange = () => {
    dirty = true;
    const mode = el('executionMode').value;
    renderRerank(el('modelRerank').value);   // 새 실행 방식에서 쓸 수 없는 리랭커면 '사용 안 함'으로 바뀐다
    const choices = {...view.settings.choices};
    if (mode !== 'api' && view.hardware.local_ai_allowed) {
      const p = view.recommendation.placements;
      Object.assign(choices, {chat: `ollama:text:${p[0].models[0]}`, embedding: 'ollama:text:qwen3-embedding:4b', vision: `ollama:vision:${p[1].models[0]}`, ocr: `ollama:vision:${p[1].models[0]}`});
      if (view.hardware.gpu.devices.length === 1) for (const role of ['vision', 'ocr']) choices[role] = choices[role].replace('ollama:vision:', 'ollama:text:');
    }
    renderRoles(choices); message('실행 방식 변경을 적용하세요.');
  };
  el('modelRerank').onchange = () => { dirty = true; updateRerankHint(); message('리랭킹 선택을 바꿨습니다. 변경 적용을 눌러 저장하세요.'); };
  el('testRerank').onclick = async () => {
    el('testRerank').disabled = true; message('리랭커 연결 확인 중…');
    try { const r = await request('/api/models/test', {model_id: el('modelRerank').value}); message(`${r.model} · ${r.message} · ${number(r.resources?.wall_seconds)}초`, !r.ok); }
    catch (e) { message(e.message, true); } finally { updateRerankHint(); }
  };
  el('saveModels').onclick = async () => {
    el('saveModels').disabled = true;
    try {
      const choices = Object.fromEntries(Object.keys(roles).map(r => [r, el(`model-${r}`).value]));
      view = await request('/api/models/settings', {mode: el('executionMode').value, choices, rerank: el('modelRerank').value}, 'PUT');
      dirty = false; await refresh(); window.reloadRagStatus?.(); message(view.database.ready ? '설정을 적용했습니다.' : '설정을 저장했습니다. 해당 임베딩 모델의 벡터DB를 생성하세요.');
    } catch (e) { message(e.message, true); }
    finally { el('saveModels').disabled = false; }
  };
  el('refreshHardware').onclick = () => refresh(true);
  el('buildModelIndex').onclick = async () => {
    if (dirty) { message('모델 변경을 먼저 적용하세요.', true); return; }
    document.querySelector('[data-tab="vector"]').click();
  };
  async function jobs() {
    try {
      const data = await request('/api/models/jobs', undefined, 'GET', POLL_TIMEOUT_MS);
      window.taskHistory?.render(data);
      if (ocrJob) await pollOCR();
    } catch (e) { el('modelJobs').textContent = e.message; }
  }
  async function documents() {
    try {
      const docs = await request('/api/ocr/documents'); pdfs = docs;
      el('ocrDocument').replaceChildren(...docs.map(d => new Option(`${d.title} · ${d.name} (${d.pages}쪽)`, d.id)));
      const sample = docs.find(d => d.title.includes('1967')); if (sample) el('ocrDocument').value = sample.id;
      if (!docs.length) { el('ocrDocument').append(new Option('수집된 PDF가 없습니다', '')); el('startOCR').disabled = true; }
      previewOriginal();
    } catch (e) { el('ocrMessage').textContent = e.message; }
  }
  function renderOCR(job) {
    el('ocrOutput').hidden = false;
    el('ocrResults').replaceChildren(...job.pages.map(p => {
      const box = node('div', null, 'ocrPage'); box.append(node('h3', `PDF ${p.page}쪽${p.incomplete ? ' · 잘린 초안' : ''}`));
      const usage = p.usage;
      box.append(node('p', `${number(p.resources?.wall_seconds ?? p.metrics?.metrics?.ocr_seconds)}초` + (usage ? ` · 입력 ${number(usage.prompt_tokens)} / 출력 ${number(usage.completion_tokens)}토큰` : ''), 'hint'));
      const comparison = node('div', null, 'ocrComparison');
      const original = node('div'); original.append(node('h3', '원문'));
      if (job.document_id) {
        const link = node('a'); link.href = `/api/ocr/documents/${encodeURIComponent(job.document_id)}/pdf#page=${p.page}`; link.target = '_blank'; link.rel = 'noreferrer';
        const image = document.createElement('img'); image.src = `/api/ocr/documents/${encodeURIComponent(job.document_id)}/pages/${p.page}`; image.alt = `${job.document} PDF ${p.page}쪽 원문`; image.className = 'originalPage'; image.loading = 'lazy'; link.append(image); original.append(link);
        const pdf = node('a', '원본 PDF에서 이 쪽 열기'); pdf.href = link.href; pdf.target = '_blank'; pdf.rel = 'noreferrer'; original.append(pdf);
      } else original.append(node('p', '이전 기록의 원본을 특정할 수 없습니다. 위 PDF 목록에서 문서를 선택하세요.', 'hint'));
      const result = node('div'); result.append(node('h3', 'OCR 인식 결과'), node('pre', p.text)); comparison.append(original, result); box.append(comparison); return box;
    }));
  }
  async function pollOCR() {
    const job = await request(`/api/models/jobs/${ocrJob}`);
    el('ocrMessage').textContent = job.error || job.progress;
    el('ocrMessage').className = job.error ? 'error' : '';
    if (job.pages.length) renderOCR(job);
    if (['complete', 'failed', 'cancelled', 'interrupted'].includes(job.status)) { ocrJob = null; el('startOCR').disabled = false; }
  }
  function previewOriginal() {
    const doc = pdfs.find(d => d.id === el('ocrDocument').value); if (!doc) return;
    const start = el('ocrPageStart'), end = el('ocrPageEnd'); start.max = end.max = doc.pages;
    if (Number(start.value) > doc.pages) start.value = 1;
    if (Number(end.value) > doc.pages) end.value = start.value;
    const page = Number(start.value); if (page < 1 || page > doc.pages) { el('ocrOriginal').hidden = true; return; }
    const pdf = `/api/ocr/documents/${encodeURIComponent(doc.id)}/pdf#page=${page}`;
    el('ocrOriginal').hidden = false; el('ocrOriginalPDF').href = el('ocrPreviewLink').href = pdf;
    el('ocrPreviewLabel').textContent = `${doc.title} · PDF ${page} / ${doc.pages}쪽`;
    el('ocrPreviewImage').src = `/api/ocr/documents/${encodeURIComponent(doc.id)}/pages/${page}`;
  }
  el('ocrDocument').onchange = previewOriginal;
  el('ocrPageStart').onchange = previewOriginal;
  window.showOCRJob = async id => {
    const job = await request(`/api/models/jobs/${id}`); document.querySelector('[data-tab="ocr"]').click();
    el('ocrMessage').textContent = `${job.model || job.model_id} · ${job.document || ''} · ${job.status}`;
    renderOCR(job); ocrJob = ['running', 'queued'].includes(job.status) ? id : null;
    el('startOCR').disabled = Boolean(ocrJob); el('ocrOutput').scrollIntoView({behavior: 'smooth'});
  };
  el('startOCR').onclick = async () => {
    el('startOCR').disabled = true; el('ocrMessage').textContent = 'OCR 시작 중…';
    try {
      const job = await request('/api/ocr/start', {document_id: el('ocrDocument').value, page_start: Number(el('ocrPageStart').value), page_end: Number(el('ocrPageEnd').value), dpi: Number(el('ocrDpi').value)});
      ocrJob = job.id; el('ocrResults').replaceChildren(); el('ocrOutput').hidden = false; await pollOCR();
    } catch (e) { el('ocrMessage').textContent = e.message; el('ocrMessage').className = 'error'; el('startOCR').disabled = false; }
  };
  document.querySelector('[data-tab="ocr"]').addEventListener('click', () => { if (!el('ocrDocument').value) documents(); });
  window.refreshModels = refresh; window.refreshModelJobs = jobs;
  refresh(); jobs(); documents();
  const poll = () => { if (!document.hidden) { refresh(); jobs(); } };
  setInterval(poll, POLL_MS);
  // 숨겨진 탭은 갱신을 쉬므로, 다시 보일 때 오래된 화면(실패 표시 포함)을 바로 새로 고친다.
  document.addEventListener('visibilitychange', poll);
})();
