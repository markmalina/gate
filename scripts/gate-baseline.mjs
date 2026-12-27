// Offline comparison only. No authorization, deploy or direct requests to Gate.
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { installation } from './gate-work.mjs';

export function observeGate({main, railway, runtime, live, ready}) {
  const issues = [];
  if (live?.status !== 'alive' || live.service !== 'gate') issues.push('unavailable');
  const version = installation({main, railway, runtime});
  if (version.decision !== 'installed') issues.push(version.reason);
  if (ready?.checks?.migrations === 'failed') issues.push('migration_failed');
  if (ready?.status !== 'ready' || ready?.checks?.database !== 'ok' ||
      ready?.checks?.migrations !== 'ok' || ready.reason !== null) {
    if (!issues.includes('migration_failed')) issues.push('not_ready');
  }
  return {issues, eligibleForScenario: issues.length === 0};
}

// Compare only names, never log descriptions, input data or session identity.
export function compareTools(tools, clientNames) {
  const names = new Set();
  const model = new Set();
  const client = new Set();
  const register = (set, name) => {
    if (typeof name !== 'string' || !/^gate_[a-z0-9_]+$/.test(name) || set.has(name))
      throw new Error('invalid catalog');
    set.add(name);
  };
  if (!Array.isArray(tools) || !Array.isArray(clientNames) || !tools.length || !clientNames.length)
    throw new Error('empty catalog');
  for (const tool of tools) {
    register(names, tool.name);
    const visibility = tool._meta?.ui?.visibility;
    if (visibility !== undefined && (!Array.isArray(visibility) || !visibility.length ||
        visibility.some(v => !['app', 'model'].includes(v)))) throw new Error('invalid visibility');
    if (!visibility || visibility.includes('model')) model.add(tool.name);
  }
  for (const name of clientNames) register(client, name);
  const difference = (a, b) => [...a].filter(name => !b.has(name)).sort();
  const commands = ['gate_stop_reply_sequence', 'gate_queue_approved_reply_sequence'];
  return {server: names.size, model: model.size, client: client.size,
    missing: difference(model, client), extra: difference(client, model),
    sequenceNamesPresent: commands.every(name => model.has(name) && client.has(name))};
}

export function sample() {
  const main = 'a'.repeat(40);
  const base = {main, railway: {sha: main, status: 'SUCCESS'},
    runtime: {service: 'gate', environment: 'production', commit: main.slice(0,12), source_sha: main},
    live: {service: 'gate', status: 'alive'},
    ready: {status: 'ready', reason: null, checks: {database: 'ok', migrations: 'ok'}}};
  const cases = {control: {}, mismatch: {runtime: {...base.runtime, source_sha: 'b'.repeat(40)}},
    offline: {live: null, ready: null, runtime: null},
    behind: {ready: {status: 'not_ready', reason: 'migration_heads_mismatch',
      checks: {database: 'ok', migrations: 'failed'}}}};
  return {sample: 'gate-A1-v1', observations: Object.fromEntries(
    Object.entries(cases).map(([name, patch]) => [name, observeGate({...base, ...patch})]))};
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [, , mode, file, client] = process.argv;
    const read = path => JSON.parse(readFileSync(path, 'utf8'));
    if (mode === 'sample') console.log(JSON.stringify(sample()));
    else if (mode === 'catalog') {
      const result = compareTools(read(file).result.tools, read(client));
      console.log(JSON.stringify(result));
      if (!result.sequenceNamesPresent || result.missing.length || result.extra.length)
        process.exitCode = 1;
    } else if (mode === 'gate') {
      const result = observeGate(read(file));
      console.log(JSON.stringify(result));
      if (!result.eligibleForScenario) process.exitCode = 1;
    } else throw new Error();
  } catch {
    console.error('invalid_baseline_input');
    process.exitCode = 2;
  }
}
