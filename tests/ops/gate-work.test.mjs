import test from 'node:test';
import assert from 'node:assert/strict';
import {release, installation} from '../../scripts/gate-work.mjs';

const head = 'a'.repeat(40), main = 'b'.repeat(40), deployed = 'c'.repeat(40);
const grant = {
  authority:'direct-gate-development', issue:1058, targets:['gate'],
  until:'2026-12-24T16:29:00Z', rollback:deployed, effects:['status'],
  caps:{releases:4, checks:20, messages:0, providerCalls:0},
};
const facts = {
  issue:1058, active:true, target:'gate', previous:'reconciled', writerFree:true,
  stagedClean:true, scopeReviewed:true, dataProtected:true, routeVerified:true,
  mergeReviewed:true, effects:['status'], head, main, current:main, deployed,
  prCI:{sha:head,result:'success'}, pushCI:{sha:main,result:'success'},
  exceptions:{newCost:false, newRecipient:false, securityChange:false,
    irreversible:false, platformPending:false, scopeExpanded:false},
  spent:{releases:0, checks:1, messages:0, providerCalls:0},
  plan:{releases:1, checks:2, messages:0, providerCalls:0},
};
const check = patch => release(grant, {...facts,...patch}, Date.parse('2026-12-24T14:00Z'));
test('one task covers a reviewed fix with new PR, CI, merge and deployment', () => {
  assert.equal(check({}).command, '/ops-deploy production target=gate expected-source-sha=' + main);
  const next = 'd'.repeat(40), fix = 'e'.repeat(40);
  const again = check({head:fix, main:next, current:next, deployed:main,
    prCI:{sha:fix,result:'success'}, pushCI:{sha:next,result:'success'},
    spent:{...facts.spent,releases:1,checks:3}});
  assert.equal(again.decision,'release');
  assert.equal(again.rollback,deployed);
  assert.equal(again.command.endsWith(next),true);
  assert.deepEqual(check({deployed:main}),{decision:'inspect',main});
});
test('unknowns, drift, expanded effects, invalid evidence and spent limits stop', () => {
  for (const patch of [
    {issue:42},{active:false},{target:'by'},{target:'ru'},{effects:['messages']},
    {previous:'unknown'},{previous:undefined},{writerFree:false},{stagedClean:false},
    {dataProtected:false},{scopeReviewed:false},{routeVerified:false},{mergeReviewed:false},
    {head:main},{current:head},{prCI:null},{pushCI:{sha:main,result:'failure'}},
    {exceptions:{}},{plan:{...facts.plan,messages:1}},{spent:{...facts.spent,checks:19}},
    {spent:{...facts.spent,releases:4}},{spent:{...facts.spent,checks:-1}},
    ...Object.keys(facts.exceptions).map(k=>({exceptions:{...facts.exceptions,[k]:true}})),
  ]) assert.equal(check(patch).decision,'stop',JSON.stringify(patch));
  assert.equal(release(grant,facts,Date.parse(grant.until)).decision,'stop');
  assert.equal(release({...grant,authority:'issue'},facts,0).decision,'stop');
});
test('installed requires two independent matching full revision observations', () => {
  const railway = {sha:main,status:'SUCCESS'};
  const runtime = {service:'gate',environment:'production',commit:main.slice(0,12)};
  assert.equal(installation({main,railway,runtime}).reason,'full_runtime_sha_required');
  runtime.source_sha = main;
  assert.equal(installation({main,railway,runtime}).decision,'installed');
  for (const patch of [{source_sha:head},{environment:'staging'},{commit:head}])
    assert.equal(installation({main,railway,runtime:{...runtime,...patch}}).decision,'stop');
  assert.equal(installation({main,railway:{...railway,status:'BUILDING'},runtime}).decision,'stop');
});
