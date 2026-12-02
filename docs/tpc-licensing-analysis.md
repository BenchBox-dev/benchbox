# TPC Software Licensing Analysis

**Date:** 2026-04-14
**Author:** Research for TODO `patch-and-redistribute-tpcds-dsdgen-subscale-support` w2
**Source:** TPC End User License Agreement v2.2 (`_sources/tpc-ds/EULA.txt`)

For how BenchBox labels and limits published TPC-derived results, see
[Publication limits](https://benchbox.dev/docs/concepts/benchmark-methodology.html#publication-limits).

## Question

Can BenchBox legally redistribute patched (modified) `dsdgen` and `dsqgen` binaries
derived from TPC-DS source code?

## Short Answer

**Yes - redistribution of modified binaries is permitted under the TPC EULA v2.2**,
subject to three concrete requirements that BenchBox must satisfy before publishing
any patched bundle. Two of these requirements also apply to the unmodified binaries
that BenchBox already ships and are currently unmet (see Gap Analysis below).

## Relevant EULA Clauses

### Clause 4b - Modification is explicitly permitted

> You may modify the Software.

Modification is an affirmative grant, not a default that requires a waiver.

### Clause 9 - Redistribution of modified software is permitted with conditions

> You may distribute the Software **as provided or as modified** as permitted under
> clause 4b of this Agreement, provided You comply with all of the terms of this
> Agreement and the following conditions:
>
> a. If You distribute the Software in **modified form**, You may only do so under a
>    license that at a minimum provides all of the protections and conditions of use
>    contained within this Agreement;
>
> b. You must include on each copy of the Software that You distribute the following
>    legend in all caps, at the top of the label and license, and in a font not less
>    than 12 point and no less prominent than any other printing:
>    **"THE TPC SOFTWARE IS AVAILABLE WITHOUT CHARGE FROM TPC."**
>
> c. You must retain all copyright, patent, trademark, and attribution notices that
>    are present in the Software; and
>
> d. **You may not charge a fee** for the distribution of this Software, including any
>    modifications permitted under clause 4.b.

### Clause 8 - TPC license terms travel with merged/integrated materials

> Any portion of the Materials merged into or integrated with other software or
> documentation will continue to be subject to the terms and conditions of this
> Agreement.

## Analysis

### What the EULA requires for modified binary distribution

| Requirement | EULA clause | BenchBox obligation | Status |
|-------------|-------------|---------------------|--------|
| Use a compatible license for TPC portions | 9a | TPC EULA governs dsdgen/dsqgen; BenchBox MIT covers BenchBox's own Python/docs. These are separable - Clause 8 ensures TPC software stays under TPC EULA regardless of the outer project license. | ✓ Architecture already separates concerns |
| Include "AVAILABLE WITHOUT CHARGE FROM TPC" notice | 9b | Must be present in each distributed bundle directory | ✗ **Missing** from current `_binaries/tpc-ds/*/` |
| Retain all copyright/attribution notices | 9c | Copyright notices in source file headers must survive into the distributed binary package | ✗ **No EULA.txt** in current `_binaries/tpc-ds/*/` |
| No fee for distribution | 9d | BenchBox is free/open-source - no fee is charged | ✓ Satisfied |

### BenchBox MIT License compatibility

BenchBox's root `LICENSE` (MIT) applies to BenchBox's own code. The TPC software is
a separate component that carries its own license (TPC EULA v2.2) via Clause 8. This
is the standard multi-license pattern used by projects that bundle third-party
components: MIT for the project's own code, component-specific license for the bundled
component.

The TPC EULA's Clause 9a requires that the distribution license "at a minimum provides
all the protections and conditions of use contained within this Agreement." The correct
interpretation is that the **TPC portions** of the distribution must be licensed under
TPC EULA (or a license at least as protective), not that the entire BenchBox project
must be relicensed. BenchBox's MIT license does not purport to relicense the TPC
software; it covers BenchBox's own contributions.

No amendments to `LICENSE` are required, but BenchBox should document the license
split explicitly (see Remediation below).

### Gap analysis - current unmodified binary distribution

The unmodified binaries currently shipped in `_binaries/tpc-ds/*/` are missing two
required elements that the EULA requires even for verbatim copies:

1. **No EULA.txt** in each bundle directory (required by Clause 9a - the EULA must
   travel with the distribution)
2. **No "AVAILABLE WITHOUT CHARGE FROM TPC" notice** (required by Clause 9b)

Patched binary distribution must remedy both gaps simultaneously. Since the patched
builds are a superset of what's already shipped, fixing these gaps covers both the
existing unmodified bundles and the new patched ones.

## Conclusion

Redistribution of patched `dsdgen`/`dsqgen` binaries is **legally viable under TPC
EULA v2.2**. The required remediation is mechanical and does not require TPC approval
or special licensing:

### Required actions before publishing any patched bundle

1. **Add `EULA.txt` to each bundle directory** (`_binaries/tpc-ds/darwin-arm64/`,
   `darwin-x86_64/`, `linux-arm64/`, `linux-x86_64/`, `windows-arm64/`,
   `windows-x86_64/`) - copy from `_sources/tpc-ds/EULA.txt`.

2. **Add a `NOTICE.txt` to each bundle directory** containing (verbatim, per Clause
   9b requirement for 12pt or equivalent prominence):
   ```
   THE TPC SOFTWARE IS AVAILABLE WITHOUT CHARGE FROM TPC.
   ```
   and attribution for the TPC-DS benchmark:
   ```
   TPC-DS benchmark tools Copyright Transaction Processing Performance Council (TPC) 2001 - 2021.
   Licensed under the TPC End User License Agreement v2.2 (see EULA.txt).
   ```

3. **Document the license split in `README.md` or `CONTRIBUTING.md`**: clarify that
   the Python/docs portions of BenchBox are MIT, and the TPC benchmark tooling in
   `_binaries/tpc-ds/` is governed by the TPC EULA v2.2.

4. **Retain source-level copyright headers** in the patched C source files - the
   existing patch set preserves all upstream headers, so this is already satisfied.

### What does NOT require TPC approval

- Modifying the source code (Clause 4b is an affirmative grant)
- Distributing the modified binaries (Clause 9 covers this)
- Keeping BenchBox under MIT for the non-TPC portions (Clause 8 only applies to
  the TPC portions, which stay under TPC EULA)

### Applicable to Windows target

No special Windows-specific licensing considerations. The same EULA governs all
platforms. The cross-compilation toolchain constraint (no MinGW on the current host)
is an engineering constraint, not a legal one.

## The `benchbox-datagen` library (recorded distribution decision, 2026-11-29)

`BenchBox-dev/benchbox-datagen` is MIT licensed and replaces the bundled TPC
tools. This section records the distribution decision adopted by the project
owner. It is a recorded distribution decision, not legal advice or a legal
conclusion; counsel has not reviewed whether compatible reimplementations or
derived tables constitute derivative works under clauses 4.a and 8. If counsel
later restricts any part of this distribution model, publication of the
affected distributions stops until the library is changed.

- **TPC-derived tables and port modules:** The MIT library may include
  generated TPC-derived tables such as
  `crates/benchbox-datagen-core/src/tpcds_update/columns.rs` (generated from
  TPC-DS 4.0.0 `column_list.txt`) and TPC-derived port modules
  (`tpcds_update/*.rs`, `dsqgen/*.rs`, `qgen.rs`). Each file's source and
  derivation basis must be recorded in `benchbox-datagen/README.md`, with the
  TPC legal notice carried in `THIRD_PARTY_LICENSES` (kept in sync with the
  README table by `python tools/third_party_licenses.py --check`).
- **Required notices on all distributions:** The library links the upstream
  Apache-2.0 `tpcdsgen` crate, which embeds TPC-derived distribution data
  carrying the TPC legal notice. All eight binary wheels (macOS arm64/x86_64,
  Linux glibc/musl x86_64/aarch64, and Windows x86_64/arm64) and the source
  distribution (sdist) must carry `THIRD_PARTY_LICENSES` containing the TPC
  legal notice along with the licenses and `NOTICE` files of all linked crates.
  Presence of `THIRD_PARTY_LICENSES` and the TPC legal notice is enforced in CI
  and release validation.
- **Install requirements for the library:** `benchbox-datagen` is a required
  dependency of `benchbox` on CPython on the eight wheel platforms, selected by
  environment markers, so `pip install benchbox` and `uv sync` install a
  wheel. The Linux glibc wheels are tagged `manylinux_2_28`, so a glibc host
  older than 2.28 (for example CentOS 7) matches the markers but has no usable
  wheel: pip and uv then fall back to the source distribution, which needs a
  Rust toolchain, and the install fails without one (`--only-binary :all:`
  fails with "has no usable wheels"). On such a host, either install a Rust
  toolchain so the source distribution builds, move to glibc 2.28 or newer (or
  a musl Python, which has `musllinux_1_2` wheels), or install `benchbox` with
  `--no-deps` plus its other dependencies and run with
  `--datagen-backend legacy`. The default backend resolves to `legacy` on a
  glibc host older than 2.28, and an explicit `--datagen-backend native` there
  works only when the library imports.
- **Templates and distribution indices stay in BenchBox:** Query templates and
  `tpcds.idx` (as well as `dists.dss` text) remain in BenchBox under its TPC
  carve-out above and are passed to the library at runtime. The library ships
  no TPC query templates, `tpcds.idx`, or `dists.dss` files.
- **CI verification fetch:** Library CI may fetch the pinned BenchBox
  conformance corpus and query templates via sparse checkout for automated
  verification without bundling those assets in the library repository or its
  published distributions.
- **Carried upstream patches:** Small, upstream-submitted, SHA-pinned patches
  (`<= ~200` changed lines) listed in `benchbox-datagen/README.md` with their
  upstream pull request are permitted on a dedicated branch containing only the
  upstream release tag plus that patch. BenchBox maintains no divergent fork
  and removes each patch pin once a verified upstream release supersedes it.
- **TPC-derived execution classification:** Because native TPC query generation
  replaces the TPC-supplied `qgen` and `dsqgen` executables (TPC-H clause
  2.1.4.1; TPC-DS clauses 4.1.2 and 4.3.1), native TPC runs are TPC-derived
  rather than specification-compliant official TPC executions. The frozen
  conformance corpus provides the equivalence evidence against the official
  tools (see `docs/internal/adr/adr-benchbox-datagen.md`).
- **Native is the default for TPC-H and TPC-DS, official runs included:** On
  every platform with a `benchbox-datagen` wheel, `benchbox run`,
  `benchbox datagen`, the MCP run tools and unbound `TPCH` and `TPCDS` Python
  objects use the native backend for TPC-H and TPC-DS unless
  `--datagen-backend legacy` is passed. They therefore no longer run the
  TPC-supplied QGen and `dsqgen` by default, and the output is TPC-derived.
  `--official` does not change the backend: official runs follow the same
  default and accept an explicit `--datagen-backend native` or `legacy`
  (owner decision 2026-12-02). `official` is BenchBox's run class, not a
  claim of a TPC audit or certification, and the data and query generator
  used is recorded in each result. The benchmarks built on TPC-H or TPC-DS
  data (TPC-Havoc, Read, Write and Transaction Primitives, Data Vault, AI
  Primitives and TPC-DS-OBT) resolve the same default; TPC-H Skew stays on
  the bundled `dbgen`.
- **Scope of the equivalence evidence:** The conformance corpus
  (`tests/fixtures/tpc_query_corpus`) was recorded from the bundled linux-x86_64
  `qgen` 3.0.0 and `dsqgen` 4.0.0 with BenchBox's patched templates, which the
  corpus manifest names by SHA-256. For TPC-H it holds the 22 queries plus 15a
  with default parameters, the seeds 0, 1, 42 and 2147483646, and 10,000
  random seeds. For TPC-DS it holds all 99 templates and the variants BenchBox
  uses, in the three draw shapes (one template, one template with streams, all
  templates per stream) across sampled seeds and streams. It also replays the
  recorded parameters of the published bundles that record a seed or query
  parameters. It proves equivalence for those inputs only: it does not show
  that the native generator is the TPC-supplied QGen or `dsqgen`, and it
  covers no seed or scale outside what it records. Where the C tool does not
  terminate (`qgen` seed 0 for Q7 and Q12) the library raises an error.
- **TPC-H data differs from `dbgen` at some fractional scales:** Native TPC-H
  data is byte-identical to `dbgen` except for `0.0102 <= SF < 0.0241`. The
  library carries a small upstream-submitted patch (`tpcgen-rs` fork commit
  `12a75b68`, upstream pull request 679) that keeps four distinct suppliers per
  part at fractional scales, where `dbgen` repeats a supplier. In that range
  the native data has a cache identity separate from `dbgen`'s, so data
  generated by one backend is never reused as the other's.
- **TPC-DS refresh sets are not native yet:** TPC-DS data maintenance
  (`-update`) sets are not produced by the native backend. A native TPC-DS run
  that needs them fails with "TPC-DS refresh sets are not native yet"; a
  default (non-explicit) TPC-DS run that includes the `maintenance` phase
  resolves to `legacy` instead.

## References

- TPC End User License Agreement v2.2: `_sources/tpc-ds/EULA.txt`
- BenchBox License: `LICENSE` (MIT)
- Data generation ADR: `docs/internal/adr/adr-benchbox-datagen.md`
- TPC website: https://www.tpc.org
