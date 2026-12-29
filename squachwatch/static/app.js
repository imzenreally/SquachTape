'use strict';
const $ = id => document.getElementById(id);
let state = null;
let selected = null;
let fingerprint = '';
let detailFingerprint = '';
let boardFingerprint = '';
let mutationPending = false;
const checkedRows = new Set();
let receivedFingerprint = '';
let savedFingerprint = '';
let undoAddresses = [];
let workspacePending = false;
const drafts = new Map();
const aliasSaving = new Set();
const localSaving = new Set();
// Session-only drafts belong to this exact received record and source, not just a MAC.
const draftKey = (r, data = state) => JSON.stringify([data.source, data.identity, data.management && data.management.boot, r.id || null, r.row, r.mac]);
const hostFields = r => ({alias:r.alias, notes:r.local.notes, tags:r.local.tags.join(', '), pinned:r.local.pinned});
const key = record => record.id || `${record.row}|${record.mac}`;
const node = (tag, text, cls) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (cls) element.className = cls;
  return element;
};
function message(text) {
  $('feedback').textContent = text || '';
  $('feedback').hidden = !text;
}
async function post(path, body = {}) {
  const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}
function filteredRecords() {
  if (!state) return [];
  const search = $('search').value.trim().toLowerCase();
  const records = state.records.filter(r =>
    (!$('showHidden').checked && r.local.hidden ? false : true) &&
    (!$('pinnedOnly').checked || r.local.pinned) &&
    (!$('tagFilter').value.trim() || r.local.tags.includes($('tagFilter').value.trim())) &&
    (!search || [r.mac, r.alias, r.type, r.state, r.when, r.local.notes, ...r.local.tags].join(' ').toLowerCase().includes(search)) &&
    (!$('type').value || r.type === $('type').value) &&
    (!$('presence').value || r.state === $('presence').value));
  const sort = $('sort').value;
  return records.sort((a, b) => {
    if (sort === 'rssi' || sort === 'hits') return b[sort] - a[sort] || a.row - b.row;
    if (sort === 'alias') return (a.alias || a.mac).localeCompare(b.alias || b.mac) || a.row - b.row;
    if (sort === 'type') return a.type.localeCompare(b.type) || a.row - b.row;
    return a.row - b.row;
  });
}
// Fixed RSSI display scale, not a range estimate. Keep the exact dBm beside it.
function meter(rssi) {
  const bar = node('span', undefined, 'meter');
  bar.setAttribute('aria-hidden', 'true');
  const lit = Math.round((rssi + 100) / 4);
  for (let i = 0; i < 16; i++) bar.append(node('i', undefined, i < lit ? 'lit' : ''));
  return bar;
}
function summary(data) {
  const rows = data.records;
  const count = n => data.complete ? String(n).padStart(2, '0') : '—';
  $('logTotal').textContent = count(rows.length);
  $('logHere').textContent = count(rows.filter(r => r.state === 'here').length);
  $('logFind').textContent = count(rows.filter(r => r.type === 'AIRTAG').length);
  const age = data.last_received ? ` · ${Math.max(0, Math.floor(data.age_seconds))}s ago` : '';
  const source = !data.complete ? 'No accepted LOG' : data.status === 'snapshot' ? 'OFFLINE SNAPSHOT' :
    data.status === 'live' ? 'Latest LOG' : 'Retained LOG';
  $('feedStatus').textContent = data.status.toUpperCase();
  $('logSource').textContent = source + age + (data.error ? ' · '+data.error : '');

}
function quickState() {
  const pinned = $('pinnedOnly').checked;
  const presence = $('presence').value;
  $('quickAll').setAttribute('aria-pressed', String(!presence && !pinned));
  $('quickHere').setAttribute('aria-pressed', String(presence === 'here' && !pinned));
  $('quickPinned').setAttribute('aria-pressed', String(pinned && !presence));
  $('quickPinned').textContent = 'Pinned ' + state.records.filter(r => r.local.pinned && (!r.local.hidden || $('showHidden').checked)).length;
}
for (const mode of ['All','Here','Pinned']) {
  $('quick'+mode).onclick = () => {
    if (!state) return;
    $('presence').value = mode === 'Here' ? 'here' : '';
    $('pinnedOnly').checked = mode === 'Pinned';
    renderList();
    renderDetail();
  };
}
$('returnFeed').onclick = () => {
  const target = document.querySelector('.record.selected') || $('quickAll');
  target.focus({preventScroll:true});
  target.scrollIntoView({block:'center'});
};
function renderList() {
  if (!state) return;
  quickState();
  const records = filteredRecords();
  const inspected = state.records.find(r => key(r) === selected);
  if (inspected && inspected.local.hidden && !$('showHidden').checked) {selected = null; detailFingerprint = '';}
  $('count').textContent = `${records.length} shown / ${state.records.length} received records`;
  $('records').replaceChildren();
  $('empty').hidden = records.length !== 0;
  $('empty').textContent = state.records.length ? 'No records match these filters.' : 'No received records. Connect to read the board, or start with a private offline snapshot.';
  records.forEach(record => {
    const button = node('button', undefined, 'record' + (key(record) === selected ? ' selected' : ''));
    button.type = 'button';
    button.dataset.kind = record.type;
    button.setAttribute('aria-pressed', String(key(record) === selected));
    const identity = node('span');
    identity.append(node('span', (record.local.pinned ? '★ ' : '') + record.type, 'kind'));
    const confidence = record.confidence_info || {label:'UNKNOWN',source:'not_exported'};
    identity.append(node('span', `Confidence ${confidence.label}`, 'confidence '+confidence.label.toLowerCase()));
    identity.append(node('strong', record.alias || record.mac));
    if (record.alias) identity.append(node('span', 'Local name', 'local-marker'));
    if (record.local.pinned || record.local.hidden || record.local.tags.length) {
      identity.append(node('span', [record.local.pinned ? 'PINNED · local' : '', record.local.hidden ? 'HIDDEN · local' : '', ...record.local.tags.map(t => '#'+t)].filter(Boolean).join(' · '), 'local-marker'));
    }
    if (record.alias) identity.append(node('span', record.mac, 'mac'));
    if (!record.address_valid) identity.append(node('span', 'Address format warning', 'warning'));
    const presence = node('span', record.state, 'state' + (record.state === 'here' ? ' here' : ''));
    presence.append(node('span', record.when, 'time'));
    const signal = node('span', `${record.rssi} dBm`, 'signal');
    signal.append(meter(record.rssi));
    identity.append(node('span', `${record.hits} ${record.hits === 1 ? 'hit' : 'hits'}`, 'hits'));
    button.append(identity, signal, presence);
    button.addEventListener('click', () => {
      selected = key(record); detailFingerprint = '';
      renderList(); renderDetail();
      if (window.matchMedia('(max-width: 900px)').matches) {
        $('returnFeed').focus({preventScroll:true});
        document.querySelector('.inspector').scrollIntoView({block:'start'});
      } else {
        document.querySelector('.record.selected').focus({preventScroll:true});
        if ($('reading').getBoundingClientRect().top < 0) {
          document.querySelector('.inspector').scrollIntoView({block:'start'});
        }
      }
    });
    const wrapper = node('div', undefined, 'record-wrap');
    const checkbox = node('input'); checkbox.type = 'checkbox'; checkbox.className = 'row-select';
    checkbox.setAttribute('aria-label', `Select row ${record.row} · ${record.mac}`);
    checkbox.checked = checkedRows.has(key(record));
    checkbox.addEventListener('change', () => {
      if (checkbox.checked && checkedRows.size >= 100) {checkbox.checked = false; message('Maximum 100 selected rows.'); return;}
      if (checkbox.checked) checkedRows.add(key(record)); else checkedRows.delete(key(record));
      selectionUI();
    });
    wrapper.append(checkbox, button); $('records').append(wrapper);
  });
  selectionUI();
}
function draftConflicts(record) {
  const draft = drafts.get(draftKey(record));
  if (!draft) return [];
  const host = hostFields(record);
  return Object.keys(draft.values).filter(field => draft.base[field] !== host[field] && draft.values[field] !== host[field]);
}
function draftStatus() {
  if (!$('draftStatus')) return;
  const scope = $('detail').dataset.draftKey;
  const record = state.records.find(r => draftKey(r) === scope);
  if (!record) return;
  const draft = drafts.get(scope);
  const fields = draft ? Object.keys(draft.values) : [];
  const conflicts = draftConflicts(record);
  const saving = aliasSaving.has(scope) || localSaving.has(scope);
  const blocked = [conflicts.includes('alias') ? 'Alias Save blocked.' : '', conflicts.some(f => f !== 'alias') ? 'Notes / tags / pin Save blocked.' : ''].filter(Boolean).join(' ');
  $('draftStatus').hidden = !fields.length;
  $('draftStatus').textContent = conflicts.length ?
    `Conflict · host changed ${conflicts.join(', ')}. This record's draft (${fields.join(', ')}) is retained. ${blocked}` :
    `Unsaved browser-session draft: ${fields.join(', ')}. Not saved on host. Reload / closing discards drafts.`;
  $('draftActions').hidden = !fields.length;
  $('draftPolicy').hidden = !fields.length;
  $('keepDraft').hidden = !conflicts.length;
  $('discardDraft').disabled = saving;
  $('keepDraft').disabled = saving;
  $('hostConflict').hidden = !conflicts.length;
  $('hostConflictValues').textContent = JSON.stringify(Object.fromEntries(fields.map(f => [f, hostFields(record)[f]])), null, 2);
  $('aliasForm').querySelector('button').disabled = aliasSaving.has(scope) || conflicts.includes('alias');
  $('localForm').querySelector('button[type=submit]').disabled = localSaving.has(scope) || conflicts.some(f => f !== 'alias');
}
function settleDraft(scope, submitted, data) {
  const draft = drafts.get(scope);
  const record = data.records.find(r => draftKey(r, data) === scope);
  if (draft && record) {
    for (const [field, value] of Object.entries(submitted)) {
      if (draft.values[field] === value) {delete draft.values[field]; delete draft.base[field];}
      else if (Object.prototype.hasOwnProperty.call(draft.values, field)) draft.base[field] = hostFields(record)[field];
    }
    if (!Object.keys(draft.values).length) drafts.delete(scope);
  }
  // Rerender normalized saved values even when the server record is unchanged.
  if ($('detail').dataset.draftKey === scope) detailFingerprint = '';
}
function renderDetail() {
  const record = state.records.find(r => key(r) === selected);
  if (!record) {
    detailFingerprint = '';
    delete $('detail').dataset.draftKey;
    $('detail').replaceChildren(node('h2', 'Record details'), node('p', 'No selected record in the current received log.', 'muted'));
    return;
  }
  const next = JSON.stringify([record, state.capabilities, state.management && state.management.boot, draftKey(record)]);
  if (next === detailFingerprint) return;
  const scope = draftKey(record);
  const sameInspector = $('detail').dataset.draftKey === scope;
  const active = sameInspector && $('detail').contains(document.activeElement) ? document.activeElement : null;
  const focus = active ? {id:active.id, start:active.selectionStart, end:active.selectionEnd} : null;
  const disclosureState = sameInspector ? [...$('detail').querySelectorAll('details')].map(e => [e.className, e.open]) : [];
  const values = {...hostFields(record), ...(drafts.get(scope) || {}).values};
  detailFingerprint = next;
  $('detail').replaceChildren($('detailsTemplate').content.cloneNode(true));
  $('detail').dataset.draftKey = scope;
  $('detailMac').textContent = record.mac;
  $('addressWarning').hidden = record.address_valid;
  const fields = [['Type', record.type], ['RSSI', `${record.rssi} dBm`], ['Hits', record.hits],
    ['Presence', record.state], ['Received time', record.when], ['Date / timezone', 'Not provided'],
    ['Temporary row', record.row], ['Board-issued record ID', record.id || 'Not provided']];
  fields.forEach(([label, value]) => $('fields').append(node('dt', label), node('dd', String(value))));
  const confidence = record.confidence_info || {label:'UNKNOWN', explanation:'Not exported by this source.'};
  $('seen').textContent = `● ${record.state.toUpperCase()} · ${record.when}`;
  $('seen').classList.toggle('here', record.state === 'here');
  $('rowNumber').textContent = `ROW ${record.row}`;
  $('subject').textContent = record.alias ? `${record.alias} · ${record.type}` : record.type;
  $('reading').append(node('span', String(record.rssi)), node('small', ' dBm'));
  $('reading').after(meter(record.rssi));
  $('boardHits').textContent = `${record.hits} board ${record.hits === 1 ? 'hit' : 'hits'}`;
  $('grade').textContent = `Confidence ${confidence.label}`;
  const confidenceBlock = node('section',undefined,'confidence-panel');
  confidenceBlock.append(node('h3',`Sighting confidence · ${confidence.label}`));
  const explanation = node('details', undefined, 'confidence-help');
  explanation.append(node('summary', 'Confidence / source limits'), node('p',confidence.explanation,'muted'));
  confidenceBlock.append(explanation);
  if (record.type === 'FLOCK') confidenceBlock.append(node('p','FLOCK is a category, not a confidence grade. A LOW sighting is not proof of a Flock camera.','warning'));
  $('addressWarning').after(confidenceBlock);
  const info = node('details',undefined,'type-info');
  info.append(node('summary','Upstream INFO · general type context'));
  if (record.type_info) {
    info.append(node('p',record.type_info.explanation),node('p',record.type_info.limitation,'muted'),
      node('p',`Source: SquachWatch ${record.type_info.source_commit.slice(0,12)} · GPLv3. Not the actual match reason.`,'muted'));
  } else info.append(node('p','No pinned general INFO is available for this received type.','muted'));
  const vendor = typeof record.vendor === 'string' ? record.vendor.replace(/[\u0000-\u001f\u007f]/g, c => `\\x${c.charCodeAt(0).toString(16).padStart(2,'0').toUpperCase()}`) : null;
  info.append(node('p',`Vendor: ${vendor !== null ? (vendor || '(empty label from board)') : 'not exported'}. Actual signature/match reason: not exported. No local OUI or name classifier is substituted.`,'muted'));
  $('detail').querySelector('.received-fields').after(info);
  $('aliasInput').value = values.alias;
  $('notesInput').value = values.notes;
  $('tagsInput').value = values.tags;
  $('pinInput').checked = values.pinned;
  for (const [id, field] of [['aliasInput','alias'],['notesInput','notes'],['tagsInput','tags'],['pinInput','pinned']]) {
    $(id).addEventListener(field === 'pinned' ? 'change' : 'input', () => {
      const current = state.records.find(r => draftKey(r) === scope);
      if (!current) return;
      const draft = drafts.get(scope) || {values:{}, base:{}};
      const value = field === 'pinned' ? $(id).checked : $(id).value;
      const host = hostFields(current)[field];
      // A pending submission can replace today's host value. Returning to that
      // value is still a newer edit; retain even empty text / false until settled.
      const savingField = field === 'alias' ? aliasSaving.has(scope) : localSaving.has(scope);
      if (value === host && !savingField) {delete draft.values[field]; delete draft.base[field];}
      else {if (!Object.prototype.hasOwnProperty.call(draft.values, field)) draft.base[field] = host; draft.values[field] = value;}
      if (Object.keys(draft.values).length) drafts.set(scope,draft); else drafts.delete(scope);
      draftStatus();
    });
  }
  $('discardDraft').addEventListener('click', () => {drafts.delete(scope); detailFingerprint = ''; renderDetail();});
  $('keepDraft').addEventListener('click', () => {
    const current = state.records.find(r => draftKey(r) === scope);
    const draft = drafts.get(scope);
    if (current && draft) {for (const field of Object.keys(draft.values)) draft.base[field] = hostFields(current)[field];}
    draftStatus();
  });
  $('toggleHidden').textContent = record.local.hidden ? 'Unhide locally' : 'Hide locally';
  $('localForm').addEventListener('submit', async event => {
    event.preventDefault();
    if (draftConflicts(record).some(f => f !== 'alias') || localSaving.has(scope) || workspacePending) return;
    const raw = {notes:$('notesInput').value, tags:$('tagsInput').value, pinned:$('pinInput').checked};
    localSaving.add(scope); draftStatus();
    try {await localChange([record.mac], {notes:raw.notes, tags:parseTags(raw.tags), pinned:raw.pinned}, {scope, raw});}
    finally {localSaving.delete(scope); draftStatus();}
  });
  $('toggleHidden').addEventListener('click', () => localChange([record.mac], {hidden:!record.local.hidden}));
  $('capReason').textContent = state.capabilities.reason;
  if (state.management && record.id) {
    $('detail').querySelector('.management').open = true;
    const controls = $('detail').querySelector('.write-controls');
    controls.replaceChildren();
    const status = $('detail').querySelector('.management .badge');
    status.textContent = state.capabilities.board_writes ? 'READY' : 'BLOCKED';
    const labels = [['Ignored', String(record.ignored)], ['Matched ignore ID', record.matched_ignore_id || 'None'],
      ['Scope', record.ignore_scope], ['Watched', String(record.watched)], ['Snoozed · read-only', String(record.snoozed)]];
    labels.forEach(([label,value]) => $('fields').append(node('dt',label),node('dd',value)));
    for (const [op,value,label,available] of [
      ['IGNORE',1,'Ignore',record.writable && !record.ignored], ['IGNORE',0,'Unignore',record.writable && record.ignored],
      ['WATCH',1,'Watch',record.watchable && !record.watched], ['WATCH',0,'Unwatch',record.watchable && record.watched]]) {
      const button = node('button',label); button.type = 'button';
      button.disabled = !available || !state.capabilities.board_writes || mutationPending;
      button.dataset.managementAction = 'true';
      button.addEventListener('click',() => manage(op,value,record.id));
      controls.append(button);
    }
    $('detail').querySelector('.management p:last-child').textContent = 'No snooze mutator. Use the board settings panel for alert filter and autoquiet.';
  }
  $('aliasForm').addEventListener('submit', async event => {
    event.preventDefault();
    if (draftConflicts(record).includes('alias') || aliasSaving.has(scope)) return;
    const raw = {alias:$('aliasInput').value};
    aliasSaving.add(scope); draftStatus();
    try {
      const updated = await post('/api/alias', {mac: record.mac, alias:raw.alias});
      settleDraft(scope, raw, updated);
      fingerprint = '';
      update(updated);
      message('Local alias saved on this computer. No board command was sent.');
    } catch (error) {message(error.message);}
    finally {aliasSaving.delete(scope); draftStatus();}
  });
  for (const [cls, open] of disclosureState) {
    const disclosure = [...$('detail').querySelectorAll('details')].find(e => e.className === cls);
    if (disclosure) disclosure.open = open;
  }
  draftStatus();
  if (focus && $(focus.id)) {
    $(focus.id).focus({preventScroll:true});
    if (typeof focus.start === 'number') $(focus.id).setSelectionRange(focus.start, focus.end);
  }
}
function update(data) {
  const received = JSON.stringify(data.records.map(({alias, local, ...r}) => r));
  if (received !== receivedFingerprint) {
    checkedRows.clear(); undoAddresses = []; receivedFingerprint = received;
  }
  state = data;
  const currentDraftKeys = new Set(data.records.map(r => draftKey(r)));
  for (const scope of drafts.keys()) if (!currentDraftKeys.has(scope)) drafts.delete(scope);
  renderSavedFilters();
  summary(data);
  $('status').textContent = data.status.toUpperCase();
  $('status').className = 'badge ' + data.status;
  const who = data.identity ? `${data.identity.board} · ${data.identity.version}` : 'Board identity not yet received';
  const modes = {live: 'USB connected · last successful read is fresh', stale: 'STALE · displayed records are not a fresh read',
    snapshot: 'OFFLINE SNAPSHOT · not live USB data', disconnected: 'DISCONNECTED · any retained records are not live',
    connecting: 'CONNECTING · allow 20 seconds for startup, then WHO / LOG'};
  $('connectionInfo').textContent = `${who} — ${modes[data.status] || data.status}`;
  document.querySelector('.connection-help').classList.toggle('has-error', Boolean(data.error));
  document.querySelector('.connection-help summary').textContent = data.error ? 'Read / management warning · open details' : 'Connection safety / capabilities';
  $('readInfo').textContent = data.last_received ?
    `Read ${Math.max(0, Math.floor(data.age_seconds))}s ago · stale after 60s · see History for collection` :
    (data.source === 'snapshot' ? 'Capture time / date / timezone unknown.' : 'Opening USB may reboot board · no auto-reconnect.');
  $('connect').disabled = data.busy || data.connected || !data.configured;
  $('connect').title = data.configured ? 'Explicitly open one persistent USB connection' : 'Start with --ssh-host or --local-serial to enable USB';
  $('refresh').disabled = data.busy || !data.connected;
  $('disconnect').disabled = data.busy || !data.connected;
  $('notice').textContent = (data.error ? `${data.error} ` : '') + data.capabilities.reason;
  if (data.busy) $('notice').textContent = 'Read / connection operation in progress. Do not reopen USB. ' + $('notice').textContent;
  const next = JSON.stringify(data.records);
  if (fingerprint !== next) {
    fingerprint = next;
    const oldType = $('type').value;
    $('type').replaceChildren(new Option('All types', ''));
    [...new Set(data.records.map(r => r.type))].sort().forEach(type => $('type').append(new Option(type, type)));
    if ([...$('type').options].some(o => o.value === oldType)) $('type').value = oldType;
    if (!data.records.some(r => key(r) === selected)) {
      selected = data.records.length ? key(data.records[0]) : null;
      detailFingerprint = '';
    }
    renderList();
  }
  renderDetail();
  renderManagement();
  selectionUI();
  stateOffline = false;
  showCollection();
}

function renderManagement() {
  const m = state.management;
  $('boardPanel').hidden = !m;
  if (!m) return;
  const ready = state.capabilities.board_writes && !mutationPending;
  $('managementBadge').textContent = ready ? 'READY · SQM1' : 'BLOCKED';
  $('managementInfo').textContent = m.consistency + (m.boot ? ` Boot ${m.boot}.` : ' No validated boot token.');
  $('mutationOutcome').textContent = m.outcome ? `${m.outcome.outcome.toUpperCase()} · ${m.outcome.message}` : 'No mutation requested. A 202 response is pending, never a success confirmation.';
  const current = m.state;
  $('saveFilter').disabled = !ready;
  $('saveAutoquiet').disabled = !ready;
  $('clearWatch').disabled = !ready || !current || !current.watch.id;
  $('alertFilter').disabled = !ready;
  $('autoquiet').disabled = !ready;
  const next = JSON.stringify([current,ready]);
  if (next === boardFingerprint) return;
  boardFingerprint = next;
  if (!current) return;
  if (document.activeElement !== $('alertFilter')) $('alertFilter').value = current.settings.alert_filter;
  if (document.activeElement !== $('autoquiet')) $('autoquiet').value = current.settings.autoquiet;
  $('watchTarget').textContent = current.watch.id || 'No current watch';
  $('ignoreRecords').replaceChildren();
  if (!current.ignores.length) $('ignoreRecords').append(node('p','No stored ignore records.','muted'));
  current.ignores.forEach(record => {
    const item = node('div',undefined,'ignore-record');
    const button = node('button','Remove ignore'); button.type = 'button';
    button.disabled = !ready; button.dataset.managementAction = 'true';
    button.addEventListener('click',() => manage('IGNORE',0,record.id));
    item.append(node('span',record.id,'address'),button); $('ignoreRecords').append(item);
  });
  $('snoozeRecords').replaceChildren();
  if (!current.snoozes.length) $('snoozeRecords').append(node('p','No snooze records at capture.'));
  current.snoozes.forEach(r => $('snoozeRecords').append(node('p',`${r.mac_hex} · ${r.always ? 'always' : r.remaining_ms_at_capture+' ms remaining at capture'}`)));
}
async function manage(op,value,id) {
  if (!state.management || !state.capabilities.board_writes || mutationPending) {
    message('Management blocked. Refresh explicitly for fresh capabilities and state.'); return;
  }
  const m = state.management;
  const payload = {op,value,boot:m.boot};
  if (id) payload.id = id;
  if (op === 'WATCH') payload.expected_watch_id = m.state.watch.id;
  const scope = op === 'WATCH' ? `Session-only watch. Current target: ${m.state.watch.id || 'none'}. This may replace or clear the single slot.` :
    op === 'IGNORE' ? 'Ignore is MAC-global and reverse-compatible, not device ownership. Unignore removes the exact matched storage record.' :
    'This changes a persistent board alert setting; unchanged_unverified does not establish durability.';
  if (!window.confirm(`${op} ${id || ''} → ${value}?\n${scope}\nWait for acknowledgement AND independent read-back. Never retry an unknown outcome.`)) return;
  mutationPending = true;
  document.querySelectorAll('[data-management-action],#saveFilter,#saveAutoquiet,#clearWatch').forEach(b => b.disabled = true);
  try {
    const response = await post('/api/manage',payload);
    message('Request accepted: '+response.outcome+'. Not confirmed until acknowledgement and read-back.');
    const result = await fetch('/api/state'); update(await result.json());
  } catch (error) {message(error.message);}
  finally {mutationPending = false; detailFingerprint = ''; boardFingerprint = '';}
}
$('saveFilter').addEventListener('click',() => manage('ALERT_FILTER',Number($('alertFilter').value)));
$('saveAutoquiet').addEventListener('click',() => manage('AUTOQUIET',Number($('autoquiet').value)));
$('clearWatch').addEventListener('click',() => {
  if (state.management && state.management.state.watch.id) manage('WATCH',0,state.management.state.watch.id);
});
async function poll() {
  try {
    const response = await fetch('/api/state', {cache: 'no-store'});
    if (!response.ok) throw new Error(`Local server returned HTTP ${response.status}`);
    update(await response.json());
  } catch (error) {
    $('status').textContent = 'APP OFFLINE'; $('status').className = 'badge';
    $('feedStatus').textContent = 'OFFLINE';
    $('logSource').textContent = state?.complete ? 'Retained LOG · app offline' : 'App offline';
    stateOffline = true;
    showCollection();
    $('connectionInfo').textContent = 'Local app unreachable. Displayed records are not live.';
    ['connect', 'refresh', 'disconnect'].forEach(id => $(id).disabled = true);
    document.querySelectorAll('[data-management-action],#saveFilter,#saveAutoquiet,#clearWatch,#alertFilter,#autoquiet').forEach(b => b.disabled = true);
    message(error.message);
  } finally {setTimeout(poll, 2000);}
}
['search', 'type', 'presence', 'sort', 'tagFilter', 'pinnedOnly', 'showHidden'].forEach(id => $(id).addEventListener(['search','tagFilter'].includes(id) ? 'input' : 'change', () => {renderList(); renderDetail();}));
['connect', 'refresh', 'disconnect'].forEach(action => $(action).addEventListener('click', async () => {
  if (action === 'connect' && !window.confirm('Opening USB may reboot the board. Open one persistent read-only connection?')) return;
  $(action).disabled = true;
  try {
    message('');
    await post(`/api/${action}`);
    const response = await fetch('/api/state'); update(await response.json());
  } catch (error) {message(error.message);}
}));
const parseTags = value => value.split(',').map(t => t.trim()).filter(Boolean);
const selectedRecords = () => state ? state.records.filter(r => checkedRows.has(key(r))) : [];
function selectionUI() {
  $('selectionInfo').textContent = `${checkedRows.size} selected (including outside filters). Maximum 100 per action. Tags replace existing selected tags.`;
  const hidden = state ? state.records.filter(r => r.local.hidden).length : 0;
  $('localTools').querySelector('summary').textContent = `Computer-local workspace · filters / bulk actions${checkedRows.size ? ' · '+checkedRows.size+' selected' : ''}${hidden ? ' · '+hidden+' hidden locally' : ''}`;
  ['tagSelected','hideSelected','unhideSelected','exportSelectedJson','exportSelectedCsv','clearSelection'].forEach(id => $(id).disabled = !checkedRows.size || workspacePending);
  $('undoHide').disabled = !undoAddresses.length || workspacePending;
  $('selectShown').disabled = workspacePending || !state || !filteredRecords().length;
}
async function localChange(addresses, changes, draftCommit = null) {
  if (workspacePending) return;
  workspacePending = true; selectionUI();
  const newlyHidden = changes.hidden === true ? addresses.filter(a => state.records.some(r => r.mac === a && !r.local.hidden)) : [];
  try {
    const data = await post('/api/workspace', {addresses, changes});
    if (changes.hidden === true) undoAddresses = newlyHidden;
    if (draftCommit) settleDraft(draftCommit.scope, draftCommit.raw, data);
    update(data);
    message(changes.hidden === true ? 'Hidden locally. No records deleted or board alerts suppressed. Undo last hide is in workspace tools.' : 'Computer-local workspace saved on dashboard host. No board command sent.');
    return true;
  } catch (error) {message(error.message); return false;}
  finally {workspacePending = false; selectionUI();}
}
const addressesForSelection = () => [...new Set(selectedRecords().map(r => r.mac))];
$('selectShown').addEventListener('click', () => {
  const shown = filteredRecords();
  const union = new Set([...checkedRows, ...shown.map(key)]);
  if (union.size > 100) {message('More than 100 rows. Narrow the filters before selecting shown.'); return;}
  shown.forEach(r => checkedRows.add(key(r))); renderList();
});
$('clearSelection').addEventListener('click', () => {checkedRows.clear(); renderList();});
$('tagSelected').addEventListener('click', () => localChange(addressesForSelection(), {tags:parseTags($('bulkTags').value)}));
$('hideSelected').addEventListener('click', () => localChange(addressesForSelection(), {hidden:true}));
$('unhideSelected').addEventListener('click', () => localChange(addressesForSelection(), {hidden:false}));
$('undoHide').addEventListener('click', async () => {
  if (await localChange([...undoAddresses], {hidden:false})) {undoAddresses = []; selectionUI();}
});
async function exportSelected(format) {
  const rows = selectedRecords().map(r => ({row:r.row, mac:r.mac}));
  try {
    const response = await fetch('/api/export-selected', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({rows, format})});
    if (!response.ok) {const error = await response.json(); throw new Error(error.error);}
    const url = URL.createObjectURL(await response.blob());
    const a = node('a'); a.href = url; a.download = `squachwatch-selected.${format}`; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    message(`${rows.length} selected received rows exported. Export all remains separate and includes hidden records.`);
  } catch (error) {message(error.message);}
}
$('exportSelectedJson').addEventListener('click', () => exportSelected('json'));
$('exportSelectedCsv').addEventListener('click', () => exportSelected('csv'));
function currentFilters() {
  return {search:$('search').value,type:$('type').value,presence:$('presence').value,sort:$('sort').value,
    show_hidden:$('showHidden').checked,tag:$('tagFilter').value,pinned_only:$('pinnedOnly').checked};
}
function applyFilters(f) {
  for (const id of ['search','type','presence','sort']) {
    if (id === 'type' && ![...$('type').options].some(o => o.value === f.type)) $('type').append(new Option(f.type, f.type));
    $(id).value = f[id];
  }
  $('showHidden').checked = f.show_hidden; $('tagFilter').value = f.tag; $('pinnedOnly').checked = f.pinned_only;
  renderList(); renderDetail();
}
function renderSavedFilters() {
  const next = JSON.stringify(state.saved_filters);
  if (savedFingerprint === next) return;
  savedFingerprint = next;
  const previous = $('savedFilters').value;
  $('savedFilters').replaceChildren(new Option('Choose saved filter', ''));
  Object.keys(state.saved_filters).sort().forEach(name => $('savedFilters').append(new Option(name, name)));
  if (Object.hasOwn ? Object.hasOwn(state.saved_filters, previous) : Object.prototype.hasOwnProperty.call(state.saved_filters, previous)) $('savedFilters').value = previous;
}
async function saveLocalFilter(remove) {
  const name = remove ? $('savedFilters').value : $('filterName').value.trim();
  if (!name) {message('Choose or enter a filter name.'); return;}
  if (!remove && Object.prototype.hasOwnProperty.call(state.saved_filters, name) && !window.confirm(`Replace saved filter ${name}?`)) return;
  try {
    update(await post('/api/filters', {name, filter:remove ? null : currentFilters()}));
    if (!remove) $('savedFilters').value = name;
    message(remove ? 'Saved filter deleted locally.' : 'Current filters saved on dashboard host. Apply explicitly after reload.');
  } catch (error) {message(error.message);}
}
$('saveLocalFilter').addEventListener('click', () => saveLocalFilter(false));
$('deleteSaved').addEventListener('click', () => saveLocalFilter(true));
$('applySaved').addEventListener('click', () => {
  const f = state.saved_filters[$('savedFilters').value]; if (f) applyFilters(f);
});
$('resetFilters').addEventListener('click', () => applyFilters({search:'',type:'',presence:'',sort:'row',show_hidden:false,tag:'',pinned_only:false}));
// Host-only collection. Keep status polling separate from USB and the item editor.
let collection, collectionFailure = '', stateOffline = true, pending = false;
let collectionEpoch = 0, intervalEdited = false, historyKey, itemsKey, editing;
function view(name) {
  for (const pane of ['log','history','lists']) {
    $(pane+'View').hidden = pane !== name;
    if (pane !== 'log') $(pane+'Nav').setAttribute('aria-pressed', String(pane === name));
  }
}
for (const name of ['history','lists']) $(name+'Nav').onclick = () => view(name);
document.querySelectorAll('.section-nav a').forEach(a => a.addEventListener('click', () => view('log')));
window.addEventListener('hashchange', () => view('log'));

function populate(id, rows, build, empty) {
  $(id).replaceChildren(...(rows.length ? rows.map(build) : [node('p',empty,'muted')]));
}
function entry(title, detail, warning = false) {
  const box = node('article');
  box.append(node('h3',title,warning ? 'warning' : ''), node('p',detail));
  return box;
}
function timedEntry(row, title, detail) {
  const box = entry(title,detail);
  box.append(node('p','First '+row.first_seen,'muted'),node('p','Last  '+row.last_seen,'muted'));
  return box;
}
function renderHistory(c) {
  const next = JSON.stringify([c.events,c.observations,c.categories,c.retention,c.last_success,c.last_attempt]);
  if (historyKey === next) return;
  historyKey = next;
  $('lastRead').textContent = 'Accepted · '+(c.last_success || 'none retained');
  $('lastAttempt').textContent = 'Attempt  · '+(c.last_attempt || 'none retained');
  const caps = c.retention;
  $('caps').textContent = `Retention · ${caps.days} days / ${caps.observations} signatures / ${caps.events} events · startup CLI only`;
  $('signatureTotal').textContent = `Categories / ${c.observation_count} retained signatures`;
  populate('categories',c.categories,r => timedEntry(r,r.label,`${r.observations} signatures · ${r.addresses} addresses`),'No retained categories.');
  populate('events',c.events,e => entry(`${e.kind.toUpperCase()} · ${e.at}`,e.detail,!['start','read','stop'].includes(e.kind)),'No retained events.');
  populate('signatures',c.observations,r => timedEntry(r,`${r.type} · ${r.mac}`,
    `${r.reads} reads · ${r.hits} hits · ${r.rssi} dBm · ${r.state} · board: ${r.when}`),'No retained rows.');
}
const targetLabel = r => [r.type,r.mac].filter(Boolean).join(' · ') || 'Unlinked';
function itemCard(item, source) {
  const equipment = item.kind === 'equipment';
  const card = entry(item.name,`${equipment ? 'Manually verified' : item.kind} · ${targetLabel(item)}`);
  if (!equipment) {
    const matches = state?.records.filter(r => r.type === item.type && (item.kind === 'category' || r.mac === item.mac));
    const result = state?.complete ? `${matches.length} matching rows` : 'Match unknown';
    card.append(node('p',`${source} · ${result}`,source === 'FRESH' ? 'fresh' : 'warning'));
  }
  const actions = node('div',undefined,'controls');
  for (const label of ['Edit','Delete']) {
    const button = node('button',label);
    button.onclick = () => label === 'Edit' ? openItem(item.kind,item) : deleteItem(item);
    actions.append(button);
  }
  card.append(actions);
  return card;
}
function renderItems(c) {
  const source = stateOffline ? 'STALE / APP OFFLINE' : !state.complete ? 'NO ACCEPTED LOG' :
    state.status === 'snapshot' ? 'OFFLINE SNAPSHOT' : state.status === 'live' ? 'FRESH' :
    state.status === 'stale' ? 'STALE' : 'STALE / '+state.status.toUpperCase();
  const next = JSON.stringify([source,c.items,state?.complete,state?.records.map(r => [r.type,r.mac])]);
  if (itemsKey === next) return;
  itemsKey = next;
  $('matchSource').textContent = `Latest accepted LOG · ${source}`;
  populate('equipment',c.items.filter(i => i.kind === 'equipment'),itemCard,'No equipment saved.');
  populate('watches',c.items.filter(i => i.kind !== 'equipment'),i => itemCard(i,source),'No local watches.');
}
function changed(item) {
  return item && JSON.stringify(collection.items.find(i => i.id === item.id)) !== JSON.stringify(item);
}
function showCollection() {
  const c = collection;
  const blocked = !c || pending || !!collectionFailure;
  $('collectionWarning').hidden = !collectionFailure;
  $('collectionWarning').textContent = collectionFailure;
  $('startCapture').disabled = blocked || stateOffline || state?.busy || !state?.connected || !c.can_start;
  $('stopCapture').disabled = pending || (!collectionFailure && !c?.running);
  $('interval').disabled = blocked || c.running;
  if (c) {
    if (!intervalEdited && document.activeElement !== $('interval')) $('interval').value = c.interval_seconds;
    const status = collectionFailure ? 'UNKNOWN' : c.status.toUpperCase();
    $('historyNav').textContent = collectionFailure ? 'HIST ?' : c.running ? 'HIST ON' : 'HISTORY';
    $('historyNav').classList.toggle('active-capture',c.running || !!collectionFailure);
    const cadence = c.running && !collectionFailure ? ` · ON / ${c.interval_seconds}s` : '';
    $('captureState').textContent = status + cadence + (c.error ? ' · '+c.error : '');
    renderHistory(c);
    renderItems(c);
  }
  document.querySelectorAll('#listsView button').forEach(b => b.disabled = blocked);
  const conflict = changed(editing?.item);
  $('saveItem').disabled = blocked || !!conflict;
  if (conflict) $('itemError').textContent = 'Host item changed or was deleted. Your draft is preserved. Cancel and reopen to review.';
}
async function pollCollection() {
  const epoch = collectionEpoch;
  try {
    if (pending) return;
    const response = await fetch('/api/collection',{cache:'no-store'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (epoch !== collectionEpoch) return;
    collection = data;
    collectionFailure = '';
  } catch (error) {
    if (epoch === collectionEpoch) collectionFailure = `Host lists and history stale · collection status unknown · ${error.message}`;
  } finally {
    showCollection();
    setTimeout(pollCollection,2000);
  }
}
async function hostChange(path,body,feedback) {
  if (pending) return false;
  pending = true;
  collectionEpoch++;
  $(feedback).textContent = 'Sending…';
  showCollection();
  try {
    collection = await post(path,body);
    collectionFailure = '';
    $(feedback).textContent = '';
    return true;
  } catch (error) {
    $(feedback).textContent = `Not confirmed · ${error.message}`;
    return false;
  } finally {
    pending = false;
    showCollection();
  }
}
$('interval').oninput = () => { intervalEdited = true; };
$('captureForm').onsubmit = async e => {
  e.preventDefault();
  if ($('startCapture').disabled) return;
  if (await hostChange('/api/collection/start',{interval_seconds:$('interval').valueAsNumber},'captureResult')) intervalEdited = false;
};
$('stopCapture').onclick = () => hostChange('/api/collection/stop',{},'captureResult');

// Freeze options for this explicit edit; never substitute another row during polling.
function openItem(kind,item = null) {
  editing = {kind,item};
  $('editorTitle').textContent = `${item ? 'Edit' : 'Add'} ${kind}${kind === 'equipment' ? '' : ' watch'}`;
  $('itemName').value = item?.name || '';
  $('itemError').textContent = $('listResult').textContent = '';
  $('verifyLabel').hidden = kind !== 'equipment';
  $('verified').required = kind === 'equipment';
  const options = new Map();
  const add = target => options.set(JSON.stringify(target),targetLabel(target));
  if (kind === 'equipment') add({});
  if (kind === 'category') collection.types.forEach(type => add({type}));
  else {
    const current = ['usb','snapshot'].includes(state?.source) ? state.records : [];
    for (const {type,mac} of [...current,...collection.observations]) add({type,mac});
  }
  const original = item?.mac ? {type:item.type,mac:item.mac} : item?.type ? {type:item.type} : {};
  if (item) add(original);
  const select = $('itemTarget');
  select.replaceChildren();
  if (kind !== 'equipment') select.append(new Option(options.size ? 'Choose a target' : 'No received rows',''));
  select.required = true;
  for (const [value,label] of options) select.append(new Option(label,value));
  if (item) select.value = JSON.stringify(original);
  select.onchange = () => {
    $('targetText').textContent = options.get(select.value) || '';
    $('verified').checked = false;
  };
  select.onchange();
  showCollection();
  $('editor').showModal();
}
document.querySelectorAll('[data-add]').forEach(b => b.onclick = () => openItem(b.dataset.add));
$('cancelItem').onclick = () => $('editor').close();
$('editor').oncancel = e => { if (pending) e.preventDefault(); };
$('editor').onclose = () => { if (!$('editor').open) editing = null; };
$('itemForm').onsubmit = async e => {
  e.preventDefault();
  if ($('saveItem').disabled || changed(editing.item)) return;
  const {kind,item} = editing;
  const body = {kind,name:$('itemName').value,...JSON.parse($('itemTarget').value)};
  if (item) body.id = item.id;
  if (kind === 'equipment') body.verified = $('verified').checked;
  $('itemFields').disabled = true;
  try {
    if (await hostChange('/api/items',body,'itemError')) {
      $('editor').close();
      $('listResult').textContent = 'Saved on dashboard host.';
    }
  } finally { $('itemFields').disabled = false; }
};
async function deleteItem(item) {
  if (changed(item) || !window.confirm(`Delete local ${item.kind}: ${item.name} · ${targetLabel(item)}?`)) return;
  if (await hostChange('/api/items/delete',{id:item.id},'listResult')) $('listResult').textContent = 'Deleted from dashboard host.';
}
pollCollection();
poll();
