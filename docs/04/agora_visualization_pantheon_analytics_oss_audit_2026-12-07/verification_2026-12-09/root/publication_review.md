# 2026-12-09 publication-copy review — root / frontend evidence

## Role and scope

Reviewer: independent task agent `/root/dec09_data_factor_audit`, reviewing the root and frontend findings at the parent's request. This is a **same-OpenAI-family publication-copy and evidence-consistency review**, not canonical cross-family product review, a TaskStore attestation, product approval, or hosted acceptance. The reviewer did not edit product code, run the unmerged hosted proof runner, mutate TaskStore, or perform new hosted requests during this review.

Reviewed source pins:

- Backend `341f2bc0f49400f1801c65a185bb80eef155e925`.
- Frontend `38ec85d27e26dd28e8787d244fbac8c04ff3374d`.

Reviewed the complete report `12_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-09.md`, root probe source/log/XML/observations, root live-read-only verifier result and source-review artifact, frontend summary/commands/probe source/log/XML/observations, original and isolated Vitest configurations, build/source/artifact manifests, actual emitted plugin bytes, and relevant production source.

## Outcome

**No blocking factual error found in the reviewed root/frontend findings.** Their conclusions are supported by their controls, current source and raw outputs. Two wording clarifications were requested and confirmed in the updated report: G2's actual source-owner HTTP/serializer test uses three local synthetic bars; G3's real bundled-module tests directly construct PluginHost with a controlled fresh-allow status (not Registry/Workspace approval or a real hosted BE allow). These narrow the observation boundary without changing the findings.

The exact frontend publication commit remains a publication-time substitution (`FE_PUBLICATION_SHA`) in the report draft reviewed. The parent must fill that link and check archived links/hashes after copying the final evidence. Library quota-detail additions were checked against its final summary for report-level consistency, but are outside this review's independent product-verification scope. PG16.2 is not conflated with worker-reported versions, and the repeated canonical-Vega case is excluded from unique-case counts. The final reviewed draft's SHA-256 is recorded in `publication_review_checks.json`.

## Independent checks performed

### 1. New contract fixture validity and runtime failure

Reconstructed the root probe's new WidgetSpec 2.2 fixture and independently called the published `widget_v2_2` schema validator: **zero schema errors**. Its nested ChartSpec 2.1 likewise has **zero `chart_v2_1` schema errors**. Calling the current production runtime validators then yields exactly `SPEC_VERSION_UNSUPPORTED` for Widget 2.2 and Chart 2.1.

This supports the report's published-versus-supported contract finding. It is not an invalid fixture masquerading as a missing runtime implementation. The root raw evidence also includes a supported old Registry-v2/Widget control and the exact historical registry-byte digest.

### 2. Real Git ancestry, synthetic verifier evidence

Independently reran the pure verifier calls with the real repository ancestry resolver:

| Local synthetic case | Result |
|---|---|
| Tested SHA pair equals observed pair, matching Registry | `passed` |
| Same exact SHA pair, changed Registry release | `failed` |
| Real descendant SHA pair, changed Registry release | `passed`, `accepted=yes` |

The tested parent pair is BE `47977551ce629f2878e9e1230ce4bab046f2a639` / FE `2562797b535e04fe10154b6310b9fbbef4dc4fe3`; the observed descendant pair is the fixed audit pins. The real resolver returns `{frontend_sha: true, backend_sha: true, exact: false}`. This is supported by `check_identity` comparing Registry only inside `if anchor['exact']`.

The proof document and observed Registry values in this probe are **synthetic local inputs**. The test demonstrates an erroneous acceptance branch, not that hosted ever accepted this fabricated proof. The report preserves that distinction. The separate real read-only hosted verifier evidence says `accepted=no`, with missing evidence, identity/CSP/status-route failures; it is not overwritten by the local synthetic result.

### 3. Frontend artifact identity recomputed independently

Read the emitted `built-plugin-manifest.json`, canonicalized each artifact object using UTF-8/sorted object keys/compact separators/no final newline, and rehashed it. Independently rehashed the committed reviewed source and each actual emitted `dist` file. Results exactly match the frontend evidence:

| Plugin version | Emitted artifact-manifest digest | Raw source / current runtime catalog pin |
|---|---|---|
| 1.0.0 | `sha256:3efb99b59720493c6574a6f5b73700695126c66d44b80046985b7b8c972c11bc` | `sha256:ddf23df16870634563a922d3fad0a33012ef32cc0b2a330e05d12b3d701e069d` |
| 1.1.0 | `sha256:b8436de4aa70abe5103b3d5f0268390f1637f3b199b845ec9d07f05440bdf7b1` | `sha256:f474cdac54732f94ebd8607cf9bbf0502502415c9320246323f207f0904c714f` |

The actual emitted files are 1,365 and 1,414 bytes and match their recorded file SHA-256. Both `artifact_digest` catalog entries equal raw source hashes, while `PluginRuntime.loadPlugin` compares only `artifact.source_digest` to that entry. The frozen contract explicitly distinguishes source-input provenance from emitted-artifact identity. Therefore the reported identity-chain gap does not depend on an invented missing transitive chunk, an incorrectly normalized hash, or an unexecuted build.

This review does not claim actual deployment tampering or a hosted integrity exploit. The build manifest's own checks pass; the missing step is binding the approved emitted manifest identity through the runtime release chain.

### 4. Real module rows/events and valid boundaries

Read both actual reviewed plugin source modules and the actual generated loader/runtime, the FE probe, and the saved observations:

- Modules select `row.stage`; canonical rows use `status/count`, yielding ready host with zero bars in the local controlled-status probe.
- The paired stage-row control renders two buttons, so the empty result is not caused by a failed loader or missing DOM mount.
- Modules emit `{type,payload}`; the host's current event branch admits `{kind,params}`. Their clicks therefore produce no delivered interaction.
- The current real-module repository test explicitly expects no interaction, while the canonical-event success test substitutes a synthetic module.
- Registry v3 has 43 entries and no plugin renderer. The actual Workspace negative control correctly rejects the plugin fixture. The report explicitly requires retaining that rejection, not bypassing it to make the test green.

The real-module tests bypass Workspace admission by constructing PluginHost directly and use a controlled fresh status. Their results support module/ABI readiness gaps; they do not establish a working product activation path or an actual authorized BE decision.

### 5. Query-shaping findings

Inspected the four captured resolver requests and production `buildWidgetQueryParams`. Unknown Factor fields and ordinary filters/invalid limit disappear; non-string evaluator semantics become `factor_rule_eval.v2`. The query mock is used only to capture the actual FE boundary and return a controlled success. Current BE strict models and the freeze require invalid/unsupported input to remain an error rather than silently change the command. The report does not count this mock success as real provider success.

### 6. Count and execution-context consistency

Parsed the raw XML/JSON independently:

| Evidence | Correct count |
|---|---|
| Root existing tests | 89 pass / 0 fail / 0 error / 0 skip |
| Root added tests | 7 cases: 4 pass / 3 fail / 0 error / 0 skip |
| FE existing targeted tests | 263 pass, **20 actual files**; 64 includes nested describe suites |
| FE added tests | 16 cases: 4 pass / 12 fail; 1 file |

The frontend isolated config changes only `globalSetup`; original setup files, aliases, jsdom settings, test environment, test source and assertions remain. It is properly reported as jsdom/Node rather than Chromium/browser acceptance. The first original-config invocation also printed `No test files found` for its chosen filter as well as the actual missing-Chromium globalSetup error; the FE author was asked to clarify both observations. This does not change the later successful selection of 20 files or the 16 additional probes.

The initial invalid Data probe fixture and cancellation harness-key error are excluded from final Data counts. The Library summary explicitly excludes the repeat of the same canonical-Vega test from unique-case totals. The main report does not convert pass rate into project completion percentage or multiply repeated cases into new evidence.

The source/build check uses public synthetic browser-auth configuration from the repository test setup. It is a local production-mode Vite build, not a deploy or proof of valid hosted OAuth configuration.

## Review evidence and exclusions

`publication_review_checks.json` preserves the independent schema results, real ancestry results, artifact/source/file rehashes and count extraction. These reviewer calculations are not added to the task's product test-case totals. The frontend artifact-index file hashes were also checked and matched at review time.

The reviewer did not independently rerun the entire Library PG suite or hosted release operations, and does not certify their product acceptance. Full merge gates/cross-family canonical review remain the parent's existing workflow. No review-proof tag or canonical attestation was created.
