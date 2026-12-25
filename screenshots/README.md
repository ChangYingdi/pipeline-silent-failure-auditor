# 截图/证据图（01-04 已落盘，本地渲染标注清楚）

01-04 为**本地证据渲染图，不是 Sentry UI 截图**，每张图内已标注
"LOCAL EVIDENCE RENDER - NOT a Sentry UI screenshot"，禁止冒充 UI 截图发帖。
真实口径：真实 Sentry 事件 PYTHON-1 / PYTHON-2 已于 2026-12-25
13:35-13:43 CST 在 Sentry UI 回读（组织 changyingdi）；
图内数字来自 traces/audit-report.json（sent_to_sentry=true，
delivery_evidence 记 PYTHON-1/2 回读）与 traces/captured-spans.json
（本地捕获 54 span）。生成脚本 tools/make_evidence_screenshots.py 可复现。

| 文件名 | 内容 |
| --- | --- |
| `01-agents-overview.png` | 两轮 run 总览：v1/v2 tasks/tool/token/caught/missed |
| `02-v1-waterfall.png` | pipeline-audit-v1 span 条 + ALL GREEN 漏报 3 |
| `03-v2-waterfall.png` | pipeline-audit-v2 span 条 + 抓 6 漏 0 |
| `04-conversations.png` | Conversation v1 vs v2 并排数字 |
| `local-trace-waterfall.svg` | 本地 54 span 离线瀑布（标注 LOCAL/非 Sentry UI） |

纪律：图内无 DSN/密钥/邮箱；发帖引用时须保留"本地渲染"标注，
不得改称 Sentry UI 截图。
