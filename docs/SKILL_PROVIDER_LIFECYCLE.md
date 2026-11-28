# Skill Provider lifecycle and scope contract

OpenBox resolves Skills through lifecycle-owned providers. Agent/session paths
must construct a `ScopeKey(user_id, project_id, workdir)` from already-resolved
session state; providers never infer a project from the backend process cwd.

## Provider contract

`backend/skill/provider.py` defines `SkillProvider` with:

- stable `id` and integer `rank`;
- `revision(scope)` and `observe(scope)` for body-free discovery;
- `list(scope)` as the provider-level listing API;
- `load(scope, candidate, revision=...)` for on-demand bodies;
- explicit `invalidate(scope)` and `dispose()` lifecycle hooks.

Every observation carries `complete`, `revision`, `diagnostics`, and
`available`. A cold provider failure produces an explicitly unavailable
catalog. An incomplete observation never replaces the registry's last-known
good (LKG) snapshot.

The standard registry (`create_default_skill_registry`) mounts five sources
(corrected 2026-11-29; an earlier version of this table listed four, with the
built-ins ranked last, which the code never did):

| Provider | What | Candidate scope | Rank | Layer (unified rule) |
|---|---|---|---:|---|
| `host-project` | session workdir dirs on the backend host (`.openbox/skills`, ...) | exact workdir | 100 | `project` |
| `host-builtin` | the backend checkout's built-ins (cwd `.openbox/skills`, ...) | project (user without a project) | 200 | `platform` |
| `personal-user-library` | owner-filtered personal library, projected through the sandbox | user | 200 | `user` |
| `wuying-scoped` | tenant-scoped Action Server catalogue | user | 400 | `user` |
| `host-global` | operator dirs (`~/.config/openbox/skills`, ...) | global | 600 | `global` |

Legacy rule (default): nearest scope wins before rank. Within the same scope,
lower rank wins, then provider id, then provider candidate stable id. The
built-ins beat user copies only through their project scope and, without a
project, through `host-builtin` sorting before `personal-user-library`.

Unified rule (`agent_tuning.unified_skill_registry`, `skill/precedence.py`):
built-in names are reserved (`platform` layer first), then `project` >
`user` > `global`; inside a layer the legacy order decides. It differs from
the legacy rule only when a project-directory Skill is named like a built-in.
The agent's listing, `skill_search` and the loader read the same snapshot, so
all three follow the rule; `skill.precedence.merge_listing` gives the app's
Skill page the same rule. Every discarded duplicate is reported as a
deterministic conflict diagnostic.

## Snapshot and loading invariant

The model-facing listing and loader share one `SkillCatalogSnapshot`. The
snapshot retains the selected provider id, provider revision, locator, and
scope without loading Skill bodies. At tool execution, the registry verifies:

1. the calling scope is the selected scope or its safe descendant;
2. the selected provider registration still exists;
3. provider revision is unchanged before and after body loading;
4. loaded name/install identity still matches the selected candidate.

Any mismatch returns a refresh-required error instead of loading from another
provider or tenant. This closes the catalogue/body TOCTOU gap.

## Cache and lifecycle

Completed cache keys contain the full `ScopeKey`, registry epoch, and every
provider revision. Concurrent observations for one key share a single in-flight
task. Explicit installation/removal invalidates the sandbox catalogue and the
two sandbox-backed Skill providers. The bounded TTL is only a fallback for
external filesystem or remote changes without a mutation notification.

Both completed-cache and LKG scope maps use the same bounded LRU limit.
Provider revisions, candidate counts, names, descriptions, sources, stable
ids, locators, paths, tool declarations, diagnostics, and metadata all have
hard bounds. Remote LKG rows retain only a body-free field allowlist; arbitrary
remote fields and Skill bodies are never copied into the provider cache.
Filesystem observations recheck their revision after every candidate has been
read, so a mixed pre/post-edit scan is incomplete and cannot replace LKG.

Registries are owned by their tenant-scoped `SandboxClient`; they are not kept
in a process-global tenant map. `register()`, `unregister()`, and `dispose()`
make test teardown and runtime client teardown explicit. The historical
host-only `skill.skill.list_skills()` / `get_skill()` calls remain available for
management integrations, while Agent resolution uses the scoped provider API.
