import test from 'node:test';
import assert from 'node:assert/strict';
import { promote } from '../../ops/recovery/promote.mjs';

const target = 'a'.repeat(40);
const before = 'b'.repeat(40);

function fixture() {
  const run = { id: 11, path: '.github/workflows/ci.yml', head_sha: target,
    head_repository: { full_name: 'markmalina/gate' }, head_branch: 'main',
    event: 'push', status: 'completed', conclusion: 'success' };
  const job = { name: 'backend', conclusion: 'success', head_sha: target };
  const state = { run, job, main: target, release: before, changes: [], status: 'ahead' };
  state.request = (path, body) => {
    if (body) {
      state.changes.push([path, body]);
      if (state.throwOnWrite) throw Error('timeout');
      state.release = body.sha;
      return {};
    }
    if (path === 'git/ref/heads/main') return { object: { sha: state.main } };
    if (path === 'git/ref/heads/release/recovery-main') return { object: { sha: state.release } };
    if (path === 'actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=' + target)
      return { total_count: 1, workflow_runs: [run] };
    if (path === 'actions/runs/11/jobs?per_page=100') return { total_count: 1, jobs: [job] };
    if (path === 'compare/' + before + '...' + target + '?per_page=1') {
      if (state.race) state.main = before;
      return { status: state.status, merge_base_commit: { sha: before } };
    }
    throw Error('Unexpected request: ' + path);
  };
  return state;
}

test('dry run, fast-forward and duplicate do at most one write to the dedicated branch', () => {
  const f = fixture();
  assert.equal(promote(target, false, f.request).status, 'ready');
  assert.equal(f.changes.length, 0);
  assert.equal(promote(target, true, f.request).status, 'promoted');
  assert.equal(promote(target, true, f.request).status, 'already-promoted');
  assert.deepEqual(f.changes, [['git/refs/heads/release/recovery-main', { sha: target, force: false }]]);
});

test('rejects stale, foreign, unchecked, divergent or moving sources before writing', () => {
  for (const change of [f => f.main = before, f => f.job.conclusion = 'skipped',
    f => f.run.conclusion = 'failure', f => f.run.head_sha = before, f => f.job.head_sha = before,
    f => f.run.head_repository.full_name = 'stranger/fork', f => f.run.event = 'pull_request',
    f => f.status = 'diverged', f => f.race = true]) {
    const f = fixture();
    change(f);
    assert.throws(() => promote(target, true, f.request));
    assert.equal(f.changes.length, 0);
  }
  assert.throws(() => promote('main', true, fixture().request), /full reviewed/);
});

test('ambiguous promotion is never retried', () => {
  const f = fixture();
  f.throwOnWrite = true;
  assert.throws(() => promote(target, true, f.request), /timeout/);
  assert.equal(f.changes.length, 1);
});
