// Shared by the live board, exported snapshots and the standalone timeline.
function filterTrace(control) {
  const panel = control.closest('.trace-content');
  if (!panel) return;
  const query = panel.querySelector('input[type="search"]')?.value.trim().toLowerCase() || '';
  const kind = panel.querySelector('[data-event-kind]')?.value || '';
  const rows = Array.from(panel.querySelectorAll(':scope > ol.trace-events > li'));
  let count = 0;
  for (const row of rows) {
    row.hidden = Boolean((kind && row.dataset.eventType !== kind) || !row.textContent.toLowerCase().includes(query));
    if (!row.hidden) count += 1;
  }
  const message = panel.querySelector('[data-event-count]');
  if (message) message.textContent = `${count} of ${rows.length} captured events`;
}

function revealWorkerEvidence(target) {
  if (!target) return;
  const panel = target.closest('.trace-content');
  if (target.parentElement?.hidden && panel) {
    panel.querySelector('input[type="search"]').value = '';
    panel.querySelector('[data-event-kind]').value = '';
    filterTrace(target);
  }
  for (let detail = target.closest('details'); detail; detail = detail.parentElement?.closest('details')) {
    detail.open = true;
  }
  target.scrollIntoView({ block: 'nearest' });
  target.querySelector('summary')?.focus({ preventScroll: true });
}

document.addEventListener('DOMContentLoaded', () => {
  for (const input of document.querySelectorAll('.trace-content input[type="search"]')) filterTrace(input);
  const target = document.getElementById(location.hash.slice(1));
  if (target?.matches('.monitor-summary')) target.open = true;
  if (target?.closest('main') && target.closest('.trace-content')) revealWorkerEvidence(target);
});
document.addEventListener('click', async (event) => {
  const evidence = event.target.closest('[data-worker-evidence]');
  if (evidence && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
    const scope = evidence.closest('.attempt-body') || document;
    const target = scope.querySelector(`[data-detail="${CSS.escape(evidence.dataset.workerEvidence)}"]`);
    if (target) {
      event.preventDefault();
      revealWorkerEvidence(target);
    }
    return;
  }
  const open = event.target.closest('[data-open-trace]');
  if (open) {
    const source = open.closest('.trace-panel')?.querySelector('.trace-content');
    if (!source) return;
    const dialog = document.createElement('dialog');
    dialog.className = 'trace-workspace';
    dialog.setAttribute('aria-label', 'Expanded worker trace');
    dialog.innerHTML = '<header><h2>Worker trace</h2><div class="trace-actions">' +
      '<button type="button" data-wrap aria-pressed="true">Wrap lines: on</button>' +
      '<button type="button" data-close-trace autofocus>Close</button></div></header>' +
      '<div class="trace-body"><p class="trace-note">View captured when opened. Close and reopen to see newer data.</p></div>';
    const content = source.cloneNode(true);
    for (const item of content.querySelectorAll('[id]')) item.removeAttribute('id');
    const type = content.querySelector('[data-event-kind]');
    if (type) type.value = source.querySelector('[data-event-kind]').value;
    dialog.querySelector('.trace-body').append(content);
    const search = content.querySelector('input[type="search"]');
    if (search) filterTrace(search);
    for (const pre of content.querySelectorAll('pre')) {
      const actions = document.createElement('div');
      actions.className = 'trace-code-actions';
      const copy = document.createElement('button');
      copy.type = 'button';
      copy.textContent = 'Copy';
      copy.setAttribute('aria-label', 'Copy following content');
      copy.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(pre.textContent);
          copy.textContent = 'Copied';
        } catch {
          copy.textContent = 'Copy unavailable';
        }
      });
      actions.append(copy);
      pre.before(actions);
    }
    dialog.querySelector('[data-close-trace]').addEventListener('click', () => dialog.close());
    dialog.querySelector('[data-wrap]').addEventListener('click', (e) => {
      const noWrap = dialog.classList.toggle('no-wrap');
      e.currentTarget.textContent = `Wrap lines: ${noWrap ? 'off' : 'on'}`;
      e.currentTarget.setAttribute('aria-pressed', String(!noWrap));
    });
    dialog.addEventListener('close', () => { dialog.remove(); if (open.isConnected) open.focus(); });
    document.body.append(dialog);
    dialog.showModal();
    bbHighlight();
  }
});
