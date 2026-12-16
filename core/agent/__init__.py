# -*- coding: utf-8 -*-
"""core.agent — Agent 研究层（ADR-20）

确定性主干（扫描→门禁→模拟盘）之外的只读研究层。三条硬边界：
1. 永不写主库：只读快照副本（VSS 拷贝），自己的账本写 data/runtime/agent/；
2. 永不进入下单判定：输出一律 advisory，带 evidence id / model / prompt_version；
3. 单进程：由 agent_worker 或 CLI 触发，配置开关即全量关停。

模块：
- gateway  ：LLM 网关（OpenAI-compatible 多后端，失败降级模板，绝不抛出）
- ledger   ：agent 输出台账（JSONL）
- analyst  ：A2 个股分析师（结构化审查卡，纯本地证据）
- news_scout / postmortem / governance：A1 情报、A3 复盘、预算健康台账

自思考闭环（P0-P2）：
- decision      ：结构化决策 schema + 置信度校准 + 决策台账 decisions.jsonl
- outcome       ：结果回流 T+1/T+3/T+5 + 夜间反思 reflection 报告
- memory        ：案例记忆 / 相似形态检索 case_memory.jsonl
- regime_policy ：regime 元控制器（仓位上限 / 是否允许买入）
- deliberation  ：多智能体审议（A2 提案 → red-team 反方 → A3 裁决）
- observer      ：晨会论点/计划 + 收盘复盘
- guardrails    ：冠军/挑战者、漂移检测、调参幅度上限、事件审计
- self_think    ：闭环编排（decide / reflect_and_learn / morning / evening / nightly）

章程文本见 docs/WHITEPAPER.md · ADR-20。
"""
