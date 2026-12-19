// Brief page — qbrain's read-only daily brief (/api/brief/*). Every number in a brief
// comes from qbrain's collector; this page only renders it and can start a new run.
import { escapeHtml, showToast } from '../utils/dom.js';
import { withBusy } from '../utils/busy.js';

const SEV_ICON = { act_now: '🔴', today: '🟠', this_week: '🟡', fyi: '🔵' };
const SEV_LABEL = { act_now: 'act now', today: 'today', this_week: 'this week', fyi: 'fyi' };
const STATUS = { all_clear: ['ok', 'All clear'], attention: ['warn', 'Attention'], action_required: ['err', 'Action required'] };
const STALE_HOURS = 26;
const $ = (id) => document.getElementById(id);

function tsDate(ts) {
    const m = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/.exec(ts || '');
    return m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6])) : null;
}
function fmtTs(ts) {
    const d = tsDate(ts);
    return d ? d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : (ts || '—');
}
const list = (items) => (items || []).map(i => `<li>${escapeHtml(i)}</li>`).join('') || '<li class="brief-none">nothing</li>';

function render(rec, isLatest) {
    const b = rec.brief || {};
    const [dot, label] = rec.ok ? (STATUS[b.status] || ['idle', b.status || '?']) : ['err', 'Failed'];
    $('briefDot').className = `status-dot ${dot}`;
    $('briefStatus').textContent = label;
    $('briefHeadline').textContent = rec.ok ? (b.headline || '') : 'Brief failed';
    $('briefLatestBtn').hidden = isLatest;

    const age = isLatest ? rec.age_hours : null;
    const stale = age != null && age > STALE_HOURS;
    $('briefMeta').innerHTML = `${escapeHtml(label)} · generated ${escapeHtml(fmtTs(rec.generated_at))}`
        + (isLatest ? '' : ' · <strong>past brief</strong>')
        + (stale ? ` · <span class="brief-stale">${Math.round(age)}h old — no new brief</span>` : '');

    const err = $('briefError');
    err.hidden = rec.ok;
    err.textContent = rec.ok ? '' : (rec.error || 'unknown error');

    $('briefAttention').innerHTML = (b.attention || []).map(a => `
        <div class="q-panel brief-card brief-${escapeHtml(a.severity)}">
            <div class="brief-card-head">
                <span title="${escapeHtml(SEV_LABEL[a.severity] || a.severity)}">${SEV_ICON[a.severity] || '•'}</span>
                <strong>${escapeHtml(a.title)}</strong>
                <span class="brief-subject">${escapeHtml(a.subject)}</span>
                ${a.new ? '<span class="q-badge q-badge-orange">new</span>' : ''}
            </div>
            <p>${escapeHtml(a.what)}</p>
            <p><span class="brief-k">Why</span> ${escapeHtml(a.why)}</p>
            <p><span class="brief-k">Next</span> ${escapeHtml(a.next_step)}</p>
        </div>`).join('');

    $('briefSections').hidden = !rec.ok;
    $('briefChanges').innerHTML = list(b.changes);
    $('briefAllClear').textContent = b.all_clear ? `✅ ${b.all_clear}` : '';
    $('briefBlind').innerHTML = list(b.blind_spots);

    const m = rec.meta || {};
    const u = m.usage || {};
    const ungrounded = m.ungrounded_numbers || [];
    $('briefFooter').innerHTML = rec.ok
        ? `${escapeHtml(m.model_served || '?')} · ${u.input_tokens ?? '?'} in / ${u.output_tokens ?? '?'} out tokens · ${m.seconds ?? '?'}s`
          + (ungrounded.length ? ` <span class="q-badge q-badge-yellow">numbers not found in data: ${escapeHtml(ungrounded.join(', '))}</span>` : '')
        : '';
}

function renderHistory(rows) {
    $('briefHistory').innerHTML = rows.map(r => {
        const [cls, label] = r.ok ? (STATUS[r.status] || ['idle', r.status || '?']) : ['err', 'Failed'];
        const badge = { ok: 'q-badge-green', warn: 'q-badge-yellow', err: 'q-badge-red' }[cls] || 'q-badge-grey';
        return `<tr class="brief-row" data-action="brief-open" data-ts="${escapeHtml(r.generated_at)}" role="button" tabindex="0">
            <td>${escapeHtml(fmtTs(r.generated_at))}</td>
            <td><span class="q-badge ${badge}">${escapeHtml(label)}</span></td>
            <td>${r.ok ? r.attention : '—'}</td>
            <td>${escapeHtml(r.ok ? (r.headline || '') : (r.error || ''))}</td></tr>`;
    }).join('') || '<tr><td colspan="4">No briefs yet.</td></tr>';
}

function getJson(url) {
    return fetch(url).then(r => r.json().then(d => { if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`); return d; }));
}

let _shown = null;  // generated_at of the latest brief on screen

export function loadBrief() {
    getJson('/api/brief/latest')
        .then(d => { _shown = d.generated_at; render(d, true); })
        .catch(e => {
            $('briefDot').className = 'status-dot idle';
            $('briefHeadline').textContent = 'No brief yet';
            $('briefMeta').textContent = e.message;
        });
    getJson('/api/brief/history').then(renderHistory).catch(() => {});
}

export function openBrief(el) {
    const ts = el.getAttribute('data-ts');
    getJson(`/api/brief/${encodeURIComponent(ts)}`)
        .then(d => render(d, false))
        .catch(e => showToast(`Brief ${ts}: ${e.message}`));
}

export function runBrief() {
    const done = withBusy('briefRunBtn');
    const before = _shown;
    $('briefStatus').textContent = 'Running…';
    fetch('/api/brief/run', { method: 'POST' })
        .then(r => r.json().then(d => { if (!r.ok) throw new Error(d.error || `HTTP ${r.status}`); }))
        .then(() => {
            showToast('qbrain started (~40s)');
            let tries = 0;
            const poll = setInterval(() => {
                getJson('/api/brief/latest').then(d => {
                    if (d.generated_at !== before || ++tries > 60) {  // 60 x 5s: give up after 5 min
                        clearInterval(poll); done(); loadBrief();
                    }
                }).catch(() => { if (++tries > 60) { clearInterval(poll); done(); } });
            }, 5000);
        })
        .catch(e => { done(); showToast(`Run failed: ${e.message}`); loadBrief(); });
}
