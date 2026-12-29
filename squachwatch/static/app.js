'use strict';
const $ = id => document.getElementById(id);
let state = null;
let stateEpoch = 0, pollTimer, checkingState = false;
let selected = null;
let fingerprint = '';
let detailFingerprint = '';
let boardFingerprint = '';
let mutationPending = false;
const checkedRows = new Set();
let exactPair = null;
const inPair = r => !exactPair || (r.type === exactPair.type && r.mac === exactPair.mac);
let receivedFingerprint = '';
let savedFingerprint = '';
let undoAddresses = [];
let workspacePending = false;
const drafts = new Map();
const aliasSaving = new Set();
const localSaving = new Set();
// Session-only drafts belong to this exact received record and source, not just a MAC.
const draftKey = (r, data = state) => JSON.stringify([data.source, data.identity, data.management && data.management.boot, data.management ? r.id || null : null, r.row, r.mac]);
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
async function post(path, body = {}, signal) {
  const response = await fetch(path, {signal, method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}
// Only /state binds the board snapshot to a LOG and a known read age.
// Never revive an older Trust response or infer a match from a type/address.
let boardRead = {}, boardExpiry;
const unknown = 'unavailable';
const yesNo = flag => flag===true ? 'yes' : flag===false ? 'no' : unknown;
const countValue = n => Number.isSafeInteger(n) && n>=0 ? n : unknown;
function boardSummary() {
  const b=state?.board;
  if (!stateOffline && state?.board_refreshing===true) {
    return {badge:'REFRESHING',text:'USB read in progress · Board details pending · Writes blocked'};
  }
  const stale=stateOffline || state?.status==='stale' || (b?.available && state.status!=='live');
  const unavailable={badge:stale?'STALE':'UNAVAILABLE',
    text:'Station verification, Ignore, Watch and settings UNKNOWN · Writes blocked'};
  if (stale || b?.available!==true) return unavailable;
  if (b.verified!==true || b.station_verified!==true || b.writes!==false || !['office-r1','office-r2','office-r3','office-r4'].includes(b.build)) {
    const station=b.station_verified===false?'Station unverified':'Station verification UNKNOWN';
    return {badge:'UNVERIFIED',text:station+' · Ignore, Watch and settings UNKNOWN · Writes blocked'};
  }
  const filter=b.settings?.alert_filter, quiet=b.settings?.autoquiet;
  const levels=['all','medium and above','high only'];
  const fields=[['Alert filter',[0,1,2].includes(filter)?`${filter} (${levels[filter]})`:unknown],
    ['Autoquiet',quiet===0?'0 (off)':[5,10].includes(quiet)?`${quiet} alerts`:unknown],
    ['Ignore count',countValue(b.ignore_count)],
    ['Watch',b.watch_active===true?'active':b.watch_active===false?'inactive':unknown],
    ['Matched',countValue(b.matched_count)],['Vendor data',b.vendor_available===true?'available':b.vendor_available===false?'not supplied':unknown]];
  if ('ignore_capacity' in b) fields.push(['Ignore capacity',countValue(b.ignore_capacity)]);
  if ('snooze_count' in b) fields.push(['Snooze count',countValue(b.snooze_count)]);
  if ('watch_radio' in b && b.watch_radio!=null) {
    fields.push(['Watch radio',typeof b.watch_radio==='string' && /^(ble|wifi)$/i.test(b.watch_radio) ? b.watch_radio : unknown]);
  }
  const partial=b.partial===true || b.matched_count!==state.records.length || fields.some(([,v])=>v===unknown);
  return {verified:true, vendors:b.vendor_available===true, badge:partial?'PARTIAL':'VERIFIED',
    text:`Station verified · ${b.build} · Read only · Writes blocked\n`+fields.map(pair=>pair.join(': ')).join(' · ')+
      (['office-r3','office-r4'].includes(b.build)?'\nDetection details match the log. Watch and suppression remain live.':
       b.build==='office-r2'?'\nRows sampled separately; not an atomic snapshot. Suppression reflects live RAM only.':'\nThe CYD sends device details in pages. They may be newer than the log.')};
}
function vendorOf(r) {
  const legacy=state?.management?.ready && !stateOffline && state.status==='live';
  if (!(boardRead.vendors || legacy) || typeof r?.vendor!=='string' || !r.vendor.trim()) return '';
  return safeVendor(r.vendor);
}
function safeVendor(vendor) {
  if (typeof vendor!=='string' || /(?:[0-9a-f]{16}|(?:d:[0-9]+:|i:|w:(?:ble|wifi):)[0-9a-f]{12})/i.test(vendor)) return '';
  return vendor.replace(/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g,
    c => (c.charCodeAt(0)>255?'\\u':'\\x')+c.charCodeAt(0).toString(16).padStart(2,'0').toUpperCase());
}
const kindLabel = r => [r.type,vendorOf(r)].filter(Boolean).join(' · ');
const displayLabel = r => [r.alias,kindLabel(r)].filter(Boolean).join(' · ');
function confidenceOf(r) {
  if (state.management && r.confidence_info) return r.confidence_info;
  if (boardRead.verified && [0,1,2].includes(r.board_confidence)) {
    const label=['LOW','MEDIUM','HIGH'][r.board_confidence];
    return {label,explanation:r.confidence_info?.label===label ? r.confidence_info.explanation : 'Reported by the board for this sighting.'};
  }
  return {label:'UNKNOWN',explanation:'No verified confidence available for this sighting.'};
}
function boardFlags(r) {
  return `Ignored: ${yesNo(boardRead.verified && r ? r.board_ignored : null)} · Watched: ${yesNo(boardRead.verified && r ? r.board_watched : null)}`;
}
function recordBoardInfo(r) {
  const rows=[boardRead.text,boardRead.usb,boardFlags(r)].filter(Boolean);
  if (boardRead.verified) {
    if ('board_type_code' in r) rows.push(`Type code: ${countValue(r.board_type_code)}`);
    if ('board_snoozed' in r) rows.push(`Snoozed: ${yesNo(r.board_snoozed)}`);
    if ('board_snooze_always' in r) rows.push(`Snooze always: ${yesNo(r.board_snooze_always)}`);
    if ('board_snooze_remaining_ms' in r) {
      const ms=countValue(r.board_snooze_remaining_ms);
      rows.push(`Snooze remaining: ${ms===unknown ? unknown : ms+' ms at capture'}`);
    }
    if ('board_watchable' in r || 'board_writable' in r) {
      rows.push('Device capability only, not permission');
      if ('board_watchable' in r) rows.push(`Watchable: ${yesNo(r.board_watchable)}`);
      if ('board_writable' in r) rows.push(`Writable: ${yesNo(r.board_writable)}`);
    }
  }
  if (boardRead.verified && ['office-r2','office-r3','office-r4'].includes(state.board.build) && 'board_channel' in r) {
    rows.push(`Channel: ${countValue(r.board_channel)}`);
    const units=r.board_restored===true?'epoch seconds (restored)':'wrapping uptime ms';
    rows.push(`First seen (raw): ${countValue(r.board_first_seen_raw)} ${units}`);
    rows.push('Name and alert queue: not provided');
  } else rows.push('Channel, name and alert queue: not provided');
  return rows.join('\n');
}
function usbSummary() {
  const h=state.usb_health;
  if (stateOffline || (!h?.attempts && !boardRead.verified && !state.board_refreshing)) return '';
  const status=boardRead.badge==='VERIFIED'?'COMPLETE':boardRead.badge;
  const coverage=boardRead.verified ? ` · ${countValue(state.board.matched_count)}/${state.records.length} LOG rows matched` : '';
  const heading=`USB board details: ${status}${coverage}`;
  if (!h?.attempts) return heading;
  const n=k=>countValue(h[k]);
  return `${heading}\nThis connection: ${n('attempts')} attempts · ${n('verified')} complete · ${n('partial')} partial · ${n('failed')} failed\n`+
    `${h.unit==='rows' || ['office-r2','office-r3','office-r4'].includes(state.board?.build)?'Rows':'Pages'}: ${n('pages_ok')} OK · ${n('pages_failed')} missed · ${n('retries')} retries · ${n('recovered')} recovered\nLast attempt: ${n('last_ms')} ms`+
    (h.reason && h.stage ? ` · ${h.stage.replaceAll('_',' ')}: ${h.reason.replaceAll('_',' ')}\nRow checksum errors: ${h.crc_events || 0} · No bytes: ${h.diag_silence || 0} · Count changes: ${(h.diag_log_growth || 0)+(h.diag_count_change || 0)}` : '');
}
let vendorExpiry, stateAt, stateDisplayedAt;
function historicalVendor(record) {
  clearTimeout(vendorExpiry);
  if (!boardRead.verified || state.board.partial!==true || state.busy || record.vendor!=null ||
      !Array.isArray(state.last_known) || !Number.isFinite(state.last_received)) return '';
  const prior=state.last_known.find(v=>v.row===record.row);
  if (!Number.isFinite(prior?.received) || prior.received>state.last_received) return '';
  const left=(60-state.age_seconds-(state.last_received-prior.received))*1000-(performance.now()-stateDisplayedAt);
  const label=safeVendor(prior.vendor);
  if (left<=0 || !label) return '';
  vendorExpiry=setTimeout(renderDetail,Math.ceil(left));
  return `Last known vendor: ${label} · Historical only, not current · LOG received ${new Date(prior.received*1000).toISOString()}`;
}
function renderBoardRead() {
  clearTimeout(boardExpiry);
  boardRead=boardSummary();
  if (boardRead.verified) {
    // A slow or failed next poll must not extend a verified snapshot.
    const snapshot=state, epoch=stateEpoch;
    boardExpiry=setTimeout(()=>{
      if (state===snapshot && !stateOffline) update({...snapshot,status:'stale',age_seconds:null},epoch);
    },(60-state.age_seconds)*1000+1);
  }
  const usb=usbSummary();
  $('scanUsb').hidden=!usb;
  $('scanUsb').textContent=usb;
  boardRead.usb=usb;
  const text=`${boardRead.badge} · ${boardRead.text}`+(usb?'\n'+usb:'');
  $('trustBoard').textContent=text;
  $('deviceBoard').hidden=!!state.management || !state.board;
  $('deviceBoard').textContent=text;
}
function filteredRecords() {
  if (!state) return [];
  const search = $('search').value.trim().toLowerCase();
  const records = state.records.filter(r =>
    inPair(r) &&
    (!$('showHidden').checked && r.local.hidden ? false : true) &&
    (!$('pinnedOnly').checked || r.local.pinned) &&
    (!$('tagFilter').value.trim() || r.local.tags.includes($('tagFilter').value.trim())) &&
    (!search || [r.mac, r.alias, r.type, vendorOf(r), r.state, r.when, r.local.notes, ...r.local.tags].join(' ').toLowerCase().includes(search)) &&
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
function readAge(seconds) {
  return Number.isFinite(seconds) && seconds >= 0 ? `${Math.floor(seconds)}s ago` : 'age unknown';
}
function summary(data) {
  const rows = data.records;
  const count = n => data.complete ? String(n).padStart(2, '0') : '—';
  $('logTotal').textContent = count(rows.length);
  $('logHere').textContent = count(rows.filter(r => r.state === 'here').length);
  $('logFind').textContent = count(rows.filter(r => r.type === 'AIRTAG').length);
  const age = data.last_received != null ? ` · ${readAge(data.age_seconds)}` : '';
  const source = !data.complete ? 'No accepted LOG' : data.status === 'snapshot' ? 'OFFLINE SNAPSHOT' :
    data.status === 'live' ? 'Latest LOG' : 'Retained LOG';
  $('feedStatus').textContent = data.status==='live' ? 'READ OK' : data.status.toUpperCase();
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
  if (exactPair) {
    const shown = new Set(records.map(key));
    for (const id of checkedRows) if (!shown.has(id)) checkedRows.delete(id);
    if (!shown.has(selected)) selected = records.length ? key(records[0]) : null;
  }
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
    identity.append(node('span', (record.local.pinned ? '★ ' : '') + kindLabel(record), 'kind'));
    const confidence = confidenceOf(record);
    identity.append(node('span', `Confidence ${confidence.label}`, 'confidence '+confidence.label.toLowerCase()));
    identity.append(node('strong', record.alias || record.mac),trustChip(record));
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
  const historical=historicalVendor(record);
  const next = JSON.stringify([record, boardRead, historical, state.capabilities, state.management && state.management.boot, draftKey(record)]);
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
  $('detailMac').after(action('Trust Center',()=>showTrust(record)));
  $('addressWarning').hidden = record.address_valid;
  const fields = [['Type', record.type], ['RSSI', `${record.rssi} dBm`], ['Hits', record.hits],
    ['Presence', record.state], ['Received time', record.when], ['Date / timezone', 'Not provided'],
    ['Temporary row', record.row], ['Vendor', vendorOf(record) || unknown]];
  fields.forEach(([label, value]) => $('fields').append(node('dt', label), node('dd', String(value))));
  const confidence = confidenceOf(record);
  $('seen').textContent = `● ${record.state.toUpperCase()} · ${record.when}`;
  $('seen').classList.toggle('here', record.state === 'here');
  $('rowNumber').textContent = `ROW ${record.row}`;
  $('subject').textContent = displayLabel(record);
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
  const vendor = vendorOf(record);
  info.append(node('p',`Vendor: ${vendor || unknown}. Actual signature/match reason: not exported. No local OUI or name classifier is substituted.`,'muted'));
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
  if (!state.management) {
    const panel=$('detail').querySelector('.management');
    panel.querySelector('.badge').textContent=boardRead.badge;
    $('recordBoard').textContent=recordBoardInfo(record);
    $('lastVendor').textContent=historical;
    $('lastVendor').hidden=!historical;
    if (state.board?.available) $('capReason').textContent='Local labels never suppress board alerts.';
    if (boardRead.verified && !sameInspector) panel.open=true;
  } else if (record.id) {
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
      const epoch = stateEpoch, requestedAt = performance.now();
      const updated = await post('/api/alias', {mac: record.mac, alias:raw.alias});
      settleDraft(scope, raw, updated);
      fingerprint = '';
      update(updated, epoch, requestedAt);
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
function update(data, epoch, requestedAt=performance.now()) {
  if (epoch !== stateEpoch || checkingState) return;
  // A delayed reply must not resurrect details after a newer lock or refresh.
  if (requestedAt <= stateAt) return;
  if (data.board?.available && Number.isFinite(data.age_seconds) && data.age_seconds>=0) {
    data={...data,age_seconds:data.age_seconds+(performance.now()-requestedAt)/1000};
  }
  if (data.status==='live' && (!data.connected || !data.complete || data.error || data.locked ||
      !Number.isFinite(data.age_seconds) || data.age_seconds<0 || data.age_seconds>60)) {
    data={...data,status:'stale'};
  }
  const received = JSON.stringify(data.records.map(({alias, local, ...r}) => r));
  if (received !== receivedFingerprint) {
    checkedRows.clear(); undoAddresses = []; receivedFingerprint = received;
  }
  // Don't trust a previous idle can_start while a new operation is busy.
  if (data.busy && !state?.busy) busyConfirmed = false;
  state = data;
  stateAt = requestedAt;
  stateDisplayedAt = performance.now();
  stateOffline = false;
  renderBoardRead();
  const currentDraftKeys = new Set(data.records.map(r => draftKey(r)));
  for (const scope of drafts.keys()) if (!currentDraftKeys.has(scope)) drafts.delete(scope);
  renderSavedFilters();
  summary(data);
  $('status').textContent = $('feedStatus').textContent;
  $('status').className = 'badge ' + (data.status==='live' ? 'read-ok' : data.status);
  const who = data.identity ? `${data.identity.board} · ${data.identity.version}` : 'Board identity not yet received';
  const modes = {live: 'USB connected · last successful read is fresh', stale: 'STALE · displayed records are not a fresh read',
    snapshot: 'OFFLINE SNAPSHOT · not live USB data', disconnected: 'DISCONNECTED · any retained records are not live',
    connecting: 'CONNECTING · allow 20 seconds for startup, then WHO / LOG'};
  $('connectionInfo').textContent = `${who} — ${modes[data.status] || data.status}`;
  document.querySelector('.connection-help').classList.toggle('has-error', Boolean(data.error));
  document.querySelector('.connection-help summary').textContent = data.error ? 'Read / management warning · open details' : 'Connection safety / capabilities';
  $('readInfo').textContent = data.last_received != null ?
    `Read ${readAge(data.age_seconds)} · stale after 60s · see History for collection` :
    (data.source === 'snapshot' ? 'Capture time / date / timezone unknown.' : 'Opening USB may reboot board · no auto-reconnect.');
  $('connect').disabled = data.busy || data.connected || !data.configured;
  $('connect').title = data.configured ? 'Explicitly open one persistent USB connection' : 'Start with --ssh-host or --local-serial to enable USB';
  $('refresh').disabled = data.busy || !data.connected;
  $('disconnect').disabled = data.busy || !data.connected;
  $('notice').textContent = (data.error ? `${data.error} ` : '') + (data.board?.available ? boardRead.text : data.capabilities.reason);
  if (data.busy) $('notice').textContent = 'Read / connection operation in progress. Do not reopen USB. ' + $('notice').textContent;
  const next = JSON.stringify([data.records,boardRead]);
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
    const epoch = stateEpoch, requestedAt = performance.now();
    const result = await fetch('/api/state'); update(await result.json(), epoch, requestedAt);
  } catch (error) {message(error.message);}
  finally {mutationPending = false; detailFingerprint = ''; boardFingerprint = '';}
}
$('saveFilter').addEventListener('click',() => manage('ALERT_FILTER',Number($('alertFilter').value)));
$('saveAutoquiet').addEventListener('click',() => manage('AUTOQUIET',Number($('autoquiet').value)));
$('clearWatch').addEventListener('click',() => {
  if (state.management && state.management.state.watch.id) manage('WATCH',0,state.management.state.watch.id);
});
function unverifiedState(checking) {
  // Invalidate every request already in flight, including local edits.
  // Leave the poll epoch intact so the next scheduled poll can recover.
  stateAt = performance.now();
  stateOffline = true;
  if (state && (state.board || state.management)) {
    renderBoardRead();
    fingerprint = '';
    renderList(); renderDetail();
  }
  $('status').textContent = checking ? 'CHECKING' : 'APP OFFLINE';
  $('status').className = 'badge';
  $('feedStatus').textContent = checking ? 'CHECKING' : 'OFFLINE';
  $('logSource').textContent = (state?.complete ? 'Retained LOG · ' : '') + (checking ? 'checking read age' : 'app offline');
  $('readInfo').textContent = 'Read age unknown';
  $('notice').textContent = 'Current capabilities unknown · Writes blocked';
  $('connectionInfo').textContent = checking ? 'Checking USB and last read…' : 'Local app unreachable. Displayed records are not live.';
  ['connect', 'refresh', 'disconnect'].forEach(id => $(id).disabled = true);
  document.querySelectorAll('[data-management-action],#saveFilter,#saveAutoquiet,#clearWatch,#alertFilter,#autoquiet').forEach(b => b.disabled = true);
  showCollection();
}
async function poll() {
  const epoch = stateEpoch, requestedAt = performance.now();
  try {
    const response = await fetch('/api/state', {cache: 'no-store', signal:AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error(`Local server returned HTTP ${response.status}`);
    const data = await response.json();
    if (epoch !== stateEpoch) return;
    checkingState = false;
    update(data, epoch, requestedAt);
  } catch (error) {
    if (epoch !== stateEpoch || requestedAt <= stateAt) return;
    checkingState = false;
    unverifiedState(false);
    message(error.message);
  } finally {
    if (epoch === stateEpoch) pollTimer = setTimeout(poll, 2000);
  }
}
['search', 'type', 'presence', 'sort', 'tagFilter', 'pinnedOnly', 'showHidden'].forEach(id => $(id).addEventListener(['search','tagFilter'].includes(id) ? 'input' : 'change', () => {renderList(); renderDetail();}));
['connect', 'refresh', 'disconnect'].forEach(action => $(action).addEventListener('click', async () => {
  if (action === 'connect' && !window.confirm('Opening USB may reboot the board. Open one persistent read-only connection?')) return;
  $(action).disabled = true;
  try {
    message('');
    await post(`/api/${action}`);
    const epoch = stateEpoch, requestedAt = performance.now();
    const response = await fetch('/api/state'); update(await response.json(), epoch, requestedAt);
  } catch (error) {message(error.message);}
}));
const parseTags = value => value.split(',').map(t => t.trim()).filter(Boolean);
const selectedRecords = () => state ? (exactPair ? filteredRecords() : state.records).filter(r => checkedRows.has(key(r))) : [];
function selectionUI() {
  const scope = exactPair ? `in ${targetLabel(exactPair)} only` : 'including outside filters';
  $('selectionInfo').textContent = `${checkedRows.size} selected (${scope}). Maximum 100 per action. Tags replace existing selected tags. Local edits affect each literal address across all types.`;
  const hidden = state ? state.records.filter(r => r.local.hidden).length : 0;
  $('localTools').querySelector('summary').textContent = `Computer-local workspace · filters / bulk actions${checkedRows.size ? ' · '+checkedRows.size+' selected' : ''}${hidden ? ' · '+hidden+' hidden locally' : ''}`;
  ['tagSelected','hideSelected','unhideSelected','exportSelectedJson','exportSelectedCsv','clearSelection'].forEach(id => $(id).disabled = !checkedRows.size || workspacePending);
  $('undoHide').disabled = !undoAddresses.length || workspacePending || (exactPair && undoAddresses.some(mac => mac !== exactPair.mac));
  $('selectShown').disabled = workspacePending || !state || !filteredRecords().length;
}
async function localChange(addresses, changes, draftCommit = null) {
  if (workspacePending) return;
  workspacePending = true; selectionUI();
  const newlyHidden = changes.hidden === true ? addresses.filter(a => state.records.some(r => r.mac === a && !r.local.hidden)) : [];
  try {
    const epoch = stateEpoch, requestedAt = performance.now();
    const data = await post('/api/workspace', {addresses, changes});
    if (changes.hidden === true) undoAddresses = newlyHidden;
    if (draftCommit) settleDraft(draftCommit.scope, draftCommit.raw, data);
    update(data, epoch, requestedAt);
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
function applyFilters(f, pair=null) {
  // An ordinary saved search cannot represent a literal pair. Never carry its checks across scopes.
  if (exactPair || pair) checkedRows.clear();
  exactPair = pair && {type:pair.type, mac:pair.mac};
  $('pairScope').hidden = $('pairNotice').hidden = !exactPair;
  $('type').disabled = $('saveLocalFilter').disabled = $('applySaved').disabled = !!exactPair;
  $('pairScopeLabel').textContent = pair ? `Exact group: ${targetLabel(pair)} · search only narrows this group.` : '';
  $('pairNotice').textContent = pair ? `Exact group: ${targetLabel(pair)}. Prior selection cleared. Local edits affect ${pair.mac} across all types. Clear the group before saving or applying filters.` : '';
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
    const epoch = stateEpoch, requestedAt = performance.now();
    update(await post('/api/filters', {name, filter:remove ? null : currentFilters()}), epoch, requestedAt);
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
$('clearPair').onclick = () => { $('resetFilters').click(); $('search').focus(); };
// Host-only collection. Keep status polling separate from USB and the item editor.
let collection, collectionFailure = '', stateOffline = true, pending = false;
let collectionEpoch = 0, intervalEdited = false, historyKey, itemsKey, editing;
function view(name) {
  document.body.classList.toggle('night',name === 'night');
  const mount = $(name === 'night' ? 'nightMount' : 'historyMount');
  if ($('instrument').parentNode !== mount) mount.append($('instrument'));
  // Keep the first LOG row above the fold; DEVICE jumps to the viewer here.
  if (name==='log') $('device').after($('viewer'));
  else $('collectionWarning').before($('viewer'));
  $('station').hidden = !stationViews.includes(name);
  for (const pane of ['log','history','lists','night','dex',...stationViews]) {
    $(pane+'View').hidden = pane !== name;
    if (pane !== 'log') $(pane+'Nav').setAttribute('aria-pressed', String(pane === name));
  }
}
$('goCapture').onclick = () => {
  $('captureState').focus();
  $('captureState').scrollIntoView({block:'center'});
};
$('leaveNight').onclick = () => { navigate('log'); $('nightNav').focus(); };
window.addEventListener('keydown',e => {
  if (e.key === 'Escape' && !$('nightView').hidden) $('leaveNight').click();
});
const stationViews = ['scan','groups','analytics','recordings','trust'];
function navigate(name) {
  if (location.hash !== '#'+name) history.pushState(null,'','#'+name);
  view(name);
  window.scrollTo(0,0);
  if (stationViews.includes(name)) refreshStation();
}
for (const name of ['history','lists','night','dex',...stationViews]) $(name+'Nav').onclick = () => navigate(name);
document.querySelectorAll('.section-nav a').forEach(a => a.addEventListener('click', () => view('log')));
function restoreView() {
  const hash = location.hash.slice(1);
  view(['history','lists','night','dex','log',...stationViews].includes(hash) ? hash : hash === 'device' ? 'log' : 'scan');
  refreshStation();
}
window.addEventListener('hashchange',restoreView);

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
  const source = checkingState ? 'CHECKING' : stateOffline ? 'STALE / APP OFFLINE' : !state.complete ? 'NO ACCEPTED LOG' :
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
let busyConfirmed = false;
function canStartSaving() {
  return !pending && !collectionFailure && !stateOffline && state?.connected &&
    collection?.can_start === true && (!state.busy || busyConfirmed);
}
function showCollection() {
  runControls();
  const c = collection;
  const blocked = !c || pending || !!collectionFailure;
  $('collectionWarning').hidden = !collectionFailure;
  $('collectionWarning').textContent = collectionFailure;
  $('startCapture').disabled = !canStartSaving();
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
  renderScanner();
  renderTrust();
  document.querySelectorAll('#listsView button').forEach(b => b.disabled = blocked);
  const conflict = changed(editing?.item);
  $('saveItem').disabled = blocked || !!conflict;
  if (conflict) $('itemError').textContent = 'Host item changed or was deleted. Your draft is preserved. Cancel and reopen to review.';
}
async function pollCollection() {
  const epoch = collectionEpoch;
  const busyAtRequest = state?.busy;
  try {
    if (pending) return;
    const response = await fetch('/api/collection',{cache:'no-store',signal:AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (epoch !== collectionEpoch) return;
    collection = data;
    // Only the manager can distinguish a handoff-capable monitor from ordinary busy.
    busyConfirmed = busyAtRequest && data.can_start === true;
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


// Host telemetry is independent of USB state, collection controls and LOG drafts.
let health = null;
function renderHealth(data) {
  const redraw = JSON.stringify([health?.hourly,health?.daily]) !== JSON.stringify([data?.hourly,data?.daily]);
  const sessionsChanged = JSON.stringify(health?.sessions) !== JSON.stringify(data?.sessions);
  health = data;
  renderScanner();
  renderTrust();
  $('signals').hidden = !data;
  if (redraw && data) plot();
  if (sessionsChanged || !data) renderSessions();
  $('healthStatus').textContent = data ? data.status.toUpperCase() : 'UNKNOWN';
  const facts = $('healthFacts');
  if (!data) {
    facts.replaceChildren(node('p','Health unavailable · history coverage unknown.','warning'));
    return;
  }
  const qty = (value, unit) => Number.isFinite(value) ? `${value}${unit}` : 'unknown';
  facts.replaceChildren(
    node('strong',`${qty(data.success_pct,'%')} accepted · ${data.accepted}/${data.attempts} attempts · ${data.incomplete} incomplete / ${data.window_hours}h`),
    node('div',`Last accepted ${data.last_success || 'unknown'} · age ${qty(data.age_seconds,'s')} · longest accepted gap ${qty(data.longest_gap_seconds,'s')}`),
    node('div',`Retained · signatures ${data.raw_count}/${data.raw_limit} · sessions ${data.session_count}/${data.session_limit}`,'muted'),
    ...(data.raw_evicted || data.session_evicted || data.event_evicted ? [
      node('div',`Cap removals since upgrade · ${data.raw_evicted} signatures / ${data.session_evicted} sessions / ${data.event_evicted} events`,'muted')] : []),
    ...data.reasons.map(reason => node('div',reason,'warning')));
}
async function pollHealth() {
  try {
    const response = await fetch('/api/health',{cache:'no-store',signal:AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error('Health unavailable');
    renderHealth(await response.json());
  } catch {
    renderHealth(null);
  } finally {
    setTimeout(pollHealth,5000);
  }
}

// Pinned SquachWatch general INFO (GPLv3), label/explanation pairs from upstream_info.json.
const fieldGuide = [
  ["UNKNOWN", "Something the scan heard that matches nothing on SquachWatch's lists. Most are ordinary: phones, earbuds, watches, smart bulbs. Its name and maker are the best clues. If it keeps turning up wherever you go, WATCH it."],
  ["FLOCK", "Flock Safety makes automated license-plate-reader cameras, usually mounted on poles at neighborhood entrances. They log every plate that passes, suspect or not. Flock says they do not do facial recognition, but reporting by 404 Media and WIRED found the cameras detect people too, and police use Flock's tools to search for specific people by description and follow them across towns. Only one of the 32 address blocks filed here belongs to Flock itself; the rest are radio chips plenty of other gadgets use too, so a LOW reading means a chip Flock might use, not a Flock camera."],
  ["AXON", "Police body cameras and the gear around them: Axon, Motorola's WatchGuard, Digital Ally and BodyWorn, plus holster sensors and patrol-car routers. It means police gear is near, not where an officer is standing."],
  ["META", "Camera glasses -- Ray-Ban Meta, Snap Spectacles and the like. They record video and photos, and the little LED that's supposed to warn you is easy to miss and easier to cover. Careful with this one: Meta puts the same Bluetooth ID on Quest headsets, so it can also just be a VR headset in a bag."],
  ["SKIMMER", "A Bluetooth card skimmer, usually wired into an ATM or gas pump reader. It sends the stolen card numbers over Bluetooth to the crook's phone, so they never have to come back for it."],
  ["RAVEN", "A Raven gunshot-detection sensor, usually mounted on a streetlight or rooftop. It listens constantly, not just after something happens. Matched on Raven's own Bluetooth service IDs, which have not been checked against real hardware -- hence the middling confidence. ShotSpotter sensors are filed here too, on ShotSpotter's own registered WiFi prefix, but only a sensor with its WiFi up can be heard: most backhaul over cellular and say nothing."],
  ["AIRTAG", "An Apple AirTag on Apple's Find My network. Fine on keys and luggage; also a known way to track a person or car. Not yours and been with you a while? Check bags and the car. On boards with RING, it can be made to beep once it has been away from its owner."],
  ["DRONE", "A drone broadcasting Remote ID, the wireless 'license plate' the FAA requires most drones to transmit. It is decoded, not just spotted: where the aircraft is, and often where the person flying it is standing. Heard over Bluetooth and in WiFi beacons. Not its camera feed -- that stays private, which is rather the point of the complaint. SquachWatch does not listen for the newer Bluetooth 5 long-range form yet, so some drones will not show."],
  ["ALPR", "An automated license-plate reader from a vendor other than Flock. Same idea: logs every plate that passes, usually feeding a shared database."],
  ["CAMERA", "A camera-brand WiFi or Bluetooth radio, matched by hardware vendor rather than a specific known network. Could be a doorbell, a security cam, almost anything with a lens. Dashcams count: the hotspot a Viofo, BlackVue, 70mai or Thinkware puts up for its app, and the fleet cameras in delivery vans. So do the cheap hidden cameras that sit in setup mode under a name like ABCD-123456-ABCDE until somebody pairs them -- the one to look for in a rental."],
  ["SAMSUNG_TAG", "A Samsung Galaxy SmartTag, riding Samsung's own item-finder network. Same tracking-without-consent concern as an AirTag, different ecosystem."],
  ["GOOGLE_TAG", "A tracker on Google's Find My Device network -- Chipolo, Pebblebee, Moto Tag and others all ride the same system. Android's answer to Find My."],
  ["TILE", "A Tile Bluetooth tracker, one of the original item-finders. Its own finder network, owned by Life360, separate from Apple's, Google's and Samsung's. Same capability either way."],
  ["RING", "A Ring doorbell or camera, Amazon's video doorbell line. Owners share clips in the Neighbors app, and police can ask owners for footage through it again."],
  ["DEAUTH", "Not a device -- a burst of WiFi deauthentication frames, the kind used to forcibly knock devices off a network. One frame is normal traffic; a flood like this usually isn't."],
  ["EVIL TWIN", "Two different boxes are broadcasting the same network name, and they disagree about security -- one wants a password, the other is wide open. That's how a fake hotspot lures you on. A mesh system never argues with itself about encryption, which is what separates this from your own router."],
  ["IBEACON", "A proximity beacon, the kind bolted inside shops, stadiums and airports. It does not track you by itself -- it shouts an ID, and an app you already installed notices and reports where you are. The number shown is which deployment and which unit, so the same first half in two places is the same operator. This is the one detection that ships switched OFF, and about volume rather than importance: one shop can put more beacons in range than this device would otherwise see all week. Turn it on in DETECTION FILTER."],
  ["HACKER", "Wireless testing hardware: a Flipper Zero, a Pwnagotchi, a WiFi Pineapple or an ESP deauther. These are legitimate tools and most owners are hobbyists or people paid to break things -- but unlike everything else here, this is gear that transmits at other radios rather than just watching. A Pwnagotchi reports its own name and how many WiFi handshakes it has captured, because it is trying to be seen by others like it. Nothing here flags a bare ESP32 dev board: that would flag half the electronics in the room, and this detector too."],
  ["LORAWAN", "A LoRaWAN network is in range: the long-range, low-power radio that utility meters, parking sensors and city infrastructure report home over. The name is the OPERATOR, read from the network prefix every device address starts with -- not a device, and not who owns one. Everything such a network carries is encrypted and stays that way; this is the envelope, not the letter. One alert per operator, however many of its devices are in earshot. Only a board with a LoRa radio hears it, and only while LORA is listening on a LoRaWAN profile -- the RX2 downlink profiles hear the most."],
  ["MY ALERT", "A WiFi network whose name matches one of YOUR patterns, from Settings > MY ALERTS. Nothing in the built-in tables says what it is: you told the board to watch for this name, and here it is. The label on the alert is the one you gave the pattern. Network names are chosen by whoever runs the router, so anyone can name theirs to match."],
  ["LISTENER", "A smart speaker with microphones, the kind that waits all day for its wake word. Sonos speakers are known by their maker's addresses and Bluetooth ID; some older and smaller Sonos models have no microphone, so a Sonos match means a mic is likely, not certain. A HomePod is known only when someone nearby talks to Siri, and then it is certain. An Echo or a Google speaker looks like every other Amazon or Google device, so it shows only while it is being set up. Ships switched OFF: turn it on in DETECTION FILTER for a hotel or rental check."]
];
function renderDex() {
  const query = $('dexSearch').value.trim().toLowerCase();
  const results = fieldGuide.filter(pair => pair.join(' ').toLowerCase().includes(query));
  $('dexCount').textContent = `${results.length} of ${fieldGuide.length} stock categories`;
  populate('dexResults',results,([label,text]) => entry(label,text),'No matching categories.');
}
$('dexSearch').oninput = renderDex;
renderDex();

function renderSessions() {
  const query = $('sessionSearch').value.trim().toLowerCase();
  const sessions = health?.sessions || [];
  const matches = sessions.filter(r => `${r.type} ${r.mac}`.toLowerCase().includes(query));
  populate('sessions',matches,r => timedEntry(r,`${r.type} · ${r.mac}`,
    `${r.reads} reads · RSSI ${r.min_rssi ?? 'unknown'} to ${r.max_rssi ?? 'unknown'} dBm`),
    !health ? 'Session history unavailable.' : sessions.length ? 'No matching sessions.' : 'No retained sessions.');
}
$('sessionSearch').oninput = renderSessions;

function comparison(series,missing) {
  const samples = series.filter(b => b.accepted > 0);
  if (samples.length < 2) return 'Baseline unknown · need at least two buckets with accepted reads. Check collection and the read trail.';
  const latest = samples.pop();
  const reads = samples.reduce((sum,b) => sum+b.accepted,0);
  const before = samples.reduce((sum,b) => sum+b.rows,0) / reads;
  const now = latest.rows / latest.accepted;
  const direction = now > before ? 'Higher' : now < before ? 'Lower' : 'Level';
  return `${direction} · ${now.toFixed(1)} vs ${before.toFixed(1)} rows/read. Last sampled bucket ${latest.at} (${latest.accepted} accepted) vs ${reads} prior accepted reads in view. ` +
    (missing || series.some(b => b.accepted < b.attempts) ? 'Check gaps and incomplete reads in the trail before comparing.' : 'Review sessions for repeated addresses and changes in sampling cadence.');
}
function inspectBucket() {
  const b = health?.[$('period').value].find(row => row.at === $('bucket').value);
  $('point').textContent = !b ? 'No buckets available.' : `${b.accepted}/${b.attempts} accepted · ${b.incomplete} incomplete · ` +
    (b.accepted ? `${b.rows} row samples` : 'row samples unknown');
}
function plot() {
  if (!health) return;
  const series = health[$('period').value];
  const key = $('measure').value;
  const peak = Math.max(0,...series.map(b => b[key]));
  const density = b => b.accepted ? b.rows / b.accepted : 0;
  const high = Math.max(0,...series.map(density));
  const bars = $('bars'), heat = $('heat'), select = $('bucket');
  const prior = select.value;
  bars.replaceChildren();
  heat.replaceChildren();
  select.replaceChildren();
  // Sparse host response: leave holes on the UTC axis, never invent zero-valued observations.
  const step = $('period').value === 'daily' ? 86400000 : 3600000;
  let missing = 0, previous;
  for (const b of series) {
    const at = Date.parse(b.at);
    const omitted = Math.min(30, (at - previous) / step - 1);
    for (let i=0; i<omitted; i++) {
      bars.append(node('div',undefined,'gap'));
      heat.append(node('span','–','cell gap'));
      missing++;
    }
    previous = at;
    const kind = !b.attempts ? 'gap' : !b.accepted ? 'miss' : '';
    const bar = node('div',undefined,'bar '+kind);
    // SVG geometry avoids both inline CSS and quantizing the graph into fixed levels.
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    const rect = document.createElementNS(svg.namespaceURI,'rect');
    const height = peak ? 100*b[key]/peak : 0;
    rect.setAttribute('height',height+'%');
    rect.setAttribute('y',(100-height)+'%');
    rect.setAttribute('width','100%');
    svg.append(rect);
    bar.title = `${b.at} · ${kind && key === 'rows' ? 'unknown' : b[key]}`;
    bar.append(svg);
    bars.append(bar);
    const level = high ? Math.ceil(4*density(b)/high) : 0;
    const cell = node('span',kind === 'gap' ? '–' : kind === 'miss' ? '×' : b.attempts > b.accepted ? '!' : '',`cell tone${level} ${kind}`);
    cell.title = `${b.at} · ${b.accepted ? density(b).toFixed(1) : 'unknown'} rows/read`;
    heat.append(cell);
    select.add(new Option(b.at,b.at));
  }
  select.disabled = !series.length;
  select.value = series.some(b => b.at === prior) ? prior : series.at(-1)?.at || '';
  $('scale').textContent = series.length ? `${series[0].at} → ${series.at(-1).at} · cyan 0–${peak} · striped = gap · pink = no accepted read` : 'No retained buckets.';
  $('legend').textContent = `${missing} missing between buckets · oldest first · dark to bright: 0–${high.toFixed(1)} · – striped gap (no attempts recorded) · × pink: no accepted read · ! partial failures. Gaps and failed reads have unknown row counts.`;
  $('baseline').textContent = comparison(series,missing);
  inspectBucket();
}
$('period').onchange = $('measure').onchange = plot;
$('bucket').onchange = inspectBucket;

// SCAN reads existing host snapshots only. Keep filtering out of the inspector until explicit navigation.
const shownRows = () => state?.complete ? state.records.filter(r => !r.local.hidden) : [];
const utc = stamp => stamp ? stamp.slice(0,19).replace('T',' ')+'Z' : 'unknown';
const qty = n => Number.isFinite(n) ? n.toLocaleString('en-US') : 'unknown';
const action = (text,fn) => {
  const b = node('button',text);
  b.type='button'; b.onclick=fn;
  return b;
};
function openLog(filters={}, record=null, pair=null) {
  navigate('log');
  if (!state) return;
  if (record) selected = key(record);
  applyFilters({search:'',type:'',presence:'',sort:'row',show_hidden:false,tag:'',pinned_only:false,...filters},pair);
  if (record) document.querySelector('.record.selected')?.click();
}
let rowIndex=0, scanKey, pairKey;
function tickRow(step=0) {
  const rows=shownRows();
  rowIndex=(rowIndex+step) % (rows.length || 1);
  const r=rows[rowIndex];
  $('ticker').textContent=r ? `#${r.row}  ${displayLabel(r)} / ${r.mac} · ${r.rssi} dBm · ${r.state}` : 'No visible observations';
  $('nextRow').disabled=$('pauseTicker').disabled=rows.length<2;
}
$('nextRow').onclick=()=>tickRow(1);
let paused=false;
$('pauseTicker').onclick=()=>{
  paused=!paused;
  $('pauseTicker').textContent=paused?'Resume ticker':'Pause ticker';
};
const reduced=matchMedia('(prefers-reduced-motion: reduce)');
function motionControls() { $('pauseTicker').hidden=reduced.matches; }
reduced.addEventListener('change',motionControls);
motionControls();
setInterval(()=>{
  if (!$('scanView').hidden && !document.hidden && !reduced.matches && !paused && !$('carrier').matches(':hover')) tickRow(1);
},5000);
$('openHealth').onclick=()=>navigate('history');
$('inventory').onclick=()=>navigate('lists');
$('inspectHour').onclick=()=>{ $('windowHours').value='1'; navigate('analytics'); };
function renderScanner() {
  const source=$('logSource').textContent;
  $('scanSource').textContent=source;
  $('pairSource').textContent=source;
  $('scanHealth').textContent=health ? `${health.status.toUpperCase()} · ${health.accepted}/${health.attempts} accepted / ${health.window_hours}h · ${health.incomplete} incomplete` : 'Health unknown';
  $('scanCollection').textContent=collectionFailure ? 'Collection status unknown' : $('captureState').textContent;
  const next=JSON.stringify([fingerprint,state?.complete]);
  if (scanKey===next) return;
  scanKey=next;
  const rows=shownRows();
  tickRow();
  const favorites=rows.filter(r=>r.local.pinned);
  for (const mode of ['Here','Gone','Pinned']) {
    const label=mode.toLowerCase(), b=$('scan'+mode);
    const n=mode==='Pinned'?favorites.length:rows.filter(r=>r.state===label).length;
    b.replaceChildren(node('strong',state?.complete?String(n).padStart(2,'0'):'—'),node('span',label.toUpperCase()));
    b.onclick=()=>openLog(mode==='Pinned'?{pinned_only:true}:{presence:label});
    b.disabled=!state?.complete;
  }
  const types=new Map();
  for (const r of rows) types.set(r.type,(types.get(r.type)||0)+1);
  populate('scanTypes',[...types],([type,n])=>action(`${type} / ${n}`,()=>openLog({type})),'No visible categories.');
  populate('favorites',favorites,r=>action(`${displayLabel(r)} · ${r.mac} · ${r.state}`,()=>openLog({},r)),'Pin a row in the LOG inspector.');
  populate('rack',rows.sort((a,b)=>b.rssi-a.rssi).slice(0,5),r=>{
    const line=node('div');
    line.append(node('span',`#${r.row} ${displayLabel(r)}`),meter(r.rssi),node('strong',r.rssi));
    return line;
  },'Awaiting visible rows.');
  renderPairs();
}
const pairId = r => JSON.stringify([r.type,r.mac]);
let pairData=null, pairFailure='Loading host samples…';
function spark(samples) {
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('viewBox','0 0 240 56');
  svg.setAttribute('role','img');
  svg.setAttribute('aria-label','RSSI in sample order: '+samples.map(s=>s.rssi).join(', ')+' dBm');
  const points=samples.map((s,i)=>[4+i*232/Math.max(1,samples.length-1),52-Math.min(48,Math.max(0,(s.rssi+110)*.6))]);
  const path=document.createElementNS(svg.namespaceURI,'polyline');
  path.setAttribute('points',points.join(' ')); svg.append(path);
  points.forEach(([x,y])=>{
    const dot=document.createElementNS(svg.namespaceURI,'circle');
    dot.setAttribute('cx',x); dot.setAttribute('cy',y); dot.setAttribute('r',2); svg.append(dot);
  });
  return svg;
}
function tagButton(tag) {
  const b=action(tag,()=>{openLog({tag}); $('localTools').open=true;});
  if (tag.startsWith('color:')) b.dataset.color=tag.slice(6);
  return b;
}
function renderPairs() {
  const search=$('pairSearch').value.trim().toLowerCase(), pattern=$('pattern').value;
  const next=JSON.stringify([scanKey,search,pattern,pairFailure,pairData?.groups,pairData?.truncated,Math.floor(Date.parse(pairData?.now)/60000)]);
  if (next===pairKey) return;
  pairKey=next;
  const map=new Map(), tags=new Set();
  for (const r of shownRows()) {
    if (!map.has(pairId(r))) map.set(pairId(r),{type:r.type,mac:r.mac,rows:[]});
    map.get(pairId(r)).rows.push(r);
    r.local.tags.forEach(tag=>tags.add(tag));
  }
  for (const g of pairData?.groups || []) {
    const id=pairId(g);
    map.set(id,{...g, rows:map.get(id)?.rows||[]});
  }
  const open=new Set([...$('pairList').querySelectorAll('details[open]')].map(d=>d.dataset.pair));
  const cards=[];
  for (const [id,g] of map) {
    const r=g.rows[0], samples=g.samples||[], labels=[];
    const age=Date.parse(pairData?.now)-Date.parse(g.last_seen);
    if (age>=0 && age<=900000) labels.push('Recent');
    if (g.reads>=5) labels.push('Frequent');
    if (samples.some((s,i)=>i && Date.parse(s.at)-Date.parse(samples[i-1].at)>=900000)) labels.push('Intermittent');
    if (pattern && !labels.includes(pattern)) continue;
    if (![g.type,g.mac,r?.alias,vendorOf(r),...(r?.local.tags||[])].join(' ').toLowerCase().includes(search)) continue;
    const card=node('details'), header=node('summary');
    card.dataset.pair=id; card.open=open.has(id);
    header.append(node('strong',[g.type,vendorOf(r),g.mac].filter(Boolean).join(' · ')),node('span',`${r?.alias||''} · ${g.rows.length} LOG · ${g.reads??'—'} reads ${labels.join(' / ')}`));
    header.append(trustChip(g));
    card.append(header);
    if (g.first_seen) card.append(node('p',`${utc(g.first_seen)} → ${utc(g.last_seen)} · ${g.min_rssi} to ${g.max_rssi} dBm`));
    if (samples.length) card.append(spark(samples),node('p',`Last ${samples.length} samples in order · −110 to −30 dBm, clipped · spacing not elapsed time`,'muted'));
    else card.append(node('p','No retained signal samples for this window.','muted'));
    const tools=node('div',undefined,'controls');
    if (r || trustIndex.has(id)) tools.append(action('Trust Center',()=>showTrust(g)));
    for (const row of g.rows) tools.append(action(`#${row.row} ${row.state} · ${row.rssi} dBm`,()=>openLog({type:g.type},row,g)));
    if (r) {
      tools.append(action('Bulk tools',()=>{
        openLog({type:g.type},null,g);
        $('localTools').open=true;
        $('localTools').scrollIntoView();
      }));
      r.local.tags.forEach(t=>tools.append(tagButton(t)));
    }
    card.append(tools); cards.push(card);
  }
  $('folders').replaceChildren(action('Folders & colors',()=>{openLog(); $('localTools').open=true; $('folderName').focus();}),...[...tags].sort().map(tagButton));
  $('pairCount').textContent=`${cards.length} / ${map.size} pairs · ${pairFailure || (pairData?.truncated?'Host detail truncated':'24h host history')}`;
  $('pairList').replaceChildren(...(cards.length?cards:[node('p','No matching pairs.')]));
}
$('pairSearch').oninput=$('pattern').onchange=renderPairs;
function appendTag(tag) {
  const tags=new Set([...parseTags($('bulkTags').value),tag]);
  if (tags.size>12 || tag.includes(',')) {message('Use at most 12 tags without embedded commas.');return;}
  $('bulkTags').value=[...tags].join(', ');
  $('bulkTags').focus();
}
$('addFolder').onclick=()=>{const name=$('folderName').value.trim(); if (name) appendTag('folder:'+name); else $('folderName').focus();};
$('addColor').onclick=()=>appendTag('color:'+$('colorName').value);

// The API is sparse. Align on UTC boundaries without converting missing reads to zeros.
function timeline(id,data,live=false) {
  const count=b=>live ? b.accepted : b.rows;
  const interval=data.bucket_seconds*1000, end=Date.parse(data.now);
  if (!(interval>=1000) || data.hours*3600000/interval>1000 || !Number.isFinite(end)) throw Error('Invalid window');
  const start=Math.floor((end-data.hours*3600000)/interval)*interval;
  const buckets=new Map(data.buckets.map(b=>[Date.parse(b.at),b]));
  const series=[];
  for (let at=start;at<=end;at+=interval) series.push(buckets.get(at)||{at:new Date(at).toISOString(),attempts:0,accepted:0});
  const peak=Math.max(1,...series.map(b=>count(b)||0));
  const graph=node('div',undefined,'histogram');
  for (const b of series) {
    const column=node('div',undefined,b.accepted?'observed':b.attempts?'failed':'missing');
    column.title=live ? `${utc(b.at)} · ${b.accepted}/${b.attempts} accepted · ${b.incomplete||0} incomplete` : pointText(b);
    if (b.accepted) {
      const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
      const rect=document.createElementNS(svg.namespaceURI,'rect');
      rect.setAttribute('width','100%'); rect.setAttribute('height',100*count(b)/peak+'%');
      svg.append(rect); column.append(svg);
    }
    graph.append(column);
  }
  const sampled=series.filter(b=>b.accepted);
  const total=sampled.reduce((n,b)=>n+count(b),0);
  const caption=live ? `${qty(total)} accepted reads · ${series.filter(b=>!b.attempts).length} gaps · 1 min each · partial edges` :
    `${sampled.length?qty(total)+' rows':'No accepted reads'} · ${series.length-sampled.length}/${series.length} buckets unsampled · ${data.bucket_seconds/60} min each · partial edges`;
  $(id).replaceChildren(graph,node('div',caption),
    node('div',`Scale 0–${qty(peak)} · cyan: sampled · pink: failed only · stripes: no attempts recorded`,'muted'));
  if (live) {
    const axis=node('div',undefined,'liveAxis');
    for (const i of [0,30,60]) axis.append(node('span',series[i].at.slice(11,16)));
    graph.after(axis);
  }
  return {series,sampled};
}
function pointText(b) {
  return `${utc(b.at)} · ${b.accepted?qty(b.rows)+' rows':'unknown rows'} · ${b.accepted}/${b.attempts} accepted`;
}
function distribution(id,rows,field) {
  const peak=Math.max(1,...rows.map(r=>r.rows));
  populate(id,rows,r=>{
    const line=node('div',undefined,'dist');
    const bar=node('progress'); bar.max=peak; bar.value=r.rows; bar.setAttribute('aria-label',String(r[field]));
    line.append(node('span',r[field]),bar,node('strong',qty(r.rows)));return line;
  },'No retained breakdown.');
}
function drawWindow(d) {
  const {series,sampled}=timeline('windowPlot',d);
  $('windowSummary').textContent=`${d.hours}h through ${utc(d.now)} · coverage from ${utc(d.coverage_start)}${d.truncated?' · detail truncated; distributions may be partial':''}`;
  const sorted=[...sampled].sort((a,b)=>a.rows-b.rows);
  $('windowStats').textContent=sorted.length?`Busiest sampled: ${pointText(sorted.at(-1))} / Quietest sampled: ${pointText(sorted[0])}`:'No sampled buckets to rank.';
  const pick=$('inspectWindow'), prior=pick.value;
  pick.replaceChildren(...series.map(b=>new Option(utc(b.at),b.at)));
  pick.value=series.some(b=>b.at===prior)?prior:series.at(-1).at;
  pick.onchange=()=>{ $('windowPoint').textContent=pointText(series[pick.selectedIndex]); };
  pick.onchange();
  const totals=Array(7).fill(null);
  for (const b of sampled) {
    const i=(new Date(b.at).getUTCDay()+6)%7;
    totals[i]=(totals[i]||0)+b.rows;
  }
  const peak=Math.max(...totals,1);
  $('weekGrid').replaceChildren(...['Mon','Tue','Wed','Thu','Fri','Sat','Sun'].map((day,i)=>{
    const n=totals[i];
    const cell=node('div',day,n===null?'unsampled':'tone'+Math.ceil(4*n/peak));
    cell.append(node('strong',n===null?'—':qty(n)));return cell;
  }));
  $('storage').replaceChildren(node('p',`Today so far: ${qty(d.today_rows)} rows`),node('p',`Yesterday: ${qty(d.yesterday_rows)} rows`),
    node('p',`Database: ${qty(d.db_bytes)} bytes`),node('p',`To DB page limit: ${qty(d.projected_days)} days at retained net growth (≥24h needed)`),node('p','Calendar totals may be partial; unknown means no estimate or accepted data.','muted'));
  distribution('categoryPlot',d.categories,'type');distribution('signalPlot',d.signals,'rssi');
  $('charts').hidden=false;
}
async function readHost(path) {
  const response=await fetch('/api/'+path,{cache:'no-store',signal:AbortSignal.timeout(8000)});
  if (!response.ok) throw Error(`HTTP ${response.status}`);
  return response.json();
}
let windowEpoch=0;
async function refreshStation() {
  const epoch=++windowEpoch;
  if ($('station').hidden) return;
  if (!$('trustView').hidden) { renderTrust(); loadTrust(); return; }
  if (!$('recordingsView').hidden) return loadRuns();
  const mode=!$('scanView').hidden?'scan':!$('groupsView').hidden?'groups':'analytics';
  const hours=mode==='scan'?1:mode==='groups'?24:Number($('windowHours').value);
  try {
    const data=await readHost(mode==='scan'?'live-hour':'analytics?hours='+hours);
    if (epoch!==windowEpoch) return;
    if (data.hours!==hours) throw Error('Unexpected report');
    if (mode==='scan') {
      if (data.bucket_seconds!==60 || !Array.isArray(data.buckets)) throw Error('Unexpected live report');
      if (!data.attempts) {
        $('hourPlot').replaceChildren();
        $('hourInfo').textContent=monitorPaused?'Monitor paused here · no live reads this hour.':'Waiting for live reads · no attempts this hour.';
      } else {
        timeline('hourPlot',data,true);
        $('hourInfo').textContent=`${qty(data.attempts)} attempts · ${qty(data.incomplete)} incomplete · through ${utc(data.now)}`;
      }
    } else if (mode==='groups') {
      pairData=data; pairFailure='';renderPairs();
    } else drawWindow(data);
  } catch(error) {
    if (epoch!==windowEpoch) return;
    const message=`Host analytics unavailable · ${error.message}`;
    if (mode==='scan') { $('hourPlot').replaceChildren(); $('hourInfo').textContent='Live reads unavailable · '+error.message; }
    else if (mode==='groups') { pairFailure=message; pairData=null; renderPairs(); }
    else { $('windowSummary').textContent=message; $('charts').hidden=true; }
  }
}
$('retryWindow').onclick=$('windowHours').onchange=()=>{
  $('charts').hidden=true; $('windowSummary').textContent='Loading window…';refreshStation();
};
setInterval(()=>{if (!document.hidden && $('recordingsView').hidden) refreshStation();},15000);

// Keep the start draft outside poll-driven nodes. Only the server can end a run.
let activeRun=null, reports=[], runStamp=0, runPending=false, runLoading=false, runEpoch=0, reportsKey;
function countdown() {
  const r=activeRun;
  if (!r || $('runError').textContent) { $('countdown').textContent=''; return; }
  const seconds=Number.isFinite(r.remaining_seconds)?Math.max(0,r.remaining_seconds-Math.floor((performance.now()-runStamp)/1000)):null;
  $('countdown').textContent=seconds===null?'Manual stop':seconds===0?'Waiting for host confirmation…':`${qty(seconds)}s remaining · scheduled end ${utc(r.ends_at)}`;
}
function totals(r) {
  return `${qty(r.rows)} rows · ${qty(r.accepted)}/${qty(r.attempts)} accepted · ${qty(r.incomplete)} incomplete`;
}
function breakdown(map) {
  return Object.entries(map||{}).map(([label,count])=>`${label}: ${qty(count)}`).join(' · ') || 'none reported';
}
function reportCard(id,r) {
  if (!r) { $(id).replaceChildren(node('p','No finished recording selected.')); return; }
  const link=node('a','Export report JSON');
  link.download='';link.href='/api/recordings/export?id='+encodeURIComponent(r.id);
  $(id).replaceChildren(node('h3',r.name+' / '+r.status),node('p',`${utc(r.started_at)} → ${utc(r.ended_at)}`),
    node('p',`Interval ${qty(r.interval_seconds)}s · ${totals(r)}`),node('p','Diagnostics · '+breakdown(r.reasons)),
    node('p','Categories · '+breakdown(r.categories)),node('p',`DB bytes ${qty(r.bytes_start)} → ${qty(r.bytes_end)}`),link);
}
function compareRuns() {
  const [a,b]=['reportPick','comparePick'].map(id=>reports.find(r=>r.id===$(id).value));
  reportCard('report',a);reportCard('compare',b);
  const mean=r=>r.accepted?(r.rows/r.accepted).toFixed(2):'unknown';
  $('delta').textContent=a&&b?(a.id===b.id?'Choose two different recordings.':`Report − reference: ${qty(a.rows-b.rows)} rows · ${qty(a.accepted-b.accepted)} accepted · rows per accepted read ${mean(a)} vs ${mean(b)}`):'Choose two finished recordings to compare.';
}
$('reportPick').onchange=$('comparePick').onchange=compareRuns;
function runControls() {
  showViewer();
  const idle=reportsKey!==undefined && canStartSaving();
  $('startRun').disabled=!idle || runPending || !!activeRun || !!$('runError').textContent;
  if (!activeRun && !$('runError').textContent) $('runTitle').textContent=idle?'Ready / new recording':'Waiting for idle stock connection';
  $('stopRun').disabled=reportsKey===undefined || runPending || !activeRun || !!$('runError').textContent;
}
function showRuns(data) {
  const ended=activeRun && !data.active ? activeRun.id : null;
  activeRun=data.active;runStamp=performance.now();
  $('runError').textContent='';
  $('runTitle').textContent=activeRun?'REC / '+activeRun.name:'Ready / new recording';
  $('runFacts').textContent=activeRun?`Started ${utc(activeRun.started_at)} · ${totals(activeRun)} · Diagnostics: ${breakdown(activeRun.reasons)}`:'';
  $('runForm').hidden=!!activeRun; $('stopRun').hidden=!activeRun;
  $('recordingsNav').textContent=activeRun?'REC ON':'Recordings';
  countdown();
  const finished=data.recordings.filter(r=>r.id!==activeRun?.id && r.status!=='active');
  const next=JSON.stringify(finished);
  const unchanged=next===reportsKey;
  reportsKey=next; runControls();
  if (unchanged && !ended) return;
  reports=finished;
  for (const [i,id] of ['reportPick','comparePick'].entries()) {
    const pick=$(id), prior=(!i && ended)||pick.value;
    pick.replaceChildren(new Option('Choose recording',''),...reports.map(r=>new Option(`${r.name} / ${utc(r.started_at)}`,r.id)));
    pick.value=reports.some(r=>r.id===prior)?prior:reports[i]?.id||'';
    pick.disabled=!reports.length;
  }
  compareRuns();
}
async function loadRuns() {
  if (runLoading || runPending) return;
  const epoch=runEpoch;
  runLoading=true;
  try {
    const data=await readHost('recordings');
    if (epoch===runEpoch) showRuns(data);
  } catch(error) {
    if (epoch!==runEpoch) return;
    $('runError').textContent=`Recording state unknown · reports may be stale · ${error.message}`;
    $('runTitle').textContent='Status unavailable'; $('runFacts').textContent=''; $('recordingsNav').textContent='REC ?';
    countdown();runControls();
  } finally {if (epoch===runEpoch) runLoading=false;}
}
async function changeRun(op,body) {
  if (runPending) return;
  runPending=true; ++runEpoch;runControls();
  $('runMessage').textContent='Waiting for host…';
  try {
    await post('/api/recordings/'+op,body);
    $('runMessage').textContent='';
  } catch(error) { $('runMessage').textContent=error.message; }
  finally {
    runPending=false;runLoading=false;
    reportsKey=undefined;
    await loadRuns();
  }
}
$('runForm').onsubmit=e=>{
  e.preventDefault();
  const name=$('runName').value.trim(), duration_seconds=Number($('duration').value);
  if (!name || (duration_seconds && duration_seconds<60)) {
    $('runMessage').textContent='Enter a name and 0 or at least 60 seconds.';return;
  }
  changeRun('start',{name,duration_seconds,interval_seconds:Number($('runInterval').value)});
};
$('stopRun').onclick=()=>{if (activeRun) changeRun('stop',{id:activeRun.id});};
// This tab requests reads only. Collection and recordings belong to the host.
const monitorLabels=new Map([
  ['monitoring','Monitoring / 30s while visible'], ['collecting','Host collecting'],
  ['busy','Host busy'], ['unavailable','Unavailable · try Refresh log']
]);
let monitorPaused=false, monitorPending=false, monitorReply='';
try { monitorPaused=sessionStorage.getItem('monitorPaused')==='yes'; } catch {} // Storage may be disabled.
function monitorBlock() {
  if (monitorPaused) return 'Paused in this tab';
  if (document.visibilityState!=='visible') return 'Waiting for visible tab';
  if (navigator.onLine===false || stateOffline || !state) return 'App offline or checking';
  if (!state.connected) return 'Waiting for USB';
  if (state.management || state.capabilities.protocol!=='stock-WHO-LOG' || !['none','usb'].includes(state.source)) return 'Stock USB only';
  if (state.locked) return 'Locked · unlock on board, then Refresh log';
  if (!collection || collectionFailure || reportsKey===undefined || $('runError').textContent) return 'Saving status unknown';
  if (activeRun || collection.running) return 'Using host reads';
  if (state.busy || pending || runPending) return 'Host busy';
  return '';
}
function showViewer() {
  const block=monitorBlock();
  if (block) monitorReply='';
  $('viewer').hidden=state?.source==='snapshot' || !!state?.management;
  const offline=stateOffline || !state || navigator.onLine===false;
  $('usbState').textContent=offline ? 'USB unknown' : state.connected ? 'USB connected' :
    state.status==='connecting' ? 'USB connecting' : 'USB disconnected';
  $('viewerRead').textContent=offline ? 'LOG unverified' : !state.complete ? 'No accepted LOG' :
    `${state.status==='live'?'Last read':'STALE'} · ${readAge(state.age_seconds)}${state.records.length?'':' · empty LOG'}`;
  $('monitorState').textContent='Monitor / this tab · '+(block || monitorLabels.get(monitorReply) || 'Checking…');
  // The monitor can report a new host run before the other polls catch up.
  const changing=monitorReply==='collecting' || pending || runPending;
  const host=offline || collectionFailure || !collection || changing ? 'unknown' : collection.running ?
    `ON / ${collection.interval_seconds}s · ${collection.status}` : 'off';
  const rec=offline || changing || reportsKey===undefined || $('runError').textContent ? 'unknown' : activeRun ? `“${activeRun.name}”` : 'off';
  $('savingState').textContent=`Background collection: ${host} · Recording: ${rec}`+
    (host==='off' && rec==='off' ? ' · Viewing only, not saving history' : '');
  $('monitorToggle').textContent=monitorPaused?'Resume monitor':'Pause monitor';
}
async function monitorTick() {
  if (monitorPending || monitorBlock()) return;
  monitorPending=true;
  try {
    const reply=await post('/api/monitor',{},AbortSignal.timeout(4500));
    monitorReply=reply.interval_seconds===30 && monitorLabels.has(reply.status) ? reply.status : 'unavailable';
  } catch {
    monitorReply='unavailable';
  } finally {
    monitorPending=false;
    showViewer();
  }
}
$('monitorToggle').onclick=()=>{
  monitorPaused=!monitorPaused;
  try { sessionStorage.setItem('monitorPaused',monitorPaused?'yes':'no'); } catch {}
  showViewer();
};
document.addEventListener('visibilitychange',()=>{
  if (document.visibilityState!=='visible') return showViewer();
  // A frozen tab can resume with both an expired age and an old GET in flight.
  ++stateEpoch;
  clearTimeout(pollTimer);
  checkingState = true;
  unverifiedState(true);
  poll();
});
window.addEventListener('online',showViewer);
window.addEventListener('offline',showViewer);
setInterval(monitorTick,5000);
setInterval(countdown,1000);
setInterval(()=>{if (!document.hidden && (state?.connected || activeRun || !$('station').hidden)) loadRuns();},4000);
// Trust is host metadata keyed only by the exact received pair. No alias or item inference.
const labels=['trusted','known','unknown','watch','muted'];
for (const id of ['trustFilter','trustChoice']) {
  for (const value of labels) $(id).append(new Option(value.toUpperCase(),value));
}
let trustData, trustEpoch=0, trustFailure='', trustStamp, trustDraft, savingTrust=false;
let trustIndex=new Map(), trustShown=[], trustLimit=48, auditPair=null, expiryTimer;
const trustSelected=new Map();
const equipment=()=>collection?.items.filter(i=>i.kind==='equipment') || [];
const targetOf=({type,mac})=>({type,mac});
function paintChip(chip) {
  const item=trustIndex.get(chip.dataset.pair);
  const label=trustFailure || !trustData ? 'unavailable' : item?.effective || 'unknown';
  chip.dataset.label=label;
  chip.textContent='Local · '+label.toUpperCase()+(item?.expired?' / expired':!item && label==='unknown'?' / new':'');
}
function trustChip(row) {
  const chip=node('span',undefined,'trustChip');
  chip.dataset.pair=pairId(row);
  paintChip(chip);
  return chip;
}
let trustScope=null;
$('trustUnscope').onclick=()=>{
  trustScope=null;
  $('trustSearch').value=$('trustFilter').value='';
  trustSelected.clear(); renderTrust();
};
function showTrust(row) {
  trustScope=targetOf(row);
  $('trustSearch').value='';
  $('trustFilter').value='';
  trustLimit=48;
  trustSelected.clear();
  navigate('trust');
  renderTrust();
}
// Host time was sampled somewhere inside the request. Charge the entire round
// trip, including parsing. Wall time also covers sleep on clocks that suspend.
const trustClock=()=>({mono:performance.now(),wall:Date.now()});
function withholdTrust(reason) {
  clearTimeout(expiryTimer);
  trustFailure=reason;
  updateTrust();
}
function acceptTrust(data,started) {
  if (!Number.isInteger(data.revision) || !Array.isArray(data.entries) || !Array.isArray(data.history)) throw Error('Invalid host response');
  const next=data.entries.reduce((n,i)=>!i.expired && i.expires_at ? Math.min(n,Date.parse(i.expires_at)-Date.parse(data.now)) : n,Infinity);
  const elapsed=Math.ceil(Math.max(performance.now()-started.mono,Date.now()-started.wall))+1;
  const remaining=next-elapsed;
  // A stale response must not flash trusted, or cause an immediate retry loop.
  // Manual refresh, the normal poll or the post-save read can confirm it.
  if (!(remaining>0) || document.hidden) return withholdTrust('Expiry unconfirmed · refresh local labels');
  trustData=data; trustFailure='';
  trustIndex=new Map(data.entries.map(i=>[pairId(i),i]));
  clearTimeout(expiryTimer);
  if (remaining<2147483000) expiryTimer=setTimeout(()=>{
    withholdTrust('Checking expiry');
    // Query once after the latest plausible expiry, not at the early cutoff.
    expiryTimer=setTimeout(loadTrust,elapsed+50);
  },remaining);
  updateTrust();
}
function updateTrust() {
  document.querySelectorAll('.trustChip').forEach(paintChip);
  renderTrust();
}
async function loadTrust() {
  if (savingTrust || document.hidden) return;
  const epoch=++trustEpoch, started=trustClock();
  try {
    const data=await readHost('trust');
    if (epoch===trustEpoch) acceptTrust(data,started);
  } catch(error) {
    if (epoch!==trustEpoch) return;
    trustFailure='Local labels unavailable · '+error.message;
    updateTrust();
  }
}
function trustCounts() {
  $('trustBulk').textContent=`Edit selected (${trustSelected.size})`;
  if (trustSelected.size>255) $('trustBulk').textContent='Select at most 255 pairs';
  $('trustBulk').disabled=!trustSelected.size || trustSelected.size>255 || !trustData || !!trustFailure;
  $('trustClear').disabled=!trustSelected.size;
  $('trustAll').disabled=!trustShown.length;
}
function describeChange(i) {
  if (!i) return 'No label';
  if (typeof i==='string') return i;
  return [i.disposition,i.expires_at && 'until '+i.expires_at,i.item_id && 'item '+i.item_id,i.evidence].filter(Boolean).join(' · ');
}
function renderAudit() {
  $('auditTitle').textContent='Local audit trail / '+(auditPair ? targetLabel(auditPair) : 'all pairs');
  $('allAudit').hidden=!auditPair;
  const rows=(trustData?.history||[]).filter(r=>!auditPair || pairId(r)===pairId(auditPair));
  populate('trustEvents',rows,r=>entry(`${r.at} · ${targetLabel(r)}`,`${describeChange(r.before)} → ${describeChange(r.after)}`),'No retained changes.');
}
function audit(row) {
  auditPair=row;
  renderAudit();
  $('trustEvents').scrollTop=0;
  $('auditTitle').focus();
  $('trustAudit').scrollIntoView();
}
function trustCard(row) {
  const id=pairId(row), item=trustIndex.get(id), card=node('article');
  const check=node('input'); check.type='checkbox'; check.checked=trustSelected.has(id);
  check.onchange=()=>{
    if (check.checked) trustSelected.set(id,targetOf(row)); else trustSelected.delete(id);
    trustCounts();
  };
  const label=node('label',undefined,'check-label');
  label.append(check,node('span',[row.type,row.vendor,row.mac].filter(Boolean).join(' · ')));
  card.append(label,trustChip(row));
  if (row.alias) card.append(node('p','Alias · '+row.alias));
  if (row.log && boardRead.verified) card.append(node('p','Board · '+row.flags,'muted'));
  if (!row.log) card.append(node('p','Not in current LOG','muted'));
  if (item?.expires_at) card.append(node('p',(item.expired?'Expired ':'Until ')+item.expires_at));
  if (item?.evidence) card.append(node('p','Evidence · '+item.evidence));
  if (item?.item_id) card.append(node('p','Inventory · '+(equipment().find(i=>i.id===item.item_id)?.name || 'link unavailable')));
  const controls=node('div',undefined,'controls');
  controls.append(action('Edit / link',()=>editTrust([row])),action('History',()=>audit(row)));
  controls.append(action('Sessions',()=>{
    navigate('history');
    $('sessionSearch').value=`${row.type} ${row.mac}`;
    renderSessions(); $('sessionSearch').focus();
    $('sessionSearch').scrollIntoView({block:'center'});
  }));
  if (row.log) controls.append(action('Alias / LOG',()=>{
    const record=state.records.find(r=>pairId(r)===id);
    if (!record) return;
    openLog({show_hidden:true},record,targetOf(row));
    $('aliasInput')?.focus();
  }));
  card.append(controls);
  return card;
}
function renderTrust(force=false) {
  if ($('trustView').hidden) return;
  $('trustCreate').disabled=!collection || pending || !!collectionFailure;
  const filter=$('trustFilter').value, search=$('trustSearch').value.trim().toLowerCase();
  const records=state?.records||[];
  const stamp=JSON.stringify([trustScope,trustFailure,trustData?.revision,trustData?.entries.map(i=>i.effective),filter,search,trustLimit,
    records.map(r=>[pairId(r),r.alias,vendorOf(r),boardFlags(r)]),boardRead,equipment()]);
  if (!force && stamp===trustStamp) return;
  trustStamp=stamp;
  $('trustUnscope').hidden=!trustScope;
  if (trustScope) $('trustUnscope').textContent='Clear exact pair · '+targetLabel(trustScope);
  const pairs=new Map();
  for (const r of records) pairs.set(pairId(r),{...targetOf(r),alias:r.alias,vendor:vendorOf(r),flags:boardFlags(r),log:true});
  for (const r of (trustData?.entries||[])) if (!pairs.has(pairId(r))) pairs.set(pairId(r),targetOf(r));
  const matches=!trustData || trustFailure ? [] : [...pairs.values()].filter(r=>{
    if (trustScope && pairId(trustScope)!==pairId(r)) return false;
    const i=trustIndex.get(pairId(r)), status=i?.effective||'unknown';
    return (!filter || filter===status || (filter==='review' && status==='unknown') || (filter==='new' && !i) ||
      (filter==='expired' && i?.expired)) && [r.type,r.mac,r.alias,r.vendor].join(' ').toLowerCase().includes(search);
  });
  trustShown=matches.slice(0,trustLimit);
  const visible=new Set(trustShown.map(pairId));
  if (!trustFailure) for (const id of trustSelected.keys()) if (!visible.has(id)) trustSelected.delete(id);
  $('trustMore').hidden=matches.length<=trustLimit;
  $('trustStatus').textContent=trustFailure || (!trustData?'Checking host…':`${trustShown.length} shown / ${matches.length} matches · LOG + saved labels · revision ${trustData.revision}`);
  populate('trustRows',trustShown,trustCard,trustFailure || !trustData ? '' : 'No matching pairs.');
  trustCounts(); renderAudit();
}
$('trustFilter').onchange=$('trustSearch').oninput=()=>{ trustLimit=48; renderTrust(); };
$('trustRefresh').onclick=loadTrust;
$('trustAuditLink').onclick=$('allAudit').onclick=()=>audit(null);
$('trustMore').onclick=()=>{trustLimit+=48; renderTrust();};
$('trustAll').onclick=()=>{for (const r of trustShown) trustSelected.set(pairId(r),targetOf(r)); renderTrust(true);};
$('trustClear').onclick=()=>{trustSelected.clear(); renderTrust(true);};
$('trustBulk').onclick=()=>editTrust([...trustSelected.values()]);
$('trustCreate').onclick=()=>openItem('equipment');
function editTrust(rows) {
  if (!trustData || trustFailure || !rows.length) return;
  const targets=rows.map(targetOf), single=targets.length===1;
  const previous=single ? trustIndex.get(pairId(targets[0])) : null;
  trustDraft={targets,revision:trustData.revision,previous,items:structuredClone(equipment())};
  $('trustSave').disabled=false;
  $('trustForm').reset();
  $('trustNotice').textContent=$('trustError').textContent='';
  $('trustTitle').textContent=`Edit ${targets.length} exact pair${single?'':'s'} / host only`;
  $('trustTargets').textContent=targets.map(targetLabel).join('\n');
  const malformed=targets.some(r=>!/^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$/.test(r.mac));
  for (const o of $('trustChoice').options) o.disabled=malformed && ['known','trusted'].includes(o.value);
  if (malformed) $('trustError').textContent='Noncanonical address: trusted and known unavailable.';
  $('trustChoice').value=previous?.effective || '';
  $('trustExpiry').value=previous?.expires_at && !previous.expired ? previous.expires_at.slice(0,19) : '';
  trustDraft.expiry=$('trustExpiry').value;
  $('trustEvidence').value=previous?.evidence || '';
  $('trustEvidence').placeholder=single?'Optional · 512 characters':'Blank keeps each existing reason';
  $('trustRevoke').hidden=single && !previous;
  $('linkLabel').hidden=!single;
  $('bulkHelp').hidden=single;
  const select=$('trustItem');
  select.replaceChildren(new Option('No link',''));
  if (single) {
    for (const i of trustDraft.items) {
      if ((!i.type || i.type===targets[0].type) && (!i.mac || i.mac===targets[0].mac)) {
        select.append(new Option(`${i.name} · #${i.id}`,String(i.id)));
      }
    }
    if (previous?.item_id) {
      select.value=String(previous.item_id);
      if (!select.value) {
        select.append(new Option('Keep existing #'+previous.item_id,String(previous.item_id)));
        select.value=String(previous.item_id);
      }
    }
  }
  select.onchange(); $('trustChoice').onchange();
  $('trustDialog').showModal();
}
$('trustItem').onchange=()=>{
  const changed=$('trustItem').value && Number($('trustItem').value)!==trustDraft.previous?.item_id;
  $('trustVerified').checked=false;
  $('trustVerified').required=!!changed;
  $('confirmLink').hidden=!changed;
};
$('trustChoice').onchange=()=>{
  $('expiryLabel').hidden=$('trustExpiry').disabled=$('trustChoice').value!=='trusted';
};
$('trustCancel').onclick=()=>$('trustDialog').close();
$('trustDialog').oncancel=e=>{ if (savingTrust) e.preventDefault(); };
$('trustRevoke').onclick=()=>saveTrust(true);
$('trustForm').onsubmit=e=>{ e.preventDefault(); saveTrust(false); };
async function saveTrust(revoke) {
  if (savingTrust || $('trustSave').disabled) return;
  const {targets,revision,previous,items,expiry}=trustDraft;
  const disposition=revoke?'unknown':$('trustChoice').value;
  const body={targets,revision,disposition,expires_at:null};
  const error=$('trustError');
  if (trustFailure || revision!==trustData.revision) {
    error.textContent='Host changed or unavailable. Cancel and reopen after refresh. Draft retained here.';
    return;
  }
  if (!revoke) {
    const value=$('trustExpiry').value;
    if (disposition==='trusted' && value) {
      body.expires_at=value===expiry ? previous.expires_at : new Date(value+'Z').toISOString();
    }
    const evidence=$('trustEvidence').value;
    if (evidence || targets.length===1) body.evidence=evidence;
    if (targets.length===1) {
      const id=Number($('trustItem').value) || null;
      if (id!==(previous?.item_id || null)) {
        if (id) {
          const displayed=items.find(i=>i.id===id);
          if (!displayed || !$('trustVerified').checked || collectionFailure || changed(displayed)) {
            $('trustVerified').checked=false;
            $('trustSave').disabled=true;
            error.textContent='Check inventory and reopen to confirm the link.'; return;
          }
          body.expected_item=displayed;
        }
        body.item_id=id;
      }
    }
  }
  savingTrust=$('trustFields').disabled=true;
  const epoch=++trustEpoch, started=trustClock();
  error.textContent='Saving on host…';
  try {
    const response=await fetch('/api/trust',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal:AbortSignal.timeout(10000)});
    const data=await response.json();
    if (response.status===409) {
      $('trustVerified').checked=false;
      $('trustSave').disabled=true;
      throw Error('Host or inventory conflict. Cancel and reopen after refresh. Draft retained here.');
    }
    if (!response.ok) throw Error(data.error || `HTTP ${response.status}`);
    trustSelected.clear();
    if (epoch===trustEpoch) acceptTrust(data,started);
    $('trustNotice').textContent=`Saved local change for ${targets.length} exact ${targets.length===1?'pair':'pairs'} · revision ${data.revision}`;
    $('trustDialog').close();
  } catch (err) {
    error.textContent='Not confirmed · '+err.message;
  } finally {
    savingTrust=$('trustFields').disabled=false;
    loadTrust();
  }
}
setInterval(()=>{if (!document.hidden && $('trustView').hidden) loadTrust();},15000);
document.addEventListener('visibilitychange',()=>{
  ++trustEpoch;
  withholdTrust('Checking local labels');
  if (!document.hidden) loadTrust();
});
loadTrust();
restoreView();
pollCollection();
poll();
pollHealth();
loadRuns();