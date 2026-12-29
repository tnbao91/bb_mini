// Shared by the live board, exported snapshots and the standalone timeline.
const localClock = new Intl.DateTimeFormat(undefined, { timeStyle: 'medium' });
const localDate = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' });
const localZone = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'long' });
function showLocalTimes(scope = document) {
  for (const item of scope.querySelectorAll('time[data-local]')) {
    const value = new Date(item.dateTime);
    if (Number.isNaN(value.valueOf())) continue;
    item.textContent = (item.dataset.local === 'date' ? localDate : localClock).format(value);
    item.title = localZone.format(value);
  }
}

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
  if (message) message.textContent = `${count} of ${rows.length} events`;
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
  showLocalTimes();
  for (const input of document.querySelectorAll('.trace-content input[type="search"]')) filterTrace(input);
  const target = document.getElementById(location.hash.slice(1));
  if (target?.matches('.monitor-summary')) target.open = true;
  if (target?.closest('main') && target.closest('.trace-content')) revealWorkerEvidence(target);
});
document.addEventListener('click', (event) => {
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
  const copy = event.target.closest('[data-copy]');
  if (copy) {
    navigator.clipboard.writeText(copy.dataset.copy).then(() => { copy.textContent = 'Copied'; }, () => { copy.textContent = 'Could not copy'; })
      .then(() => setTimeout(() => { copy.textContent = 'Copy'; }, 2000));
  }
});
