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
  if (['ask', 'crawl', 'models', 'ocr', 'vector'].includes(initialTab)) {
    document.querySelector(`[data-tab="${initialTab}"]`).click();
  }

  // 예시 질문
  for (const q of EXAMPLES) {
    const b = document.createElement('button');
    b.className = 'chip';
    b.textContent = q;
    b.onclick = () => { $('question').value = q; ask(); };
    $('examples').appendChild(b);
  }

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

  // 답변 텍스트의 [n]을 근거 링크로 바꿔 넣는다(HTML 주입 없이 노드로 구성)
  function renderAnswer(el, text, nSources) {
    el.textContent = '';
    const parts = text.split(/(\[\d+\])/);
    for (const part of parts) {
      const m = part.match(/^\[(\d+)\]$/);
      if (m && Number(m[1]) >= 1 && Number(m[1]) <= nSources) {
        const a = document.createElement('a');
        a.href = `#src-${m[1]}`;
        a.className = 'cite';
        a.textContent = m[1];
        a.title = `근거 ${m[1]}`;
        a.onclick = ev => { ev.preventDefault(); focusSource(m[1]); };
        el.appendChild(a);
      } else {
        el.appendChild(document.createTextNode(part));
      }
    }
  }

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

  let busy = false;
  async function ask() {
    const q = $('question').value.trim();
    if (q.length < 2 || busy) return;
    busy = true;
    $('askBtn').disabled = true;
    $('answerCard').hidden = false;
    $('answer').className = 'answer pending';
    const t0 = Date.now();
    const tick = () => { $('answer').textContent = `근거를 찾고 답변을 만드는 중… ${((Date.now() - t0) / 1000).toFixed(0)}초`; };
    tick();
    const timer = setInterval(tick, 500);
    $('answerMeta').textContent = '';
    $('sources').textContent = '';
    $('verifyWarn').hidden = true;
    try {
      const body = {question: q, k: 6};
      if ($('askYear').value) body.year = Number($('askYear').value);
      const r = await fetch('/api/ask', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
      clearInterval(timer);
      $('answer').className = 'answer';
      renderAnswer($('answer'), data.answer, data.sources.length);
      const unv = data.unverified || [];
      $('verifyWarn').hidden = !unv.length;
      $('verifyWarn').textContent = unv.length
        ? `확인 필요: 근거 원문에서 그대로 찾지 못한 수치 — ${unv.join(', ')}. 아래 근거 자료와 대조해 보세요.` : '';
      const model = (data.model || '').split('/').pop();
      $('answerMeta').textContent = `${model} · 검색 ${data.timing.search}초 · 생성 ${data.timing.generate}초` +
        (data.used_images.length ? ` · 도표 이미지 ${data.used_images.length}개 확인` : '');
      renderSources(data);
    } catch (e) {
      clearInterval(timer);
      $('answer').className = 'answer error';
      $('answer').textContent = `오류: ${e.message}`;
    } finally {
      busy = false;
      $('askBtn').disabled = false;
    }
  }

  $('askBtn').onclick = ask;
  $('question').addEventListener('keydown', e => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); ask(); }
  });
  loadStatus();
  window.reloadRagStatus = loadStatus;
})();
