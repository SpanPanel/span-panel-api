# Releasing

This repository publishes **more than one PyPI distribution** from a single source tree. That makes releasing less obvious than `git tag && push`, so this document is the reference: what lives where, how a tag selects what gets published, and what an
administrator has to do to release everything.

## Layout

One repository, one [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/), independent distributions:

| Distribution              | Directory            | Manifest                           | Purpose                                                                 |
| ------------------------- | -------------------- | ---------------------------------- | ----------------------------------------------------------------------- |
| `span-panel-api`          | repository root      | `pyproject.toml`                   | The **bootstrap** — transport, dispatch, protocols. Contains no parser. |
| `span-panel-api-schema-1` | `packages/schema-1/` | `packages/schema-1/pyproject.toml` | Parent/child-schema parser (`data-model-version` 1.x)                   |

`span-panel-api-schema-0`, the flat-schema parser (firmware `r202603`–`r202627`), was retired in 3.11.0 and its package removed from the workspace. Its releases stay on PyPI, and a `schema-0-v*` tag now fails at the manifest check below.

Adapters are discovered at runtime through the `span_panel_api.schema_adapters` entry-point group. The bootstrap never imports an adapter, and adding an adapter to the field is an install, not an upgrade. Future adapters follow the same pattern under
`packages/schema-N/`.

Consequences for releasing:

- **Each distribution has its own version number** in its own manifest.
- **Each distribution is its own PyPI project**, with its own trusted publisher.
- **A release publishes exactly one distribution.** Releasing "the repo" means cutting one release per distribution.

## Two version axes

The bootstrap and the adapters do not share a version, and this is deliberate rather than an oversight.

- **The bootstrap** versions on its own library API — the transport and the `SchemaAdapter` protocol.
- **An adapter** versions on _its_ library API. The wire format it parses is fixed and is declared by `SUPPORTS_DATA_MODEL_VERSIONS`, not by the version number. A release of `span-panel-api-schema-1` means the parser changed, never that the panel did.

So `span-panel-api 3.0.0` and `span-panel-api-schema-1 1.0.0` are unrelated numbers, and either can move without the other.

Each adapter declares a floor on the bootstrap in its manifest, in the form `span-panel-api>=X.Y.Z,<4.0`. That dependency is why the versions committed in the manifests are load-bearing: they participate in resolution, so they are not placeholders that a
release process may overwrite.

A released version's floors name **stable** versions on purpose. A specifier that names a prerelease is pip's own signal that prereleases are acceptable for that requirement, so a floor left pointing at a beta would leave a released install willing to
resolve a future beta of its sibling without anyone asking for one. A beta is the one exception; see [Pre-releases](#pre-releases).

## How a tag selects a distribution

`.github/workflows/release.yml` runs on `release: published`, or by hand (see [If no run starts](#if-no-run-starts)), and derives everything from the tag name. There is no lookup table — the manifest path is computed by convention:

| Tag               | Distribution published    | Manifest read                      |
| ----------------- | ------------------------- | ---------------------------------- |
| `vX.Y.Z`          | `span-panel-api`          | `pyproject.toml`                   |
| `schema-N-vX.Y.Z` | `span-panel-api-schema-N` | `packages/schema-N/pyproject.toml` |

Worked example for `schema-1-v1.0.0b1`:

```text
TAG                 = schema-1-v1.0.0b1
${TAG#schema-}      → 1-v1.0.0b1          strip leading "schema-"
${SCHEMA%%-v*}      → 1                   strip trailing "-v…"      ⇒ schema number
PACKAGE             = span-panel-api-schema-1
MANIFEST            = packages/schema-1/pyproject.toml
VERSION             = ${TAG#schema-1-v} → 1.0.0b1
```

Because the schema number is _extracted_ rather than enumerated, a future `schema-2-v0.1.0` resolves to `packages/schema-2/pyproject.toml` with no change to the workflow.

A tag matching neither form (`1.2.3`, `nightly`) fails immediately with a message naming both accepted forms.

## The tag does not set the version

The workflow **verifies** the version; it does not write it.

```text
tag  schema-1-v1.0.0b1
  ⇒ packages/schema-1/pyproject.toml must declare version = "1.0.0b1"
  ⇒ otherwise the job fails without publishing
```

This means the release ritual is **bump, commit, then tag** — never tag-and-let-CI-stamp. Earlier versions of this workflow rewrote the version from the tag with `sed`, which cannot work here: there is no single manifest to stamp, and the adapter's
dependency floor on the bootstrap means a stamped version could silently disagree with what resolution actually uses.

A mismatch is a hard failure with both numbers in the message, so the common mistake — tagging before committing the bump — is caught before anything reaches PyPI.

## Releasing one distribution

1. **Bump the version** in that distribution's manifest, and record the change in its `CHANGELOG.md` (the root one for the bootstrap, `packages/schema-N/CHANGELOG.md` for an adapter).

   **Changelogs carry public versions only.** A beta gets no heading of its own: fold its changes into the entry for the public version it is working towards, described against the **last public release** rather than against the beta before it. A fix that
   only repairs something an earlier beta broke does not appear at all — from the point of view of somebody upgrading between released versions, it never happened. This keeps the file answering the question a reader actually has ("what changes if I
   upgrade?") instead of narrating development.

   So the heading names the public version even while the manifest carries a beta's number: a beta's bump changes the manifests and the lockfile, never a changelog heading. A version withdrawn from PyPI keeps a one-line `## [X.Y.Z] [YANKED]` entry naming
   the version that replaces it, and its surviving changes move into that version's entry, still described against the last public release.

2. **Merge to `main`** and let CI go green.
3. **Create a GitHub Release:**
   - **Tag** — `vX.Y.Z` or `schema-N-vX.Y.Z`, per the table above.
   - **Target** — the branch holding the bump: `main`, unless the release comes from a `prerelease/*` branch. A tag cut from the wrong branch builds the wrong version and fails the verification step.
   - **Set as a pre-release** — tick this for any `aN` / `bN` / `rcN` version.
4. **Approve the deployment.** The `release` environment requires the maintainer's approval, so the run waits, with nothing checked or built yet, until it is approved from the run's page ("Review deployments").
5. **Watch the run.** `gh run watch "$(gh run list --workflow=release.yml --limit 1 --json databaseId -q '.[0].databaseId')"`

The job prints exactly what it resolved, which is the first thing to read if something looks wrong:

```text
Tag 'schema-1-v1.0.0b1' releases span-panel-api-schema-1 1.0.0b1 from packages/schema-1/pyproject.toml
Version 1.0.0b1 confirmed.
```

### If no run starts

The workflow starts from GitHub's `release: published` event, and a dropped event is silent: the release and its tag exist, but no run appears. Start it by hand with the tag as the ref:

```bash
gh workflow run release.yml --ref schema-1-v1.0.0b1
```

Give a tag, never a branch. A branch name carries no distribution or version, so the job fails at the first check.

## Releasing every distribution

There is no "release everything" button, and that is intentional — the distributions version independently, so a coordinated release is a sequence of single-distribution releases rather than one action.

To release the whole workspace:

1. Bump every manifest that changed, in one branch, with its changelog entry.
2. If the bootstrap's version moved and adapters need the new floor, update `span-panel-api>=…` in each adapter manifest **in the same branch**. Do not release an adapter whose floor points at a bootstrap version that is not yet on PyPI, unless the
   bootstrap's extra also floors on this adapter's new version: then the floors name each other, and step 4's last case puts the adapter first.
3. Merge and let CI go green.
4. Cut the releases so that **a distribution whose floor names another's new version goes after it**, except where the floors name each other (the last case below). PyPI accepts them in any order, but this one means there is never a window in which a
   distribution is installable and what it requires is not.

   - When the adapters' floors on `span-panel-api` move to the new bootstrap, cut the **bootstrap first**, then each adapter:

     ```text
     v3.0.0                → span-panel-api
     schema-1-v1.0.0       → span-panel-api-schema-1
     ```

   - When the bootstrap raises its extras' floors (`span-panel-api-schema-1>=…`) to adapter versions not yet on PyPI, cut **those adapters first**, then the bootstrap. Released first, the bootstrap would leave `span-panel-api[schema-1]` at the new version
     unresolvable until the adapter arrives.
   - When both floors move in one release, each naming the other's new version, cut **the adapter first**. Its floor on the bootstrap is a hard dependency, so until the bootstrap arrives a resolver keeps the adapter users already have. The bootstrap's
     floor on the adapter binds only through its extra, so a bootstrap released first could be installed on its own beside an older adapter it refuses at discovery. An adapter that needs nothing from the new bootstrap keeps its floor where it is, which
     avoids the case altogether.

5. Verify from PyPI rather than from CI — see below.

Only bump and release what actually changed. A distribution with no changes does not need a release just because a sibling had one.

## Adding a new adapter

When `packages/schema-N/` lands, the workflow needs no edit — but PyPI does, and this is the step that will be forgotten:

1. **Create the PyPI project and its trusted publisher before the first release.** Because the project does not exist yet, this is a _pending publisher_, added from account/organization publishing settings rather than from the (non-existent) project page:

   | Field             | Value                     |
   | ----------------- | ------------------------- |
   | PyPI Project Name | `span-panel-api-schema-N` |
   | Owner             | `SpanPanel`               |
   | Repository name   | `span-panel-api`          |
   | Workflow name     | `release.yml`             |
   | Environment name  | `release`                 |

   Every field except the project name is identical across all distributions here, since they all publish from the same repository and workflow. Once the project exists, the same entry is visible and editable at
   `https://pypi.org/manage/project/<name>/settings/publishing/`.

2. **Add the package to the workspace** — it is matched by `members = ["packages/*"]` automatically, but the root `[tool.uv.sources]` and the dev dependency group need an entry if the test suite is to exercise it.
3. **Ship a `py.typed` marker** in the new package. CI fails the build without it.

Trusted publishing verifies repository, workflow filename, and environment — it cannot distinguish _which_ distribution a run is building. That is inherent to a monorepo, and it is why the workflow builds only the tagged package: `dist/` never contains a
sibling that could be uploaded by accident.

## What the workflow checks

The job starts once the deployment is approved, then runs these in order, all before anything is uploaded:

1. **Tag names a known distribution** — otherwise fail, naming both accepted forms.
2. **The derived manifest exists** — catches a `schema-N` tag with no matching directory.
3. **The tag version equals the committed version** — read with `tomllib`, compared exactly.
4. **Only the tagged package is built** — `uv build --package <name>`, so `dist/` holds exactly one distribution.
5. **Every built wheel ships `py.typed`** — a fully annotated distribution that omits it resolves as `Any` for every downstream consumer, silently undoing the strict typing this repository maintains.

| Failure                                     | Meaning                                                                                                         |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `Tag '…' names no distribution`             | Tag is malformed. Use `vX.Y.Z` or `schema-N-vX.Y.Z`.                                                            |
| `resolves to '…', which does not exist`     | Tag names a schema whose directory is not in this commit — usually a tag cut from the wrong branch.             |
| `declares version 'A' but the tag says 'B'` | The bump was not committed, or the release targets the wrong branch.                                            |
| `ships no py.typed marker`                  | The new package is missing the marker file.                                                                     |
| OIDC / trusted publishing rejection         | The PyPI publisher for that project is missing or does not match. Nothing was uploaded; fix and re-run the job. |

A failed release is safe. Every check runs before upload, so a failure means nothing reached PyPI.

How to retry depends on the cause, because a re-run builds the tag's own commit again. A fault outside the repository, such as a missing PyPI publisher, needs only the job re-run once it is fixed. A missing bump or a tag on the wrong commit needs the tag
recreated: delete the release and its tag (`gh release delete <tag> --cleanup-tag`), then publish the release again from the right commit.

## Verifying a release

CI going green proves the build, not the install. The seam this repository is built around — a bootstrap that finds a parser it never imports — can only be exercised across a real package boundary, so verify from PyPI:

```bash
# 1. The bootstrap alone must fail by name, not with ModuleNotFoundError
python3 -m venv .solo && ./.solo/bin/pip install span-panel-api
./.solo/bin/python -c "
from span_panel_api.adapters import installed_adapter_keys, resolve_adapter
from span_panel_api.exceptions import SpanPanelAdapterMissingError
print('adapters:', installed_adapter_keys())
try:
    resolve_adapter('schema_1', 'release check')
except SpanPanelAdapterMissingError as exc:
    print('raised as designed:', exc.needed, exc.available)
"

# 2. The extra is the upgrade path, so check it resolves the adapter through discovery
python3 -m venv .both && ./.both/bin/pip install "span-panel-api[schema-1]"
./.both/bin/python -c "
from span_panel_api.adapters import installed_adapter_keys
print('adapters:', installed_adapter_keys())
"
```

Expected: `adapters: []` then a named `SpanPanelAdapterMissingError` in the first, and `adapters: ['schema_1']` in the second.

Add `--pre` only when the versions being verified are pre-releases. A final's floors never name a prerelease, so verifying one needs no `--pre`.

## Pre-releases

Versions like `3.0.0b1` are pre-releases in both places that matter:

- **PyPI** will not install them without `--pre`, so `pip install span-panel-api` continues to resolve the last stable release.
- **GitHub** should have "Set as a pre-release" ticked, which keeps them out of the repository's "Latest release" slot.

The publish workflow itself does not care — `on: release: published` fires either way.

**A beta's floors name betas, and the final restores stable ones.** A beta built against a sibling's beta floors on that beta (`span-panel-api>=3.6.1b1` in the adapter, `span-panel-api-schema-1>=1.2.1b1` in the extra), because no stable floor can express
it: `>=3.6.1` excludes `3.6.1b1`, which sorts before it, and `>=3.6.0` admits a stable version that lacks what the beta needs. The final's bump moves every such floor back to the stable version (`>=3.6.1`, `>=1.2.1`); check the built wheels'
`Requires-Dist` for a leftover `b` or `rc` before tagging.

## When the emitter releases

`ebus-panel-sim` is a pinned dev dependency, so a release past the pin arrives the way every other dependency's does: as a Dependabot pull request, ungrouped and on its own. Following it is bump the pin, re-run `scripts/capture_parent_child_reference.py`,
run the suite — and the suite is what says whether the wire moved. See DEVELOPMENT.md, "Conformance against the specification and the producer". If the capture changes, that is a release of `span-panel-api-schema-1`, for the reason the next section gives.

## A capture change is a release of the adapter that ships it

Each adapter carries the reference capture its consumers test against — `span_panel_api_schema_1/reference/parent_child_tree.json`. That is package data, so re-running a capture changes what the wheel contains even when no parser did, and that is a release
of that adapter like any other change to its contents. Bump the adapter's version and add a CHANGELOG entry saying the capture moved; downstream test suites read these bytes out of the version they pin, and a version that silently means two different trees
is the thing this arrangement exists to prevent.
