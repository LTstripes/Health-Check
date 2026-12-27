/* Production JS over a synthetic DOM; no browser, runtime or provider calls. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const {rhr: packet, sleep} = JSON.parse(fs.readFileSync(0, 'utf8'));
class Clock extends Date { constructor() { super('2099-01-04T12:00:00Z'); } }
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.attrs = {}; this.events = {}; this.text = ''; }
  set textContent(text) { this.text = String(text); this.children = []; }
  get textContent() { return this.text + this.children.map(item => item.textContent).join(' '); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.text = ''; this.children = items; }
  setAttribute(key, value) { this.attrs[key] = value; }
  addEventListener(key, callback) { this.events[key] = callback; }
  removeEventListener(key) { delete this.events[key]; }
  focus() { this.focused = true; }
}
function tree(root) { return [root, ...root.children.flatMap(tree)]; }
function presentationText(root) { return root.tag === 'pre' ? '' : root.text + root.children.map(presentationText).join(' '); }
const tick = () => new Promise(resolve => setImmediate(resolve));
function fixture(params, mode = 'saved') {
  const result = structuredClone(packet);
  result.evaluated_at_utc = params.get('evaluated_at_utc');
  result.evaluation_local_date = params.get('evaluation_local_date');
  result.collection_policy = {status: 'valid', disabled_streams: ['google:heart_rate']};
  for (const [index, dto] of result.items.entries()) {
    const source = {source_id: 'source-' + index, provider_code: dto.query.provider_code,
      source_instance_id: 'synthetic-' + index, source_kind: 'synthetic', device_model: null, device_code: null, device_attributed: false};
    dto.query.evaluation_local_date = dto.query.requested_start_date = dto.query.requested_end_date = result.evaluation_local_date;
    dto.query.evaluated_at_utc = result.evaluated_at_utc;
    dto.query.source_id = params.get(index ? 'google_source_id' : 'garmin_source_id');
    dto.available_sources = [source];
    dto.source_identity = source;
    delete dto.source_selection;
    if (index && !dto.query.source_id) dto.source_selection = {
      state: 'unique_eligible_source', mode: 'auto', selected_source_id: source.source_id, search_complete: true};
    const age = index ? 3 : 0;
    const date = new Date(result.evaluation_local_date); date.setUTCDate(date.getUTCDate() - age);
    dto.state = age ? 'last_eligible' : 'exact'; dto.reason = null;
    dto.search.complete = true;
    dto.observation = {value: index ? 59 : 0, unit: 'bpm', source_local_date: date.toISOString().slice(0, 10),
      observation_age_days: age, record_status: 'partial', raw_payload_id: 'synthetic-raw', field_path: 'synthetic-field'};
    dto.refresh.terminal_status = 'reauth_required';
    dto.refresh.last_attempt_utc = '2099-01-03T23:40:10.123400+00:00';
    dto.refresh.last_successful_refresh_utc = '2099-01-02T00:15:12.003400+14:00';
    dto.newer_exclusions = index ? [{source_local_date: result.evaluation_local_date, reason: 'ambiguous_same_date_records', record_ids: ['a', 'b'], candidate_count: 2}] : [];
    if (mode === 'ambiguous' && index && !dto.query.source_id) {
      dto.available_sources.push({...source, source_id: 'source-other', source_instance_id: 'other'});
      dto.state = 'ambiguous'; dto.reason = 'source_selection_required'; dto.observation = dto.source_identity = null;
    }
    if (mode === 'cap') { dto.state = 'search_incomplete'; dto.reason = dto.search.reason = 'candidate_group_cap'; dto.search.complete = false; dto.search.incomplete_group_date = result.evaluation_local_date; dto.observation = null; }
  }
  return result;
}
function setup(mode = 'saved') {
  const elements = Object.fromEntries(['saved-diagnostics', 'saved-rhr-results', 'saved-rhr-feedback', 'saved-rhr-refresh', 'saved-rhr-clock'].map(id => [id, new Element('div')]));
  elements['data-status'] = {dataset: {ownerZone: 'Pacific/Kiritimati'}};
  const requests = [];
  const doc = {activeElement: null, querySelectorAll: () => [], createElement: tag => new Element(tag),
    getElementById: id => elements[id] || tree(elements['saved-rhr-results']).find(item => item.id === id)};
  const context = {document: doc, window: {}, Date: Clock, Intl, URLSearchParams, AbortController, setTimeout, clearTimeout,
    fetch: (url, options) => new Promise(resolve => requests.push({url, options, resolve}))};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../src/healthcheck/web/static/owner_dates.js'), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../src/healthcheck/web/static/data_status.js'), 'utf8'), context);
  const detail = elements['saved-diagnostics'];
  assert.equal(requests.length, 0);
  detail.open = true; detail.events.toggle();
  assert.equal(requests.length, 1);
  assert.match(requests[0].url, /evaluation_local_date=2099-01-05/);
  assert.equal(detail.events.toggle, undefined);
  async function finish(index, mutate, status = 200) {
    const request = requests[index], params = new URL(request.url, 'http://localhost').searchParams;
    const body = fixture(params, mode); if (mutate) mutate(body);
    request.body = body;
    request.resolve({ok: status === 200, status, json: async () => body}); await tick();
  }
  return {elements, requests, doc, finish, context, formatDate: context.window.healthcheckOwnerDate,
    refresh: () => elements['saved-rhr-refresh'].events.click()};
}
(async () => {
  const current = setup(); await current.finish(0);
  for (const key of ['results', 'refresh', 'feedback']) current.elements['saved-sleep-' + key] = new Element('div');
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../src/healthcheck/web/static/data_saved_sleep.js'), 'utf8'), current.context);
  const sleepRequest = current.requests[1];
  assert.match(sleepRequest.url, /saved-sleep.*evaluation_local_date=2099-01-05/);
  sleepRequest.resolve({ok: true, json: async () => sleep});
  await tick();
  const [garmin, google] = current.elements['saved-sleep-results'].children[0].children;
  assert.match(garmin.textContent, /Пробуждение: 2 января 2099.*потока сна Garmin — 3 января 2099, 12:45 UTC/s);
  assert.match(google.textContent, /Пробуждение: 1 января 2099.*потока сна Google — неизвестно/s);
  current.requests.pop();
  const capped = structuredClone(sleep);
  const item = capped.items.find(entry => entry.provider === "google");
  item.evaluation_night = {source_id: item.source.source_id,
    observation: {...item.observation, wake_date: capped.evaluation_local_date,
      observation_age_days: 0, partial: true, role_uncertain: true}};
  Object.assign(item, {state: "search_incomplete", search_complete: false,
    source: null, observation: null, reason: "search_work_cap",
    source_selection: {state: "search_incomplete", mode: "auto", selected_source_id: null}});
  const readSleep = async body => {
    current.elements['saved-sleep-refresh'].events.click();
    current.requests.pop().resolve({ok: true, json: async () => body});
    await tick();
    return current.elements['saved-sleep-results'];
  };
  const night = (await readSleep(capped)).children[0].children[1].textContent;
  assert.match(night, /проверена только эта дата.*Запись частичная.*роль этой сессии не подтверждена.*лимит поиска/s);
  assert.doesNotMatch(night, /Последний пригодный/);
  for (const mutate of [
    packet => {packet.evaluation_night.source_id = "unknown";},
    packet => {packet.evaluation_night.observation.wake_date = "2099-01-03";},
    packet => {packet.evaluation_night.observation.value = null;},
    packet => {packet.search_complete = true;},
  ]) {
    const invalid = structuredClone(capped);
    mutate(invalid.items.find(entry => entry.provider === "google"));
    assert.equal((await readSleep(invalid)).children.length, 0);
  }
  const text = current.elements['saved-rhr-results'].textContent;
  assert.match(text, /0 bpm/); assert.match(text, /59 bpm/); assert.match(text, /Возраст: 3 дн/);
  assert.match(text, /Нужен повторный вход/); assert.match(text, /Отдельный поток «Пульс» отключён/);
  assert.match(text, /ambiguous_same_date_records/); assert.match(text, /synthetic-raw/);
  assert.match(text, /Запись частичная/); assert.match(text, /правило возраста: не настроено/i);
  const visible = presentationText(current.elements['saved-rhr-results']);
  const body = current.requests[0].body;
  for (const dto of body.items) {
    assert.ok(visible.includes(current.formatDate(dto.observation.source_local_date)));
    assert.ok(visible.includes(current.formatDate(dto.query.evaluation_local_date)));
    assert.ok(visible.includes(current.formatDate(dto.refresh.last_attempt_utc)));
    assert.ok(visible.includes(current.formatDate(dto.refresh.last_successful_refresh_utc)));
    assert.ok(text.includes(dto.refresh.last_attempt_utc));
    assert.ok(text.includes(dto.refresh.last_successful_refresh_utc));
    assert.ok(text.includes(dto.observation.source_local_date));
  }
  assert.match(visible, /3 января 2099, 23:40 UTC/);
  assert.match(visible, /2 января 2099, 00:15 UTC\+14:00/); // preserve the supplied civil fields
  assert.doesNotMatch(visible, /\d{4}-\d{2}-\d{2}/);
  assert.ok(current.elements['saved-rhr-clock'].textContent.includes(current.formatDate(body.evaluated_at_utc)));
  assert.doesNotMatch(current.elements['saved-rhr-clock'].textContent, /\d{4}-\d{2}-\d{2}/);
  const missingDates = setup(); await missingDates.finish(0, body => {
    body.items[0].refresh.last_attempt_utc = null;
    body.items[0].refresh.last_successful_refresh_utc = '2099-02-30T12:00:00Z';
  });
  assert.ok(presentationText(missingDates.elements['saved-rhr-results']).includes(missingDates.formatDate(null)));
  assert.ok(presentationText(missingDates.elements['saved-rhr-results']).includes(missingDates.formatDate('2099-02-30T12:00:00Z')));
  assert.equal(current.requests[0].options.cache, 'no-store');
  assert.match(current.requests[0].url, /^\/api\/imports\/saved-rhr\?/);
  assert.ok(tree(current.elements['saved-rhr-results']).filter(item => item.tag === 'details').every(item => !item.attrs.open));
  const autoControl = tree(current.elements['saved-rhr-results']).find(item =>
    item.tag === 'details' && tree(item).some(child => child.id === 'saved-source-google_health'));
  assert.ok(autoControl && !autoControl.attrs.open);
  current.refresh(); current.refresh();
  assert.equal(current.requests[1].options.signal.aborted, true);
  await current.finish(2, body => { body.items[0].observation.value = 72; });
  await current.finish(1, body => { body.items[0].observation.value = 99; });
  assert.match(current.elements['saved-rhr-results'].textContent, /72 bpm/);
  assert.doesNotMatch(current.elements['saved-rhr-results'].textContent, /99 bpm/);
  assert.equal(current.elements['saved-rhr-results'].attrs['aria-busy'], 'false');
  const choices = setup('ambiguous'); await choices.finish(0);
  assert.match(choices.elements['saved-rhr-results'].textContent, /Выберите источник явно/);
  const select = choices.doc.getElementById('saved-source-google_health');
  select.value = 'source-other'; choices.doc.activeElement = select; select.events.change();
  assert.match(choices.requests[1].url, /google_source_id=source-other/);
  await choices.finish(1, body => {
    const dto = body.items[1]; dto.source_identity = {...dto.source_identity, source_id: 'source-other'};
    dto.available_sources = [dto.source_identity];
  });
  assert.equal(choices.doc.getElementById('saved-source-google_health').focused, true);
  for (const mutate of [body => body.items.pop(), body => body.items[0].query.metric_code = 'sleep',
    body => body.items[0].observation.observation_age_days = 5, body => body.items[0].source_identity.provider_code = 'google_health']) {
    const invalid = setup(); await invalid.finish(0, mutate);
    assert.equal(invalid.elements['saved-rhr-feedback'].dataset.failureCode, 'invalid_response');
    assert.equal(invalid.elements['saved-rhr-results'].children.length, 0);
  }
  const cap = setup('cap'); await cap.finish(0);
  assert.match(cap.elements['saved-rhr-results'].textContent, /candidate_group_cap/);
  assert.doesNotMatch(presentationText(cap.elements['saved-rhr-results']), /\d{4}-\d{2}-\d{2}/);
  assert.doesNotMatch(cap.elements['saved-rhr-results'].textContent, /59 bpm/);
  const failed = setup(); await failed.finish(0, body => {body.secret = 'synthetic-secret';}, 503);
  assert.equal(failed.elements['saved-rhr-feedback'].dataset.failureCode, 'database_unavailable');
  assert.doesNotMatch(failed.elements['saved-rhr-feedback'].textContent, /synthetic-secret/);
  console.log('PASS: saved values, formatted civil/UTC/offset dates with exact disclosure, missing/invalid dates, age, refresh separation, overrides, caps, validation, repeated and late requests');
})().catch(error => {console.error(error); process.exitCode = 1;});
