import {heading, panel} from '../components/common/heading.js';
import {entries, records} from '../components/common/records.js';
import {badge} from '../components/common/status.js';
import {topic} from '../constants/project.js';
import {date, el, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

export function evidencePage(state, identity) {
  const current = state.evidence.find(row=>row.id===identity) || state.evidence[0];
  if (!current) return heading(topic.modules[3]) + '<p class="empty">执行完成后，可查看、复核和导出证据。</p>';
  const {report} = current;
  const metrics = Object.entries(report.metrics).map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');
  const sections = report.sections.map(x=>panel(x.title, entries(x.rows))).join('');
  const withdrawn = !!current.withdrawn_at;
  const editable = ['operator','reviewer'].includes(state.session.role);
  const review = withdrawn ? '<p class="note">证据已撤证，不能再复核。</p>'
    : current.reviewer ? `<p data-testid="reviewed">${esc(current.reviewer)} · ${esc(date(current.reviewed_at))}</p><p>${esc(current.review_note)}</p>`
    : state.session.role==='reviewer'?'<form id="review-form"><label>复核意见<textarea name="note" maxlength="500" required></textarea></label><button>签署复核</button></form>'
    : '<p class="note">待复核员签署</p>';
  const tools = [];
  if (!withdrawn) tools.push(`<button id="download" data-id="${current.id}">导出证据</button>`);
  if (editable && !withdrawn) tools.push(`<button class="secondary" id="withdraw-evidence" data-id="${current.id}">撤证</button>`);
  const stateBadge = withdrawn
    ? `${badge('withdrawn', '已撤证')}<p class="note">${esc(current.withdrawn_by)} · ${esc(date(current.withdrawn_at))}</p>`
    : '';
  const history = state.evidence.map(row=>[`<a href="#evidence/${row.id}">执行 ${row.run_id}</a>`, esc(row.report.summary), esc(row.reviewer || '待复核'), badge(row.withdrawn_at ? 'withdrawn' : 'complete', row.withdrawn_at ? '已撤证' : '已完成')]);
  return `${heading(topic.modules[3], report.summary, tools.join(''))}
    <div class="spread evidence-top" data-evidence-id="${current.id}"><dl class="metrics">${metrics}</dl><aside class="brief"><h2>复核签署</h2>${stateBadge}${review}<details><summary>结果校验码</summary><code class="digest">${esc(current.digest)}</code></details></aside></div>
    ${sections}<details><summary>历史证据</summary>${records(['执行','结论','复核','状态'], history)}</details>`;
}

export function bindEvidence(state, api, update, fail) {
  const identity = document.querySelector('[data-evidence-id]')?.dataset.evidenceId;
  if (!identity) return;
  const button = document.getElementById('download');
  if (button) button.addEventListener('click', async()=>{
    try {
      const response = await api(`/evidence/${identity}/download`, {response:true});
      const url = URL.createObjectURL(await response.blob());
      const link = el('a');
      link.href = url;
      link.download = `evidence-${identity}.json`;
      link.click();
      setTimeout(()=>URL.revokeObjectURL(url), 1000);
    } catch (error) { fail(error); }
  });
  document.getElementById('withdraw-evidence')?.addEventListener('click', async event=>{
    if (!confirm('撤证后该证据不再可复核或导出，无人再用的正文将被释放。确定撤证？')) return;
    event.currentTarget.disabled = true;
    try { await api(`/evidence/${identity}/withdraw`, {method:'POST'}); await update(); }
    catch (error) { fail(error); event.currentTarget.disabled = false; }
  });
  submit('review-form', async data=>{
    await api(`/evidence/${identity}/review`, {method:'POST', data:{note:data.get('note')}});
    await update();
  }, fail);
}
