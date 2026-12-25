#!/usr/bin/env python3
"""判定包核心文件 sha256 清单（令牌绑定 manifest hash 用，v35）。

核心文件任一变更后重跑本脚本重生成 MANIFEST-20261225.sha256；
--check 只核对不写。清单本身与 RECHECK 历史记录不入清单（避免自引用）。
不读任何密钥/DSN，只哈希下列公开材料文件。
"""
import hashlib
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "MANIFEST-20261225.sha256"
CORE = [
    "README.md", "MATRIX.md", "DEV-POST-EN.md", "DEV-POST-ZH.md",
    "SUBMIT-CHECKLIST.md", "SUBMIT-FORM-PACK-20261225.md",
    "EXTERNAL-CLEARANCE-20261225.md", "BLIND-REVIEW-idle-0220-20261225.md",
    "screenshots/README.md", "screenshots/local-trace-waterfall.svg",
    "screenshots/01-agents-overview.png", "screenshots/02-v1-waterfall.png",
    "screenshots/03-v2-waterfall.png", "screenshots/04-conversations.png",
    "tools/make_evidence_screenshots.py",
    "agent/pipeline_auditor.py", "agent/fixture_queue.json",
    "agent/requirements.txt", "tools/inject_dsn.py", "tools/make_waterfall.py",
    "tools/make_manifest.py", "tests/test_auditor.py",
    "tests/test_inject_dsn.py", "tests/test_package_audit.py",
    "traces/audit-report.json", "traces/captured-spans.json",
]


def digest(rel):
    return hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()


def render():
    return "".join(f"{digest(rel)}  {rel}\n" for rel in CORE)


if __name__ == "__main__":
    if "--check" in sys.argv:
        ok = MANIFEST.exists() and MANIFEST.read_text() == render()
        print("manifest OK" if ok else "manifest STALE: rerun tools/make_manifest.py")
        sys.exit(0 if ok else 1)
    MANIFEST.write_text(render())
    print(f"wrote {MANIFEST.name}: {len(CORE)} files")
