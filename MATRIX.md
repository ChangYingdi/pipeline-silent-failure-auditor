# 矩阵 — #941 Sentry Agent Tracing（我方差异版）

官方必备件（VERIFY.md #941 第 3 项）逐项映射：

| # | 官方要求 | 我方实现 | 状态 |
| --- | --- | --- | --- |
| 1 | 官方模板发 DEV 帖 + #sentrychallenge | DEV-POST-EN.md 按模板七章起草 | 草稿齐；**未发帖（无令牌）** |
| 2 | agent 真接 Sentry Agent Tracing 发 traces（model/tool/token） | 手动 gen_ai 埋点：invoke_agent（system instructions/工具定义/输入输出/运行总量）/chat（response model/total tokens/finish reasons）/execute_tool（description/call id/参数/结果、error span 带 error.type+status message）、conversation ID 全 span | 真实事件 PYTHON-1/2 已发送回读（2026-12-25 13:35–13:43 CST）；sent_to_sentry=true |
| 3 | 正文用 traces 说明搭建/表现/问题/调试修复 | EN 稿 What the Traces Showed 四节 + v2 改法 | 草稿齐；数字与 Sentry 回读一致，延迟根 segment 实测 v1 21.4/v2 20.2 ms（captured-spans） |
| 4 | 帖内含 traces 与截图 | screenshots/01-04 已落盘（本地渲染、稿内标注非 UI 截图）+ 真实事件回读 |
| 5 | demo：视频或可运行链接 | 可运行命令+终端记录在稿内；公开仓未建 | 待建仓/录屏（发帖前） |
| 10 | 表现说明 latency/tokens/cost | tokens+根 span 延迟实测 21.4/20.2 ms+成本 $0.00 USD（本地 planner） | 齐，证据 captured-spans 根 segment |
| 11 | 判定包完整性 | 表单包（含官方链接/资格/收款/公布日）+manifest sha256+盲审重审 78/100 过 M 线 75 | 判定包已对账刷新；只剩公开仓 URL（等令牌推仓）+令牌发帖；内部死线 2026-12-26 15:59 CST（官方前 48h） |
| 6 | 需登录项目给测试账号/说明 | 不需登录；复现命令即说明 | 齐 |
| 7 | 英文稿才评奖 | EN 为正式稿，ZH 仅对照 | 齐 |
| 8 | 每人一份 entry、实质差异 | 角度=管线静默失败审计，与 BriefScout 错开 | 齐 |
| 9 | Bonus：Conversations/broken tool/wasted tokens | 三项全做：conversation ID、坏工具 1/轮、浪费 45→0 | 齐（本地数） |

评审映射：Meaningful use（证据三件套/判定上 span，非贴 logo）；
traces 讲解清晰度（v1/v2 同 fixture 对照表）；Originality（静默失败
审计角度，避开 token loop/工具失败红海的通用叙事，落到赏金管线实景）。
