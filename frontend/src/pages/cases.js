import {heading, panel} from '../components/common/heading.js';
import {entries, records} from '../components/common/records.js';
import {badge} from '../components/common/status.js';
import {date, esc} from '../utils/dom.js';
import {topic} from '../constants/project.js';

export function casesPage(state, identity) {
  const {spec, session, cases, runs, storage} = state;
  const selected = cases.find(row=>row.id===identity) || cases[0];
  const operator = session.role==='operator';
  const editor = ['operator','reviewer'].includes(session.role);
  const rows = cases.map(row=>[`<a href="#cases/${row.id}" ${row.id===selected?.id?'aria-current="true"':''}>${esc(row.title)}</a>`, esc(row.author), badge(row.withdrawn_at ? 'withdrawn' : 'complete', row.withdrawn_at ? '已撤档' : '在档'), esc(date(row.created_at))]);
  const instruction = selected ? `<h2>${esc(selected.title)}</h2><p>${esc(spec.guidance)}</p>` : '';
  const input = selected ? Object.entries(selected.payload).map(([key, value])=>{
    const label = spec.field_labels[key] || key;
    const rows = Array.isArray(value) && value.every(x=>x && typeof x === 'object' && !Array.isArray(x));
    return panel(label, rows ? entries(value.slice(0,10), spec.field_labels) + (value.length>10?`<p class="note">显示前 10 条，共 ${value.length} 条。</p>`:'') : `<pre>${esc(value)}</pre>`);
  }).join('') : '';
  const released = storage ? storage.metrics['已释放正文'] : 0;
  const detail = selected ? `${selected.withdrawn_at
    ? `${badge('withdrawn', '已撤档')}<p class="note">${esc(selected.withdrawn_by)} · ${esc(date(selected.withdrawn_at))} 撤档</p>`
    : `<p class="note">该档案记录 ${runs.filter(row=>row.case_id===selected.id).length} 次执行。</p>
       ${operator ? `<a href="#editor/${selected.id}">复制为新档案</a>` : ''}
       ${editor ? `<button class="secondary" type="button" id="withdraw-case" data-id="${selected.id}">撤档</button>` : ''}`}`
    : `<h2>${esc(spec.customer)}</h2>`;
  return `${heading(topic.modules[0], spec.summary, operator?'<a class="button" href="#editor">建立档案</a>':'')}
    <div class="spread"><section aria-label="档案目录">${records([spec.entity_labels[0], '经办', '状态', '建立时间'], rows, '尚未建立档案。经办员可以从演示资料建立第一份。')}</section>
    <aside class="brief">${instruction || `<h2>${esc(spec.customer)}</h2>`}${detail}
      ${storage?`<dl class="storage" data-testid="storage"><dt>在用正文</dt><dd>${esc(storage.metrics['在用正文'])}</dd><dt>已释放正文</dt><dd>${esc(released)}</dd><dt>正文份数</dt><dd>${esc(storage.metrics['正文份数'])}</dd></dl>`:''}</aside></div>
    ${input ? `<div class="inspection">${input}</div>`:''}`;
}

export function storagePanel(state) {
  const storage = state.storage;
  if (!storage) return '';
  const metrics = Object.entries(storage.metrics).map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');
  const rows = storage.bodies.map(row=>[esc(row.id), `<code>${esc(row.digest.slice(0, 12))}…</code>`, esc(row.size), badge(row.state==='已释放'?'withdrawn':'complete', row.state), esc(row.refs), esc(date(row.created_at)), esc(date(row.released_at))]);
  return `<dl class="metrics">${metrics}</dl>${panel('正文去重台账', records(['编号','摘要','字节','状态','引用','建立时间','释放时间'], rows, '尚未出现配方正文。'))}`;
}

export function bindCases(state, api, update, fail) {
  const button = document.getElementById('withdraw-case');
  if (!button) return;
  const identity = button.dataset.id;
  button.addEventListener('click', async ()=>{
    if (!confirm('撤档后不能再为此档案新建预检，无人再用的正文会被释放。确定撤档？')) return;
    button.disabled = true;
    try { await api(`/cases/${identity}/withdraw`, {method:'POST'}); await update(); }
    catch (error) { fail(error); button.disabled = false; }
  });
}
