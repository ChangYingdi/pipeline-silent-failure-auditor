# #941 DEV Sentry Agent Tracing Challenge — 我方差异版

- 角度：**赏金管线 agent 静默失败复盘**（PipelineSilentFailureAuditor）。
  与盼娣 BriefScout 错开：她做「找/筛 brief」，我方做「审计声称已完成
  的工作」——证据闸、时区猜测、工具错误被吞、重复总结烧 token。
- 官方口径（据 `~/workspace/verify-939-941-45-20261224/VERIFY.md` #941）：
  总池 $3,000.00 USD、3 名各 $1,000.00 USD、官方截止 2026-12-28 15:59 CST
  （2026-12-27 23:59 PST）、内部死线 2026-12-26 15:59 CST（官方前 48h）、英文稿才评奖、每人一份 entry、标签
  #sentrychallenge、必备真实 traces+截图+demo。
- **状态：建造完成（2026-12-24 10:21 CST 里程碑：畸形输入加固+span
  富属性，数字不变；2026-12-25 00:20 CST 轮修状态同义词躲门/
  重复与带空格 source 双计扫空/跨源同 id 双计/显式偏移与小写 IANA
  误 flag/ISO 截止误 flag；2026-12-25 02:20 CST 盲审轮修单数字小时
  偏移（+8:30 类）与 deadline 内嵌 ISO 偏移误 flag、越界偏移误收，
  代码 763 行、测试 30 条，离线逻辑子集 20/20 绿、fixture 数字不变，
  全套含 span 形状待装 SDK 环境复跑，见
  BLIND-REVIEW-idle-0220-20261225.md；2026-12-25 05:20 CST 轮修状态短语躲门（successfully submitted/done ✅/已提交，带否定守卫）/静默零源/int 与带空格 id 双计/brief 空白变体与空 brief，全套 34/34 绿、fixture 数字不变，见 RECHECK-idle-0520-20261225.md；2026-12-25 07:20 CST 轮修否定词作用域躲门（submitted, not yet approved/已提交，未审核）/内嵌偏移越界绕校验与 GMT±偏移误 flag/DST 间隙与歧义时刻静默映射/brief 畸形强制转换与 NFC 缓存变体/浮点与缺失 id，代码 913 行、测试 38 条，离线逻辑子集 29/29 绿（本机无 SDK，span 形状/送达未验）、fixture 数字不变，见 RECHECK-idle-0720-20261225.md；2026-12-25 13:20 CST 轮装 SDK 3.1.0 全套 41/41 绿、本地真跑 54 span、占位 DSN exit 3，修畸形 DSN traceback 崩溃改干净 exit 3 不回显值/flush 超时 inf·nan·负数归位/resubmitted 与 100%完成躲门，代码 936 行、测试 41 条、fixture 数字不变，见 RECHECK-idle-1320-20261225.md；2026-12-25 15:50 CST 轮建安全注入预检 `tools/inject_dsn.py`（env/stdin 读 DSN、不打印不落盘、test event 以 HTTP 2xx+回返 event id 判定，缺失 exit 2/畸形 exit 3/不可达 exit 4 实测干净失败），修提交包对表过期测试数与 DSN 明文命令，全套 50/50 绿，见 RECHECK-idle-1550-20261225.md；2026-12-25 18:50 CST 轮判定包就绪审计补表现三项/表单官方字段/manifest，全套 56/56 绿，见 RECHECK-idle-1850-20261225.md；2026-12-25 23:20 CST 轮修截止 UTC 溢出崩溃/未扫任务静默消失/队列溢出 envelope 不计数假送达/environment 未钉死/DSN 端口 0 误收，内部死线 2026-12-26 15:59 CST 写死各清单，本地 traces 刷新含 delivery_evidence 字段，代码 999 行、全套 61/61 绿、fixture 数字不变，见 RECHECK-idle-2320-20261225.md），
  盲审重审 78/100 过 M 线 75（2026-12-25 23:30 CST，BLIND-REVIEW-RERUN-2330-20261225.md），未发帖等令牌。** 真实事件 PYTHON-1/PYTHON-2 已发送并在 Sentry UI 回读（2026-12-25 13:35–13:43 CST，组织 changyingdi，DSN 值不落盘）；traces/audit-report.json sent_to_sentry=true，54 条本地 span 为同轮离线证据；4 图 screenshots/01-04 已落盘（本地渲染、稿内诚实标注，非 Sentry UI 截图）。发帖前只剩公开仓 URL 补进 DEV 稿 Code/Demo 节（等令牌推仓）与令牌本身。

## 跑法

```bash
pip install -r agent/requirements.txt
python3 agent/pipeline_auditor.py --mode both          # 本地 mock 捕获
# 真实 Sentry：DSN 只用 read -s 隐藏输入进环境变量，绝不写进命令/历史；
# 先预检（test event 送达才继续），完整一条命令见 EXTERNAL-CLEARANCE §2
read -rsp 'Sentry DSN (hidden): ' SENTRY_DSN && echo && export SENTRY_DSN SENTRY_ENV=challenge
python3 tools/inject_dsn.py && python3 agent/pipeline_auditor.py --mode both; unset SENTRY_DSN SENTRY_ENV
python3 -m unittest discover -s tests -v               # 61 测试
python3 tools/make_waterfall.py traces/captured-spans.json screenshots/local-trace-waterfall.svg
```

## 文件

| 路径 | 内容 |
| --- | --- |
| `agent/pipeline_auditor.py` | agent 本体：工具+v1/v2 循环+手动 gen_ai 埋点 |
| `agent/fixture_queue.json` | 合成队列（9 任务，形状镜像真实失败模式） |
| `agent/requirements.txt` | sentry-sdk>=3,<4 |
| `tests/` | 61 个 unittest（test_auditor 45 + test_inject_dsn 9 + test_package_audit 7：manifest/hash、表单官方字段、延迟成本 USD、占位计数、内部死线） |
| `tools/inject_dsn.py` | DSN 安全注入预检（env/stdin 读、不打印不落盘、test event 送达证据判定） |
| `traces/audit-report.json` | 运行报告（sent_to_sentry=true，PYTHON-1/2 已回读；本地 span 为离线证据） |
| `traces/captured-spans.json` | 本地捕获的 54 条 span envelope 原文 |
| `tools/make_waterfall.py` | 离线渲染 span 瀑布 SVG |
| `screenshots/` | 01-04 本地渲染图已落盘 + 瀑布图（非 Sentry UI，稿内已标注） |
| `DEV-POST-EN.md` / `DEV-POST-ZH.md` | DEV 帖英文稿 + 中文对照（占位已清零，grep 0/0） |
| `MATRIX.md` / `RECHECK.md` | 要求矩阵 / 复检记录 |
| `SUBMIT-CHECKLIST.md` | 卡 key 清单与发帖前闸 |
| `SUBMIT-FORM-PACK-20261225.md` | DEV 发帖表单字段包（官方链接/资格/收款/逐字段卡谁） |
| `EXTERNAL-CLEARANCE-20261225.md` | 外部清项清单（历史记录：DSN 注入/截图/占位逐处，均已清） |
| `BLIND-REVIEW-idle-0220-20261225.md` | 旧盲审 70/100；重审 78/100 过 M 线见 BLIND-REVIEW-RERUN-2330-20261225.md |
| `MANIFEST-20261225.sha256` + `tools/make_manifest.py` | 判定包核心文件 sha256 清单（令牌绑定用，核心文件变更后重生成） |
