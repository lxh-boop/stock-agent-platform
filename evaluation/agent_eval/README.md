# Day 7 / Stage 0 — Agent 离线回归基线

基准业务代码：`cbafc2913a5e3bc565110db6eb5fce0899092ec9`。本阶段只新增评估入口，不改变原 Agent、工具定义、Prompt、数据库、审批、生产配置或业务算法。既有 ADR 0001–0003 保持有效。

## 运行

在已安装项目测试依赖的仓库根目录执行：

```bash
python -m pytest -q tests/unit/test_agent_eval_baseline.py
python scripts/evaluate/run_agent_baseline.py --output-dir outputs/agent_eval/baseline
```

Windows 也可使用项目 .venv 中的 Python。数据集固定在 `evaluation/agent_eval/cases.json`，共 32 个场景，至少 72 项参数化测试观测。复用现有离线 pytest case 及其 mock、fake model、时间与数据 fixture；不调用真实付费模型、不连接生产服务。请只在隔离的测试工作区运行，禁止提供真实生产凭据。本入口屏蔽常见密钥环境变量，禁用模型自动下载，默认使用不存在的 MCP 目录；它不是网络或文件系统沙箱。

`cases.jsonl` 保存逐场景通过、失败、错误、跳过、未运行；`summary.json` 保存 commit、工作区是否有未提交变更、数据集 SHA256、依赖版本、退出码及统计；`report.md` 提供人工可读汇总。参数化场景必须达到规定的最小测试数量且全部通过才判通过。安全项失败、跳过或未执行不算通过。原始 pytest 输出不持久化，以避免意外记录隐私或密钥。失败时可在隔离测试环境单独运行相应 selector 诊断。

## 基线与后续阶段

1. 先保存基线报告。保留原测试及 fixture；修改后的版本使用同一数据集和依赖版本另存报告。缺依赖/收集失败/测试跳过必须明确，不填造结果。
2. 此入口评估的是程序与脚本化 Agent 回归，不是开放问题的大模型任务成功率，也不衡量真实 Token、调用延迟、检索召回率或生成质量。pytest 耗时也不能当作真实 Agent 延迟。真实模型和固定语料的语义评估仍需在隔离环境另行建立并运行。
3. Stage 1 后再增加动态工具发现、预算、可信上下文的测试；Stage 2 增加真实工具轨迹与 Artifact 测试；不修改现有基线来掩盖回归。
4. 原 `tests/fixtures/agent_questions.csv` 仍使用历史 intent/tool 名，保留原文件，不将旧名字当成新引擎的唯一正确执行路径。当前选择的是已有明确断言的测试场景。
5. 既有 `GraphRunTracer.record_tool_trace` 会构造 success=True 的事后记录，故不能用其结果作为真实工具成功率。先复用测试断言，之后从实际执行入口采集。

本阶段不宣称完成完整的 Day 7 改造，也不触发部署。没有可用的真实模型测试结果时，保留 null。
