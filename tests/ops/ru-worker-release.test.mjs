import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import {
  RAILWAY,
  RU_RELEASE,
  TARGETS,
  makeRailway,
  validateRuntime,
} from "../../.github/actions/gate-deploy/gate-deploy.mjs";

const sha = "a".repeat(40);
const id = "11111111-1111-4111-8111-111111111111";
const environment = {
  AGENT_OPS_DEPLOY_TARGET: "gate-ru",
  AGENT_OPS_EXPECTED_SOURCE_SHA: sha,
  AGENT_OPS_CALLER_REPOSITORY: "markmalina/gate",
  AGENT_OPS_CALLER_REPOSITORY_ID: "1293746267",
  AGENT_OPS_EXECUTOR_REPOSITORY: "markmalina/gate",
  AGENT_OPS_REF: "refs/heads/main",
  AGENT_OPS_WORKFLOW_REF: "markmalina/gate/.github/workflows/ru-worker-release.yml@refs/heads/main",
  AGENT_OPS_EVENT_NAME: "workflow_run",
  AGENT_OPS_RUN_ID: "1",
  AGENT_OPS_RUN_ATTEMPT: "1",
  AGENT_OPS_EXECUTOR_SOURCE_SHA: sha,
  AGENT_OPS_WORKFLOW_SHA: sha,
  AGENT_OPS_CHECKED_OUT_SHA: sha,
};

test("only the RU workflow and its tested checkout can select the RU worker", () => {
  assert.equal(validateRuntime(environment).target, "gate-ru");
  for (const patch of [
    { AGENT_OPS_DEPLOY_TARGET: "gate" },
    { AGENT_OPS_EXPECTED_SOURCE_SHA: "b".repeat(40) },
    { AGENT_OPS_WORKFLOW_REF: environment.AGENT_OPS_WORKFLOW_REF.replace("ru-worker-release", "ops-deploy") },
    { AGENT_OPS_EVENT_NAME: "workflow_dispatch" },
    { AGENT_OPS_RUN_ATTEMPT: "2" },
  ]) {
    assert.throws(() => validateRuntime({ ...environment, ...patch }));
  }
});

test("RU Railway executor rejects the production credential and confines deploy to the vault service", async () => {
  const token = "synthetic-ru-railway-token";
  function railway(scope) {
    const calls = [];
    const client = makeRailway({ target: "gate-ru", token, fetchFn: async (_, options) => {
      const { query, variables } = JSON.parse(options.body);
      calls.push(variables);
      if (query.includes("query FastDeployAuth")) {
        assert.deepEqual(variables, { projectId: RU_RELEASE.projectId });
        return Response.json({ data: {
          projectToken: { id, project: { id: scope.projectId }, environment: { id: scope.environmentId } },
          project: { id: RU_RELEASE.projectId, services: { edges: [{ node: { id: RU_RELEASE.serviceId } }] } },
        } });
      }
      assert.deepEqual(variables, { serviceId: RU_RELEASE.serviceId, environmentId: RU_RELEASE.environmentId, commitSha: sha });
      return Response.json({ data: { serviceInstanceDeployV2: id } });
    } });
    return { client, calls };
  }
  const bad = railway(RAILWAY);
  await assert.rejects(bad.client.authenticate(), /E_AUTH/u);
  await assert.rejects(bad.client.deploy(RU_RELEASE.serviceId, sha), /E_TARGET/u);
  assert.equal(bad.calls.length, 1);

  const correct = railway(RU_RELEASE);
  await correct.client.authenticate();
  await assert.rejects(correct.client.deploy(TARGETS.gate.serviceId, sha), /E_TARGET/u);
  assert.equal(await correct.client.deploy(RU_RELEASE.serviceId, sha), id);
  assert.equal(correct.calls.length, 2);
});

test("the release workflow requires an enabled worker and successful CI for the same main SHA", async () => {
  const workflow = await readFile(".github/workflows/ru-worker-release.yml", "utf8");
  const condition = workflow.match(/    if: >-\n      \$\{\{([\s\S]*?)\n      \}\}/u)?.[1];
  assert.ok(condition);
  const allowed = new Function("github", "vars", `return (${condition});`);
  const run = {
    path: ".github/workflows/ci.yml", event: "push", conclusion: "success",
    run_attempt: 1, head_branch: "main", head_repository: { id: 1293746267 }, head_sha: sha,
  };
  const github = {
    repository: "markmalina/gate", repository_id: "1293746267",
    ref: "refs/heads/main", run_attempt: 1, sha, event: { workflow_run: run },
  };
  const vars = { GATE_RU_AUTO_RELEASE: "true" };
  assert.equal(allowed(github, vars), true);
  assert.equal(allowed(github, {}), false);
  for (const patch of [
    { path: ".github/workflows/other.yml" }, { event: "pull_request" },
    { conclusion: "failure" }, { run_attempt: 2 }, { head_branch: "other" }, { head_sha: "b".repeat(40) },
    { head_repository: { id: 1 } },
  ]) {
    assert.equal(allowed({ ...github, event: { workflow_run: { ...run, ...patch } } }, vars), false);
  }
  assert.match(workflow, /environment: gate-ru-worker/u);
  assert.match(workflow, /secrets\.RAILWAY_RU_PROJECT_TOKEN/u);
  assert.doesNotMatch(workflow, /accept_deploy|serviceInstanceUpdate|volumeUpdate/u);
});

test("BY has a separate workflow, manifest proof and pinned service", async () => {
  const { BY_RELEASE, fastDeploy } = await import("../../.github/actions/gate-deploy/gate-deploy.mjs");
  const packageSha = "b".repeat(40);
  const by = {
    ...environment, AGENT_OPS_DEPLOY_TARGET: BY_RELEASE.target, GATE_BY_PACKAGE_SHA: packageSha,
    AGENT_OPS_WORKFLOW_REF: environment.AGENT_OPS_WORKFLOW_REF.replace("ru-worker", "by-worker"),
  };
  assert.throws(() => validateRuntime({ ...by, GATE_BY_PACKAGE_SHA: "" }));
  assert.throws(() => validateRuntime({ ...by, AGENT_OPS_DEPLOY_TARGET: "gate-ru" }));
  assert.throws(() => validateRuntime({ ...by, AGENT_OPS_WORKFLOW_REF: environment.AGENT_OPS_WORKFLOW_REF }));
  const proof = await fastDeploy({
    github: { resolveMain: async () => sha },
    railway: { authenticate: async () => {}, deploy: async (service, revision) => {
      assert.equal(service, BY_RELEASE.serviceId);
      assert.notEqual(service, RU_RELEASE.serviceId);
      assert.equal(revision, packageSha);
      return id;
    }, wait: async (service, deployment, revision) => {
      assert.deepEqual([service, deployment, revision], [BY_RELEASE.serviceId, id, packageSha]);
    } },
  }, validateRuntime(by));
  assert.equal(proof.result, "SUCCEEDED");
  assert.equal(proof.expectedSourceSha, sha);
  assert.equal(proof.deployments[0].sha, packageSha);
  const workflow = await readFile(".github/workflows/by-worker-release.yml", "utf8");
  assert.match(workflow, /git write-tree/u);
  assert.match(workflow, /HEAD:railway.personal-by.toml/u);
  assert.match(workflow, /github.event.workflow_run.head_sha == github.sha/u);
  assert.doesNotMatch(workflow, /accept_deploy|serviceInstanceUpdate|volumeUpdate|git push|git\/refs/u);
});
