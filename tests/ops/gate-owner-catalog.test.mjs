import assert from 'node:assert/strict';
import test from 'node:test';
import {core, legacy, inspect} from '../../scripts/gate-owner-catalog.mjs';

const names = [...core, 'gate_mtproto_media_prepare', 'gate_prepare_owner_trial'];
const profile = {client: names, legacy, mediaDescription: '100 MiB total.'};
const descriptors = names.map(name => ({name, description: profile.mediaDescription}));

test('owner profile needs all core tools, stable legacy status and the trial itself', () => {
  assert.equal(new Set(core).size, 22);
  assert.equal(new Set(legacy).size, 18);
  assert.equal(inspect(descriptors, profile).compatible, true);
  for (const removed of names) {
    const result = inspect(descriptors.filter(t => t.name !== removed),
      {...profile, client: names.filter(name => name !== removed)});
    assert.equal(result.compatible, false);
    assert.deepEqual(result.diff.missing, []);
    assert.deepEqual(result.diff.extra, []);
  }
  assert.equal(inspect(descriptors, {...profile, legacy: [...legacy].reverse()}).compatible, false);
  const app = descriptors.with(-1, {name: names.at(-1), _meta: {ui: {visibility: ['app']}}});
  assert.equal(inspect(app, profile).trialAvailable, false);
});

test('missing, old or conflicting size label fails without echoing descriptions', () => {
  for (const text of ['', '32.100 MiB total.', '32 MiB total.', '32 MiB total. 100 MiB total.']) {
    const result = inspect(descriptors, {...profile, mediaDescription: 'hidden ' + text});
    assert.equal(result.compatible, false);
    assert.equal(JSON.stringify(result).includes('hidden'), false);
  }
  assert.equal(inspect(descriptors.map(t => ({...t, description: '32 MiB total.'})),
    profile).compatible, false);
});
