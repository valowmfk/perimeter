// Brief page — qbrain's read-only daily brief (/api/brief/*, proxied to the cluster's qbrain API).
// Every number comes from qbrain's collector; this page only renders it and can start a new run.
// If the API is down the page says so; there is no local fallback (it would hide the failure).
import { appendLogLine, escapeHtml, showToast } from '../utils/dom.js';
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

// OBS-14 handoffs: read-only. Text is escaped and shown raw (never rendered as markdown/HTML).
function renderHandoffs(d) {
    const when = (t) => t ? new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '—';
    const row = (h) => `<tr>
        <td>${h.id}</td><td>${escapeHtml(h.from)} → ${escapeHtml(h.to)}</td><td>${escapeHtml(h.topic)}</td>
        <td><details><summary>${escapeHtml(h.title)}</summary><pre class="handoff-body">${escapeHtml(h.body)}</pre>`
        + (h.refs.length ? `<div class="q-summary-line">refs: ${h.refs.map(escapeHtml).join(', ')}</div>` : '')
        + (h.reply_to ? `<div class="q-summary-line">reply to #${h.reply_to}</div>` : '')
        + (h.status === 'acked' ? `<div class="q-summary-line">ack (${escapeHtml(when(h.acked_at))}): ${escapeHtml(h.ack_note || '')}</div>` : '')
        + `</details></td>
        <td><span class="q-badge ${h.status === 'open' ? 'q-badge-yellow' : 'q-badge-green'}">${h.status}</span></td>
        <td>${escapeHtml(when(h.created_at))}</td></tr>`;
    $('handoffOpen').textContent = `${d.open.length} open`;
    $('handoffOpen').className = `q-badge ${d.open.length ? 'q-badge-yellow' : 'q-badge-grey'}`;
    $('handoffRows').innerHTML = [...d.open, ...d.acked].map(row).join('') || '<tr><td colspan="6">No handoffs yet.</td></tr>';
}

let _shown = null;  // generated_at of the latest brief on screen

export function loadBrief() {
    getJson('/api/brief/latest')
        .then(d => { _shown = d.generated_at; render(d, true); })
        .catch(e => {
            $('briefDot').className = 'status-dot err';
            $('briefStatus').textContent = 'Unavailable';
            $('briefHeadline').textContent = 'Brief unavailable';
            $('briefMeta').textContent = '';
            $('briefError').hidden = false;
            $('briefError').textContent = e.message;
            $('briefAttention').innerHTML = '';
            $('briefSections').hidden = true;
        });
    getJson('/api/brief/history').then(renderHistory)
        .catch(e => { $('briefHistory').innerHTML = `<tr><td colspan="4">History unavailable: ${escapeHtml(e.message)}</td></tr>`; });
    getJson('/api/handoffs').then(renderHandoffs).catch(() => {});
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
    const t0 = Date.now();
    $('briefStatus').textContent = 'Running…';
    appendLogLine('[BRIEF] Starting qbrain (collect, diff, one model call; ~40-60s)...');
    fetch('/api/brief/run', { method: 'POST' })
        .then(r => r.json().then(d => { if (!r.ok) throw Object.assign(new Error(d.error || `HTTP ${r.status}`), { status: r.status }); }))
        .then(() => {
            showToast('qbrain started (~40s)');
            let tries = 0;
            const finish = (d) => {
                clearInterval(poll); done(); loadBrief();
                if (!d) { appendLogLine('[ERROR] [BRIEF] No new brief after 5 min; check the qbrain job in the cluster'); return; }
                const b = d.brief || {};
                if (!d.ok) { appendLogLine(`[ERROR] [BRIEF] qbrain run failed: ${d.error || 'unknown error'}`); return; }
                appendLogLine(`[OK] [BRIEF] Done in ${Math.round((Date.now() - t0) / 1000)}s: ${b.status}, ${(b.attention || []).length} attention item(s)`);
                // own line: the stream colours any line containing "error" red, and headlines often do
                if (b.headline) appendLogLine(`[BRIEF] ${b.headline}`);
            };
            const poll = setInterval(() => {
                ++tries;
                getJson('/api/brief/latest').then(d => {
                    if (d.generated_at !== before) finish(d);
                    else if (tries > 60) finish(null);  // 60 x 5s: give up after 5 min
                    else if (tries % 3 === 0) appendLogLine(`[INFO] [BRIEF] still running (${Math.round((Date.now() - t0) / 1000)}s)...`);
                }).catch(() => { if (tries > 60) finish(null); });
            }, 5000);
        })
        .catch(e => {
            done();
            if (e.status === 409 || e.status === 429) {  // not failures: already running / used < 15 min ago
                appendLogLine(`[INFO] [BRIEF] ${e.message}`);
                showToast(e.message);
            } else {
                appendLogLine(`[ERROR] [BRIEF] Could not start qbrain: ${e.message}`);
                showToast(`Run failed: ${e.message}`);
            }
            loadBrief();
        });
}
