import unittest

from policy import ci_state, diff_flags, inside_recipe, recommendation, risk
from roles.runner import RoleError, parse_result
from roles.worker import editable


class PolicyTests(unittest.TestCase):
    def test_release_update_and_critical_override(self):
        diff = '-version = v"1.0.0"\n+version = v"1.1.0"\n+    tag="v$(version)"'
        factors = diff_flags(diff, [{"filename": "L/lwbgt/build_tarballs.jl"}], "L/lwbgt")
        self.assertEqual(factors, set())
        self.assertEqual(risk("L/lwbgt", factors), "low")
        self.assertEqual(risk("M/MozillaCACerts", factors), "high")

    def test_scope_and_downstream_contract(self):
        files = [
            {"filename": "C/cclipper2/build_tarballs.jl"},
            {"filename": "C/cclipper2/bundled/patch.diff"},
            {"filename": "C/cclipper2/bundled/link", "previous_filename": ".buildkite/old"},
        ]
        diff = '+Dependency("Clipper2_jll"; compat="=3.0.0")\n+platforms = supported_platforms()'
        self.assertEqual(
            diff_flags(diff, files, "C/cclipper2"),
            {"shared", "patch", "dependency", "compat", "platform"},
        )

    def test_build_script_and_source_origin_changes_are_not_low_risk(self):
        files = [{"filename": "L/lwbgt/build_tarballs.jl"}]
        self.assertEqual(diff_flags("-make install\n+cmake --install build", files, "L/lwbgt"),
                         {"build-script"})
        diff = '-    GitSource("https://github.com/upstream/lwbgt.git",\n'
        diff += '+    GitSource("https://github.com/fork/lwbgt.git",'
        self.assertEqual(diff_flags(diff, files, "L/lwbgt"), {"provenance"})

    def test_worker_scope(self):
        for path in [".github/workflows/test.yml", "L/lwbgt/../hello", "L/lwbgt2/build_tarballs.jl",
                     "L/lwbgt/bundled/AGENTS.md"]:
            self.assertFalse(editable(path, "L/lwbgt"))
        self.assertTrue(inside_recipe("L/lwbgt/bundled/patches/fix.patch", "L/lwbgt"))

    def test_buildkite_requires_aggregate_and_job(self):
        build = "buildkite/yggdrasil/build-lwbgt-x86-64-linux-gnu"
        aggregate = "buildkite/yggdrasil"
        for checks, outcome in [
            ({}, "waiting"),
            ({aggregate: ("success", "")}, "waiting"),
            ({build: ("success", "")}, "waiting"),
            ({aggregate: ("success", ""), build: ("pending", "")}, "waiting"),
            ({aggregate: ("success", ""), build: ("success", "")}, "green"),
            ({aggregate: ("success", ""), build: ("skipped", "")}, "failed"),
            ({aggregate: ("failure", ""), build: ("pending", "")}, "failed"),
        ]:
            with self.subTest(checks=checks):
                self.assertEqual(ci_state(checks), outcome)

    def test_recommendation_requires_current_evidence(self):
        evidence = dict.fromkeys(("provenance", "matrix", "abi_products", "jll_smoke", "audit_license"), "checked")
        review = {"verdict": "MERGE WITH ISSUES", "evidence": evidence}
        self.assertEqual(recommendation(review, "green", True, False), "MERGE WITH ISSUES")
        self.assertEqual(recommendation(review, "green", True, True), "DECISION")
        self.assertEqual(recommendation(review, "waiting", None, False), "WAIT FOR CI")
        evidence["jll_smoke"] = None
        self.assertEqual(recommendation(review, "green", True, False), "DECISION")

    def test_role_result_rejects_ambiguous_output(self):
        self.assertEqual(parse_result('info\nYGGDRASIL_RESULT {"verdict":"MERGE"}'), {"verdict": "MERGE"})
        for value in ["{}", "YGGDRASIL_RESULT {", "YGGDRASIL_RESULT []",
                      "YGGDRASIL_RESULT {}\nYGGDRASIL_RESULT {}"]:
            with self.subTest(value=value), self.assertRaises(RoleError):
                parse_result(value)
