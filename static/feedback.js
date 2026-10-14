// 답변 평가 위젯: 좋은 답 / 아쉬운 답, 사유, 고친 답. 질의응답 탭과 대화 기록 탭이 함께 쓴다.
(() => {
  const n = (tag, text, cls) => { const x = document.createElement(tag); if (text != null) x.textContent = text; if (cls) x.className = cls; return x; };
  const NAMES = {1: 'up', '-1': 'down'};

  // turn: {id, answer, rating, feedback_note, corrected_answer}. onSaved(저장된 기록)는 선택.
  window.feedbackWidget = (turn, onSaved) => {
    const box = n('div', null, 'feedback');
    let rating = turn.rating ?? null;
    const up = n('button', '좋은 답', 'secondary'), down = n('button', '아쉬운 답', 'secondary'), message = n('span', null, 'hint');
    const head = n('div', null, 'actions');
    head.append(n('span', '이 답변은 어땠나요?', 'feedbackAsk'), up, down, message);
    const more = n('div', null, 'feedbackMore');
    const note = n('input'); note.maxLength = 2000; note.placeholder = '예: 2023년 수치가 빠졌다'; note.value = turn.feedback_note || '';
    const fixed = n('textarea'); fixed.rows = 6; fixed.maxLength = 20000; fixed.value = turn.corrected_answer || '';
    fixed.placeholder = '바른 답을 적으면 재학습의 정답과 평가셋의 기준 답으로 씁니다. 근거 번호 [1] 표기는 그대로 둡니다.';
    const noteLabel = n('label', '사유 (선택)'), fixedLabel = n('label', '고친 답 (선택)');
    noteLabel.append(note); fixedLabel.append(fixed);
    const load = n('button', '지금 답을 불러와 고치기', 'link'), save = n('button', '평가 저장'), clear = n('button', '평가 지우기', 'secondary');
    load.type = 'button';
    const tools = n('div', null, 'actions');
    tools.append(save, clear, load);
    // 고친 답은 재학습의 정답이 되므로 관리자만 적는다(서버도 일반 유저의 고친 답은 받지 않는다).
    const canCorrect = document.body.dataset.role === 'admin';
    fixedLabel.hidden = load.hidden = !canCorrect;
    more.append(noteLabel, fixedLabel, tools);
    box.append(head, more);

    const paint = () => {
      up.classList.toggle('chosen', rating === 1);
      down.classList.toggle('chosen', rating === -1);
      more.hidden = rating === null;
    };
    async function send(next) {
      message.textContent = '저장 중…';
      try {
        const body = next === null ? {rating: null} : {rating: NAMES[next], note: note.value, corrected_answer: fixed.value};
        const r = await fetch(`/api/history/${turn.id}/feedback`, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${r.status}`);
        rating = data.rating;
        if (rating === null) { note.value = ''; fixed.value = ''; }
        message.textContent = rating === null ? '평가를 지웠습니다.' : '저장했습니다.';
        paint();
        if (onSaved) onSaved(data);
      } catch (e) { message.textContent = `저장하지 못했습니다: ${e.message}`; }
    }
    up.onclick = () => send(1);
    down.onclick = () => send(-1);
    save.onclick = () => send(rating);
    clear.onclick = () => send(null);
    load.onclick = () => { if (!fixed.value.trim() || window.confirm('적어 둔 고친 답을 지금 답으로 바꿀까요?')) fixed.value = turn.answer || ''; fixed.focus(); };
    paint();
    return box;
  };
})();
