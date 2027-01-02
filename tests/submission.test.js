'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

function setup(fetch) {
  const document = {body: {dataset: {}}, addEventListener() {}, querySelector: () => ({})};
  const app = vm.createContext({document, navigator: {}, fetch});
  vm.runInContext(fs.readFileSync('app/static/app.js', 'utf8'), app);
  vm.runInContext('state.selectedMeta = {type: "movie"}', app);
  const refresh = app.refreshJobs;
  app.refreshJobs = async () => true;
  const button = {disabled: false};
  const status = {classList: {add() {}, remove() {}}};
  return {app, document, refresh, button, status, submit: endpoint => app.submitRip(endpoint, {}, button, status)};
}

for (const endpoint of ['/api/rip', '/api/cd/rip']) {
  test(endpoint + ' sends one POST for a burst and distinguishes reused jobs', async () => {
    let count = 0;
    let resolve;
    const {button, status, submit} = setup(() => {
      count++;
      return new Promise(accept => { resolve = accept; });
    });
    const burst = Array.from({length: 24}, () => submit(endpoint));
    assert.equal(button.disabled, true);
    assert.equal(count, 1);
    resolve({ok: true, json: async () => ({job_ids: ['a', 'b'], reused_job_ids: ['a']})});
    await Promise.all(burst);
    assert.match(status.textContent, /Queued 1 new job\. 1 already queued or running/);
    assert.equal(button.disabled, false);
  });
}

test('network failure unlocks the form and an explicit retry can reuse a job', async () => {
  let count = 0;
  const {button, status, submit} = setup(async () => {
    if (++count === 1) throw new Error('offline');
    return {ok: true, json: async () => ({job_ids: ['a'], reused_job_ids: ['a']})};
  });
  await submit('/api/rip');
  assert.equal(count, 1);
  assert.match(status.textContent, /Check Jobs/);
  assert.equal(button.disabled, false);
  await submit('/api/rip');
  assert.match(status.textContent, /already queued or running/);
  assert.equal(count, 2);
});

test('refresh failure keeps the successful submission message', async () => {
  const {app, document, refresh, status, submit} = setup(async endpoint => {
    if (endpoint === '/api/jobs') throw new Error('offline');
    return {ok: true, json: async () => ({job_ids: ['a']})};
  });
  const list = {childElementCount: 0};
  const error = {};
  document.querySelector = selector => selector === '#jobs-list' ? list : error;
  app.refreshJobs = refresh;
  await submit('/api/rip');
  assert.match(status.textContent, /Queued 1 new job.*Refresh/);
  assert.equal(list.hidden, true);
  assert.match(error.textContent, /Could not load Jobs/);
});

test('a late initial Jobs response cannot overwrite a newer refresh', async () => {
  let respond;
  const {document, refresh} = setup(() => new Promise(resolve => { respond = resolve; }));
  let renders = 0;
  const list = {replaceChildren() { renders++; }};
  document.querySelector = () => list;
  const initial = refresh();
  const first = respond;
  const latest = refresh();
  respond({ok: true, json: async () => []});
  await latest;
  first({ok: true, json: async () => []});
  await initial;
  assert.equal(renders, 1);
  assert.equal(list.hidden, false);
});
