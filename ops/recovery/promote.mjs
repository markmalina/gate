// Promote an explicitly selected, tested Gate main revision. No Railway token.
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const repo = 'markmalina/gate';
const branch = 'release/recovery-main';
const sha = /^[a-f0-9]{40}$/;

function api(path, body) {
  const args = ['api', '--hostname', 'github.com', 'repos/' + repo + '/' + path];
  if (body) args.push('--method', 'PATCH', '--input', '-');
  return JSON.parse(execFileSync('gh', args, {
    encoding: 'utf8', input: JSON.stringify(body), timeout: 30000,
  }));
}

function check(ok, message) {
  if (!ok) throw new Error(message);
}

export function promote(target, write = false, request = api) {
  check(typeof target === 'string' && sha.test(target), 'Supply the full reviewed main SHA');
  const head = name => request('git/ref/heads/' + name).object.sha;
  const previous = head(branch);
  check(sha.test(previous), 'Invalid release ref');
  if (previous === target) return { status: 'already-promoted', target };
  check(head('main') === target, 'Stale main');
  const runs = request('actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=' + target);
  check(runs.total_count === 1, 'Expected one push CI');
  const [ci] = runs.workflow_runs;
  check(ci.path === '.github/workflows/ci.yml' && ci.head_repository?.full_name === repo &&
    ci.head_branch === 'main' && ci.head_sha === target && ci.event === 'push' &&
    ci.status === 'completed' && ci.conclusion === 'success' && Number.isSafeInteger(ci.id),
  'Unverified CI');
  const jobs = request('actions/runs/' + ci.id + '/jobs?per_page=100');
  const backend = jobs.jobs.filter(job => job.name === 'backend');
  check(jobs.total_count === jobs.jobs.length && backend.length === 1 &&
    backend[0].conclusion === 'success' && backend[0].head_sha === target, 'Unverified backend');
  const diff = request('compare/' + previous + '...' + target + '?per_page=1');
  check(diff.status === 'ahead' && diff.merge_base_commit.sha === previous,
    'Refusing divergent history');
  const proof = { previous, target, ci: ci.id };
  if (!write) return { status: 'ready', ...proof };
  check(head(branch) === previous && head('main') === target, 'Head changed during checks');
  // Never retry an ambiguous write. Observe the remote release ref and deployment first.
  request('git/refs/heads/' + branch, { sha: target, force: false });
  check(head(branch) === target, 'Unexpected release ref after promotion');
  return { status: 'promoted', ...proof };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [, , target, flag, ...extra] = process.argv;
  check(extra.length === 0 && (flag === undefined || flag === '--publish'), 'Invalid arguments');
  console.log(JSON.stringify(promote(target, flag === '--publish')));
}
