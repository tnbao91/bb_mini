// Performance view. bb_mini/performance.py supplies ticket outcomes and one row per run.
let showAllRuns = false;

function initPerformance() {
  const root = document.getElementById('ticket-performance');
  if (!root) return;
  let data;
  try { data = JSON.parse(root.dataset.performance); } catch { root.textContent = 'Performance data unavailable.'; return; }
  const find = name => root.querySelector(`[data-perf-${name}]`);
  const node = (tag, text, className) => {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    if (className) item.className = className;
    return item;
  };
  const known = values => values.filter(value => value != null);
  const total = values => known(values).length ? known(values).reduce((sum, value) => sum + value, 0) : null;
  const median = values => {
    const list = known(values).sort((a, b) => a - b), middle = Math.floor(list.length / 2);
    return !list.length ? null : list.length % 2 ? list[middle] : (list[middle - 1] + list[middle]) / 2;
  };
  const tokens = value => value == null ? '—' : value >= 1e6 ? `${(value / 1e6).toFixed(1)}M` : value >= 1e3 ? `${Math.round(value / 1e3)}K` : String(value);
  const time = value => value == null ? '—' : value < 90 ? `${Math.round(value)}s` : value < 5400 ? `${Math.round(value / 60)} min` : `${(value / 3600).toFixed(1)} h`;
  const money = value => value == null ? '—' : `$${value.toFixed(value < 0.1 ? 3 : 2)}`;
  const percent = (part, whole) => `${Math.round(100 * part / whole)}%`;
  const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;
  const provider = name => ({codex: 'Codex', 'claude-code': 'Claude Code', antigravity: 'Antigravity'})[name] || name;
  const configuration = row => `${row.provider}|${row.model}|${row.effort}`;
  const kind = row => `${row.type} / ${row.domain} / ${row.difficulty}`;
  const totalTokens = row => row.input_tokens == null ? null : row.input_tokens + (row.output_tokens || 0);
  const audit = (row, key) => row.audit?.[key] ?? null;

  const days = Number(find('period').value), work = find('kind')?.value || '';
  const since = days ? Date.now() / 1000 - days * 86400 : 0;
  const sinceDate = new Date(since * 1000).toISOString().slice(0, 10);
  const runs = data.runs.filter(row => row.started >= since && (!work || kind(row) === work));
  const tickets = data.groups.filter(group => !work || kind(group) === work).flatMap(group =>
    group.tickets.filter(ticket => ticket.first_date >= sinceDate).map(ticket => ({outcome: ticket.outcome, key: configuration(group)})));
  const judge = list => {
    const completed = list.filter(ticket => ticket.outcome === 'completed').length;
    return {completed, judged: completed + list.filter(ticket => ticket.outcome === 'needs_work').length};
  };

  // Totals
  const overall = judge(tickets);
  const priced = runs.filter(row => row.cost != null).length;
  find('totals').replaceChildren(...[
    ['Completed', overall.judged ? `${overall.completed} of ${overall.judged}` : '—'],
    ['Time', time(total(runs.map(row => row.seconds)))],
    ['Tokens', tokens(total(runs.map(totalTokens)))],
    [priced && priced < runs.length ? `Cost · ${priced} of ${runs.length} runs` : 'Cost', money(total(runs.map(row => row.cost)))],
  ].map(([label, value]) => {
    const item = node('div');
    item.append(node('dt', label), node('dd', value));
    return item;
  }));

  // Models
  const choice = data.recommendations.find(item => item.status === 'selected' && (item.scope.join(' / ') === work || data.recommendations.length === 1));
  const models = [...new Set(runs.map(configuration))].map(key => {
    const list = runs.filter(row => configuration(row) === key);
    return {...list[0], count: list.length, ...judge(tickets.filter(ticket => ticket.key === key)),
      recommended: choice && configuration(choice) === key,
      time: median(list.map(row => row.seconds)), context: median(list.map(row => audit(row, 'context_tokens'))),
      window: median(list.map(row => audit(row, 'context_window'))), tokens: median(list.map(totalTokens)),
      cache: median(list.map(row => row.cache_read_tokens)), output: median(list.map(row => row.output_tokens)),
      cost: median(list.map(row => row.cost)), estimated: list.some(row => row.cost != null && row.cost_estimated)};
  });
  const rate = model => model.judged ? model.completed / model.judged : -1;
  models.sort((a, b) => Boolean(b.recommended) - Boolean(a.recommended) || rate(b) - rate(a) || b.count - a.count || a.model.localeCompare(b.model));
  const cell = (label, value, note, share) => {
    const item = node('td');
    const name = node('span', label, 'cell-label');
    name.setAttribute('aria-hidden', 'true');
    item.append(name, value);
    // In a comparison, each cell has the value, then its bar, then the note, so that all bars of a row are level.
    if (note && share === undefined) item.append(node('small', note));
    if (share !== undefined) item.classList.add('perf-compare');
    if (share != null) {
      const bar = node('span', null, 'perf-bar'), fill = node('span');
      bar.setAttribute('aria-hidden', 'true');
      fill.style.width = `${100 * share}%`;
      if (!share) fill.style.minWidth = 0;
      bar.append(fill);
      item.append(bar);
    }
    if (note && share !== undefined) item.append(node('small', note));
    return item;
  };
  const nameOf = row => {
    const item = node('th', row.model, 'configuration');
    item.scope = 'row';
    if (row.recommended) item.append(node('span', 'Recommended', 'perf-pick'));
    item.append(node('small', `${provider(row.provider)} · ${row.effort}${row.count ? ` · ${plural(row.count, 'run')}` : ''}`));
    return item;
  };
  const tokenCell = (all, cache, output, share) => {
    const item = cell('Tokens', tokens(all), all == null ? '' : `${tokens(cache)} cache · ${tokens(output)} output`, share);
    item.classList.add('perf-tokens');
    return item;
  };
  const filled = row => row.window && row.context != null ? percent(row.context, row.window) : '';
  const share = (model, key) => model[key] == null ? null : model[key] / Math.max(1e-9, ...known(models.map(other => other[key])));
  find('models').replaceChildren(...models.map(model => {
    const row = node('tr');
    row.append(nameOf(model),
      cell('Completed', model.judged ? percent(model.completed, model.judged) : '—', model.judged ? `${model.completed} of ${model.judged}` : '',
        model.judged ? model.completed / model.judged : null),
      cell('Time', time(model.time), '', share(model, 'time')),
      cell('Context', tokens(model.context), filled(model), share(model, 'context')),
      tokenCell(model.tokens, model.cache, model.output, share(model, 'tokens')),
      cell('Cost', money(model.cost), model.estimated ? 'estimate' : '', share(model, 'cost')));
    return row;
  }));

  // Runs: only what needs attention becomes a note.
  const notes = row => {
    const info = row.audit || {}, list = [];
    if (row.phase !== 'exited') list.push(row.phase.replaceAll('_', ' '));
    if (info.context_window && info.context_tokens / info.context_window >= 0.7) list.push('context nearly full');
    if (info.compactions) list.push('context compacted');
    if (info.failed_tools) list.push(`${plural(info.failed_tools, 'tool call')} failed`);
    if (info.denials) list.push('permission denied');
    if (info.retries) list.push('API retried');
    if (row.partial) list.push('usage incomplete');
    const text = list.join(', ');
    return text.charAt(0).toUpperCase() + text.slice(1);
  };
  const limit = 10;
  find('runs').replaceChildren(...(showAllRuns ? runs : runs.slice(0, limit)).map(row => {
    const line = node('tr'), link = node('a', `${row.ticket} H-${row.attempt}`);
    link.href = `#attempt-${row.ticket}-${row.attempt}`;
    link.title = row.title || '';
    line.append(cell('Run', link, new Date(row.started * 1000).toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'})),
      nameOf(row), cell('Result', row.merged ? 'Merged' : row.result || 'No verdict'), cell('Time', time(row.seconds)),
      cell('Context', tokens(audit(row, 'context_tokens')), filled({context: audit(row, 'context_tokens'), window: audit(row, 'context_window')})),
      tokenCell(totalTokens(row), row.cache_read_tokens, row.output_tokens),
      cell('Cost', money(row.cost), row.cost != null && row.cost_estimated ? 'estimate' : ''), cell('Notes', notes(row)));
    line.lastChild.className = 'perf-notes';
    return line;
  }));
  const more = find('more');
  more.hidden = runs.length <= limit;
  more.textContent = showAllRuns ? 'Show fewer' : `Show all ${runs.length}`;
  find('content').hidden = !runs.length;
  find('empty').hidden = Boolean(runs.length);

  // Quota belongs to the account, so filters do not change it.
  const quotas = [...new Set(data.runs.map(row => row.provider))].sort().flatMap(name => {
    const latest = data.runs.find(row => row.provider === name && Object.keys(audit(row, 'limits') || {}).length);
    const current = latest ? Object.entries(latest.audit.limits).filter(([, item]) => !item.resets_at || item.resets_at * 1000 > Date.now()) : [];
    return current.length ? [`${provider(name)} ${current.map(([key, item]) => `${Math.round(item.used_percent)}% of ${key} limit`).join(', ')}`] : [];
  });
  find('quota').textContent = quotas.length ? `Quota used at last run: ${quotas.join(' · ')}` : '';
}
document.addEventListener('DOMContentLoaded', initPerformance);
document.addEventListener('change', event => {
  if (event.target.matches('#ticket-performance select')) initPerformance();
});
document.addEventListener('click', event => {
  if (!event.target.closest('[data-perf-more]')) return;
  showAllRuns = !showAllRuns;
  initPerformance();
});
