let currentJob = null;
let poller = null;
const $ = id => document.getElementById(id);

function val(id){return $(id).value.trim()}
function num(id){return Number($(id).value || 0)}
function chk(id){return $(id).checked}

function recentFiveYears(){
  const year=Number(new Intl.DateTimeFormat('en',{year:'numeric',timeZone:'Asia/Seoul'}).format(new Date()));
  $('filter_years').checked=true; $('year_start').value=year-4; $('year_end').value=year;
  $('year_start').disabled=$('year_end').disabled=false;
}
$('recentFiveYears').onclick=recentFiveYears;
$('filter_years').onchange=()=>{$('year_start').disabled=$('year_end').disabled=!chk('filter_years')};
recentFiveYears();

function payload(){return {
  start_url: val('start_url'), output_root: val('output_root'), category: val('category') || '전체',
  year_start: chk('filter_years')?num('year_start'):null, year_end: chk('filter_years')?num('year_end'):null,
  headless: chk('headless'), overwrite: chk('overwrite'), max_pages: num('max_pages'), max_items: num('max_items'),
  delay_sec: num('delay_sec'), timeout_ms: num('timeout_ms'), convert_to_pdf: chk('convert_to_pdf'), enable_rag: chk('enable_rag'),
  chunk_size: num('chunk_size'), chunk_overlap: num('chunk_overlap'), use_llm: chk('use_llm'), llm_endpoint: val('llm_endpoint'),
  llm_api_key: val('llm_api_key'), llm_model: val('llm_model'), use_selected_model: chk('use_selected_model')
}}

async function api(url, opts={}){
  const r = await fetch(url, {headers:{'Content-Type':'application/json'}, ...opts});
  const text = await r.text();
  let data; try{data=JSON.parse(text)}catch{data={detail:text}}
  if(!r.ok) throw new Error(Array.isArray(data.detail)?data.detail.map(x=>x.msg).join('\n'):data.detail || text || `HTTP ${r.status}`);
  return data;
}

$('llmTest').onclick = async()=>{
  $('llmMsg').textContent='테스트 중...';
  try{
    let d;
    if(chk('use_selected_model')){
      const settings=await api('/api/models');
      const r=await api('/api/models/test',{method:'POST',body:JSON.stringify({model_id:settings.effective.chat.id})});
      d={ok:r.ok,message:r.answer||r.message};
    }else{
      d=await api('/api/llm/test',{method:'POST',body:JSON.stringify({endpoint:val('llm_endpoint'),api_key:val('llm_api_key'),model:val('llm_model')})});
    }
    $('llmMsg').textContent=d.ok ? `성공: ${d.message}` : `실패: ${d.message}`;
    $('llmMsg').className=d.ok?'okmsg':'error';
  }catch(e){$('llmMsg').textContent=e.message;$('llmMsg').className='error'}
}

$('startBtn').onclick = async()=>{
  try{
    const d=await api('/api/jobs/start',{method:'POST',body:JSON.stringify(payload())});
    currentJob=d.job_id; $('jobId').textContent=`Job: ${currentJob}`; $('stopBtn').disabled=false; $('startBtn').disabled=true;
    render(d); if(poller) clearInterval(poller); poller=setInterval(refresh,1200); window.refreshCrawlHistory?.();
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
    if(!['RUNNING','QUEUED'].includes(d.status)){
      clearInterval(poller); poller=null; $('stopBtn').disabled=true; $('startBtn').disabled=false;
    }
  }catch(e){console.error(e)}
}

function render(d){
  $('status').textContent=d.status; const p=d.progress||{};
  for(const k of ['processed','ok','partial','failed','year_filtered','attachments','chunks']) $(k).textContent=p[k]||0;
  $('current').textContent=p.current||'';
  $('logs').textContent=(d.logs||[]).map(x=>`${x.time} [${x.level}] ${x.message}`).join('\n') || '로그 없음';
  $('logs').scrollTop=$('logs').scrollHeight;
  const a=d.artifacts||{}; const links=[];
  for(const name of ['documents.csv','documents.jsonl','rag_chunks.jsonl','run.log','job_config.json','performance.json','filtered_documents.jsonl']){
    const key=name.replaceAll('.','_').replace('documents_csv','documents_csv');
    const exists = name==='job_config.json' || Boolean(a[key]);
    if(exists) links.push(`<a href="/api/jobs/${d.job_id}/artifact/${name}">${name}</a>`)
  }
  links.push(`<a href="/api/jobs/${d.job_id}/archive.zip">전체 ZIP</a>`);
  $('downloads').innerHTML=links.join('');
}

// 새로고침하거나 새 브라우저를 열어도 서버에서 진행 중인 수집 작업을 이어서 표시한다.
async function reconnectCrawl(){
  try{
    const jobs=await api('/api/jobs');
    const job=jobs.find(j=>['RUNNING','QUEUED'].includes(j.status)) || jobs.find(j=>j.config.year_start!==null && j.config.year_start!==undefined);
    if(!job)return;
    currentJob=job.job_id; $('jobId').textContent=`Job: ${currentJob}`;
    if(job.config.year_start){$('year_start').value=job.config.year_start;$('year_end').value=job.config.year_end;}
    $('filter_years').checked=Boolean(job.config.year_start);$('filter_years').onchange();
    for(const key of ['start_url','output_root','category']) $(key).value=job.config[key];
    const running=['RUNNING','QUEUED'].includes(job.status);
    $('stopBtn').disabled=!running; $('startBtn').disabled=running;
    render(job);await refresh();if(running && !poller)poller=setInterval(refresh,1200);
  }catch(e){console.error(e)}
}
reconnectCrawl();

window.loadCrawlConfig=config=>{
  for(const [key,value] of Object.entries(config)){
    const field=$(key); if(!field || key==='llm_api_key')continue;
    if(field.type==='checkbox')field.checked=Boolean(value); else field.value=value??'';
  }
  $('filter_years').checked=Boolean(config.year_start);$('filter_years').onchange();
};
window.selectCrawlJob=async job=>{
  if(poller)clearInterval(poller);poller=null;
  currentJob=job.job_id;$('jobId').textContent=`Job: ${currentJob}`;
  const running=['RUNNING','QUEUED'].includes(job.status);$('stopBtn').disabled=!running;
  $('startBtn').disabled=running;render(job);await refresh();
  if(running)poller=setInterval(refresh,1200);
  $('statusCard').scrollIntoView({behavior:'smooth'});
};

function renderDocs(rows){
  const tb=$('resultTable').querySelector('tbody'); tb.innerHTML='';
  for(const r of rows){
    const tr=document.createElement('tr');
    const vals=[r.status,r.list_page,r.title,r.department,r.publication_date,r.category,r.attachment_count,r.original_text_chars];
    vals.forEach(v=>{const td=document.createElement('td');td.textContent=v||'';tr.appendChild(td)});
    const td=document.createElement('td');const a=document.createElement('a');a.href=r.source_url;a.target='_blank';a.rel='noreferrer';a.textContent='열기';td.appendChild(a);tr.appendChild(td);tb.appendChild(tr);
  }
}
