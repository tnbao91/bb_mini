// Ticket-level leaderboard. Metrics are computed by workflow_performance.py.
function initPerformance() {
  const root = document.getElementById('ticket-performance');
  if (!root) return;
  let data;
  try { data = JSON.parse(root.dataset.performance); } catch { root.textContent = 'Performance data unavailable.'; return; }
  const since = root.querySelector('[data-perf-since]').value;
  const until = root.querySelector('[data-perf-until]').value;
  const inDate = ticket => (!since || ticket.first_date >= since) && (!until || ticket.first_date <= until);
  const median = values => {
    values.sort((a,b) => a-b);
    if (!values.length) return null;
    const middle = Math.floor(values.length / 2);
    return values.length % 2 ? values[middle] : (values[middle-1] + values[middle]) / 2;
  };
  const groups = (data.groups || []).map(original => {
    const tickets = original.tickets.filter(inDate);
    const completed = tickets.filter(t => t.outcome === 'completed');
    const needs = tickets.filter(t => t.outcome === 'needs_work');
    const evaluated = completed.length + needs.length;
    const firstPass = completed.filter(t => t.first_pass).length;
    const costs = {};
    for (const key of ['estimated_cost','reported_cost']) {
      const values = completed.map(t => t[key]).filter(v => v != null);
      costs[key] = {median:median(values), covered:values.length, total:completed.length};
    }
    const duration = completed.map(t => t.duration_seconds).filter(v => v != null);
    return {...original, tickets, evaluated, completed:completed.length, needs_work:needs.length,
      pending:tickets.filter(t => t.outcome === 'pending').length, blocked:tickets.filter(t => t.outcome === 'blocked').length,
      infrastructure:tickets.filter(t => t.outcome === 'infrastructure').length, first_pass:firstPass,
      completion_rate:evaluated ? completed.length / evaluated : null,
      first_pass_rate:evaluated ? firstPass / evaluated : null, costs,
      duration_median:median(duration), duration_covered:duration.length};
  }).filter(g => g.tickets.length);
  const filters = [...root.querySelectorAll('[data-perf-filter]')];
  for (const control of filters) {
    if (!control.dataset.initialized) {
      if (control.dataset.perfFilter !== 'provider' && control.options.length === 2) control.selectedIndex = 1;
      control.dataset.initialized = 'true';
    }
  }
  const selected = Object.fromEntries(filters.map(input => [input.dataset.perfFilter, input.value]));
  const comparable = ['type', 'domain', 'difficulty'].every(key => selected[key] && selected[key] !== 'unclassified');
  const basis = root.querySelector('[data-perf-basis]').value;
  const mode = root.querySelector('[data-perf-mode]').value;
  const qualityMetric = root.querySelector('[data-perf-y]').value;
  const shown = groups.filter(g => Object.entries(selected).every(([key, value]) => !value || g[key] === value));
  const thresholds = data.thresholds;
  const eligibility = g => {
    if (!comparable) return 'Select task group';
    if (g.evaluated < thresholds.evaluated || g.completed < thresholds.completed) return 'Too few tickets';
    if (g.needs_work || g.pending) return 'Review: unfinished tickets';
    if (g.completion_rate < thresholds.quality) return 'Below quality threshold';
    if (mode === 'cost' && g.costs[basis].median == null) return 'Cost unavailable';
    if (mode === 'time' && g.duration_median == null) return 'Elapsed time unavailable';
    if (g.costs[basis].covered / g.completed < thresholds.cost_coverage) return 'Cost coverage low';
    if (mode === 'time' && g.duration_covered / g.completed < thresholds.cost_coverage) return 'Time coverage low';
    if (!g.tickets.filter(t => ['completed', 'needs_work'].includes(t.outcome)).every(t => t.model_confirmed && t.effort_confirmed)) return 'Identity unconfirmed';
    return '';
  };
  const eligible = g => !eligibility(g);
  const value = g => mode === 'quality' ? g.completion_rate : mode === 'time' ? g.duration_median : g.costs[basis].median;
  shown.sort((a, b) => {
    const ea = eligible(a), eb = eligible(b);
    if (ea !== eb) return ea ? -1 : 1;
    const av = value(a), bv = value(b);
    if (av == null || bv == null) return av == null ? (bv == null ? 0 : 1) : -1;
    return (mode === 'quality' ? bv - av : av - bv) ||
      (mode === 'quality' ? (b.first_pass_rate || 0) - (a.first_pass_rate || 0) : 0) || a.model.localeCompare(b.model);
  });
  const excluded = data.excluded || {};
  root.querySelector('[data-perf-notice]').textContent =
    `${since && until && since > until ? 'Start date is after end date. ' : ''}${comparable ? '' : 'Choose a specific type, domain and difficulty for ranking.'}`.trim();
  root.querySelector('[data-perf-method]').textContent =
    `Thresholds: ${thresholds.evaluated} evaluated, ${thresholds.completed} completed, ` +
    `${Math.round(thresholds.quality*100)}% completed, ${Math.round(thresholds.cost_coverage*100)}% cost coverage, confirmed identity and no unfinished tickets. ` +
    `Excluded totals before these UI filters: ${excluded.mixed || 0} mixed configuration, ${excluded.unknown_configuration || 0} unknown configuration, ${excluded.unmonitored || 0} unmonitored. Dates use first monitored attempt in UTC.`;
  const mixed = root.querySelector('[data-perf-mixed]');
  mixed.replaceChildren();
  const moneyMixed = value => value == null ? 'unavailable' : `$${value.toFixed(4)}`;
  const mixedTickets = (data.mixed_tickets || []).filter(ticket => inDate(ticket) &&
    ['type', 'domain', 'difficulty'].every(key => !selected[key] || ticket[key] === selected[key]) &&
    (!selected.provider || ticket.attempts.some(attempt => attempt.provider === selected.provider)));
  if (!mixedTickets.length) mixed.textContent = 'No mixed-configuration tickets match these filters.';
  for (const ticket of mixedTickets) {
    const p = document.createElement('p'), link = document.createElement('a');
    link.href = `#ticket-${ticket.ticket}`; link.textContent = ticket.ticket;
    p.append(link, document.createTextNode(` · ${ticket.completed ? 'completed' : 'not completed'} · total estimated ${moneyMixed(ticket.estimated_cost)} · total CLI ${moneyMixed(ticket.reported_cost)}`));
    const list = document.createElement('ul');
    for (const attempt of ticket.attempts) {
      const li = document.createElement('li'), attemptLink = document.createElement('a');
      attemptLink.href = `#attempt-${ticket.ticket}-${attempt.attempt}`; attemptLink.textContent = `H-${attempt.attempt}`;
      li.append(attemptLink, document.createTextNode(` · ${attempt.provider} / ${attempt.model} / ${attempt.effort} · estimated ${moneyMixed(attempt.estimated_cost)} · CLI ${moneyMixed(attempt.reported_cost)}`));
      list.append(li);
    }
    mixed.append(p, list);
  }
  const rows = root.querySelector('[data-perf-rows]');
  rows.replaceChildren();
  rows.closest(".worker-table").hidden = !shown.length;
  root.querySelector('[data-perf-empty]').hidden = Boolean(shown.length);
  const headings = [...root.querySelectorAll('[role="columnheader"]')];
  const pct = (n, d) => d ? `${n}/${d} (${Math.round(100*n/d)}%)` : '—';
  let rank = 0;
  for (const g of shown) {
    const tr = document.createElement('tr');
    const cost = g.costs[basis];
    tr.setAttribute('role', 'row');
    const configuration = document.createElement('th');
    configuration.scope = 'row';
    configuration.setAttribute('role', 'rowheader');
    configuration.className = 'configuration';
    configuration.textContent = g.model;
    const configurationDetail = document.createElement('small');
    configurationDetail.textContent = `${g.provider} · ${g.effort} · ${g.type} / ${g.domain} / ${g.difficulty}`;
    configuration.append(configurationDetail);
    tr.append(configuration);
    const cells = [eligible(g) ? String(++rank) : eligibility(g),
      pct(g.completed,g.evaluated), pct(g.first_pass,g.evaluated), cost.median == null ? 'Unavailable' : `$${cost.median.toFixed(4)}`,
      g.duration_median == null ? 'Unavailable' : `${(g.duration_median / 60).toFixed(1)} min`,
      `${g.evaluated} evaluated · ${g.needs_work} needs work · ${g.pending} pending · ${g.blocked} blocked · ${g.infrastructure} infrastructure · ${cost.covered}/${cost.total} cost`, ''];
    cells.forEach((value, index) => {
      const cell = document.createElement('td');
      cell.setAttribute('role', 'cell');
      const label = document.createElement('span');
      label.className = 'cell-label';
      label.setAttribute('aria-hidden', 'true');
      label.textContent = headings[index + 1].textContent;
      cell.append(label, document.createTextNode(value));
      tr.append(cell);
    });
    const details = document.createElement('details'), summary = document.createElement('summary');
    summary.textContent = `${g.tickets.length} tickets`; details.append(summary);
    const list = document.createElement('ul');
    for (const ticket of g.tickets) {
      const li = document.createElement('li'), link = document.createElement('a');
      link.href = `#ticket-${ticket.ticket}`; link.textContent = ticket.ticket;
      const money = value => value == null ? 'unavailable' : `$${value.toFixed(4)}`;
      li.append(link, document.createTextNode(` · ${ticket.outcome} · estimated ${money(ticket.estimated_cost)} · CLI ${money(ticket.reported_cost)} · ${ticket.duration_seconds == null ? 'elapsed unavailable' : (ticket.duration_seconds / 60).toFixed(1) + ' min elapsed'} · ${ticket.worker_seconds == null ? 'worker time unavailable' : (ticket.worker_seconds / 60).toFixed(1) + ' min worker time'} · ${ticket.model_confirmed ? 'model reported' : 'model requested'} · ${ticket.effort_confirmed ? 'effort reported' : 'effort requested'} · `));
      ticket.attempts.forEach((attempt, index) => {
        if (index) li.append(document.createTextNode(', '));
        const attemptLink = document.createElement('a');
        attemptLink.href = `#attempt-${ticket.ticket}-${attempt}`;
        attemptLink.textContent = `H-${attempt}`;
        li.append(attemptLink);
      });
      list.append(li);
    }
    details.append(list); tr.lastChild.append(details); rows.append(tr);
  }
  const scatter = root.querySelector('[data-perf-scatter]');
  scatter.replaceChildren();
  const plotted = shown.filter(g => g[qualityMetric] != null && g.costs[basis].median != null);
  if (!plotted.length) { scatter.textContent = 'No comparable cost and outcome data.'; scatter.className = 'chart-empty'; }
  else {
    scatter.className = 'scatter';
    const maxCost = Math.max(...plotted.map(g => g.costs[basis].median), 0.000001);
    const grid = document.createElement('div'); grid.className = 'scatter-grid';
    for (const g of plotted) {
      const dot = document.createElement('button'); dot.type='button'; dot.className='scatter-dot';
      dot.style.left = `${5 + 90 * g.costs[basis].median / maxCost}%`;
      dot.style.bottom = `${5 + 90 * g[qualityMetric]}%`;
      const size = Math.min(32, 14 + Math.sqrt(g.evaluated) * 2); dot.style.width = dot.style.height = `${size}px`;
      const label = `${g.provider} / ${g.model} / ${g.effort} · ${g.type} / ${g.domain} / ${g.difficulty}: completed ${pct(g.completed,g.evaluated)}, first pass ${pct(g.first_pass,g.evaluated)}, $${g.costs[basis].median.toFixed(4)}, ${g.evaluated} evaluated`;
      dot.title = label; dot.setAttribute('aria-label', label);
      dot.addEventListener('click', () => { root.querySelector('[data-perf-point]').textContent = label; });
      grid.append(dot);
    }
    const y = document.createElement('span'); y.className = 'scatter-y'; y.textContent = `${qualityMetric === 'first_pass_rate' ? 'First pass' : 'Completion'} 0–100%`;
    const x = document.createElement('span'); x.className = 'scatter-x'; x.textContent = `Median cost $0–$${maxCost.toFixed(4)}`;
    const detail = document.createElement('p'); detail.dataset.perfPoint=''; detail.className='panel-note'; detail.textContent='Select a point for details. Leaderboard rows link to evidence.';
    scatter.append(y,grid,x,detail);
  }
  const modelSelect = root.querySelector('[data-perf-model]');
  const previous = modelSelect.value;
  const models = [...new Set(shown.map(g => `${g.provider} / ${g.model}`))].sort((a, b) =>
    shown.filter(g => `${g.provider} / ${g.model}` === b).length - shown.filter(g => `${g.provider} / ${g.model}` === a).length || a.localeCompare(b));
  modelSelect.replaceChildren(...models.map(name => new Option(name, name)));
  if (models.includes(previous)) modelSelect.value = previous;
  const bars = root.querySelector('[data-perf-efforts]'); bars.replaceChildren();
  const modelGroups = shown.filter(g => `${g.provider} / ${g.model}` === modelSelect.value);
  if (!modelGroups.length) { bars.textContent='No effort data for this selection.'; bars.className='chart-empty'; }
  else {
    bars.className='effort-bars';
    for (const g of modelGroups) {
      const row=document.createElement('div'); row.className='effort-row';
      const label=document.createElement('span'); label.textContent=comparable ? g.effort : `${g.effort} · ${g.type} / ${g.domain} / ${g.difficulty}`;
      const bar=document.createElement('div'); bar.className='effort-track';
      const fill=document.createElement('div'); fill.className='effort-fill'; fill.style.width=`${(g.completion_rate || 0)*100}%`; bar.append(fill);
      const info=document.createElement('small'); const cost=g.costs[basis];
      info.textContent=`completed ${pct(g.completed,g.evaluated)} · first pass ${pct(g.first_pass,g.evaluated)} · ${cost.median == null ? 'cost unavailable' : '$'+cost.median.toFixed(4)} · n=${g.evaluated}`;
      row.append(label,bar,info); bars.append(row);
    }
  }
}
document.addEventListener('DOMContentLoaded', initPerformance);
document.addEventListener('change', event => {
  if (event.target.closest('#ticket-performance') && event.target.matches('select, input[type="date"]')) initPerformance();
});
