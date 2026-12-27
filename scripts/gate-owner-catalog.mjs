// Offline evidence only. Names and the published limit cannot authorize a call.
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { compareTools } from './gate-baseline.mjs';

export const legacy = Object.freeze([
  "gate_get_status",
  "gate_list_unanswered",
  "gate_get_reply_context",
  "gate_save_reply_draft",
  "gate_prepare_reply_document",
  "gate_send_approved_reply",
  "gate_send_approved_document",
  "gate_queue_approved_reply_sequence",
  "gate_alpha_list_installations",
  "gate_alpha_get_webhook_status",
  "gate_alpha_control_installation",
  "gate_alpha_run_model_preflight",
  "gate_alpha_list_shadow_reviews",
  "gate_alpha_get_test_group_presence",
  "gate_alpha_send_review",
  "gate_alpha_verify_review_replay",
  "gate_beta_export_space_checkpoint",
  "gate_beta_get_provider_probe"
]);
export const core = Object.freeze([...legacy,
  'gate_get_owner_reply_readiness', 'gate_preview_reply_media',
  'gate_prepare_reply_media', 'gate_stop_reply_sequence',
]);
const trial = 'gate_prepare_owner_trial';
const media = 'gate_mtproto_media_prepare';

function advertisedLimit(description) {
  if (typeof description !== 'string') return null;
  const matches = [...description.matchAll(/(?:^|\s)([1-9]\d*) MiB total\b/g)];
  return matches.length === 1 ? Number(matches[0][1]) : null;
}

export function inspect(tools, profile) {
  const {client, mediaDescription, legacy: observed} = profile;
  const diff = compareTools(tools, client);
  const visible = new Map(tools.filter(t => !t._meta?.ui?.visibility ||
    t._meta.ui.visibility.includes('model')).map(t => [t.name, t.description]));
  const shared = name => visible.has(name) && client.includes(name);
  const coreMissing = core.filter(name => !shared(name));
  const legacyMatch = Array.isArray(observed) && observed.length === legacy.length &&
    legacy.every((name, i) => observed[i] === name);
  const limits = {server: advertisedLimit(visible.get(media)),
    client: advertisedLimit(mediaDescription)};
  const limitMatch = shared(media) && limits.server === 100 && limits.client === 100;
  const trialAvailable = shared(trial);
  const compatible = diff.missing.length === 0 && diff.extra.length === 0 &&
    !coreMissing.length && legacyMatch && limitMatch && trialAvailable;
  return {diff, coreMissing, legacyMatch, limits, limitMatch, trialAvailable, compatible};
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const read = path => JSON.parse(readFileSync(path, 'utf8'));
    const result = inspect(read(process.argv[2]).result.tools, read(process.argv[3]));
    console.log(JSON.stringify(result));
    if (!result.compatible) process.exitCode = 1;
  } catch {
    console.error('invalid_catalog_input');
    process.exitCode = 2;
  }
}
