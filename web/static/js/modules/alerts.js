// Alerting dead-man's switch — header chip fed by /api/alerts/heartbeat/status.
// Green "heartbeat Xs ago" when OK, red "DOWN Xm" when the pipeline is silent,
// idle "alerting off" when the feature's secrets aren't set.

function fmtAge(s) {
    if (s == null) return '—';
    if (s < 90) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 90) return `${m}m`;
    return `${Math.floor(m / 60)}h`;
}

export function refreshHeartbeat() {
    const dot = document.getElementById('alertHeartbeatDot');
    const meta = document.getElementById('alertHeartbeatMeta');
    if (!dot || !meta) return;
    fetch('/api/alerts/heartbeat/status')
        .then(r => r.json())
        .then(d => {
            if (!d.configured) {
                dot.className = 'status-dot idle';
                meta.textContent = 'alerting off';
            } else if (d.state === 'down') {
                dot.className = 'status-dot err';
                meta.textContent = `alerting DOWN ${fmtAge(d.age_seconds)}`;
            } else {
                dot.className = 'status-dot ok';
                meta.textContent = `heartbeat ${fmtAge(d.age_seconds)} ago`;
            }
        })
        .catch(() => { /* transient; next tick retries */ });
}
