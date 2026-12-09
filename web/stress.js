// Local scenario editor and microscopic run controls.
const StressLab = (() => {
  const $ = id => document.getElementById('stress-' + id);
  const panel = $('panel');
  const pickers = Array.from(panel.querySelectorAll('[data-stress-pick]'));
  const reverseButtons = Array.from(panel.querySelectorAll('[data-stress-reverse]'));
  const styles = { normal: 'Normal', aggressive: 'Aggressiv', slow: 'Långsam' };
  const draft = { groups: [], incidents: [], programs: Object.create(null) };
  const commandLabels = {
    add_group: 'Fordon tillagda', add_incident: 'Händelse tillagd',
    clear_incident: 'Händelse avslutad', pause: 'Pausad', resume: 'Fortsatte',
    step: 'Steg', speed: 'Hastighet ändrad',
  };
  let edges = new Map(), directions = new Map(), options = null, status = null, runId = null, picker = null;
  let timer = null, visible = false, generation = 0, pending = null, nextDraft = 1;
  let listsKey = '', replaying = false;
  const number = id => $(id).valueAsNumber;
  const running = () => ['running', 'cancelling'].includes(status?.status);
  const editable = () => Boolean(options?.ready && (!running() || (!replaying && status?.status === 'running')));
  const unique = prefix => prefix + '-' + Date.now().toString(36) + '-' + nextDraft++;

  async function request(path, data) {
    const config = data === undefined ? { cache: 'no-store' } : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    };
    const response = await fetch(path.startsWith('/api/') ? path : '/api/stress' + path, config);
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || 'HTTP ' + response.status);
    return payload;
  }

  function notice(text) { $('notice').textContent = text; }
  function activity(text) { $('command-status').textContent = text; }
  function clearPicker() {
    picker = null;
    for (const button of pickers) button.setAttribute('aria-pressed', 'false');
  }

  function showFrame() {
    if (!visible) return;
    for (const button of reverseButtons) {
      button.hidden = !opposite(document.getElementById(button.dataset.stressReverse).value);
    }
    const targets = running() ? [] : draft.incidents.map(item => item.edge);
    targets.push(...['origin', 'destination', 'incident-edge'].map(id => $(id).value.trim()));
    Render.stressFrame(status?.vehicles || [], status?.active_incidents || [], targets);
  }

  function opposite(id) {
    const edge = edges.get(id.trim());
    const candidates = edge && directions.get(JSON.stringify([edge.to, edge.from]));
    return candidates?.find(other => other !== edge.id);
  }

  function lanes() {
    const edge = edges.get($('incident-edge').value.trim());
    const selected = new Set(Array.from($('lanes').selectedOptions, option => option.value));
    $('lanes').replaceChildren(...(edge?.lanes || []).map(lane => new Option(
      'Körfält ' + lane.slice(lane.lastIndexOf('_') + 1), lane, false, selected.has(lane))));
    $('lanes-label').hidden = $('incident-kind').value !== 'accident';
    showFrame();
  }

  function item(list, text, label, action) {
    const row = document.createElement('li');
    const name = document.createElement('span');
    name.textContent = text;
    row.append(name);
    if (action) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'action-btn';
      button.textContent = label;
      button.setAttribute('aria-label', label + ' ' + text);
      button.addEventListener('click', action);
      row.append(button);
    }
    list.append(row);
  }

  function listDrafts() {
    const incidents = running() ? status.incidents || [] : draft.incidents;
    const key = JSON.stringify([draft, incidents, running(), replaying, status?.programs,
      incidents.filter(i => i.end_s > (status?.time_s ?? 0)).map(i => i.id)]);
    if (key === listsKey) return;
    listsKey = key;
    for (const id of ['groups', 'incidents', 'programs']) $(id).replaceChildren();
    for (const group of draft.groups) {
      if (running()) break;
      item($('groups'), `${group.id} · ${group.count} · ${styles[group.style]} · ${group.origin} → ${group.destination}`, 'Ta bort', () => {
        draft.groups = draft.groups.filter(entry => entry !== group);
        listDrafts();
      });
    }
    for (const incident of incidents) {
      const type = incident.kind === 'accident' ? 'Olycka' : 'Vägspärr';
      const clearable = status?.status === 'running' && !replaying && incident.end_s > (status.time_s ?? 0);
      const range = incident.end_s <= incident.start_s ? 'avbruten' : `${incident.start_s}–${incident.end_s} s`;
      const remove = running() ? (clearable ? () => send('clear_incident', incident.id) : null)
        : () => {
          draft.incidents = draft.incidents.filter(entry => entry !== incident);
          listDrafts();
          showFrame();
        };
      item($('incidents'), `${type} · ${incident.edge} · ${range}`, running() ? 'Avsluta' : 'Ta bort', remove);
    }
    const selected = $('vehicle-program').value;
    $('vehicle-program').replaceChildren(new Option('Inget program', ''));
    const programs = running() ? status.programs || [] : Object.keys(draft.programs);
    for (const name of programs) {
      $('vehicle-program').append(new Option(name, name));
      item($('programs'), name, 'Redigera', running() ? null : () => {
        $('program-id').value = name;
        $('program-source').value = draft.programs[name];
        $('program-source').focus();
      });
    }
    if (programs.includes(selected)) $('vehicle-program').value = selected;
  }

  function results(metrics) {
    const container = $('results');
    container.hidden = !metrics;
    if (!metrics) return;
    const nf = new Intl.NumberFormat('sv-SE', { maximumFractionDigits: 2 });
    const fields = [
      ['scheduled', 'Planerade'], ['requested', 'Begärda'], ['entered', 'Insläppta'],
      ['arrived', 'Framme'], ['driving', 'På väg'], ['waiting_to_enter', 'Väntar på infart'],
      ['peak_queue', 'Som mest stillastående'], ['mean_travel_time_s', 'Restid (s), medel'],
      ['mean_departure_delay_s', 'Avgångsförsening (s), medel'],
    ];
    function table(title, entries) {
      const node = document.createElement('table');
      node.createCaption().textContent = title;
      const header = node.createTHead().insertRow();
      for (const label of ['Namn', ...fields.map(([, label]) => label)]) {
        const head = document.createElement('th');
        head.scope = 'col';
        head.textContent = label;
        header.append(head);
      }
      const body = node.createTBody();
      for (const [name, values] of entries) {
        const row = body.insertRow();
        const label = document.createElement('th');
        label.scope = 'row';
        label.textContent = values.program ? name + ' · ' + values.program : name;
        row.append(label);
        for (const [key] of fields) row.insertCell().textContent = values[key] == null ? '—' : nf.format(values[key]);
      }
      return node;
    }
    container.replaceChildren(table('Hela körningen', [['Totalt', metrics.total]]),
      table('Per grupp', Object.entries(metrics.groups)),
      table('Per körstil', Object.entries(metrics.styles).map(([style, value]) => [styles[style], value])));
  }

  function refresh() {
    const active = running();
    const recoverable = status?.job_id && ['orphaned', 'orphaned_running'].includes(status.status);
    const live = active && !replaying;
    $('editor').disabled = active || !options?.ready;
    $('group-form').querySelector('fieldset').disabled = !editable() || Boolean(pending);
    $('incident-form').querySelector('fieldset').disabled = !editable() || Boolean(pending);
    $('program-form').querySelector('fieldset').disabled = active || !options?.ready;
    $('start').disabled = active || !options?.ready || Boolean(pending);
    $('pause').hidden = $('step').hidden = $('live-rate-label').hidden = !live;
    $('pause').disabled = $('live-rate').disabled = Boolean(pending) || status?.status !== 'running';
    $('step').disabled = !status?.paused || $('pause').disabled;
    $('cancel').hidden = !active && !recoverable;
    $('cancel').disabled = status?.status === 'cancelling';
    $('cancel').textContent = recoverable ? 'Avsluta tidigare jobb' : 'Avbryt';
    $('replay').hidden = $('export').hidden = status?.status !== 'done';
    $('replay').disabled = Boolean(pending);
    $('pause').textContent = status?.paused ? 'Fortsätt' : 'Pausa';
    if (status?.rate) $('live-rate').value = status.rate;
    $('export').href = runId ? `/api/stress/${runId}/result` : '#';
    $('export').download = runId ? `stresstest-${runId}.json` : '';
    $('time').textContent = status?.time_s != null ? `${status.time_s} / ${status.duration_s} s` : '';
    $('group-time').textContent = live ? 'Första avgång om (s)' : 'Första avgång (s)';
    $('incident-time').textContent = live ? 'Start om (s)' : 'Start (s)';
    listDrafts();
    showFrame();
  }

  async function poll(epoch) {
    if (!visible || epoch !== generation || !runId) return;
    try {
      const update = await request(`/${runId}/status`);
      if (!visible || epoch !== generation) return;
      status = update;
      replaying = Boolean(update.replay);
      const receipt = update.receipts?.find(entry => entry.id === pending);
      if (receipt) {
        activity(receipt.error || `${commandLabels[receipt.action]} vid ${receipt.time_s} s.`);
        pending = null;
      } else if (pending && !running()) {
        activity('Körningen avslutades innan kommandot kunde tillämpas.');
        pending = null;
      }
      const labels = { done: 'Körningen är klar.', cancelled: 'Körningen avbröts.',
        cancelling: 'Avbryter…', orphaned: 'Körningens utfall saknas efter omstarten.',
        orphaned_running: 'Körningen ägs av en tidigare server.' };
      const sample = update.metrics?.total.driving > update.vehicles?.length
        ? ' Kartan visar ett urval av fordonen.' : '';
      notice(update.error || labels[update.status] ||
        (replaying ? 'Spelar om den sparade tidslinjen.' :
          update.paused ? 'Körningen är pausad.' : 'Simulerar trafik.' + sample));
      results(update.metrics);
      refresh();
      if (running()) timer = setTimeout(() => poll(epoch), 450);
    } catch (error) {
      if (!visible || epoch !== generation) return;
      notice('Kunde inte läsa körningen. Försöker igen… ' + error.message);
      timer = setTimeout(() => poll(epoch), 1500);
    }
  }

  async function send(action, value) {
    if (!runId || (pending && action !== 'cancel')) return;
    const id = unique('cmd');
    if (action !== 'cancel') pending = id;
    activity('Skickar ändringen…');
    refresh();
    try {
      const payload = await request(`/${runId}/commands`, { id, action, value });
      if (payload.status === 'cancelling') {
        pending = null;
        status.status = 'cancelling';
        activity('Avbryter körningen…');
      }
    } catch (error) {
      pending = null;
      activity(error.message);
    }
    refresh();
  }

  async function cancel() {
    if (running()) return send('cancel');
    if (!status?.job_id) return;
    try {
      await request('/api/cancel?job_id=' + encodeURIComponent(status.job_id), {});
      poll(generation);
    } catch (error) {
      activity(error.message);
    }
  }

  async function start(replay = false) {
    if (pending || running()) return;
    const background = $('background').checked && options.background
      ? { build_id: options.background.build_id, offset_s: number('offset') } : null;
    const body = replay ? { replay_run_id: runId } : {
      ...draft, duration_s: number('duration'), seed: number('seed'), rate: Number($('rate').value),
      paused: $('paused').checked, background,
    };
    pending = 'start';
    activity('');
    refresh();
    try {
      const payload = await request('', body);
      runId = payload.run_id;
      status = { status: 'running', programs: Object.keys(draft.programs) };
      replaying = replay;
      pending = null;
      results(null);
      clearPicker();
      refresh();
      poll(++generation);
    } catch (error) {
      pending = null;
      activity(error.message);
      refresh();
    }
  }

  function backgroundNote() {
    const data = options?.background;
    const checked = Boolean(data && $('background').checked);
    $('background').disabled = !data;
    $('offset-label').hidden = !checked;
    let text = data ? `Sparat underlag ${data.epoch} – ${data.end}` :
      options?.background_error || '';
    const offset = number('offset'), duration = number('duration');
    const localClock = data && !/(?:Z|[+-]\d\d:\d\d)$/.test(data.epoch);
    const epoch = data ? Date.parse(data.epoch + (localClock ? 'Z' : '')) : NaN;
    if (checked && Number.isFinite(epoch + offset + duration)) {
      const timeZone = localClock ? 'UTC' : 'Europe/Stockholm';
      const display = t => new Date(t).toLocaleString('sv-SE', { timeZone });
      text += `. Valt fönster ${display(epoch + offset * 1000)} – ${display(epoch + (offset + duration) * 1000)}.`;
    }
    $('background-note').textContent = text;
  }

  for (const button of pickers) {
    button.addEventListener('click', () => {
      const next = picker === button.dataset.stressPick ? null : button.dataset.stressPick;
      clearPicker();
      picker = next;
      if (picker) {
        button.setAttribute('aria-pressed', 'true');
        activity('Klicka på en riktad väg på kartan.');
      } else activity('');
    });
  }
  for (const button of reverseButtons) {
    button.addEventListener('click', () => {
      const input = document.getElementById(button.dataset.stressReverse);
      const reverse = opposite(input.value);
      if (reverse) {
        input.value = reverse;
        lanes();
      }
    });
  }
  for (const id of ['origin', 'destination']) $(id).addEventListener('input', showFrame);
  for (const id of ['incident-edge', 'incident-kind']) $(id).addEventListener('input', lanes);
  for (const id of ['background', 'offset', 'duration']) $(id).addEventListener('input', backgroundNote);
  $('group-form').addEventListener('submit', event => {
    event.preventDefault();
    const group = {
      id: $('group-id').value.trim() || unique('grupp'),
      origin: $('origin').value.trim(), destination: $('destination').value.trim(), count: number('count'),
      interval_s: number('interval'), style: $('style').value, program: $('vehicle-program').value || null,
    };
    if (!edges.has(group.origin) || !edges.has(group.destination)) return activity('Välj två vägar i SUMO-nätet.');
    if (running()) return send('add_group', { ...group, delay_s: number('first') });
    if (draft.groups.some(item => item.id === group.id)) return activity('Gruppnamnet används redan.');
    draft.groups.push({ ...group, start_s: number('first') });
    activity('');
    listDrafts();
  });
  $('incident-form').addEventListener('submit', event => {
    event.preventDefault();
    const edge = $('incident-edge').value.trim();
    const kind = $('incident-kind').value;
    const selected = Array.from($('lanes').selectedOptions, lane => lane.value);
    if (!edges.has(edge)) return activity('Välj en väg i SUMO-nätet.');
    if (kind === 'accident' && !selected.length) return activity('Välj minst ett körfält.');
    const incident = { id: unique('handelse'), edge, kind, lanes: selected };
    const delay = number('incident-start'), duration = number('incident-duration');
    if (running()) return send('add_incident', { ...incident, delay_s: delay, duration_s: duration });
    draft.incidents.push({ ...incident, start_s: delay, end_s: delay + duration });
    activity('');
    listDrafts();
    showFrame();
  });
  $('program-form').addEventListener('submit', async event => {
    event.preventDefault();
    const name = $('program-id').value.trim();
    const source = $('program-source').value;
    try {
      await request('/validate-program', { source });
      draft.programs[name] = source;
      activity('Program sparat.');
      listDrafts();
    } catch (error) { activity(error.message); }
  });
  $('start').addEventListener('click', () => start());
  $('replay').addEventListener('click', () => start(true));
  $('pause').addEventListener('click', () => send(status?.paused ? 'resume' : 'pause'));
  $('step').addEventListener('click', () => send('step'));
  $('live-rate').addEventListener('change', () => send('speed', Number($('live-rate').value)));
  $('cancel').addEventListener('click', cancel);

  return {
    async open(requestedRunId = null) {
      visible = true;
      panel.hidden = false;
      Render.setStressMode(true);
      const epoch = ++generation;
      if (requestedRunId && requestedRunId !== runId) {
        runId = requestedRunId;
        status = null;
        pending = null;
        results(null);
      }
      notice('Läser SUMO-nätet…');
      try {
        options = await request('/options');
        if (!visible || epoch !== generation) return;
        edges = new Map((options.edges || []).map(edge => [edge.id, edge]));
        directions = new Map();
        const roadOptions = document.createDocumentFragment();
        for (const edge of edges.values()) {
          const key = JSON.stringify([edge.from, edge.to]);
          if (!directions.has(key)) directions.set(key, []);
          directions.get(key).push(edge.id);
          roadOptions.append(new Option(Render.roadName(edge.id) || edge.name, edge.id));
        }
        $('roads').replaceChildren(roadOptions);
        $('count').max = options.vehicle_budget || '';
        $('program-source').value ||= options.starter;
        notice(options.error || 'Välj vägar, lägg till fordon och starta en körning.');
        backgroundNote();
        refresh();
        runId ||= options.latest_run_id;
        if (runId) poll(epoch);
      } catch (error) {
        if (visible && epoch === generation) notice(error.message);
      }
    },
    close() {
      if (!visible) return;
      visible = false;
      panel.hidden = true;
      ++generation;
      clearTimeout(timer);
      clearPicker();
      Render.setStressMode(false);
    },
    pick(id) {
      if (!visible || !picker) return;
      if (!edges.has(id)) return activity('Vägen finns inte i SUMO-nätet.');
      const input = document.getElementById(picker);
      input.value = id;
      clearPicker();
      activity('');
      lanes();
      input.focus();
    },
  };
})();
