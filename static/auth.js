// APP_API_TOKEN 이 설정된 서버: 401 이 오면 토큰을 물어 로그인(HttpOnly 쿠키)한 뒤 요청을 다시 보낸다.
(() => {
  const nativeFetch = window.fetch.bind(window);
  let pending = null;
  async function login() {
    const token = window.prompt('접속 토큰을 입력하세요');
    if (!token) return false;
    const r = await nativeFetch('/api/auth/login', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token})});
    return r.ok;
  }
  window.fetch = async (input, init) => {
    const first = await nativeFetch(input, init);
    if (first.status !== 401) return first;
    pending = pending || login().finally(() => { pending = null; });
    return (await pending) ? nativeFetch(input, init) : first;
  };
})();
