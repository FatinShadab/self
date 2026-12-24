"""Unit tests for documentation claims guard (scripts/check_docs_claims.py)."""
from __future__ import annotations

import unittest
from pathlib import Path
import sys

# Locate scripts/ relative to repo root (on host).
# In container (/opt/agent), scripts/ is intentionally not copied into the image.
SCRIPTS_AVAILABLE = False
for parent in Path(__file__).resolve().parents:
    if (parent / "scripts" / "check_docs_claims.py").is_file():
        if str(parent) not in sys.path:
            sys.path.insert(0, str(parent))
        SCRIPTS_AVAILABLE = True
        break

if SCRIPTS_AVAILABLE:
    from scripts.check_docs_claims import (
        get_ground_truth_facts,
        normalize_anchor,
        check_claims,
        check_markdown_links_and_paths,
        check_symbol_citations,
    )


@unittest.skipUnless(SCRIPTS_AVAILABLE, "Host-side scripts/check_docs_claims is not included in container image")
class DocsClaimsTests(unittest.TestCase):
    def test_ground_truth_facts_integrity(self) -> None:
        import re
        from scripts.check_docs_claims import REPO_ROOT
        facts = get_ground_truth_facts()
        self.assertEqual(facts["tool_count"], 29)
        # Verify docs claim and AST event count agree instead of hardcoding an integer
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        event_claims = [int(m) for m in re.findall(r"\b(\d+)\s+(?:structured\s+)?events\b", readme_text, re.IGNORECASE)]
        self.assertTrue(len(event_claims) > 0, "Expected event count claim in README.md")
        for claim in event_claims:
            self.assertEqual(facts["event_count"], claim)
        self.assertEqual(facts["core_api_version"], "1.1.0")
        self.assertEqual(facts["version_file"], "1.1.0")
        self.assertGreater(min(facts["test_counts"].values()), 0, "every suite must be found")
        self.assertEqual(facts["total_test_count"], sum(facts["test_counts"].values()))
        self.assertEqual(facts["packages_count"], 12)
        self.assertEqual(facts["state_files_count"], 42)
        self.assertEqual(facts["env_vars_count"], 44)

    def test_normalize_anchor(self) -> None:
        self.assertEqual(normalize_anchor("What is this?"), "what-is-this")
        self.assertEqual(normalize_anchor("How to Run"), "how-to-run")
        self.assertEqual(normalize_anchor("1. Test the Checkout"), "1-test-the-checkout")

    def test_check_claims_detects_tampered_count(self) -> None:
        facts = get_ground_truth_facts()
        # Create a mock tampered facts dict where tool_count is changed
        tampered_facts = dict(facts)
        tampered_facts["tool_count"] = 999
        errors = check_claims(tampered_facts)
        self.assertIsInstance(errors, list)
        self.assertTrue(any("verified tool count is 999" in e for e in errors))

        # A changed number of tests must be noticed for every suite
        for name in facts["test_counts"]:
            changed = dict(facts, test_counts=dict(facts["test_counts"], **{name: 9999}))
            self.assertTrue(any(f"'{name}'" in e for e in check_claims(changed)), name)
        self.assertEqual(check_claims(facts), [])

        # Verify symbol citations in documentation are all valid
        symbol_errors = check_symbol_citations()
        self.assertEqual(symbol_errors, [])


if __name__ == "__main__":
    unittest.main()
