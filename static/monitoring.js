// 운영 상태(관리자): 경보 띠, 현재 경보, 지표, 서비스, 날짜별 추세, 경보 기록. 점검은 서버의 5분 타이머가 한다.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const time = value => value ? new Date(value).toLocaleString('ko-KR', {timeZone: 'Asia/Seoul', hour12: false}) : '-';
  const pct = value => value == null ? '-' : `${Math.round(value * 1000) / 10}%`;
  // 상태는 색만으로 알리지 않는다: 기호와 글자를 함께 쓴다.
  const LEVEL = {critical: ['■', '위험'], warning: ['▲', '주의']};
  const SERVICE = {web: '웹 서버', text: '모델(text: LLM·임베딩)', vision: '모델(vision: VLM·OCR)', rerank: '리랭커'};
  const EVENT = {opened: '생김', resolved: '풀림'};
  let timer = null;

  async function api(path, method = 'GET') {
    const response = await fetch(path, {method});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
    return data;
  }

  function alertItem(a) {
    const [mark, word] = LEVEL[a.level] || ['•', a.level];
    const item = n('li', null, `opsAlert ${a.level}`);
    item.append(n('b', `${mark} ${word}`), n('span', ` ${a.message}`), n('span', ` · ${time(a.since)}부터`, 'hint'));
    return item;
  }

  function banner(view) {
    const box = el('opsBanner');
    const alerts = view.alerts || [];
    box.hidden = !alerts.length;
    if (!alerts.length) return;
    const worst = alerts[0].level;
    box.className = `opsBanner ${worst}`;
    const [mark, word] = LEVEL[worst] || ['•', ''];
    const go = n('button', '운영 상태 보기', 'link');
    go.onclick = () => document.querySelector('[data-tab="ops"]').click();
    box.replaceChildren(n('b', `${mark} ${word}`), n('span', ` ${alerts[0].message}${alerts.length > 1 ? ` 외 ${alerts.length - 1}건` : ''} `), go);
  }

  function tile(label, value, note) {
    const box = n('div', null, 'opsTile');
    box.append(n('span', label, 'hint'), n('b', value));
    if (note) box.append(n('span', note, 'hint'));
    return box;
  }

  function tiles(s) {
    const d = s.questions.day, h = s.questions.hour;
    const items = [
      tile('질문 (24시간)', d.total.toLocaleString(), `최근 1시간 ${h.total}건`),
      tile('실패', pct(d.error_rate), `${d.errors}건`),
      tile('자료 없음', pct(d.not_found_rate), `관련 근거 없음 ${d.refused_low_relevance}건`),
      tile('근거 없는 답 보류', String(d.withheld_uncited), `확인 안 된 수치 ${d.with_unverified}건`),
      tile('아쉬운 답', String(d.rated_down), '평가 기준'),
      tile('응답 시간 p95', d.p95_seconds == null ? '-' : `${d.p95_seconds}초`, d.avg_seconds == null ? '' : `평균 ${d.avg_seconds}초`),
      ...s.disks.map(x => tile(x.label === '/' ? '디스크 /' : '디스크 데이터', `${x.used_percent}%`, `남은 공간 ${x.free_gib}GB`)),
      ...s.gpus.map(g => tile(`GPU ${g.index} 메모리`, `${Math.round(g.memory_used_mib / 1024 * 10) / 10}/${Math.round(g.memory_total_mib / 1024)}GB`,
                              `사용률 ${g.utilization_percent}% · ${g.temperature_c}℃`)),
      ...['state', 'archive'].map(kind => {
        const b = s.backup[kind] || {};
        const label = kind === 'state' ? '백업 (매일)' : '백업 (매주)';
        if (b.missing) return tile(label, '없음');
        return tile(label, b.ok ? '성공' : '실패', `${b.age_hours}시간 전`);
      }),
    ];
    el('opsTiles').replaceChildren(...items);
  }

  function services(s) {
    const rows = Object.entries(s.services).map(([name, v]) => {
      const state = !v.enabled ? '쓰지 않음' : !v.active ? '■ 꺼짐' : v.healthy === false ? '■ 응답 없음' : '● 정상';
      const tr = n('tr');
      tr.append(n('td', SERVICE[name] || name), n('td', state), n('td', String(v.restarts)));
      return tr;
    });
    el('opsServices').replaceChildren(...rows);
  }

  async function daily() {
    const days = await api('/api/monitoring/daily?days=7');
    el('opsDaily').replaceChildren(...days.map(d => {
      const tr = n('tr');
      for (const value of [d.day.slice(5), d.total, pct(d.error_rate), pct(d.not_found_rate), d.withheld_uncited, d.with_unverified,
                           d.rated_down, d.p95_seconds == null ? '-' : `${d.p95_seconds}초`, d.disk_root_max == null ? '-' : `${d.disk_root_max}%`]) {
        tr.append(n('td', String(value)));
      }
      return tr;
    }));
  }

  async function history() {
    const events = await api('/api/monitoring/alerts?limit=50');
    el('opsHistory').replaceChildren(...(events.length ? events.map(e => {
      const [mark, word] = LEVEL[e.level] || ['•', e.level];
      return n('li', `${time(e.at)} · ${EVENT[e.event] || e.event} · ${mark} ${word} · ${e.message}`);
    }) : [n('li', '아직 기록이 없습니다.', 'hint')]));
  }

  async function load() {
    try {
      const view = await api('/api/monitoring');
      banner(view);
      el('opsChecked').textContent = view.checked_at ? `마지막 점검 ${time(view.checked_at)} (5분마다)` : '아직 점검하지 않았습니다.';
      el('opsAlerts').replaceChildren(...(view.alerts.length ? view.alerts.map(alertItem) : [n('li', '● 정상 — 경보가 없습니다.', 'opsAlert ok')]));
      if (view.snapshot) { tiles(view.snapshot); services(view.snapshot); }
      if (!el('tab-ops').hidden) await Promise.all([daily(), history()]);
    } catch (e) { el('opsChecked').textContent = `불러오지 못했습니다: ${e.message}`; }
  }

  el('opsCheckNow').onclick = async () => {
    el('opsCheckNow').disabled = true;
    try { await api('/api/monitoring/check', 'POST'); await load(); }
    catch (e) { el('opsChecked').textContent = `점검하지 못했습니다: ${e.message}`; }
    finally { el('opsCheckNow').disabled = false; }
  };
  document.querySelector('[data-tab="ops"]').addEventListener('click', load);

  // 관리자에게만: 역할을 확인한 뒤(auth.js) 경보 띠를 띄우고 1분마다 다시 본다.
  document.addEventListener('auth-ready', event => {
    if (event.detail.role !== 'admin') return;
    load();
    clearInterval(timer);
    timer = setInterval(load, 60000);
  });
})();
