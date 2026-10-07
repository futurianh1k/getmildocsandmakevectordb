let currentJob = null;
let poller = null;
const $ = id => document.getElementById(id);

function val(id){return $(id).value.trim()}
function num(id){return Number($(id).value || 0)}
function chk(id){return $(id).checked}

function payload(){return {
  start_url: val('start_url'), output_root: val('output_root'), category: val('category') || '전체',
  headless: chk('headless'), overwrite: chk('overwrite'), max_pages: num('max_pages'), max_items: num('max_items'),
  delay_sec: num('delay_sec'), timeout_ms: num('timeout_ms'), convert_to_pdf: chk('convert_to_pdf'), enable_rag: chk('enable_rag'),
  chunk_size: num('chunk_size'), chunk_overlap: num('chunk_overlap'), use_llm: chk('use_llm'), llm_endpoint: val('llm_endpoint'),
  llm_api_key: val('llm_api_key'), llm_model: val('llm_model')
}}

async function api(url, opts={}){
  const r = await fetch(url, {headers:{'Content-Type':'application/json'}, ...opts});
  const text = await r.text();
  let data; try{data=JSON.parse(text)}catch{data={detail:text}}
  if(!r.ok) throw new Error(data.detail || text || `HTTP ${r.status}`);
  return data;
}

$('llmTest').onclick = async()=>{
  $('llmMsg').textContent='테스트 중...';
  try{
    const d=await api('/api/llm/test',{method:'POST',body:JSON.stringify({endpoint:val('llm_endpoint'),api_key:val('llm_api_key'),model:val('llm_model')})});
    $('llmMsg').textContent=d.ok ? `성공: ${d.message}` : `실패: ${d.message}`;
    $('llmMsg').className=d.ok?'okmsg':'error';
  }catch(e){$('llmMsg').textContent=e.message;$('llmMsg').className='error'}
}

$('startBtn').onclick = async()=>{
  try{
    const d=await api('/api/jobs/start',{method:'POST',body:JSON.stringify(payload())});
    currentJob=d.job_id; $('jobId').textContent=`Job: ${currentJob}`; $('stopBtn').disabled=false; $('startBtn').disabled=true;
    render(d); if(poller) clearInterval(poller); poller=setInterval(refresh,1200);
  }catch(e){alert(e.message)}
}

$('stopBtn').onclick=async()=>{
  if(!currentJob)return; await api(`/api/jobs/${currentJob}/stop`,{method:'POST'}); $('stopBtn').disabled=true;
}

async function refresh(){
  if(!currentJob)return;
  try{
    const d=await api(`/api/jobs/${currentJob}`); render(d);
    const docs=await api(`/api/jobs/${currentJob}/documents?limit=500`); renderDocs(docs);
    if(['COMPLETED','FAILED','STOPPED'].includes(d.status)){
      clearInterval(poller); poller=null; $('stopBtn').disabled=true; $('startBtn').disabled=false;
    }
  }catch(e){console.error(e)}
}

function render(d){
  $('status').textContent=d.status; const p=d.progress||{};
  for(const k of ['processed','ok','partial','failed','attachments','chunks']) $(k).textContent=p[k]||0;
  $('current').textContent=p.current||'';
  $('logs').textContent=(d.logs||[]).map(x=>`${x.time} [${x.level}] ${x.message}`).join('\n') || '로그 없음';
  $('logs').scrollTop=$('logs').scrollHeight;
  const a=d.artifacts||{}; const links=[];
  for(const name of ['documents.csv','documents.jsonl','rag_chunks.jsonl','run.log','job_config.json']){
    const key=name.replaceAll('.','_').replace('documents_csv','documents_csv');
    const exists = name==='documents.csv'?a.documents_csv : name==='documents.jsonl'?a.documents_jsonl : name==='rag_chunks.jsonl'?a.rag_chunks_jsonl : name==='run.log'?a.run_log : true;
    if(exists) links.push(`<a href="/api/jobs/${d.job_id}/artifact/${name}">${name}</a>`)
  }
  links.push(`<a href="/api/jobs/${d.job_id}/archive.zip">전체 ZIP</a>`);
  $('downloads').innerHTML=links.join('');
}

function renderDocs(rows){
  const tb=$('resultTable').querySelector('tbody'); tb.innerHTML='';
  for(const r of rows){
    const tr=document.createElement('tr');
    const vals=[r.status,r.list_page,r.title,r.department,r.publication_date,r.category,r.attachment_count,r.original_text_chars];
    vals.forEach(v=>{const td=document.createElement('td');td.textContent=v||'';tr.appendChild(td)});
    const td=document.createElement('td');const a=document.createElement('a');a.href=r.source_url;a.target='_blank';a.rel='noreferrer';a.textContent='열기';td.appendChild(a);tr.appendChild(td);tb.appendChild(tr);
  }
}
