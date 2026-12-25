"""判定包就绪审计回归（2026-12-25 18:50 CST 轮）：表单官方字段/证据清单/
manifest hash/占位残留/USD 标注/盲审材料齐备度。只读本地文件，不联网。"""
import pathlib
import re
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def read(rel):
    return (ROOT / rel).read_text()


class TestPackageAudit(unittest.TestCase):
    def test_manifest_matches_core_files(self):
        r = subprocess.run([sys.executable, "tools/make_manifest.py", "--check"],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_form_pack_official_fields(self):
        pack = read("SUBMIT-FORM-PACK-20261225.md")
        for needle in ("dev.to/challenges/sentry-2026-12-02",
                       "sentry-2026-12-02-contest-rules", "中国大陆不在排除名单",
                       "2027-01-07", "Ramp", "affidavit", "#sentrychallenge",
                       "没令牌禁发"):
            self.assertIn(needle, pack)

    def test_latency_tokens_cost_in_both_drafts(self):
        for rel in ("DEV-POST-EN.md", "DEV-POST-ZH.md"):
            text = read(rel)
            self.assertIn("20 ms", text, rel)
            self.assertIn("$0.00 USD", text, rel)

    def test_amounts_carry_usd(self):
        for rel in ("README.md", "MATRIX.md", "SUBMIT-FORM-PACK-20261225.md",
                    "EXTERNAL-CLEARANCE-20261225.md", "DEV-POST-EN.md",
                    "DEV-POST-ZH.md"):
            for m in re.finditer(r"\$[\d,]+\.\d{2}(?! USD)", read(rel)):
                self.fail(f"{rel}: amount without USD: {m.group(0)}")

    def test_replace_counts_and_no_stray_placeholders(self):
        self.assertEqual(read("DEV-POST-EN.md").count("REPLACE"), 0)
        self.assertEqual(read("DEV-POST-ZH.md").count("REPLACE"), 0)
        for rel in ("DEV-POST-EN.md", "DEV-POST-ZH.md", "README.md", "MATRIX.md"):
            self.assertNotRegex(read(rel), r"TO "+"FILL|TO"+"DO|FIX"+"ME|X"+"XX")

    def test_internal_deadline_is_explicit(self):
        # Official 2026-12-28 15:59 CST minus 48h = internal deadline
        # 2026-12-26 15:59 CST. "最晚 12-26" alone reads as end-of-day
        # and would breach it; the actionable docs must pin the hour.
        for rel in ("EXTERNAL-CLEARANCE-20261225.md",
                    "SUBMIT-FORM-PACK-20261225.md", "MATRIX.md"):
            self.assertIn("2026-12-26 15:59 CST", read(rel), rel)

    def test_blind_materials_listed_in_readme(self):
        readme = read("README.md")
        for needle in ("SUBMIT-FORM-PACK-20261225.md",
                       "EXTERNAL-CLEARANCE-20261225.md",
                       "BLIND-REVIEW-idle-0220-20261225.md",
                       "MANIFEST-20261225.sha256", "70/100"):
            self.assertIn(needle, readme)


if __name__ == "__main__":
    unittest.main()
