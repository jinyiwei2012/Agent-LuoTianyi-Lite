# Lite 历史归档

这里保存各阶段的设计依据与交付证据。文中的代码路径、命令、测试结果和发布状态以记录当时的版本为准。旧路径 `docs/research/` 和 `docs/verification/` 的资料分别保存在本目录下的同名子目录。

当前需求和验收标准见[产品需求文档](../开发进程文档/PRD/AgentluoChat-Lite/PRD.md)和[功能规格说明](../开发进程文档/SPEC/AgentluoChat-Lite/SPEC.md)。

## 两端候选包

[第二阶段候选包核验](verification/lite-candidates-phase2.md)记录 Windows 和 Android 测试包的构建来源、文件校验值、回归结果和待验收范围。

[第三阶段宿主机验收](verification/lite-host-phase3.md)记录桌面原生整窗、静音播放、跨端恢复、合成索引和构建路径复查。Android 真机和在线服务仍待验收。

[交接审查修复与复测](verification/lite-handoff-review.md)记录在第三阶段之后核对的 17 项问题、独立复审和含媒体归档的宿主机内存峰值。

## 六模块重构

[重构规格](REFACTOR.md)记录模块职责、依赖关系、六个实施阶段和验收场景。对应的第 17 至 22 号拉取请求已合入 `feat/agentluochat-lite`，最终合并提交为 `d5e8e8d`。

## 单机版首版交付

- [源码迁移清单](迁移清单.md)、[实施计划](agentluochat-lite-plan.md)、[提交前检查清单](agentluochat-lite-implementation-checklist.md)
- [问题修复计划](agentluochat-lite-remediation-plan.md)、[核心与存储复审](agentluochat-lite-gate1.md)、[桌面与启动复审](agentluochat-lite-gate2.md)
- [验证记录](agentluochat-lite-verification.md)、[窗口截图和测试报告](verification/agentluochat-lite/)

## 早期方案与技术决策

- [旧版开发计划](plan.md)、[旧版验证记录](verification.md)、[各阶段技术决策](AI_DECISIONS.md)
- [上游功能地图](research/upstream-feature-map.md)、[桌面技术选型](research/native-shell-options.md)、[记忆与聊天](research/memory-and-chat.md)、[世界任务](research/world-tasks.md)、[媒体与迁移](research/heavy-features.md)
