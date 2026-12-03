# Difficulty, risk and review

Difficulty measures engineering effort. Risk measures the effect on downstream binary users, installability or trust. A source-refresh PR can be easy to implement and high risk to merge.

| Difficulty | Examples | Routing |
| --- | --- | --- |
| Easy | Canonical patch/minor version, source digest or tag refresh with the existing recipe intact | SWE-2.1 |
| Medium | New conventional single recipe, targeted toolchain flag repair, a localized source patch, a reproducible build failure | SWE-2.1 first |
| Hard | Cross-artifact loading, platform or compiler matrix redesign, unclear upstream failure or repeated substantive review findings | Configured stronger Devin model or maintainer |

| Risk | Criterion | Outcome |
| --- | --- | --- |
| Low | Existing recipe, same source origin, platform matrix, license, products, ABI and dependency contract | Eligible for a manual merge recommendation with all evidence |
| Medium | New ordinary recipe, scoped patch, or dependency work with its existing compat contract | Manual review of the affected contract and matrix |
| High | Changed compat or pins, platform or product coverage, ABI, runtime loading, toolchain, provenance, publication, critical recipe, or unknown effects | Maintainer decision |
| Maintainer-owned | Security reports, source trust or licensing decisions, publication, shared CI/platform configuration or multiple recipes | Maintainer handles the decision before automated implementation |

A critical recipe can be mechanical to update and still go to a maintainer. The initial list includes trust bundles, crypto/network components, runtime/compiler support and common MPI/GPU infrastructure. The master raises risk when the diff has affected scope, compat, product, toolchain, platform, loader, audit or publication signals. The reviewer supplies the semantic assessment.

## Evidence at the candidate head

The worker and reviewer receive Yggdrasil's `AGENTS.md`, `CONTRIBUTING.md`, every `SKILL.md` and the Markdown companion files in `.agents/skills/` at the trusted target base commit. Workers read them from the recipe workspace. Reviewers receive the same guidance in their read-only prompt alongside the complete untrusted candidate recipe. Both roles apply all matching topic rules, including signals outside the changed lines. A missing, incomplete or oversized guidance snapshot holds the task for a maintainer.

1. Confirm the issue, recipe scope, upstream repository and release, pinned commit/tag or checksum, project and bundled licenses, and Yggdrasil's versioning conventions.
2. Check dependencies and actual selected versions, Julia compat, explicit pins, public products and SONAMEs, relevant compiler and cross-platform settings, and runtime load behavior. A dependent JLL needs its prerequisite wrapper to be registered before the dependent PR builds.
3. Match the expected triplets and variants to Buildkite job contexts. Require the aggregate and actual build jobs on the current head. Read applicable audit and test evidence. A native Linux load check covers the platforms and Julia release that actually ran.
4. Require the relevant native JLL smoke evidence. Include supported OS and Julia versions as directed by the recipe and Yggdrasil testing guide. Missing evidence becomes a decision or a change request.
5. Tie the recommendation to both the reviewed base and PR head. A SHA change invalidates it. Prioritize a current GitHub changes-requested review and any unresolved blocking finding. Follow-up issues must have separate acceptance criteria and leave the current recipe correct on its supported matrix.

Only a human maintainer merges in this release. A future low-risk merge executor needs separate approval, a current-head recheck, independent counted review, no outstanding blockers, a protected-branch-compatible SHA-guarded merge and a publication check. The Yggdrasil `merge me` label is maintainer workflow information.

## Counted reviews

| Recipe risk | Minimum reviewer level | Independent ratings |
| --- | --- | --- |
| Low | 3 | One for a merge recommendation |
| Medium | 4 | Two for a merge recommendation |
| High | 5 | One supporting rating for the maintainer's decision |

[The registry](../review-policy.json) defines these requirements and the default advisory route. Maintainers can register additional model levels and evidence through a [local reviewer registry](operations.md#local-reviewer-registry). A counted reviewer needs an explicit operator opt-in and a model available on the Devin account. Qualify models using evidence for the evaluation route.

A counted rating is a clean review with complete evidence from a qualifying model on the current head and base. It requires a native reviewer session ID distinct from the known writer sessions and all other counted reviewers. Missing author or reviewer session IDs leave the review advisory. A blocking verdict clears the preceding counted approvals for that candidate. A REJECT verdict holds that head and base for maintainer action. After a split, each counted rating also needs evidence for the kept scope and its invariant.

The master requests counted reviews only when an operator has configured an eligible `YF_COUNTED_REVIEW_MODEL` and the advisory pass and other recipe gates are clear. `YF_STRONG_MODEL` is the separate technical escalation setting. A qualifying model can supply multiple ratings from distinct fresh sessions. If the required ratings cannot be collected within the call limits, the job records the remaining requirement for the maintainer. Risk remains the highest observed classification for the task.

## Split and upstream decisions

The split proposal names the standalone change, the deferred work, the invariant the kept change must preserve, a follow-up title and whether the deferred part needs a decision. A split can trigger one fix pass on the existing draft within its recipe scope. Shared, cross-recipe and maintainer-owned edits go to a maintainer. The revised head needs a fresh review and an open, separate Yggdrasil follow-up issue. The operator files and links the issue. If it closes before the recipe merges, the recommendation holds until the operator supplies a suitable link.

An upstream redirect records the project and issue target, the root cause, an isolated reproduction and the downstream action when the fix ships. The operator handles any upstream filing and downstream closure. A recipe waiting for an already-planned dependency release or JLL registration awaits verification or a maintainer decision. A rejected approach stays blocked for maintainer disposition.

## Historical calibration

| Yggdrasil example | Consequence for factory policy |
| --- | --- |
| lwbgt release update changed version, source commit and tag with 18 green Buildkite build contexts. [PR](https://github.com/JuliaPackaging/Yggdrasil/pull/15917) | Baseline easy case. Independently confirm the release and product ABI. |
| MozillaCACerts passed its Buildkite build with a two-line change. [PR](https://github.com/JuliaPackaging/Yggdrasil/pull/15919) | Treat trust-store changes as high risk regardless of diff size. |
| TCLAP was a single-file, header-only new recipe. peppi_jlrs needed multiple reviews for a one-file Rust recipe. [TCLAP](https://github.com/JuliaPackaging/Yggdrasil/pull/12245) · [peppi_jlrs](https://github.com/JuliaPackaging/Yggdrasil/pull/12665) | New recipe approval includes products, licenses and dependency role. Build systems matter more than file count. |
| cclipper2 changed an exact dependency pin and a C++ flag with green builds. [PR](https://github.com/JuliaPackaging/Yggdrasil/pull/15923) | Compare downstream compatibility and build flags explicitly. |
| AMReX had a native macOS OpenMP report. MUMPS passed a serial case but failed parallel behavior. SQLite/PROJ exposed a cross-artifact macOS library-path problem. [OpenMP](https://github.com/JuliaPackaging/Yggdrasil/issues/15891) · [MPI](https://github.com/JuliaPackaging/Yggdrasil/issues/15133) · [macOS rpath](https://github.com/JuliaPackaging/Yggdrasil/issues/15183) | Require platform-native and operationally representative evidence for runtime cases. |
| ONNX split products and changed the build matrix. ProtocolBuffers work covered multiple recipes and shared files. [ONNX](https://github.com/JuliaPackaging/Yggdrasil/pull/12697) · [Coordinated recipes](https://github.com/JuliaPackaging/Yggdrasil/pull/9794) | Product, platform and shared behavior require maintainer attention. |
| Hwloc published stale tarballs after skipped builds. Pandoc showed successful CI with a registration failure. [Hwloc](https://github.com/JuliaPackaging/Yggdrasil/issues/15511) · [Pandoc](https://github.com/JuliaPackaging/Yggdrasil/issues/15486) | Keep artifact publication separate from PR merge and Buildkite status. |
| Historical issues asked for a build without entering a structured queue. [Older request](https://github.com/JuliaPackaging/Yggdrasil/issues/13284) · [Older request](https://github.com/JuliaPackaging/Yggdrasil/issues/7097) | Backfill inactive and let a maintainer reactivate a selected issue. |

## Links

- [Yggdrasil recipe guide](https://github.com/JuliaPackaging/Yggdrasil/blob/master/AGENTS.md)
- [Yggdrasil agent skills](https://github.com/JuliaPackaging/Yggdrasil/tree/master/.agents/skills)
- [Yggdrasil reviewer guide](https://github.com/JuliaPackaging/Yggdrasil/blob/master/.agents/skills/reviewing-prs/SKILL.md)
- [Yggdrasil JLL testing guide](https://github.com/JuliaPackaging/Yggdrasil/blob/master/.agents/skills/testing-jll/SKILL.md)
- [Yggdrasil Buildkite design](https://github.com/JuliaPackaging/Yggdrasil/blob/master/.buildkite/README.md)
