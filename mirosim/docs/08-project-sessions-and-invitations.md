# 08 通用项目编排、灵活场次与人员标签邀请

> 本设计在 `docs/01`–`07` 的底座之上，把单点引擎升级为可通用适配多种场景的**项目工作区**，支持按标签邀请人物、逐场灵活编排、中途干预与分叉、动态主持人控场、三层结果输出与统一事件时间线。所有模拟产物继续遵守 `SIMULATION_NOTICE_v1` 与既有效度边界。

---

## 1. 为什么升级：既有设计的 5 处不通用

复核既有代码与前三类场景包后，发现 5 处写死在“外卖政策听证”上的约束：

1. **立场枚举写死**：`deliberation.py` 写死了 `support / conditional / oppose / indifferent` 4 档，无法表达“多选一”“可接受价位”“综合评分”等态度形态。
2. **场景类型写死**：`policy / marketing / brand` 硬编码在 schema 与分析代码中，扩展到“社区议事”“内部决策”“劳资谈判”需改动多处代码。
3. **同轮盲答**：既有研讨引擎在一轮内让所有人基于上一轮记录各自生成，不是真正的轮流发言，无法当场接话、追问或反驳。
4. **方案不可在会中修订**：一场研讨只能围绕固定文本，无法模拟“加一条款/让一步后立场如何变化”。
5. **角色与主持人单一**：参会人无角色分工，主持人仅是 3 句静态问话，缺少动态控场、点名、追问及“带权力主持人”机制。

此外，固定 `30 / 100 / 500` 三档一次跑到底不够灵活；真实推演中往往需要**先挑人邀请 → 跑一轮看看 → 临时加人或改方案 → 分叉对比**。

---

## 2. 通用推演六要素

不再按行业写死场景类型；任意项目均由以下 6 个要素声明，既有 `policy` / `marketing` / `brand` 保留为内置模板：

| 要素 | 说明 | 配置形态 |
|---|---|---|
| **1. 议题（`topic`）** | 讨论什么：单一方案（赞成与否）、多方案备选（选哪个）、开放议题（怎么办） | 标题、背景、初始方案列表 `proposals[]`、评估日期 `as_of_date` |
| **2. 角色（`roles`）** | 参会人身份：决策者、受影响方、专家、主持人、旁听公众等；同一人物库在不同项目担任不同角色 | 角色定义 + 权限（发言权、表决权、拍板权、可见范围） |
| **3. 流程（`sessions`）** | 由若干可拼装环节按需依次添加，而非一次性写死的管道 | 场次列表，可逐场追加、中途干预、从任一时点分叉 |
| **4. 可见范围（`visibility`）** | 每个环节谁能看到什么 | `public`（全场可见）、`group:<id>`（组内可见）、`private:<actor_ids>`（私聊可见）、`self`（仅本人内心） |
| **5. 结果机制（`resolution`）** | 公开层如何收尾 | `collect_only`（仅收集意见）、`vote`（表决）、`consensus`（协商一致）、`authority_decides`（决策者拍板）、`individual_choice`（各自决定，如购买） |
| **6. 测量声明（`attitude_spec`）** | 本项目里“态度”和“行动”具体指什么 | 态度类型（`stance_enum` / `choice_among_options` / `numeric_threshold` / `likert_scale`）+ 行动选项表 |

---

## 3. 流程拼装：9 种基础环节

项目里的每一场（`session`）从以下 9 种环节中任选一种：

| 环节 `stage_type` | 人与人的关系 | 复用/新增 |
|---|---|---|
| `panel`（独立表态） | 互不知情，各自独立反应 | 复用现有 `engines/panel.py` |
| `encounter`（日常刷到广告） | 互不可见；不说明是评审，只记当时怎么做、以为自己会得到什么 | 新增 |
| `discussion`（同场讨论） | 同轮内按序轮流发言，后发言者看到本轮前面人的话 | 升级 `engines/deliberation.py` |
| `breakout`（分组讨论） | 多个小组并行，组间互不可见 | 新增（多子房 `discussion`） |
| `caucus`（私下沟通） | 2–3 人会外串联、结盟、试探底线 | 新增（小范围 `private` 可见） |
| `diffusion`（向外传播） | 消息沿关系网逐步转述给未到场者 | 复用现有 `engines/diffusion.py` |
| `inject`（事件/修订注入） | 中途插入新消息、突发事件或修订方案 | 新增（纯记录 + 触发后续） |
| `decision`（形成决定） | 公开表决、签字、或决策者拍板 | 新增 |
| `briefing`（纪要回传） | 将上一场公开纪要/争议摘要同步给下一批人 | 新增 |

**规模自然适配**：不写死人数档位。任意人数均可启动；启动前估算调用量，当同场人数超过建议上限（如 > 12 人）时提示改用分组（`breakout`）或“全员 `panel` → 代表 `discussion` → `briefing` + `diffusion`”。

---

## 4. 项目工作区、逐轮推进、干预与分叉

### 4.1 目录结构

```text
projects/<project_id>/
├── project.yaml                # 项目六要素定义与默认规则
├── roster.json                 # 项目邀请名单（含来源、角色、锁定标记、体检报告）
├── proposals.jsonl             # 方案版本链（v0, v1, v2... 含修订人、来源与 diff 说明）
├── events.jsonl                # 统一事件时间线（所有场次、干预、分叉共用）
├── branches/
│   └── <branch_id>/            # 分叉分支元数据（parent_branch, fork_event_seq, reason）
└── sessions/
    └── <session_id>/           # 单场次配置、录制 recording.jsonl 与场次汇总
```

### 4.2 灵活编排能力

- **逐轮推进**：每场可设 `step_by_step: true`（跑一轮停下供查看）或一次跑完指定轮数，结束后随时追加轮次。
- **中途干预**：任意两轮之间允许插入一条 `source: "human_intervention"` 事件：
  - 注入突发信息或外部新闻；
  - 提交修订方案（写入 `proposals.jsonl` 新版本）；
  - 临时加人入场或请人离场；
  - 切换主持人风格或指定主持人点名某人回应。
- **任意时点分叉**：指定 `(branch_id, fork_event_seq)` 复制新分支，原分支冻结不动；可在新分支中修改方案或注入不同事件，最后并排比较两条平行走向。
- **场次衔接**：新场次可指定 `input_from_session`（例如：只邀请上一场私下反对者、或把上一场公开纪要作为本场 `briefing` 输入）。

---

## 5. 同场讨论（`discussion`）的 4 项深化

1. **同轮顺序交互**：每轮按发言顺序（由 `speak_propensity` + 主持人点名 + 确定性随机决定）依次调用，后发言者立即可见本轮前面已发出的公开内容；未发言的旁听者在轮末仍更新内心想法与真实态度，记录完整轨迹。
2. **显式发言动作（`speech_act`）**：
   - `statement`（陈述观点）、`agree`（附和）、`challenge`（反驳）、`question`（提问/追问）、`propose_condition`（提条件或让步）、`propose_amendment`（提修改方案）、`pressure`（施压，如威胁退出/投诉）、`pass`（沉默观望）。
   - 每条公开发言可选标注 `reply_to`（回应哪条 `event_id`）与 `addressed_to`（指向谁），用于构建实时交互网络与冲突度指标。
3. **方案版本链**：会中提出并采纳的修改写入 `proposals.jsonl` 成为新版本（如 `v1`），后续所有态度与表决记录均绑定 `proposal_version`，可精确追踪某一条款修改带来了哪些人的态度转向。
4. **可配置主持人（`moderator`）**：
   - `scripted`：固定问题列表（低成本、最易复现）；
   - `ai_moderator`：独立模型角色，**仅可见 `public` 事件**（严禁窥探任何人的 `private_payload`），可根据场上分歧动态点名、追问矛盾、提炼折中方案或宣布进入表决；
   - `stakeholder_chair`：由一名带自身利益与权力的参会人物兼任主持（如领导主持内部会），用于观测权力压制下的表面服从；
   - `none`：无主持自由讨论。
5. **反作弊原则**：不把“矛盾加剧”或“达成妥协”作为提示词模式硬塞给模型；只设定真实前提（利益冲突、主持人风格、信息注入），是否吵起来或谈拢由推演自然涌现并由冲突度、熵值与表面服从率事后度量。

---

## 6. 人员标签体系与邀请推荐

### 6.1 四类标签

| 来源 | 说明 | 示例 |
|---|---|---|
| **档案标签（`profile`）** | 从人物卡字段直接派生，0 模型调用 | `region:广东`、`tier:tier2`、`age:40-49`、`income:200k_500k`、`occ:owner`、`channel:group_chat` |
| **性格标签（`trait`）** | 由 MBTI 连续轴、五项补充特质、动机与价值观阈值派生 | `extravert`（外向健谈）、`thinking`（理性优先）、`low_inst_trust`（制度信任低）、`price_sensitive`、`high_conformity` |
| **履历标签（`history`）** | 从过往项目 `events.jsonl` 自动沉淀 | `hist:often_surface_comply`、`hist:high_speaker`、`hist:persuader`、`hist:opposed:<proj>` |
| **手工标签（`manual`）** | 用户手动标注并持久化于人物库 `tags.json` | `核心代表`、`重点观察` |

### 6.2 四种邀请方式（可混用）

1. **点名（`pin`）**：直接指定 `persona_id` 列表。
2. **条件筛选（`filter`）**：按标签组合筛选并指定数量（如 `region in [川渝, 广东] AND price_sensitive`，取 5 人）。
3. **推荐补位（`recommend`）**：在已选人员基础上，围绕议题关键词与多样性目标自动补齐缺失视角，并为每人输出**推荐理由**。
4. **按人群比例抽样（`frame_sample`）**：沿用既有 `population_frame` 分层抽样与代表性权重，用于需要估计群体分布的场次。

### 6.3 名单构成体检（5 项提醒）

生成或修改 `roster.json` 时自动执行体检并展示提醒（不强制阻断，但写入清单与报告）：

- **弱势受影响方缺席**：与议题相关且 `power < 0.35` 的群体无人入选；
- **健谈者扎堆**：高 `speak_propensity` 人物占比过高（如 > 70%），容易被话多者主导；
- **立场一边倒**：初始倾向集中于单一方向；
- **模型家族单一**：超过 70% 的受邀者由同一个模型扮演；
- **样本代表性声明**：明确标注本场名单来源是 `targeted_invite`（定向邀请，仅代表受邀者本人反应）还是 `frame_sample`（按比例抽样，可做加权汇总），两者不得混为一谈。

### 6.4 议题相关度

- 默认采用**离线关键词匹配**（对比议题关键词与人物 `stakes` / `constraints` / `occupation` / `consumption.categories`），0 次模型调用；
- 可选开启模型打分（每人 1 次调用并缓存于项目目录），用于复杂语义匹配。

---

## 7. 三层结果与统一事件时间线

### 7.1 三层结果

每次场次与项目收尾同时产出三层结果及其偏差：

- **公开层（`public_outcome`）**：会议纪要、公开表决/共识分布、采纳的修订条款、主要公开论点（附原文 `event_id` 证据）。
- **内心层（`private_outcome`）**：每人从开场到散场的真实态度迁移矩阵、`private_note` 演变轨迹、**表面服从率**（公开 ≠ 私下）。
- **行动层（`action_outcome`）**：散会后的实际行动选择、会后对外转述与传播归因（`causal_graph.jsonl`）、**知行背离率**（心里认同但观望/规避）。

### 7.2 统一事件结构（`events.jsonl`）

所有环节与人为干预按全局递增 `seq` 追加写入同一条 `events.jsonl`：

```json
{
  "event_id": "ev_000042",
  "seq": 42,
  "project_id": "proj_demo",
  "branch_id": "main",
  "session_id": "s_02_hearing",
  "stage_type": "discussion",
  "round": 2,
  "proposal_version": "v1",
  "actor_id": "p_7c20de",
  "actor_role": "stakeholder",
  "model_member": "kimi",
  "model_id": "kimi-k2.5",
  "persona_version": 1,
  "persona_hash": "3f9a1c0b7d2e4a58",
  "source": "model",
  "event_type": "speech",
  "visibility": "public",
  "reply_to": "ev_000038",
  "addressed_to": "p_0a31f7",
  "public_payload": {
    "speech_act": "propose_condition",
    "speech": "恶劣天气免罚我同意，但赔付必须平台和站点按比例分摊。",
    "public_attitude": {"stance": "conditional", "condition": "平台分摊赔付"}
  },
  "private_payload": {
    "private_attitude": {"stance": "oppose"},
    "private_note": "如果全压给站点，下季度现金流就断了。",
    "emotion_tension": 0.72,
    "surface_compliance": true
  },
  "created_at": "2026-12-09T08:00:00Z"
}
```

**强隔离约束**：组装任何人物或 AI 主持人的上下文时，代码层只允许读取 `visibility` 命中的 `public_payload`，绝不序列化 `private_payload`。

---

## 8. 通用性验收样例与分步实施

### 两套跨场景验收样例

1. **政策听证会（赞成度 + 方案修订 + 主持人 + 会后扩散）**：全员独立表态 → 邀请各方代表同场讨论 → 第 2 轮末注入修订条款 `v1`（分叉对比原版 `v0`）→ 纪要回传并扩散。
2. **品牌新品共创（多选一 + 分组讨论 + 各自决定）**：按消费标签邀请目标客群 → 3 个产品概念多选一独立表态 → 两个平行焦点小组讨论 → 各自做出购买/放弃选择。

### 分步小 PR 实施计划

1. **PR 1（本文档）**：锁定六要素、八环节、场次干预/分叉、标签邀请与统一事件时间线契约。
2. **PR 2**：解耦写死的态度枚举与场景类型（`attitude_spec` 与通用场景模板，向后兼容旧数据）。
3. **PR 3**：实现四类标签派生、四种邀请方式与名单体检（纯离线，在现有 50 人库直接验证）。
4. **PR 4**：实现项目工作区、同轮顺序发言、发言动作、方案版本链、可配置主持人、干预/分叉与统一 `events.jsonl`。
5. **PR 5**：本地 Web 界面（`mirosim serve`），先做全链路只读观测（总览、会议实况公开/私下对照、传播归因图、个人轨迹），再叠加建场次/邀请/干预/分叉操作。
