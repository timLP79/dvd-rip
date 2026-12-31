'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const context = {fmtDuration: String};
vm.runInNewContext(fs.readFileSync('app/static/health.js', 'utf8'), context);
const report = context.ripReport;
const check = {status: 'passed', detail: 'Decoded', duration_seconds: 120, audio_tracks: 2};

test('source warnings survive a clean decode', () => {
  const result = report({drive_errors: 3, check}, 'done');
  assert.equal(result.kind, 'review');
  assert.match(result.text, /3 drive I\/O errors.*Decoded.*2 audio tracks/);
});

test('distinguishes missing counters, unchecked history and incomplete checks', () => {
  assert.equal(report(null, 'done').kind, 'unchecked');
  assert.equal(report({check: {status: 'unavailable'}}, 'done').kind, 'unchecked');
  assert.match(report({check}, 'done').text, /counter unavailable/);
  assert.equal(report({drive_errors: 0, check}, 'done').kind, 'passed');
  for (const status of ['warning', 'failed']) {
    assert.equal(report({check: {status}}, 'done').kind, 'review');
  }
});

test('slow writes hide ETA until growth resumes, even if percentage creeps up', () => {
  const sample = {idle_seconds: 5, write_age_seconds: 60};
  assert.equal(report(sample, 'running').paused, true);
  assert.equal(report({...sample, write_age_seconds: 0}, 'running').paused, false);
  assert.equal(report(sample, 'running', true).paused, false);
  assert.equal(report(sample, 'done').paused, false);
});
