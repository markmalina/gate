# Gate MCP: Auth0 + ChatGPT activation runbook

This runbook activates the implemented OAuth resource-server boundary and the explicit,
idempotent reply-send MVP. It does not add a custom authorization server, expose secrets in
Git, or permit autonomous message sending.

## Fixed production identifiers

- Gate MCP resource / Auth0 API Identifier: `https://gate-production-bab1.up.railway.app/mcp`
- Protected-resource metadata:
  `https://gate-production-bab1.up.railway.app/.well-known/oauth-protected-resource/mcp`
- Gate MCP endpoint: `https://gate-production-bab1.up.railway.app/mcp`
- Access-token algorithm: `RS256`

OAuth issuer identifiers are exact strings. Preserve the trailing slash used by Auth0, for
example `https://example.eu.auth0.com/`.

## 1. Create the Auth0 API

In an Auth0 tenant, create an API with:

- Name: `Gate MCP`
- Identifier: `https://gate-production-bab1.up.railway.app/mcp`
- Signing algorithm: `RS256`
- Permissions:
  - `gate:status:read`
  - `gate:inbox:read`
  - `gate:drafts:write`
  - `gate:messages:send`

Enable RBAC and include permissions in access tokens. Assign only these permissions to Mark's
user for the private MVP. Existing ChatGPT connections must be reconnected after the fourth
permission is granted so that the new access token contains it.

## 2. Add explicit Gate grants to Mark's Auth0 user

Store this structure in the user's Auth0 `app_metadata`, using the real Gate UUID values:

```json
{
  "gate_access": {
    "workspace_id": "mark-personal",
    "account_ids": ["<allowed-account-uuid>"],
    "project_ids": ["<allowed-project-uuid>"]
  }
}
```

Do not put these authorization grants in `user_metadata`, which the user can edit.

## 3. Add namespaced access-token claims

Create and deploy an Auth0 Post Login Action, then attach it to the Login flow:

```javascript
exports.onExecutePostLogin = async (event, api) => {
  const access = event.user.app_metadata?.gate_access;
  if (!event.authorization || !access) return;

  const namespace = "https://gate-production-bab1.up.railway.app/claims";
  api.accessToken.setCustomClaim(`${namespace}/workspace_id`, access.workspace_id);
  api.accessToken.setCustomClaim(`${namespace}/account_ids`, access.account_ids);
  api.accessToken.setCustomClaim(`${namespace}/project_ids`, access.project_ids);
};
```

The Action must add claims to the access token, not only the ID token.

### Private pair check for Gate #1008

The single-account example above describes the original MVP. For this trial check
the current Gate M application, the Gate API audience and the existing owner
identity before changing anything. Use the two account constants and the one
default project in [identity.py](../app/models/identity.py). Preserve other
metadata. Never issue grants to other clients or users, add a wildcard, map
Telegram chat IDs to grants or publish token material. Review the active Login
flow and its deployed revision, including the refresh path. The example alone
does not check the client and audience. See the [Post Login trigger](https://auth0.com/docs/customize/actions/explore-triggers/post-login).

Inspect the private text of `gate_get_status` on the same connection. The
structured response reports the effective workspace selection. A separate
`owner_trial_grants` line compares the validated token with the trial boundary
before workspace resolution. It is only available to the bound owner with the
required scopes and an eligible status response.

| Value | Meaning |
|---|---|
| missing | The configured key was absent from the verified claims. Check both the issuer and the configured key. |
| partial | A strict subset of the required set was signed. |
| exact | Exactly the expected set was signed. |
| extra / different | The set contains unrelated grants. Stop and review the scope. |
| runbook / default / custom | The configured key uses the namespace above, the built-in Gate key, or another name. No configured key is echoed. |

After an approved correction obtain a newly issued access token for this
connection. Extra accounts or projects block this trial (`signed_scope_too_broad`).
Require both sets to be exact and `owner_trial_scope` to report
`scope_matches`. If it reports `effective_pair_missing`, check active readable
accounts in that workspace before changing Telegram. Verify each Business
binding and the fresh owner-only dialog separately. These hints never activate
a trial, approve a draft or replace the private Telegram confirmation.

## 4. Create the ChatGPT OAuth application

Create an Auth0 application for ChatGPT using Authorization Code with PKCE. Use the exact
callback URL displayed by ChatGPT when the Gate developer-mode app is created. Do not invent
or shorten the callback URL.

Keep the Auth0 client secret outside GitHub. Enter the client credentials only in the ChatGPT
developer-mode OAuth configuration when the UI requests them.

## 5. Configure Railway

Set these variables in the existing Gate production service:

```text
GATE_MCP_ENABLED=true
MCP_AUTH_MODE=oauth
MCP_AUTHORIZATION_SERVER=https://<tenant>.<region>.auth0.com/
MCP_PUBLIC_RESOURCE_URL=https://gate-production-bab1.up.railway.app/mcp
MCP_OAUTH_JWKS_URL=https://<tenant>.<region>.auth0.com/.well-known/jwks.json
MCP_OAUTH_ALLOWED_ALGORITHMS=RS256
MCP_OAUTH_WORKSPACE_CLAIM=https://gate-production-bab1.up.railway.app/claims/workspace_id
MCP_OAUTH_ACCOUNT_IDS_CLAIM=https://gate-production-bab1.up.railway.app/claims/account_ids
MCP_OAUTH_PROJECT_IDS_CLAIM=https://gate-production-bab1.up.railway.app/claims/project_ids
```

No Auth0 client secret is needed by Gate. Gate only verifies access tokens using the public
JWKS endpoint.

## 6. Connect ChatGPT and verify

In ChatGPT Developer Mode, create a private app pointing to the Gate MCP endpoint and choose
OAuth with the Auth0 application credentials. Then verify, in order:

1. ChatGPT discovers all five tools.
2. Login requests only `gate:status:read`, `gate:inbox:read`, `gate:drafts:write`, and `gate:messages:send`.
3. `gate_get_status` succeeds.
4. `gate_list_unanswered` returns only explicitly granted account/project data and labels every item `RU` or `BY`.
5. A fresh `gate_get_reply_context` returns the dialog, account, recipient and `context_snapshot`. Review the messages and raw events and require `context_ready=true`.
6. Pass that snapshot as `expected_context_snapshot` to `gate_save_reply_draft`. The saved draft reports `sent=false` and returns the account and recipient confirmation fields.
7. Before `gate_send_approved_reply`, ChatGPT shows Mark the final text, `RU`/`BY` account and recipient, then waits for explicit confirmation.
8. When Gate accepts a new dialog event before final admission, the old draft returns `context_changed` and `sent=false`. Show the result in the requesting Work: «Не отправлено. Пока готовился ответ, диалог изменился.» A fresh draft needs a fresh review and approval.
9. An unchanged, explicitly approved draft makes one Telegram send. Repeating the same tool call returns the existing attempt without another Telegram send.
10. A Telegram timeout returns `status=unknown`. Report the uncertainty in the requesting Work and wait for reconciliation.

## One owner grant for Telegram RU

In the existing Gate MCP API, add `gate:personal:owner` once and assign it both to
the existing Gate M application's User-Delegated Access and to the connected
owner's user permissions. Refresh the existing Gate M catalog and reconnect the
same user after deployment. Future Telegram RU tools in the main Gate M product
reuse this scope. Refresh discovery when new tools are released.

The RU worker checks the signed issuer, client, subject, workspace and account
against its existing binding. Register each new product operation with its exact
internal permission and checks. The owner scope permits only registered product
operations and does not replace an operation's confirmation, peer restrictions
or idempotency. Business and staging routes continue to use their own permissions.
Previously issued operation-specific user tokens keep their existing access.

## Rollback

Set `GATE_MCP_ENABLED=false` in Railway. Gate immediately returns 404 from `/mcp`; Telegram
ingress and the existing Telegram-admin workflow remain independent.
