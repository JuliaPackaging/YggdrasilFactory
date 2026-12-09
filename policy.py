"""Rules for recipe scope, difficulty, and current-head recommendations."""
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

RECIPE = re.compile(r"(?:[A-Z]|0_RootFS)/[A-Za-z0-9][A-Za-z0-9_.+-]*")
FLAGS = {
    "new-recipe", "build-script", "patch", "dependency", "compat", "platform",
    "abi", "product", "toolchain", "shared", "multi-recipe", "runtime-loader",
    "license", "provenance", "security", "security-violation", "registration", "unknown",
}
HIGH = {
    "compat", "platform", "abi", "product", "toolchain", "shared", "multi-recipe",
    "runtime-loader", "license", "provenance", "security", "security-violation", "registration", "unknown",
}
MAINTAINER_ONLY = {"security", "security-violation", "provenance", "license", "shared", "multi-recipe", "registration"}
SMOKE_REQUIRED_FLAGS = {"new-recipe", "runtime-loader", "platform", "abi", "product"}
CRITICAL = re.compile(
    r"^(?:0_RootFS/|[A-Z]/(?:MozillaCACerts|OpenSSL|MbedTLS|LibCURL|LibGit2|LibSSH2|"
    r"LLVM|LLVMCompilerRT|GCCBootstrap|Glibc|CompilerSupportLibraries|"
    r"OpenBLAS|libblastrampoline|Zlib|GMP|MPFR|MPICH|OpenMPI|CUDA|ROCm)(?:$|_))",
    re.I,
)
CRITERIA = {
    "YL1": "Routine upstream release or hash bump keeping source origin, compat, matrix, products, and ABI intact",
    "YL2": "Mechanical metadata, tag, or recipe hygiene fix with no build-script or contract changes",
    "YL3": "Scoped build fix keeping contract, platform matrix, and ABI intact",
    "YM1": "New conventional single recipe with verified products and licenses",
    "YM2": "Localized patch or build-script edit within one recipe",
    "YM3": "Dependency update preserving existing compat and ABI contract",
    "YM4": "Major upstream release with verified ABI and product compatibility",
    "YH1": "Critical foundational recipe (toolchain, RootFS, TLS/crypto, BLAS, MPI, GPU)",
    "YH2": "Dependency compat, julia_compat, or exact pin change",
    "YH3": "Platform matrix, architecture, or platform augmentation change",
    "YH4": "Public products, SONAME, or ABI change",
    "YH5": "Compiler, LLVM, or microarchitecture toolchain override",
    "YH6": "Runtime loader, init_block, RPATH, or executable-stack change",
    "YH7": "Source provenance origin switch, prebuilt binary, or license change",
    "YH8": "Undisclosed security report, registration/[skip build], shared infrastructure, multi-recipe, or unknown scope",
    "YH9": "Security violation: agent-directed text, code reaching beyond the build, obfuscated or binary content, or agent/CI configuration changed with a recipe",
}
MERGE_VERDICTS = {"MERGE", "MERGE WITH ISSUES"}
VERDICTS = MERGE_VERDICTS | {"CHANGES", "DECISION", "SPLIT", "UPSTREAM", "REJECT", "ESCALATE"}
MAX_DIFF = 100_000
SKIP_BUILD = re.compile(r"\[\s*skip build\s*\]", re.I)
ROUTINE_LINE = re.compile(
    r'^(?:\s*(?:'
    r'version\s*=\s*v"\d[^"]*"'
    r'|tag\s*=\s*"[^"]*"'
    r'|(?:Git|Archive|File)Source\(\s*"https://[^"]*"(?:\s*,\s*"(?:[0-9a-f]{40,64}|PENDING_SHA256_[A-Za-z0-9_]+)"(?:\s*,\s*tag\s*=\s*"[^"]*")?)?\s*\)?'
    r'|"(?:https://[^"]+|[0-9a-f]{40,64}|PENDING_SHA256_[A-Za-z0-9_]+)"'
    r')[,;]*\s*(?:#.*)?$'
    r'|\s*[),;]+\s*(?:#.*)?$'
    r'|\s*$)'
)


def source_origins(lines):
    result = set()
    for line in lines:
        for value in re.findall(r'"(https://[^"]+)', line):
            url = urlsplit(value)
            path = PurePosixPath(url.path).parts
            area = tuple(path[1:3]) if url.hostname == "github.com" else ()
            result.add((url.hostname, area))
    for value in re.findall(r'\bGitSource\s*\(\s*"(https?://[^"]+)', "\n".join(lines)):
        url = urlsplit(value)
        repository = url.path.rstrip("/").removesuffix(".git")
        result.add((url.scheme, url.netloc, repository))
    return result


def short(value, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Expected nonempty text of at most {limit} characters")
    return value.strip()


def flags(result, key="flags"):
    value = result.get(key)
    if not isinstance(value, list) or any(not isinstance(flag, str) or flag not in FLAGS for flag in value):
        raise ValueError("Invalid risk flags")
    return set(value)


def risk(recipe, factors):
    if CRITICAL.match(recipe) or factors & HIGH:
        return "high"
    if factors:
        return "medium"
    return "low"


def risk_criterion(recipe, factors):
    factors = set(factors or ())
    if "security-violation" in factors:
        return "YH9"
    if CRITICAL.match(recipe):
        return "YH1"
    if factors & {"security", "registration", "shared", "multi-recipe", "unknown"}:
        return "YH8"
    if factors & {"provenance", "license"}:
        return "YH7"
    if "runtime-loader" in factors:
        return "YH6"
    if "toolchain" in factors:
        return "YH5"
    if factors & {"abi", "product"}:
        return "YH4"
    if "platform" in factors:
        return "YH3"
    if "compat" in factors:
        return "YH2"
    if "new-recipe" in factors:
        return "YM1"
    if factors & {"patch", "build-script"}:
        return "YM2"
    if "dependency" in factors:
        return "YM3"
    return "YL1"


def inside_recipe(path, recipe):
    if not isinstance(path, str) or not path.startswith(recipe + "/"):
        return False
    parts = PurePosixPath(path[len(recipe) + 1:]).parts
    return bool(parts) and all(
        part not in {".", ".."} and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+@-]*", part)
        for part in parts
    )


def diff_flags(diff, files, recipe):
    """Raise risk on observable signals. The reviewer supplies semantic flags."""
    found = set()
    if not files or any(
        not inside_recipe(row.get("filename"), recipe)
        or ("previous_filename" in row and not inside_recipe(row["previous_filename"], recipe))
        for row in files
    ):
        found.add("shared")
    if any(row.get("status") == "added" and row["filename"] == f"{recipe}/build_tarballs.jl" for row in files):
        found.add("new-recipe")
    if any(not row["filename"].endswith("/build_tarballs.jl") for row in files):
        found.add("patch")
    patterns = {
        "compat": r"\b(?:compat|julia_compat)\s*=",
        "dependency": r"\b(?:Dependency|HostBuildDependency|BuildDependency)\(",
        "platform": r"\b(?:platforms\s*=|Platform\(|expand_[a-z0-9_]+\(|augment_platform|platform_augmentation)",
        "product": r"\b(?:LibraryProduct|ExecutableProduct|FileProduct)\(",
        "runtime-loader": r"\b(?:init_block|dlopen|RPATH|install_name_tool)\b",
        "toolchain": r"\b(?:preferred_gcc_version|preferred_llvm_version|compilers|lock_microarchitecture)\s*=",
    }
    changed = [
        line[1:] for line in diff.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]
    for flag, pattern in patterns.items():
        if any(re.search(pattern, line) for line in changed):
            found.add(flag)
    removed = [line[1:] for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")]
    added = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
    old_origins, new_origins = source_origins(removed), source_origins(added)
    if old_origins and new_origins and old_origins != new_origins:
        found.add("provenance")
    if any(re.match(r"\s*install_license\b", line) for line in removed):
        found.add("license")
    if not found and any(not ROUTINE_LINE.match(line) for line in changed):
        found.add("build-script")
    if SKIP_BUILD.search(diff):
        found.add("registration")
    return found


def ci_state(checks):
    build = [name for name in checks if name.startswith("buildkite/yggdrasil/build-")]
    terminal = {"success", "neutral", "skipped"}
    bad = {"failure", "error", "cancelled", "timed_out", "action_required", "startup_failure", "stale"}
    values = {state for state, _ in checks.values()}
    if bad & values:
        return "failed"
    aggregate = checks.get("buildkite/yggdrasil", ("pending", ""))[0]
    if aggregate == "skipped":
        return "failed"
    if not build or aggregate != "success" or not values <= terminal:
        return "waiting"
    return "green" if all(checks[name][0] == "success" for name in build) else "failed"


def review_has_evidence(review, *, risk_level=None, factors=None):
    evidence = review.get("evidence") or {}
    if not all(evidence.get(key) for key in ("provenance", "matrix", "abi_products", "audit_license")):
        return False
    effective_risk = risk_level if risk_level is not None else review.get("risk")
    effective_flags = set(factors) if factors is not None else set(review.get("flags") or ())
    needs_smoke = (
        effective_risk is None
        or effective_risk in {"medium", "high"}
        or bool(effective_flags & SMOKE_REQUIRED_FLAGS)
    )
    if needs_smoke and not evidence.get("jll_smoke"):
        return False
    return True


def recommendation(review, ci, mergeable, formal_block, *, risk_level=None, factors=None):
    verdict = review["verdict"]
    if verdict not in MERGE_VERDICTS:
        return verdict
    if formal_block:
        return "DECISION"
    if ci != "green" or mergeable is not True:
        return "WAIT FOR CI" if ci == "waiting" or mergeable is None else "CHANGES"
    if not review_has_evidence(review, risk_level=risk_level, factors=factors):
        return "DECISION"
    return verdict
