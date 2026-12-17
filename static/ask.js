// 질의응답 탭: /api/ask 호출, 답변의 [n] 출처 링크, 근거 자료·도표 표시
(() => {
  const $ = id => document.getElementById(id);
  const TYPE_KO = {text: '본문', table: '표', figure: '도표'};
  const EXAMPLES = [
    '북한 특수작전군 병력 규모는?',
    '화성-15형 미사일의 사거리는?',
    '국방혁신 4.0의 추진 중점과 과제는?',
    '병사 봉급은 어떻게 변해왔나?',
    '청해부대는 어떤 임무를 수행했나?',
  ];
  // 오프라인 데모 모드(합성데이터)에서 보여 줄 예시. 마지막 질문은 자료 밖 질문을 거절하는지 보여 준다.
  const DEMO_EXAMPLES = [
    '병장 월 봉급은 얼마인가?',
    '상비병력 규모는 어떻게 변해왔나?',
    '예비군 동원훈련 시간은?',
    '국방 AI 전환 추진 일정은?',
    '오늘 서울 날씨는?',
  ];

  // 탭 전환
  document.querySelectorAll('.tab').forEach(btn => {
    btn.onclick = () => {
      document.querySelectorAll('.tab').forEach(b => {
        const on = b === btn;
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', on);
        $('tab-' + b.dataset.tab).hidden = !on;
      });
    };
  });

  const initialTab = new URLSearchParams(location.search).get('tab');
  if (['ask', 'mine', 'history', 'eval', 'crawl', 'models', 'ocr', 'vector', 'admin', 'users', 'ops'].includes(initialTab)) {
    document.querySelector(`[data-tab="${initialTab}"]`).click();
  }

  // 예시 질문
  function showExamples(list) {
    $('examples').replaceChildren();
    for (const q of list) {
      const b = document.createElement('button');
      b.className = 'chip';
      b.textContent = q;
      b.onclick = () => { $('question').value = q; ask(); };
      $('examples').appendChild(b);
    }
  }
  showExamples(EXAMPLES);

  async function loadStatus() {
    try {
      const r = await fetch('/api/rag/status');
      const s = await r.json();
      if (!s.index_ready) {
        $('ragStatus').textContent = '선택한 임베딩의 검색 색인이 없습니다. 장비·모델 탭에서 벡터DB를 생성하세요.';
        $('ragStatus').className = 'hint error';
        return;
      }
      $('ragStatus').textContent = `색인: ${s.documents.join(', ') || '-'} · 청크 ${s.chunks.toLocaleString()}개 (도표·표 ${s.figure_chunks.toLocaleString()}개)`;
      if (s.demo) {
        $('ragStatus').textContent = `오프라인 데모 모드 · 합성데이터(실제 정책과 무관) · ${$('ragStatus').textContent}`;
        showExamples(DEMO_EXAMPLES);
      }
      const currentYear = $('askYear').value;
      $('askYear').replaceChildren(new Option('전체 (최신판 우선)', ''));
      for (const y of s.years) {
        const o = document.createElement('option');
        o.value = y; o.textContent = `${y}년판`;
        $('askYear').appendChild(o);
      }
      $('askYear').value = currentYear;
    } catch (e) {
      $('ragStatus').textContent = '색인 상태를 불러오지 못했다.';
    }
  }

  // 모델이 쓴 마크다운에서 허용하는 것: 제목·문단·목록·표·강조·코드뿐이다. 링크와 이미지는 받지 않는다
  // (수집 문서에 섞인 문구가 답변을 통해 외부 주소를 열게 하지 못하도록).
  const SAFE_HTML = {
    ALLOWED_TAGS: ['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'br', 'hr', 'strong', 'em', 'del', 'ul', 'ol', 'li',
                   'blockquote', 'code', 'pre', 'table', 'thead', 'tbody', 'tr', 'th', 'td'],
    ALLOWED_ATTR: ['align', 'start'],
  };

  function citeLink(n) {
    const a = document.createElement('a');
    a.href = `#src-${n}`;
    a.className = 'cite';
    a.textContent = n;
    a.title = `근거 ${n}`;
    a.onclick = ev => { ev.preventDefault(); focusSource(n); };
    return a;
  }

  // 글자 노드 안의 [n]을 근거 링크로 바꾼다(HTML 주입 없이 노드로 구성). 코드 블록 안은 건드리지 않는다.
  function linkCitations(root, nSources) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const targets = [];
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (/\[\d+\]/.test(node.nodeValue) && !node.parentElement.closest('code, pre')) targets.push(node);
    }
    for (const node of targets) {
      const fragment = document.createDocumentFragment();
      for (const part of node.nodeValue.split(/(\[\d+\])/)) {
        const m = part.match(/^\[(\d+)\]$/);
        if (m && Number(m[1]) >= 1 && Number(m[1]) <= nSources) fragment.appendChild(citeLink(m[1]));
        else if (part) fragment.appendChild(document.createTextNode(part));
      }
      node.replaceWith(fragment);
    }
  }

  // 답변(마크다운)을 화면에 그린다. 라이브러리를 못 불러왔으면 글자 그대로 보여 준다.
  function renderAnswer(el, text, nSources) {
    renderMarkdown(el, text);
    linkCitations(el, nSources);
  }

  function renderMarkdown(el, text) {
    if (!window.marked || !window.DOMPurify) {
      el.classList.remove('md');
      el.textContent = text;
      return;
    }
    el.classList.add('md');
    el.innerHTML = DOMPurify.sanitize(marked.parse(text, {gfm: true, breaks: true}), SAFE_HTML);
    for (const table of el.querySelectorAll('table')) {   // 넓은 표는 답변 안에서 가로로 스크롤한다
      const wrap = document.createElement('div');
      wrap.className = 'answerTable';
      table.replaceWith(wrap);
      wrap.appendChild(table);
    }
  }
  window.renderMarkdown = renderMarkdown;   // 대화 기록 탭도 같은 규칙으로 그린다

  function focusSource(n) {
    const li = $(`src-${n}`);
    if (!li) return;
    li.scrollIntoView({behavior: 'smooth', block: 'center'});
    li.classList.remove('flash');
    void li.offsetWidth;
    li.classList.add('flash');
  }

  function renderSources(res) {
    const ol = $('sources');
    ol.textContent = '';
    for (const s of res.sources) {
      const li = document.createElement('li');
      li.id = `src-${s.n}`;
      if (res.cited.includes(s.n)) li.classList.add('cited');

      const head = document.createElement('div');
      head.className = 'srcHead';
      const num = document.createElement('span');
      num.className = 'srcNum'; num.textContent = s.n;
      const badge = document.createElement('span');
      badge.className = `badge ${s.content_type}`; badge.textContent = TYPE_KO[s.content_type] || s.content_type;
      const title = document.createElement('span');
      const pages = s.page_end && s.page_end !== s.page_start ? `${s.page_start}-${s.page_end}` : s.page_start;
      title.className = 'srcTitle';
      title.textContent = `${s.title} ${s.edition || ''} · p.${pages}`;
      head.append(num, badge, title);
      if (res.used_images.includes(s.n)) {
        const v = document.createElement('span');
        v.className = 'badge vlm'; v.textContent = '이미지 확인';
        v.title = '답변 시 VLM이 원본 도표 이미지를 직접 확인함';
        head.appendChild(v);
      }
      li.appendChild(head);

      if (s.section_path) {
        const p = document.createElement('div');
        p.className = 'srcPath'; p.textContent = s.section_path;
        li.appendChild(p);
      }

      const body = document.createElement('div');
      body.className = 'srcBody';
      if (s.image_url) {
        const a = document.createElement('a');
        a.href = s.image_url; a.target = '_blank'; a.rel = 'noreferrer';
        const img = document.createElement('img');
        img.src = s.image_url; img.loading = 'lazy'; img.alt = `근거 ${s.n} 도표`;
        a.appendChild(img);
        body.appendChild(a);
      }
      const txt = document.createElement('div');
      txt.className = 'srcText';
      const full = s.text || '';
      const short = full.length > 380 ? full.slice(0, 380) + '…' : full;
      txt.textContent = short;
      body.appendChild(txt);
      li.appendChild(body);

      const foot = document.createElement('div');
      foot.className = 'srcFoot';
      if (full.length > 380) {
        const more = document.createElement('button');
        more.className = 'link'; more.textContent = '전체 보기';
        more.onclick = () => {
          const open = txt.textContent === short;
          txt.textContent = open ? full : short;
          more.textContent = open ? '접기' : '전체 보기';
        };
        foot.appendChild(more);
      }
      if (s.source_url) {
        const a = document.createElement('a');
        a.href = s.source_url; a.target = '_blank'; a.rel = 'noreferrer'; a.textContent = '원문 게시물';
        foot.appendChild(a);
      }
      li.appendChild(foot);
      ol.appendChild(li);
    }
  }

  // 서버가 보내는 사건 흐름(Server-Sent Events)을 읽어 사건마다 handle(이름, 값)을 부른다.
  async function readEvents(response, handle) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream: true});
      let cut;
      while ((cut = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        const name = (frame.match(/^event: (.*)$/m) || [])[1];
        const data = (frame.match(/^data: (.*)$/m) || [])[1];
        if (name && data) handle(name, JSON.parse(data));
      }
    }
  }

  function metaLine(info, seconds) {
    const model = (info.model || '').split('/').pop();
    return `${model} · 검색 ${info.timing.search}초 · ${seconds}` +
      ` · 리랭킹 ${info.reranker ? info.reranker.split('/').pop() : '없음'}` +
      (info.used_images.length ? ` · 도표 이미지 ${info.used_images.length}개 확인` : '');
  }

  // 답변 아래의 '확인 필요' 안내. 오류 판정이 아니라 사람이 근거와 대조해 볼 지점이다.
  function renderWarnings(data) {
    const notes = [];
    const unv = data.unverified || [], weak = data.weak_citations || [], uncited = data.uncited || [], guess = data.speculative || [];
    const trimmed = data.context_trimmed || {};
    // 근거가 없어 답하지 않은 이유를 알린다. 유효한 근거 번호가 나오기 전의 초안은 서버가 보류한다.
    if (data.refusal === 'low_relevance') notes.push('질문과 관련된 근거를 찾지 못해 답하지 않았습니다. 국방 정책자료에 있는 내용인지, 다른 표현으로 물어보세요');
    if (data.refusal === 'uncited') notes.push('모델의 답에 근거 번호가 하나도 없어(근거 없이 쓴 답일 수 있어) 보여 주지 않았습니다');
    if (data.truncated) notes.push(`답변이 길이 상한(${Number(data.max_tokens).toLocaleString()}토큰)에 닿아 중간에 끊겼습니다 — 관리자 설정 탭에서 답변 길이 상한을 늘릴 수 있습니다`);
    if (unv.length) notes.push(`근거 원문에서 그대로 찾지 못한 수치 — ${unv.join(', ')}`);
    if (weak.length) notes.push(`인용한 근거와 표현이 거의 겹치지 않는 문장 ${weak.length}개 — ` +
      weak.slice(0, 3).map(w => `"${w.text.slice(0, 40)}${w.text.length > 40 ? '…' : ''}" [${w.cited.join('][')}]`).join(', ') +
      (weak.length > 3 ? ' 등' : ''));
    if (uncited.length) notes.push(`근거 번호가 없는 문장 ${uncited.length}개 — ` +
      uncited.slice(0, 3).map(t => `"${t.slice(0, 40)}${t.length > 40 ? '…' : ''}"`).join(', ') + (uncited.length > 3 ? ' 등' : ''));
    if (guess.length) notes.push(`근거에 없는 짐작 표현('~로 보인다', '아마' 등)이 있는 문장 ${guess.length}개 — ` +
      guess.slice(0, 2).map(t => `"${t.slice(0, 40)}${t.length > 40 ? '…' : ''}"`).join(', '));
    if (trimmed.dropped || trimmed.per_source_chars) notes.push(`모델 문맥에 맞추려고 근거를 줄였습니다` +
      (trimmed.dropped ? ` (순위가 낮은 근거 ${trimmed.dropped}개를 빼고` : ' (') + ` 근거당 ${trimmed.per_source_chars}자). 관리자 설정의 근거 수·근거당 글자 수를 줄이면 이 안내가 사라집니다`);
    if (data.unreadable_sources) notes.push(`글자가 깨져 읽을 수 없는 근거 ${data.unreadable_sources}건을 제외했습니다(해당 문서는 다시 처리해야 합니다)`);
    const box = $('verifyWarn');
    box.hidden = !notes.length;
    box.replaceChildren();
    if (!notes.length) return;
    box.append('확인 필요');
    const list = document.createElement('ul');
    for (const note of notes) { const li = document.createElement('li'); li.textContent = note; list.appendChild(li); }
    box.append(list, '아래 근거 자료와 대조해 보세요.');
  }

  // 이 화면에서 이어진 질문을 대화 기록에서 한 묶음으로 본다. 새로고침하면 새 묶음이다.
  const sessionId = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : `s-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let busy = false;
  let last = null;   // 복사·저장에 쓰는 마지막 답변
  async function ask() {
    const q = $('question').value.trim();
    if (q.length < 2 || busy) return;
    busy = true;
    last = null;
    $('askBtn').disabled = $('copyAnswer').disabled = $('saveAnswer').disabled = true;
    $('answerCard').hidden = false;
    $('answer').className = 'answer pending';
    const t0 = Date.now();
    const elapsed = () => ((Date.now() - t0) / 1000).toFixed(0);
    let stage = '근거를 찾는 중…';
    const tick = () => { if ($('answer').classList.contains('pending')) $('answer').textContent = `${stage} ${elapsed()}초`; };
    tick();
    const timer = setInterval(tick, 500);
    $('answerMeta').textContent = '';
    $('sources').textContent = '';
    $('verifyWarn').hidden = true;
    $('answerFeedback').replaceChildren();

    let text = '', nSources = 0, drawn = false, finished = false;
    const draw = () => { drawn = false; renderAnswer($('answer'), text, nSources); };
    const handle = (name, data) => {
      if (name === 'sources') {
        nSources = data.sources.length;
        renderSources({...data, cited: []});
        stage = '답변을 작성하는 중…';
        if (nSources) $('answerMeta').textContent = metaLine(data, '작성 중…');
      } else if (name === 'delta') {
        text += data.text;
        $('answer').className = 'answer';
        if (!drawn) { drawn = true; requestAnimationFrame(draw); }   // 조각마다 다시 그리지 않고 화면 갱신 주기에 맞춘다
      } else if (name === 'done') {
        finished = true;
        text = data.answer;
        $('answer').className = 'answer';
        renderAnswer($('answer'), text, data.sources.length);
        renderWarnings(data);
        $('answerMeta').textContent = data.sources.length ? metaLine(data, `생성 ${data.timing.generate}초`) : '';
        renderSources(data);
        last = {...data, question: q, asked_at: new Date()};
        $('copyAnswer').disabled = $('saveAnswer').disabled = false;
        // 기록된 답이면 바로 평가할 수 있게 한다(기록을 껐으면 history_id 가 비어 있다).
        if (data.history_id && window.feedbackWidget) $('answerFeedback').append(window.feedbackWidget({id: data.history_id, answer: data.answer}));
      } else if (name === 'error') {
        throw new Error(data.detail);
      }
    };
    try {
      const body = {question: q, style: $('askStyle').value, session_id: sessionId};   // 근거 수는 관리자 설정의 형식별 값을 쓴다
      if ($('askYear').value) body.year = Number($('askYear').value);
      const r = await fetch('/api/ask/stream', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${r.status}`);
      }
      await readEvents(r, handle);
      if (!finished) throw new Error('답변이 끝나기 전에 연결이 끊겼습니다. 다시 질문해 주세요.');
    } catch (e) {
      // 쓰던 답이 있으면 남겨 두고 그 아래에 오류를 알린다.
      if (text) { $('verifyWarn').hidden = false; $('verifyWarn').textContent = `오류: ${e.message}`; }
      else { $('answer').className = 'answer error'; $('answer').textContent = `오류: ${e.message}`; }
    } finally {
      clearInterval(timer);
      busy = false;
      $('askBtn').disabled = false;
    }
  }

  // 저장·복사용 마크다운: 질문, 답변, 번호가 맞는 근거 목록
  function exportMarkdown(res) {
    const lines = [`> 질문: ${res.question}`, '', res.answer, ''];
    if (res.sources.length) {
      lines.push('---', '', '## 근거 자료', '');
      for (const s of res.sources) {
        const pages = s.page_end && s.page_end !== s.page_start ? `${s.page_start}-${s.page_end}` : s.page_start;
        lines.push(`${s.n}. ${s.title} ${s.edition || ''} · p.${pages} · ${TYPE_KO[s.content_type] || s.content_type}`.replace(/\s+/g, ' ') +
          (s.section_path ? ` — ${s.section_path}` : '') + (s.source_url ? ` (${s.source_url})` : ''));
      }
      lines.push('');
    }
    lines.push(`_${res.asked_at.toLocaleString('ko-KR')} · ${(res.model || '').split('/').pop()} · AI가 위 근거 자료로 작성한 답변입니다. 수치는 원문과 대조해 확인하세요._`);
    return lines.join('\n');
  }

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    // http 로 접속한 경우(예: 사내망 주소) 클립보드 API 를 쓸 수 없다.
    const area = document.createElement('textarea');
    area.value = text; area.style.position = 'fixed'; area.style.opacity = '0';
    document.body.appendChild(area); area.select();
    const ok = document.execCommand('copy');
    area.remove();
    if (!ok) throw new Error('copy');
  }

  $('copyAnswer').onclick = async () => {
    if (!last) return;
    try { await copyText(exportMarkdown(last)); $('copyAnswer').textContent = '복사됨'; }
    catch (e) { $('copyAnswer').textContent = '복사 실패'; }
    setTimeout(() => { $('copyAnswer').textContent = '복사'; }, 1500);
  };
  $('saveAnswer').onclick = () => {
    if (!last) return;
    const stamp = last.asked_at.toISOString().slice(0, 16).replace(/[-:T]/g, '');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([exportMarkdown(last)], {type: 'text/markdown;charset=utf-8'}));
    link.download = `답변-${stamp}.md`;
    link.click();
    URL.revokeObjectURL(link.href);
  };
  try { $('askStyle').value = localStorage.getItem('askStyle') || 'report'; } catch (e) { /* 저장소를 못 쓰면 기본값 */ }
  $('askStyle').onchange = () => { try { localStorage.setItem('askStyle', $('askStyle').value); } catch (e) { /* 무시 */ } };

  $('askBtn').onclick = ask;
  $('question').addEventListener('keydown', e => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); ask(); }
  });
  loadStatus();
  window.reloadRagStatus = loadStatus;
})();
