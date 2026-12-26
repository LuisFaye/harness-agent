# 阶段 1.4 离线对照实验报告（S2 上下文 + S5 记忆）

- 生成时间：2026-12-26T06:39:10.746825+00:00
- 执行性质：**offline_deterministic_benchmark**（确定性离线对照，真实模型缓存命中与延迟另行实测）

## 1. S2 上下文策略对照（同一长会话，含早期双约束、长工具输出、约束撤销）

- Token 预算：550｜会话消息总数：10｜新增记忆时稳定前缀零变化：True

| 策略 | 估算 Token | 是否超预算 | 保留有效约束 | 清除已撤销约束 | 保留证据编号 | 供应商缓存命中 |
|---|---:|---|---|---|---|---|
| full_history | 673 | True | False | False | False | unknown (offline replay) |
| recent_window_only | 44 | False | False | False | False | unknown (offline replay) |
| legacy_summary_plus_recent | 191 | False | True | False | False | unknown (offline replay) |
| structured_summary_plus_recent | 463 | False | True | True | True | unknown (offline replay) |

## 2. S5 记忆策略对照（10 条干扰项 + 过期 + 暂停 + 限时覆盖冲突）

- 写入准确性核验：{'temp_does_not_write_long_term': True, 'timed_has_expiry_and_timed_scope': True, 'long_term_writes_user_scope': True}

| 策略 | 命中目标旧事实 | 泄露已暂停/禁止项 | 相关查询带入无关数 | 无关查询带入数 | 限时覆盖与到期恢复 |
|---|---|---|---:|---:|---|
| recent_5 | False | False | 5 | 5 | False |
| relevance_top_5 | True | True | 1 | 0 | False |
| relevance_plus_scope_and_conflict | True | False | 0 | 0 | True |
