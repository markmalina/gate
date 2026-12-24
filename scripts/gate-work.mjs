// Work-side policy check. No network, credentials or authority from repository text.
// Supply a trusted task record separately from observations for each release.
import { readFileSync } from 'node:fs';
import { isDeepStrictEqual } from 'node:util';
import { pathToFileURL } from 'node:url';

const sha = value => typeof value === 'string' && /^[a-f0-9]{40}$/.test(value);
const count = n => Number.isSafeInteger(n) && n >= 0;
const stop = reason => ({decision: 'stop', reason});
const routes = new Set(['gate', 'ru', 'by', 'recovery-main', 'recovery-ru']);
const limits = ['releases', 'checks', 'messages', 'providerCalls'];
const clean = {
  newCost: false, newRecipient: false, securityChange: false,
  irreversible: false, platformPending: false, scopeExpanded: false,
};

export function release(grant, facts, now = Date.now()) {
  if (!grant || grant.authority !== 'direct-gate-development' ||
      !Number.isSafeInteger(grant.issue) || grant.issue <= 0 ||
      !facts || facts.issue !== grant.issue || facts.active !== true ||
      !Number.isFinite(Date.parse(grant.until)) || Date.parse(grant.until) <= now ||
      !sha(grant.rollback) || !Array.isArray(grant.targets) ||
      !grant.targets.includes(facts.target) || !routes.has(facts.target))
    return stop('task');
  if (facts.previous !== 'reconciled' || facts.writerFree !== true ||
      facts.stagedClean !== true) return stop('reconcile');
  if (!isDeepStrictEqual(facts.exceptions, clean) || facts.scopeReviewed !== true ||
      facts.dataProtected !== true || facts.routeVerified !== true ||
      !Array.isArray(grant.effects) || !Array.isArray(facts.effects) ||
      !facts.effects.every(e => typeof e === 'string' && grant.effects.includes(e)))
    return stop('boundary');
  for (const key of limits) {
    const cap = grant.caps?.[key], used = facts.spent?.[key], next = facts.plan?.[key];
    if (!count(cap) || !count(used) || !count(next) || next > cap - used)
      return stop('budget');
  }
  if (facts.plan.releases !== 1 || facts.plan.checks < 1 ||
      facts.plan.messages > 0 && !facts.effects.includes('messages') ||
      facts.plan.providerCalls > 0 && !facts.effects.includes('providerCalls'))
    return stop('plan');
  const {head, main, prCI, pushCI, current, deployed} = facts;
  if (![head, main, current, deployed].every(sha) || main !== current ||
      !isDeepStrictEqual(prCI, {sha:head, result:'success'}) ||
      !isDeepStrictEqual(pushCI, {sha:main, result:'success'}) ||
      facts.mergeReviewed !== true) return stop('source');
  if (main === deployed) return {decision:'inspect', main};
  const result = {decision:'release', issue:grant.issue, target:facts.target,
    head, main, rollback:grant.rollback};
  if (facts.target === 'gate')
    result.command = '/ops-deploy production target=gate expected-source-sha=' + main;
  return result;
}

// This verifies the installation only. Always check health and the user scenario too.
export function installation({main, railway, runtime} = {}) {
  if (!sha(main) || railway?.status !== 'SUCCESS' || railway.sha !== main ||
      runtime?.service !== 'gate' || runtime.environment !== 'production')
    return stop('deployment');
  const observed = runtime.source_sha ?? runtime.commit;
  if (!sha(observed)) return stop('full_runtime_sha_required');
  if (observed !== main || ![main, main.slice(0,12)].includes(runtime.commit))
    return stop('runtime_drift');
  return {decision:'installed', main};
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const read = path => JSON.parse(readFileSync(path, 'utf8'));
    const [, , mode, file, observations] = process.argv;
    const result = mode === 'release' ? release(read(file), read(observations))
      : mode === 'installation' ? installation(read(file)) : stop('mode');
    console.log(JSON.stringify(result));
    if (result.decision === 'stop') process.exitCode = 1;
  } catch {
    console.error('invalid_work_input');
    process.exitCode = 1;
  }
}
