# memory/ —— Neuro 的记忆（外部存储，按需检索，平时沉默）

**这里不是“模型每次都读一堆文件”。** 运行时只有 `resident.json`（常驻层）
必然进 system prompt；`memories.json` 只在话题强相关时命中 1~2 条短片段；
其余运行态文件模型根本不读，只是程序自己落盘的状态。

## 目录结构（2026-12-19 整理）

```
memory/
├── resident.json          常驻层：身份 / 稳定偏好 / 记忆规则（每轮都带）
├── memories.json          情景片段：短印象 + 标签 + 向量（按需检索，最多命中 1~2 条）
├── memory_last_forget.txt 周度整理时间戳（程序内部）
├── README.md              本说明
├── state/                 其它模块运行态（不是记忆，模型不读）
│   ├── procedural.json      习惯 / 程序记忆
│   ├── intent.json          自主意图
│   ├── reflection.jsonl     主动行为反思日志
│   ├── reflection_insights.json
│   ├── social_feedback.json 用户反馈结算
│   ├── adaptation.json      在线学习权重
│   ├── capsules.json        胶囊场
│   ├── symbolic 等工具审计 / 声纹 / 视觉流水 / 明日意图也在这里
└── _internal/             历史归档与备份（不参与运行）
    ├── archive/             2026-12-19 起所有 .bak* 备份统一放这里
    └── removed-*            更早清理出来的旧文件
```

所有辅助状态统一通过 `backend/memory_system.py` 的 `state_path()` 写入
`memory/state/`。旧版本把文件散在 `memory/` 根目录，首次访问会自动迁移，
升级不需要手工搬。

## 每轮到底注入多少记忆

1. **常驻层** `resident.json`：事实 + 5 条规则，已压缩到约 1.6k 字。
   桌面操控细节只留三条硬习惯，完整流程在 `agent_bridge` 的 TOOL_PROMPT 里，
   不在这里重复占注意力。
2. **情景层** `memories.json`：默认沉默；只有语义/标签/情绪命中过阈值才注入。
   最多 2 条、每条 ≤160 字、合计 ≤ `max_inject_chars`（默认 420 字）。
3. **工作台** `[Workspace]`：脑增益 + 当前焦点 + 最近 3 条情节，约 400 字。
4. **开场 / 主动搭话**：开场只带常驻层；主动搭话最多 1 条可选片段。

退出报告里显示的「本轮存入的印象」只是给 cmd 看的审计记录，
**不会注入模型、不会成为下次开场话题**。

不会注入：整段聊天流水账、最近 N 条原文、`workspace_gist` 碎句、
`state/` 里的任何运行态、`_internal/` 里的任何备份。

## 遗忘机制（2026-12-19 分级版）

分数 = `importance × 0.5^(年龄 / 有效半衰期) + 0.08 × 引用数 × 衰减`，低于
`forget_score` 删除。有效半衰期按重要性分层：

| 重要性 | 含义 | 有效半衰期 | 结果 |
|---|---|---|---|
| 9-10 | 核心身份 / 长期项目 / 常驻规则 | ∞ | 永不过期 |
| 8 | 重要话题 / 他的目标 / 在办的事 | 3× 基础 = 9 天 | 约 25 天后沉底 |
| 4-7 | 普通闲聊 / 一次性请求 | 基础 3 天 | 一周左右淡掉 |
| <4 |  greeting / 玩笑 | — | 总结阶段直接跳过 |

- 总量硬上限 `max_fragments`（默认 32 条，写入即裁剪，不等周整理）。
- 周度兜底 `weekly_max_age_days`（默认 14 天）：普通琐事两周未想起就清掉。
- 检索门控也吃时间衰减：越旧越要强相关才想得起来；用户明确“你还记得”
  时跳过门控，这是主动回想，不是模型自作主张翻旧账。
- 引用次数只给微弱保护（0.08），且随年龄衰减，防止“提过几次就永久免疫”。

## 想手动改记忆

- 让模型记住某事 → 在 `memories.json` 加一条（`vec` 留 `null`，首次检索自动补）。
- 改身份 / 偏好 → 改 `resident.json` 的 `facts`（保持短句，别写操作手册）。
- 改回忆性格 → 改 `resident.json` 的 `rules`。
- 调遗忘速度 → `config.json` 的 `memory` 段：`half_life_days` / `forget_score` /
  `keep_min_importance` / `max_fragments` / `max_inject_chars`。
