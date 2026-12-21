// Checks page (OBS-16): ping hosts + http(s) URLs that Prometheus probes via /api/sd/probes.
// Perimeter validates and stores them in coverage.yml; Q's rules alert on them.
import { escapeHtml, showToast } from '../utils/dom.js';
import { withBusy } from '../utils/busy.js';
import { confirmModal } from '../utils/modal.js';

const $ = (id) => document.getElementById(id);

const LIGHT = { up: ['green', 'up'], down: ['red', 'down'], unknown: ['grey', 'no data'] };

function row(c, type) {
    const [color, label] = LIGHT[c.status] || LIGHT.unknown;
    const light = `<span class="q-dot q-dot-lg q-dot-${color}" role="img" aria-label="${label}" title="${label}"></span>`;
    const target = type === 'http' ? c.url : c.address;
    const remove = c.editable
        ? `<button type="button" class="q-mini-btn" data-action="remove-check" data-name="${escapeHtml(c.name)}">Remove</button>`
        : '';
    return `<tr><td>${light}</td><td>${escapeHtml(c.name)}</td><td>${type === 'http' ? 'URL' : 'ping'}</td>`
         + `<td style="word-break:break-all">${escapeHtml(target)}</td><td>${escapeHtml(c.severity || '—')}</td><td>${remove}</td></tr>`;
}

export function loadChecks() {
    fetch('/api/checks')
        .then(r => r.json().then(d => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
            if (!ok) throw new Error(d.error || 'load failed');
            const rows = d.http.map(c => row(c, 'http')).concat(d.ping.map(c => row(c, 'ping')));
            $('checksBody').innerHTML = rows.join('') || '<tr><td colspan="6" style="opacity:.6">No checks yet.</td></tr>';
            const all = d.http.concat(d.ping), down = all.filter(c => c.status === 'down').length;
            $('checksStatus').textContent = down ? `${down} down` : `${d.http.length} URL · ${d.ping.length} ping`;
            $('checksStatusMeta').textContent = d.status_error
                ? `Status unavailable: ${d.status_error}`
                : `Status as of ${new Date().toLocaleTimeString()} · ${down} down`;
        })
        .catch(err => { $('checksBody').innerHTML = `<tr><td colspan="6">${escapeHtml(err.message)}</td></tr>`; });
}

export function onCheckTypeChange() {
    const http = $('checkType').value === 'http';
    $('checkTargetLabel').textContent = http ? 'URL' : 'Address';
    $('checkTarget').placeholder = http ? 'https://host.example/' : '192.0.2.10 or host.example';
    $('checkTargetHint').textContent = http
        ? 'Up = any 2xx/3xx/401/403 answer (an auth page counts). No credentials in the URL.'
        : 'IPv4 address or a hostname that resolves.';
}

export function addCheck() {
    const type = $('checkType').value;
    const body = { type, name: $('checkName').value.trim(), severity: $('checkSeverity').value };
    body[type === 'http' ? 'url' : 'address'] = $('checkTarget').value.trim();
    const status = $('checkAddStatus');
    const done = withBusy('add-check');
    fetch('/api/checks', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
        .then(r => r.json())
        .then(d => {
            done();
            if (d.error) { status.textContent = d.error; status.style.color = 'var(--red, #ef4444)'; return; }
            status.textContent = `Added ${d.name}`; status.style.color = 'var(--green, #10b981)';
            showToast(`Check added: ${d.name}`);
            $('checkName').value = ''; $('checkTarget').value = '';
            loadChecks();
        })
        .catch(err => { done(); status.textContent = `Error: ${err.message}`; status.style.color = 'var(--red, #ef4444)'; });
}

export async function removeCheck(el) {
    const name = el?.dataset?.name;
    if (!name) return;
    const ok = await confirmModal({ title: 'Remove check', message: `Stop probing ${name}? Its alerts stop too.`,
                                    confirm: 'Remove', variant: 'danger' });
    if (!ok) return;
    fetch(`/api/checks/${encodeURIComponent(name)}`, { method: 'DELETE' })
        .then(r => r.json())
        .then(d => { if (d.error) throw new Error(d.error); showToast(`Check removed: ${name}`); loadChecks(); })
        .catch(err => showToast(`Remove failed: ${err.message}`));
}
