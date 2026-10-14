// 회원 관리 탭(관리자): 계정 만들기, 역할 변경, 정지·다시 사용, 비밀번호 재설정, 삭제.
(() => {
  const el = id => document.getElementById(id);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const time = value => value ? new Date(value).toLocaleString('ko-KR', {timeZone: 'Asia/Seoul', hour12: false}) : '없음';
  const say = (text, error) => { el('userMessage').textContent = text; el('userMessage').className = error ? 'hint error' : 'hint'; };

  async function api(path, method = 'GET', body) {
    const r = await fetch(path, body === undefined ? {method} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : r.status === 422 ? '이름(영문 소문자·숫자 3~32자)과 비밀번호(10자 이상)를 확인하세요.' : `HTTP ${r.status}`);
    return data;
  }
  const action = (text, fn) => {
    const b = n('button', text, 'secondary');
    b.onclick = async () => { b.disabled = true; try { await fn(); await load(); } catch (e) { say(e.message, true); } finally { b.disabled = false; } };
    return b;
  };

  async function load() {
    let users;
    try { users = await api('/api/users'); } catch (e) { say(`불러오지 못했습니다: ${e.message}`, true); return; }
    const me = (window.currentUser || {}).username;
    el('userHint').textContent = users.length
      ? `계정 ${users.length}개 (관리자 ${users.filter(u => u.role === 'admin').length}명). 관리자는 모든 기능을, 일반 유저는 질의응답만 씁니다.`
      : '아직 계정이 없어 누구나 모든 기능을 쓸 수 있습니다. 첫 관리자 계정을 만들면 그때부터 로그인이 필요합니다.';
    el('newUserRole').value = users.length ? 'user' : 'admin';
    el('newUserRole').disabled = !users.length;
    el('userList').replaceChildren(...users.map(u => {
      const row = n('div', null, 'jobRow'), mine = u.username === me;
      row.append(n('b', `${u.username}${mine ? ' (나)' : ''} · ${u.role === 'admin' ? '관리자' : '일반'} · ${u.active ? '사용 중' : '정지'}`),
                 n('p', `만든 날 ${time(u.created_at)} · 마지막 로그인 ${time(u.last_login_at)}`, 'hint'));
      if (!mine) {
        row.append(action(u.role === 'admin' ? '일반으로 바꾸기' : '관리자로 바꾸기', () => api(`/api/users/${u.id}`, 'PATCH', {role: u.role === 'admin' ? 'user' : 'admin'})),
                   action(u.active ? '정지' : '다시 사용', () => api(`/api/users/${u.id}`, 'PATCH', {active: !u.active})));
      }
      row.append(action('비밀번호 재설정', async () => {
        const password = window.prompt(`${u.username} 의 새 비밀번호 (10자 이상). 그 계정의 로그인은 모두 끝납니다.`);
        if (password == null) return;
        await api(`/api/users/${u.id}`, 'PATCH', {password});
        say(`${u.username} 의 비밀번호를 바꿨습니다.`);
      }));
      if (!mine) row.append(action('삭제', async () => {
        if (!window.confirm(`${u.username} 계정을 삭제할까요? 그 계정의 대화 기록은 남습니다.`)) return;
        await api(`/api/users/${u.id}`, 'DELETE');
      }));
      return row;
    }));
  }

  el('newUserForm').onsubmit = async event => {
    event.preventDefault();
    const first = el('newUserRole').disabled;
    try {
      const user = await api('/api/users', 'POST', {username: el('newUserName').value.trim(), password: el('newUserPassword').value, role: el('newUserRole').value});
      el('newUserForm').reset();
      if (first) { window.alert(`관리자 ${user.username} 계정을 만들었습니다. 이제부터 로그인이 필요합니다.`); location.reload(); return; }
      say(`${user.username} 계정을 만들었습니다.`);
      await load();
    } catch (e) { say(e.message, true); }
  };
  document.querySelector('[data-tab="users"]').addEventListener('click', load);
  if (!el('tab-users').hidden) load();
})();
