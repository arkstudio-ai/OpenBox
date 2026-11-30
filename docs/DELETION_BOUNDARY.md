# Shared deletion boundary

`backend/policies/deletion-boundary.md` defines one deletion boundary for all
ECD cloud-desktop and browser operations. It covers deleting, clearing, wiping,
or otherwise removing existing data or resources through any tool or route,
regardless of platform, object type, or recoverability. Platform and browser
skills do not duplicate it. Developers' coding agents read the identical policy in
[the backend development guide](../backend/AGENTS.md#deletion-boundary--ecd-与浏览器统一删除边界).
The [policy test](../backend/tests/unit/test_deletion_boundary.py) checks that both texts match.

Deletion requires explicit authorization of a reviewable scope. Existing approval
of the same scope remains valid. Targets must be identified independently of
changing list positions, execution stays within the approved set, and uncertain
results or unexpected loss stop deletion for a read-only investigation.

The instruction loader injects this policy on every model step of a deployment
that lists the file in `instructions`. Since ebe2278c (2026-10-26), the server
loads its checkout's `AGENTS.md` only if explicitly configured. Listing that file
would include its developer instructions in every request. The policy is a model
behavior boundary, not a tool-level authorization engine; it does not technically
block arbitrary shell, GUI, CDP, or API deletion. No destructive operation was
executed during validation.

## Deployment (decision for the operator)

Not done: no deployment configuration was changed together with the policy file.

- The backend image ships the policy at `/app/policies/deletion-boundary.md`
  (`backend/Dockerfile` copies `backend/`; nothing in `.dockerignore` excludes
  it). Its SHA-256 is
  febda736c984b96e405f84c55bbb4186b94bbf17c380c9b7de00e66bc94660be, the same
  bytes as the gw2 durable copy recorded on 2026-09-11 below.
- For the product's models to follow it, a deployment lists it in
  `instructions` in its `openbox.json`, next to its other entries:

  ```json
  "instructions": ["/app/policies/deletion-boundary.md"]
  ```

  Do not list `AGENTS.md`, and do not list two copies of the same text: every
  listed file is injected. A listed path that does not exist is skipped without
  an error, so check the result (last step).
- On 2026-09-11 gw2 listed `/tmp/openbox-blobs/policies/published-content.md`
  (below). Check what it lists and what that file holds now, in the backend
  container:

  ```bash
  docker compose exec -T backend python -c 'from core.config import get_config; print(get_config().instructions)'
  docker compose exec -T backend sha256sum /tmp/openbox-blobs/policies/published-content.md
  ```

  If that file is listed and has the hash above, the models already receive
  this policy, and pointing the entry at `/app/policies/deletion-boundary.md`
  only removes the dependency on a copy placed by hand on a volume. If it is not
  listed, missing or different, the models do not receive the current policy.
- The change is an edit of `config/openbox.json` and a backend restart (the
  configuration is read at start), with the idle gate and backups of
  docs/DEPLOY.md, on an image that has the file. Afterwards the loader names it:

  ```bash
  docker compose exec -T backend python - <<'EOF'
  import asyncio
  from core.config import get_config
  from session.instruction import instruction_system_with_config
  parts = asyncio.run(instruction_system_with_config(get_config(), discover_local=False))
  print([part.splitlines()[0] for part in parts])   # includes 'Instructions from: /app/policies/deletion-boundary.md'
  EOF
  ```

## Validation

- `tests/unit/test_deletion_boundary.py`: with the policy file in
  `instructions`, six model-family prompt builds include it through the
  instruction loader and leave out `AGENTS.md`'s kernel rules; the file equals
  the `AGENTS.md` section; with `instructions` empty nothing loads it.
- 2026-09-11: live gw2 cached-worker discovery and fresh-worker configured
  instructions both load the generalized policy and no longer load the
  published-content-only rule.
- 2026-09-11: backend, frontend, Redis, and PostgreSQL remain healthy; no
  restart was needed.

## Production activation on 2026-09-11

- Live copy: `/app/AGENTS.md` in `openbox-backend-1`.
- Durable copy: `/tmp/openbox-blobs/policies/published-content.md` on the existing
  `openbox_blob-data` volume. The legacy filename remains for compatibility with
  cached configuration; its contents are the shared ECD/browser deletion policy.
- `/opt/openbox/config/openbox.json` includes that durable path in `instructions`.
  Replacement containers also load the rule without depending on this source PR.
- The previous policy copies were backed up under
  `/tmp/openbox-blobs/policies/backups/` before replacement, after verifying their
  expected hashes. The earlier configuration backup remains at
  `/opt/openbox/backups/20260911-published-content-boundary/openbox.json.before`.
- Current policy SHA-256: febda736c984b96e405f84c55bbb4186b94bbf17c380c9b7de00e66bc94660be.

Once an image containing this `backend/AGENTS.md` is deployed and verified, remove
only the emergency instruction-list entry to avoid duplicate prompt text. Preserve
unrelated current configuration instead of restoring the historical config backup.

**Superseded:** that step relied on `/app/AGENTS.md` being discovered implicitly,
which ended with ebe2278c (2026-10-26). Removing the entry now removes the policy
from every prompt; see [Deployment](#deployment-decision-for-the-operator).
