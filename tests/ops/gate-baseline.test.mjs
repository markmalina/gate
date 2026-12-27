import test from 'node:test';
import assert from 'node:assert/strict';
import {sample, compareTools, observeGate} from '../../scripts/gate-baseline.mjs';

test('A1: installation, liveness and migrations are independent', () => {
  const {control, mismatch, offline, behind} = sample().observations;
  assert.deepEqual(control, {issues: [], eligibleForScenario: true});
  assert.deepEqual(mismatch.issues, ['runtime_drift']);
  assert.ok(offline.issues.includes('unavailable'));
  assert.deepEqual(behind.issues, ['migration_failed']);
  for (const result of [offline, mismatch, behind, observeGate({})])
    assert.equal(result.eligibleForScenario, false);
});

test('app-only tools excluded, absent stop cannot pass on matching counts', () => {
  const queue = 'gate_queue_approved_reply_sequence', stop = 'gate_stop_reply_sequence';
  const tools = [{name: queue}, {name: stop, _meta: {ui: {visibility: ['app','model']}}},
    {name: 'gate_chunk', _meta: {ui: {visibility: ['app']}}}];
  assert.deepEqual(compareTools(tools, [queue, 'gate_other']), {
    server: 3, model: 2, client: 2, missing: [stop], extra: ['gate_other'],
    sequenceNamesPresent: false});
  assert.equal(compareTools(tools, [queue, stop]).sequenceNamesPresent, true);
  assert.equal(compareTools([{name: queue}], [queue]).sequenceNamesPresent, false);
  assert.throws(() => compareTools(tools, [queue, queue]));
  assert.throws(() => compareTools(tools.concat(tools), [queue]));
  assert.throws(() => compareTools([{name: queue, _meta:{ui:{visibility:[]}}}], [queue]));
});
