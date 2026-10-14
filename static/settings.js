// 관리자 설정 탭: RAG 조정값(답변 길이·근거 수·검색 후보 수 등)을 읽고 저장한다.
// 입력 칸은 서버가 준 항목 설명(이름·범위·기본값)으로 그린다. 모든 글자는 textContent 로 넣는다.
(() => {
  const el = id => document.getElementById(id);
  const node = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  const num = value => Number(value).toLocaleString('ko-KR');
  let view = null, dirty = false;

  function message(text, error = false) { el('ragSettingsMessage').textContent = text; el('ragSettingsMessage').className = error ? 'error' : 'okmsg'; }

  async function api(method = 'GET', body) {
    const options = body === undefined ? {method} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
    const response = await fetch('/api/rag/settings', options);
    const data = await response.json().catch(() => ({}));
    if (response.ok) return data;
    if (typeof data.detail === 'string') throw new Error(data.detail);
    // 검증 오류: 어느 항목인지 화면의 이름으로 알려 준다.
    const titles = Object.fromEntries((view?.fields || []).map(f => [f.name, f.title]));
    const lines = (data.detail || []).map(d => {
      const field = titles[(d.loc || []).at(-1)];
      return (field ? `${field}: ` : '') + String(d.msg || '').replace(/^Value error, /, '');
    });
    throw new Error(lines.join(' · ') || `HTTP ${response.status}`);
  }

  function input(field, value) {
    const box = document.createElement('input');
    box.id = `rag-${field.name}`; box.name = field.name;
    if (field.type === 'boolean') { box.type = 'checkbox'; box.checked = Boolean(value); return box; }
    box.type = 'number'; box.required = true; box.value = value;
    box.step = field.type === 'integer' ? '1' : '0.01';
    if (field.minimum != null) box.min = field.minimum;
    if (field.maximum != null) box.max = field.maximum;
    return box;
  }

  function renderForm() {
    const groups = new Map();
    for (const field of view.fields) {
      if (!groups.has(field.group)) groups.set(field.group, []);
      groups.get(field.group).push(field);
    }
    const sections = [];
    for (const [group, fields] of groups) {
      const grid = node('div', null, 'grid');
      for (const field of fields) {
        const value = view.settings[field.name], standard = view.defaults[field.name];
        const box = input(field, value);
        const label = node('label', null, field.type === 'boolean' ? 'check span2' : '');
        const range = field.minimum != null ? ` · 범위 ${num(field.minimum)}~${num(field.maximum)}` : '';
        const hint = node('span', `${field.description} 기본값 ${field.type === 'boolean' ? (standard ? '켬' : '끔') : num(standard)}${range}`, 'hint');
        if (field.type === 'boolean') label.append(box, node('span', field.title), hint);
        else label.append(field.title + (value !== standard ? ' · 변경됨' : ''), box, hint);
        grid.append(label);
      }
      sections.push(node('h3', group), grid);
    }
    el('ragSettingsFields').replaceChildren(...sections);
    el('ragSettingsState').textContent = view.problem
      ? '저장된 설정 파일(data/rag-settings.json)을 읽을 수 없어 기본값으로 동작 중입니다. 값을 확인하고 다시 저장하거나 기본값으로 되돌리세요.'
      : view.customized
        ? '저장된 설정을 쓰고 있습니다. 저장하면 다음 질문부터 적용됩니다(서버 재시작 불필요).'
        : '기본값을 쓰고 있습니다. 저장하면 다음 질문부터 적용됩니다(서버 재시작 불필요).';
    el('ragSettingsState').className = view.problem ? 'hint error' : 'hint';
    el('resetRagSettings').disabled = !view.customized;
  }

  // 문맥 예산: 입력(지시문 + 근거) + 답변 상한이 답변 모델의 문맥에 들어가는지. 저장된 값 기준으로 서버가 어림한다.
  function renderBudget() {
    const models = view.models;
    el('ragBudgetModel').textContent = models.context_tokens
      ? `답변 모델 ${models.chat_model} · 문맥 ${num(models.context_tokens)}토큰. 입력과 답변이 이 안에 함께 들어가야 합니다.`
      : `답변 모델 ${models.chat_model || '미확인'} · 문맥 크기를 알 수 없어(API 모델) 초과 여부는 확인하지 않습니다.`;
    el('ragBudget').replaceChildren(...view.budget.map(row => {
      const total = row.prompt_tokens + row.max_tokens;
      let text = `${row.label} — 입력 약 ${num(row.prompt_tokens)}토큰 (근거 ${row.sources}개 × ${num(row.context_chars)}자) + 답변 상한 ${num(row.max_tokens)}토큰 = 약 ${num(total)}토큰`;
      if (row.fits === true) text += ` · 문맥 안에 들어갑니다 (여유 약 ${num(row.context_tokens - total)}토큰)`;
      if (row.fits === false) text += ` · 문맥을 약 ${num(total - row.context_tokens)}토큰 넘습니다. 답할 때 지시문이 잘리지 않도록 순위가 낮은 근거를 빼고 근거를 줄여 맞춥니다. 근거 수나 근거당 글자 수를 줄이거나 답변 상한을 낮추세요.`;
      return node('p', text, row.fits === false ? 'budgetRow error' : 'budgetRow');
    }));
  }

  function render(data) { view = data; dirty = false; renderForm(); renderBudget(); }

  function collect() {
    return Object.fromEntries(view.fields.map(field => {
      const box = el(`rag-${field.name}`);
      return [field.name, field.type === 'boolean' ? box.checked : Number(box.value)];
    }));
  }

  async function load() {
    try {
      const data = await api();
      if (!dirty) render(data);   // 응답을 기다리는 사이에 고치기 시작했으면 덮어쓰지 않는다
    } catch (e) {
      if (!view) el('ragSettingsState').textContent = '설정을 불러오지 못했습니다. 탭을 다시 누르면 재시도합니다.';
      message(e.message, true);
    }
  }

  el('ragSettingsForm').oninput = () => { dirty = true; message('바꾼 값은 저장해야 적용됩니다.'); };
  el('ragSettingsForm').onsubmit = async event => {
    event.preventDefault();
    if (!view) return;
    el('saveRagSettings').disabled = true;
    try {
      render(await api('PUT', collect()));
      const over = view.budget.filter(row => row.fits === false).map(row => row.label);
      if (over.length) message(`저장했습니다. 다만 ${over.join('·')} 형식이 모델 문맥을 넘습니다. 아래 문맥 예산을 확인하세요.`, true);
      else message('저장했습니다. 다음 질문부터 적용됩니다.');
    } catch (e) { message(e.message, true); }
    finally { el('saveRagSettings').disabled = false; }
  };
  el('resetRagSettings').onclick = async () => {
    if (!window.confirm('저장된 RAG 설정을 지우고 모든 값을 기본값으로 되돌릴까요?')) return;
    try { render(await api('DELETE')); message('기본값으로 되돌렸습니다.'); }
    catch (e) { message(e.message, true); }
  };
  // 탭을 열 때 새로 읽는다(답변 모델을 바꿨으면 문맥 예산이 달라진다). 고치던 값은 덮어쓰지 않는다.
  document.querySelector('[data-tab="admin"]').addEventListener('click', () => { if (!dirty) load(); });
  load();
})();
