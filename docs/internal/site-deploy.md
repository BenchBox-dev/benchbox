# Site deploy

benchbox.dev is built and deployed from
[`BenchBox-dev/benchbox-site`](https://github.com/BenchBox-dev/benchbox-site)
by its `.github/workflows/deploy.yml`. Deploys, rollback, the deploy target
variable and the gates are described in the "Deploys" section of that
repository's `AGENTS.md` and in its `README.md`.

This repository feeds the site through one artifact. After each successful
push to `develop`, `.github/workflows/site-inputs.yml` builds the
`site-inputs-<sha>` bundle with `make site-inputs` (`scripts/site_inputs.py`)
and sends it to the site repository as a `core-bundle` dispatch. The bundle
carries the Explorer snapshot and fixtures, the prompt catalog, the
`docs-data` and `doc-contracts.json` facts, and the attestations the site's
deploy checks. The site-owned Markdown lives in the site repository; core no
longer ships docs sources or downloads.

The site, the Results Explorer app, the landing page, the blog and blog drafts
live only in the site repository. Change them there by pull request.

## Changing the default Explorer read model

Every site deploy builds from `benchbox-site` `main`, whose build refuses a
read model outside the range declared in
`explorer/scripts/explorer-build-contract.mjs`. Change the default here in this
order:

1. Make the new version selectable and leave the default alone.
2. Teach the site to read it and merge that to `benchbox-site` `main`. Checking
   that the resulting deploy succeeds is advisable.
3. Change the default.

A pull request that changes `EXPLORER_READ_MODEL_VERSION` fails the `ci-paths`
job (`scripts/check_read_model_default.py`) unless the new value is inside that
range, or when the range cannot be read.

## Bundle profiles

The published bundle is schema 6. `scripts/site_inputs.py build` takes
`--profile schema6|schema5|schema4|exact3|candidate6|candidate5|candidate4`, and `schema6` is the
default: the schema 5 members plus `result-bundle.schema.json` (12 members:
`repo-files.json`, the five `explorer/` members, `landing/prompt-catalog.json`,
`api-public-symbols.json`, `attestations.json`, `docs-data`, `doc-contracts.json`, and the
result bundle JSON Schema). Schema 5 is the same set without the schema member and stays
selectable. The publication workflow never passes a profile. `exact3` emits the retired schema 3
bundle. The site verifier accepts only schemas 4, 5 and 6, so an `exact3` bundle cannot be deployed.

`result-bundle.schema.json` is generated from `SchemaV2Validator` by
`benchbox/core/results/bundle_json_schema.py` (`uv run -- python -m benchbox.core.results.bundle_json_schema` regenerates
`quality/result-bundle.schema.json`; the same command with `--check` is the drift gate in `make ci-lint`
and the lint guards of `ci.yml`). `build` writes a fresh generation into the bundle and `verify`
requires the member to parse, carry `$id` `https://benchbox.dev/schemas/result-bundle-2.schema.json`
and the current `result_schema_version`, and be byte-equal to a regeneration. The site publishes
it at `/schemas/result-bundle-2.schema.json`. The decision and the compatibility promise for
major version 2 are in `docs/internal/adr/adr-result-bundle-json-schema.md`.

Schemas 5 and 6 keep the schema 4 contract checks: `verify` selects the exact member
set from `manifest.schema` and rejects any other set, validates
`docs-data/docs-data.json` against `quality/docs-data.schema.json` and
`doc-contracts.json` against `quality/doc-contracts.schema.json` (including its `path_privacy` detector contract), and checks
`certified_by` the way the site's verifier does (schemas 4, 5 and 6 take
`candidate` or a numeric run id string). `build` records
`candidate` when no `--certified-by` is given (schema 3 keeps `local`). The
site's deploy additionally requires a numeric run id whose run is the
`trunk.yml` push on `develop` for the same commit and succeeded, so a locally
built bundle never deploys. The publication workflow's certifier wiring lives
in `.github/workflows/site-inputs.yml`.

The consumer must accept a schema before core emits it: a site that predates
schema 6 rejects the default bundle, so deploy the site first. Rollback after
the docs removal is a site operation, not a bundle rebuild: dispatch the site
deploy workflow with `mode=rollback` and the `receipt_run_id` of a deploy from
before the removal, which restores that run's built artifact. Building a
`schema4` or `candidate4` bundle from a pre-removal core revision does not
bring the old pages back, because the site no longer reads the `docs` or
`downloads` members. Those profiles and `exact3` stay selectable, but building
a bundle that needs the relocated `docs` or `downloads` members fails fast
with an error pointing at the pre-removal core revision. `verify` still
accepts those older schemas.
