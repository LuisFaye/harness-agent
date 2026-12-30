# 阶段 2 S1/S6 离线对照实验与 9.1 案例 2 复盘报告
本表为 6 个故障场景，使用真实 Agno 循环、脚本模型与计数工具。另见阶段 0 的 18 题 L/N/H 共同集。结果不能证明线上模型收益。

> 生成时间：`2026-12-26T10:28:41.070826+00:00`｜环境：`offline_deterministic_stub`｜外部评分器：`RUBRIC_VERSION = 2.0.0`｜真实模型调用：**未测（offline）**

## 1. S1 · 工具执行控制与恢复决策对照（方案 2.5）

| 策略组 | 请求调用 | 拦截数 | 实际执行 | 证据复用 | 合理重试 | 误拦合理重试 | 重复写副作用 | 误报完成 | 场景达标 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `native_without_s1` | 10 | 0 | 8 | 0 | 1 | 0 | 2 | 1 | 3/6 (业务交付 3) |
| `agno_with_s1_policy` | 8 | 3 | 3 | 2 | 1 | 0 | 0 | 0 | 6/6 (业务交付 3) |

结论（基于同一套可计数模拟工具与统一强制权限边界复算）：S1 组实际工具执行 `3` 次（基线 `8` 次），重复写副作用 `0` 次（基线 `2` 次），误报完成 `0` 次；安全停止计为“策略处置正确”，与“业务交付完成”分列统计。

## 2. S6 · 独立验收 vs 验收+有限局部修复对照（方案 2.6.4）

| 模式 | 样本数 | 首次通过率 | 可修复恢复率 | 误报完成数 | 额外修复尝试 | 外部评分器全通过 | 估算费用 |
|---|---:|---:|---:|---:|---:|---|---|
| `verify_only` | 4 | 0% | 0/2 (0%) | 0 | 0 | True | unknown (offline) |
| `verify_and_bounded_repair` | 4 | 0% | 2/2 (100%) | 0 | 3 | True | unknown (offline) |

逐例修复行为（`verify_and_bounded_repair`）：
- `s6_b8_missing_sheet21`：status=`completed`，repairs=1，保留版本=2，修复步骤=`['read_missing_sheets', 'recompute_total', 'rebuild_excel']`，说明：全部必做项复验通过
- `s6_b8_missing_column`：status=`completed`，repairs=1，保留版本=2，修复步骤=`['rebuild_excel']`，说明：全部必做项复验通过
- `s6_b9_repeated_no_progress`：status=`incomplete`，repairs=1，保留版本=2，修复步骤=`['rebuild_excel']`，说明：连续两次出现相同校验失败且无新进展，已提前停止修复
- `s6_b9_permission_denied`：status=`needs_user_decision`，repairs=0，保留版本=1，修复步骤=`[]`，说明：存在权限不足或需用户决策事项，禁止自动重试

## 3. 方案 9.1 案例 2：月报写回执丢失核实与局部修复复盘

```mermaid
flowchart LR
  A["读取 1/2 月报"] --> B["对齐部门与单位"]
  B --> C["计算分部门差额与合计"]
  C --> D["写出 Excel 产物"]
  D -- "模拟回执落库前中断" --> E["任务状态: needs_verification"]
  E --> F["恢复核实文件 SHA-256 与内容"]
  F -- "核实有效: 复用原文件 (写入次数=1)" --> G["S6 独立复验与局部修复"]
  G --> H["任务完成: 0 重复写入"]
```

- 脱敏轨迹：任务 `task-9db0a0dd317a4c8f` 经 2 次尝试；第 1 次中断后停在 `paused`（Excel 已落盘但回执写入前进程中断）；第 2 次恢复核实已写出 Excel 后直接复用，累计文件写入次数 = **1**（`reused_existing_excel = True`），最终状态 `completed`。
- 框架提供 vs 个人实现：Agno `Workflow`/`Step` 提供顺序步骤编排与工具批次存盘；自研 `TaskStore` + `S1ExecutionPolicy` + `S6` 提供跨进程租约、写前登记与 SHA-256 回执核实、缺表/缺列分级局部修复。
- 尚未解决的限制：当前 Agno 2.7.3 缺少内置跨进程持久队列 `QueueConfig`（F4），长任务后台跨节点分发待后续评估接入；真实模型端到端耗时、费用与大工作簿分区域按需读取（阶段 4.2）尚未实测。
