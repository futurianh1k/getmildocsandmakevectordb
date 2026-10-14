// 로그인 상태와 역할에 맞춰 화면을 연다. 관리자는 모든 탭, 일반 유저는 질의응답만 본다.
// 화면에서 숨기는 것은 편의일 뿐이고, 권한은 서버가 API 마다 판정한다.
(() => {
  const nativeFetch = window.fetch.bind(window);
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  let mode = 'accounts';

  async function post(path, body) {
    const r = await nativeFetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {})});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : r.status === 422 ? '입력값을 확인하세요.' : `HTTP ${r.status}`);
    return data;
  }

  function field(label, type, name, autocomplete) {
    const wrap = n('label', label), input = n('input');
    input.type = type; input.name = name; input.autocomplete = autocomplete; input.required = true;
    wrap.append(input);
    return [wrap, input];
  }

  function showLogin() {
    if (document.getElementById('loginOverlay')) return;
    const overlay = n('div', null, 'loginOverlay'); overlay.id = 'loginOverlay';
    const form = n('form', null, 'loginBox'), message = n('p', null, 'hint error');
    message.setAttribute('role', 'alert');
    form.append(n('h2', mode === 'setup' ? '관리자 계정이 필요합니다' : '로그인'));
    let read;
    if (mode === 'setup') {
      // 계정이 없는 서버를 밖에서 열었다. 첫 관리자는 서버에서만 만들 수 있다.
      form.append(n('p', '아직 계정이 없습니다. 서버에서 아래 명령으로 첫 관리자를 만든 뒤 새로고침하세요.', 'hint'), n('pre', 'python accounts.py add <이름> --admin'));
      overlay.append(form);
      document.body.append(overlay);
      return;
    }
    if (mode === 'token') {
      const [wrap, token] = field('접속 토큰', 'password', 'token', 'off');
      form.append(n('p', '서버에 설정된 접속 토큰을 입력하세요.', 'hint'), wrap);
      read = () => ({token: token.value});
    } else {
      const [a, username] = field('이름', 'text', 'username', 'username'), [b, password] = field('비밀번호', 'password', 'password', 'current-password');
      form.append(a, b);
      read = () => ({username: username.value, password: password.value});
    }
    const submit = n('button', '로그인'); submit.type = 'submit';
    form.append(submit, message);
    form.onsubmit = async event => {
      event.preventDefault();
      submit.disabled = true;
      try { await post('/api/auth/login', read()); location.reload(); }
      catch (e) { message.textContent = e.message; submit.disabled = false; }
    };
    overlay.append(form);
    document.body.append(overlay);
    form.querySelector('input').focus();
  }

  function passwordDialog() {
    const dialog = n('dialog', null, 'loginBox'), form = n('form'), message = n('p', null, 'hint error');
    const [a, current] = field('지금 비밀번호', 'password', 'current', 'current-password');
    const [b, next] = field('새 비밀번호 (10자 이상)', 'password', 'new', 'new-password');
    const [c, again] = field('새 비밀번호 확인', 'password', 'again', 'new-password');
    next.minLength = again.minLength = 10;
    const save = n('button', '바꾸기'), cancel = n('button', '닫기', 'secondary'), actions = n('div', null, 'actions');
    save.type = 'submit'; cancel.type = 'button'; cancel.onclick = () => dialog.close();
    actions.append(save, cancel);
    form.append(n('h2', '비밀번호 변경'), a, b, c, actions, message);
    form.onsubmit = async event => {
      event.preventDefault();
      if (next.value !== again.value) { message.textContent = '새 비밀번호가 서로 다릅니다.'; return; }
      try { await post('/api/auth/password', {current: current.value, new: next.value}); message.className = 'hint'; message.textContent = '바꿨습니다. 다른 기기의 로그인은 끝났습니다.'; form.reset(); }
      catch (e) { message.className = 'hint error'; message.textContent = e.message; }
    };
    dialog.append(form);
    dialog.addEventListener('close', () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
  }

  function accountBar(user) {
    const bar = n('div', null, 'accountBar');
    bar.append(n('span', `${user.username} · ${user.role === 'admin' ? '관리자' : '일반'}`));
    if (mode === 'accounts') { const change = n('button', '비밀번호 변경', 'link'); change.onclick = passwordDialog; bar.append(change); }
    const out = n('button', '로그아웃', 'link');
    out.onclick = async () => { try { await post('/api/auth/logout'); } finally { location.reload(); } };
    bar.append(out);
    document.querySelector('header').append(bar);
  }

  // 로그인이 풀렸으면(세션 만료 등) 어느 요청에서든 로그인 화면을 띄운다.
  window.fetch = async (input, init) => {
    const response = await nativeFetch(input, init);
    if (response.status === 401 && !String(input).startsWith('/api/auth/')) showLogin();
    return response;
  };

  (async () => {
    let me;
    try { me = await (await nativeFetch('/api/auth/me')).json(); }
    catch (e) { return; }
    mode = me.mode;
    window.currentUser = me.user;
    if (me.auth_required && !me.user) { showLogin(); return; }
    document.body.dataset.role = me.user ? me.user.role : 'admin';   // 계정을 쓰지 않는 설치는 모두 관리자다
    document.body.dataset.authMode = me.mode;
    // 주소(?tab=history 등)로 관리자 탭을 연 일반 유저는 질의응답 탭으로 돌린다.
    const active = document.querySelector('.tab.active');
    if (me.user && me.user.role !== 'admin' && active && active.hasAttribute('data-admin')) document.querySelector('[data-tab="ask"]').click();
    if (me.user) accountBar(me.user);
    // 역할을 확인했다. 관리자 화면 부품(운영 상태의 경보 띠 등)이 이것을 듣고 관리자 API 를 부른다.
    document.dispatchEvent(new CustomEvent('auth-ready', {detail: {role: document.body.dataset.role, mode: me.mode}}));
  })();
})();
