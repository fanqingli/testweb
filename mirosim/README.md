# MiroSim 平行推演系统 · 可执行设计

> 本目录全部内容为系统设计与样例。样例中的人物、品牌、政策均为虚构的合成数据，不代表任何真实个人、机构或真实意见（`SIMULATION_NOTICE_v1`）。

## 这是什么

在《MiroSim 平行推演系统 · 详细设计 v3.0》的基础上，把「用可复用的虚拟人物预评估政策、营销与品牌方案」这件事细化到可以开工的程度：
设计文档、数据契约、配置、提示词模板、样例数据，以及两个可以直接运行的工具。

一句话：**给定一件还没发生的事的几个候选版本，让同一批有长期档案的虚拟人在互不相通的平行世界里各经历一个版本，比较他们的理解、态度、打算和说法有什么不同，以及这些不同出现在哪类人身上。**

## 项目模板与内部审计

Web 新建项目时可选模板，在“审计报告”页查看或下载当前分支的 Markdown。也可从本目录运行：

```bash
python -m mirosim.cli project init --dir runs/brand --id brand --title 新品共创 --template brand --personas examples/personas
python -m mirosim.cli project invite --dir runs/brand --personas examples/personas --target-n 3
python -m mirosim.cli project run-session --dir runs/brand --stage-type panel --backend mock
python -m mirosim.cli project report --dir runs/brand --branch main --out runs/brand/audit.md
```

`policy` 政策听证（立场）、`brand` 新品共创（概念选择）、`crisis` 危机舆情（信任量表）只在建项时复制默认值，`suggested_stages` 不会自动执行。可用 `--proposal`、`--resolution`、`--attitude-spec`、`--actions` 覆盖，替换概念时需同步调整方案和选项。未选模板保持原有行为。

总览、分支比较和审计都按各分支当前方案版本、实际作答人去重汇总，含独立摸底和传播。未对新版作答者不沿用旧版回答。末次有效态度记录的行动缺失或越界时，保留态度、排除该人行动并单列异常条数；历史录制中已被替换为合法默认值的行动无法事后识别。公开层包含全场发言和分组讨论中的当众发言，不导出内心独白或私聊原话。表决平票时不判胜者，另列并列选项。知行背离沿用“支持却观望、规避或退出”；品牌、危机模板另有预设，其他自定义选项可在 `project.yaml` 写 `say_do_rule`（`attitudes` 列表或 `attitude_min` 数值，加 `gap_actions` 列表），未设时显示“未设判断口径”而不是 0。历史原话、冲突和决定仍按原版本列出，不把当前汇总当作正式表决。名单体检是当前项目级信息，不是历史快照。报告仅供内部分析。

## 网页议事厅

```bash
python -m mirosim.cli serve --dir trials --personas examples/personas
```

- **议事厅：**同场讨论按半圆席位入座，外圈是当众表态，圆心是内心态度；摸底、刷到广告和传播标明“各自单独作答”。下方“议事记录”按人物 × 轮次排开，点一格查看当时的发言、内心和表态。
- **议事实录 / 审计报告：**按时间顺序看全部原话；报告直接在页面里打开，也能下载。
- `--dir` 下最多三层的项目和运行目录都会列出，`trials` 里按广告版本分开的试跑也能打开。
- “改口”只指同一人在同一条线上前后两次表态不同，不说明原因；平行版本之间不比较。人数只描述这次推演，不代表现实比例。
- 页面只读取已有记录，不调用模型。人物姓名和处境来自名单或 `--personas`，都没有时只显示编号。

## 相对 v3.0 做了什么

| | v3.0 | 本设计 |
|---|---|---|
| 推演形态 | 会议研讨 | 群体反应、研讨、传播三种模式，共用人物库与分析底座 |
| MBTI | 人物卡上的一个字符串 | 四字母 + 四条连续轴 + 五项补充特质；发言概率、字数、转述、立场变动上限由代码执行 |
| 人物成长 | 每场后自动更新 | 人物版本不可变、记忆只追加、平行世界分支；只有现实中发生了的版本才写入人物的人生 |
| 人群 | 相关方代表 | 另加人群框架：分群、占比、抽样、代表性权重 |
| 对照 | 单变量敏感性 | 现状、安慰剂、负对照；安慰剂差异作为噪声底 |
| 可复现 | 重放一致率 ≥ 90% | 拆成回放（逐字节一致）与重跑稳定性（报告区间） |
| 场景 | 政策 | 政策、营销、品牌三个场景包 |
| 结论强度 | 不随校准状态变 | 四级效度阶梯，等级决定报告能下什么结论 |

v3.0 的运行清单、分析台账、命题级共识、影响权重、证据回指、模型档位、行业树与岗位族、合规要求均保留沿用。详见 `docs/00-thinking-and-decisions.md` §3。

## 同一项目的跨场次回忆

摸底、讨论、分组、私聊和传播开场时，每人只收到自己在当前分支最近三场的有效记录。每场保留末次内心态度、行动意向和想法，以及本人最近一次非空发言和所提条件（文本各取前 160 字）。旧版方案的回答标注原版本，可以改口；发言摘录供核对承诺，不自动认定已承诺或已履行。

回忆不进入主持人或其他人的提示词，不写入人物卡，不增加模型调用次数，但会增加输入长度。Web 个人轨迹可点“场前回忆”回查来源；这表示模型收到过该记录，不代表它影响了回答。录制含本人私密信息，仅供内部使用。

旧数据可能将无效行动替换成首个选项。对没有回忆来源字段的历史记录，回忆会略去无法区分真假的首项意向，仍保留当时态度和想法。

## 日常刷到广告时的反应

`panel` 请人物评价方案，会让人比平时警觉。想看谁会误会广告，改用 `encounter`：

```bash
python -m mirosim.cli project run-session --dir runs/brand --stage-type encounter --backend mock
```

- 当前方案正文要写成广告本身的内容，人物会原样看到。提示词不出现项目主题和背景，也不说这是评审。
- 每人一次调用，记录当时在做什么、闪过的念头、反应（划走、点开看、去问、直接办）和“以为自己会得到什么、要付出什么”。提问不提示限速、涨价这类具体条件。
- 没有态度，不计入三层结果，也不带入后续场次的回忆和结项履历。报告按场次列出反应人数和每人的理解，是否误会要对照实情人工判断。
- 人物不会想起之前的场次和结项履历，因为那些记录会提到方案评审和模拟项目。已发布的公开消息仍会看到。

## 让人物记住日常事实

人物卡没写现用套餐、常买的牌子时，模型会每场现编，同一个人前后说法不一。把这些事实写进人物卡，以后每场都会带上：

```yaml
personas:
  p_xxxxxx:
    name: 某某          # 须与人物库一致，防止写错人
    facts:
      手机套餐: "每月 59 元，30GB 流量，够用。要换得先问家里人。"
```

```bash
python -m mirosim.cli daily-facts --personas runs/lib --facts facts.yaml          # 只核对，不写入
python -m mirosim.cli daily-facts --personas runs/lib --facts facts.yaml --write  # 确认后写入
```

- 写入时人物卡版本加一；同主题的旧事实被替换，其他主题保留。没写日常事实的人物，提示词不变。
- 写入前的整个人物库留底在 `runs/lib/versions/<日期>-<序号>/`。写入后提示词会变，回放写入前的录制须用 `--personas` 指向留底。

## 换发言顺序，结论还成立吗？

沿用上面的品牌项目。A 取 `--branch`（默认 main）当前方案；B 传入完整正文，建议只改一个条件，如退货条款。先加 `--dry-run` 查看配对名单、顺序和调用量：

```bash
python -m mirosim.cli project stability --dir runs/brand --out runs/brand-check \
  --variant '同价新品：A 轻便装、B 家庭装、C 环保补充装。请选择偏好的概念或均不选。均支持七天无理由退货。' \
  --orders 3 --dry-run
```

去掉 `--dry-run` 后默认只跑 Mock，不可解读占位答案。每个顺序跑三组：A 原案、B 修订案、C 原案重跑（提示词与 A 相同，只换调用种子），从同一份历史开始，使用当前名单及加人/离场干预、同一人物卡、回忆、模型分配、种子和固定主持词。各组均重提方案，A、B 只有正文不同。每场一轮，按指定顺序邀请每位有发言权者发言（可沉默，不按倾向抽签或点名），旁听者最后更新。顺序为名单原序、中间轮移、末次逆序，最多取有发言权的人数。实验不改原项目。请勿同时编辑源项目和人物库。

- `stability.json` 中 `pairs` 按顺序逐人列出 A/B/C 三层选择。用序号、组别和 `event_id` 到如 `1_B.jsonl` 回查。`personas` 记录每人的人物卡版本和内容哈希，`models` 记录实际模型。输出目录含私密取值、事件和录制，仅限内部使用。
- `findings` 按整体、模型成员和个人列出差值 **B − A**：枚举为选择该项的人数差，数值量表为均值差。公开层仅看有发言权者。某一侧沉默、回答无效或行动缺失，对应层的该组差值为空，不补零。
- C − A 是同一方案重跑出现的波动。同一人群、同一层所有选项中，C − A 绝对值的最大值记为 `noise_floor`。B − A 须超过它才算差异：已观察到的配对中既有超过 `noise_floor` 的正差也有负差，为 `reversal`；至少三种顺序且 B、C 均无缺失时，全部大于 `noise_floor` 为 `stable_up`，全部小于其负值为 `stable_down`，全为 0 为 `flat`，全部不超过 `noise_floor` 为 `within_noise`，其余为 `insufficient`。按每个回答 30% 随机重答、两案相同的离线模拟，15 人整体误报稳定差异的比例低于 5%；个人层只有一人，更容易误报。总数不变不代表无人改口。`opposite_model_groups` 只提示不同模型组方向相反，不区分人物构成与模型影响。

真实后端须显式加 `--backend openai --max-calls N`，N 至少为 `3 × 实际顺序数 × 有效参会人数`，串行且不重试。人物库有模型分配文件则必须覆盖有效参会人，否则使用单模型 `tier-economy`。中断后保留部分录制，重跑须另选新目录并重新计费。模型服务不一定支持固定种子，结果只是本次顺序敏感性检查，不是因果证明或现实预测。

### 换模型重答

平时每人固定用一个模型，分不清差异来自人物还是模型。`model-swap` 让同一批人物用每个模型各独立摸底几次，回答同一方案：

```bash
python -m mirosim.cli project model-swap --dir runs/hearing --out runs/hearing-swap \
  --members ds_flash,kimi,minimax --repeats 2 --dry-run
```

- 调用量为 `人数 × 模型数 × 重复次数`。`--participants` 可只选少数人物；省略 `--members` 时取参会人现有分配中的全部模型。
- 只用人物卡、议题、当前方案和公开消息，不带旧回答和继承记忆：它们由原模型生成，会把各模型带向同一选择。因此结果不代表带着讨论经历时的反应。
- `findings` 按内心态度、行动意向分别给出：`noise` 是同一人同一模型重答的平均差异（选项不同记 1，数值取差）；`model.distance` 是同一人换模型的平均差异，`person.distance` 是同一模型换人的平均差异；`excess` 为扣除 `noise` 后的差异。
- `verdict` 用置换检验判断差异是否超出随机波动：p ≤ 0.05 为 `detected`，否则为 `not_detected`，无法比较为 `insufficient`。`not_detected` 不等于没有差异，人少时较小的差异查不出来。两层共四项检验，未做多重比较校正。
- 无效回答不补，按模型计入 `missing`。原始回答在 `answers` 和 `1_kimi.jsonl` 等文件，含私密内容，仅限内部使用。
- 真实后端须加 `--backend openai --max-calls N`，串行且不重试。中断后用相同参数和目录重跑，已完成的调用不重复计费。

## 参与意愿与模型停用

一个人物由人物卡和固定模型共同构成，模型带来的差异是这个人的一部分。新建项目的 `project.yaml` 默认含 `participation: true`；旧项目没有这一项，提示词和行为不变。

- 摸底、讨论、分组和私聊时，人物多答一项私下的 `participation`：`speak` 主动说、`if_asked` 被问再说、`listen` 只听、`leave` 离开。不增加调用次数，漏答记为空、不影响发言概率。传播和换顺序实验不问这一项。
- 下一轮发言概率 = 性格与话语权算出的概率 + `config/participation.yaml` 中的加减值，再抽签。数值是设计假设，不按模型区分。主持人点名仍必定发言。
- 选择离开的人，从下一轮起不再参加本分支的任何场次；用 `add_participant` 干预可重新邀请，之前的意愿随之作废。
- `assign-models` 只给新人物分配模型，已有分配不改。模型移出 `persona_pool` 后，用它的人物档案保留、暂停受邀（名单中列入 `paused`），`--pool` 真实运行遇到这些人会在调用前报错，不换用其他模型。补人时他们不占名额。自定义模型配置请给 `invite` 和 `serve` 传 `--models`。

## AI 主持人控场

`--moderator-mode ai_moderator` 时，主持人每轮按本场公开发言控场，看不到任何人的私下态度和参与意愿。不增加调用次数：

- **用较强的模型：** 真实运行时，主持人默认用 `config/model_tiers.yaml` 的 `moderator_tier`（目前是 `deepseek-v4-pro`，随机性低于参会者），不再借用参会者的模型；没配置就报错。可用 `--moderator-tier` 临时更换。旧场次续开或回放时保持原主持人。
- **职业设定：** `prompts/moderator_system.md` 写明主持人的性格、中立、专业能力和底线。这只能减少倾向，不能保证消除。报告的“主持人控场”列出每人被点名和发言的次数、最后公开立场和主持词原文，供人工核对。
- **广泛收集：** 每轮最多点 3 人。还有人没发过言时，至少请其中 2 人（不足 2 人则全请）；主持人漏点时由程序补上，并写进主持词。
- **鼓励发言：** 主持人给每人一个具体、好回答的问题，说明只说一句或没想好都可以。被点名者仍可保留意见。
- **避免对抗循环：** 最近两轮内，同两人互相反驳或施压共 3 次以上，本轮请双方先听，由其他人说，下一轮恢复；人工点名不受此限。双方仍会记录内心变化。只有模型标明回应对象的发言才能识别。
- **不编造、听反对：** 提示主持人只引用职业和本人公开说过的话，不替人编经历；每轮都会请不同意的人说理由。前一条靠提示词约束，仍可能失效，重要场次请核对主持词。
- **接住反对：** 有人当众反对（`oppose`）后，下一轮主持词会附上他的原话，问什么情况下会改变看法，也说明可以继续反对。这段由程序写入，不靠模型转述。原话超过 150 字时，主持人只报句子编号（最多 3 句），程序照摘原句；没报或报错时取首尾两句。每人只追问一次；一轮放不下的留到下一轮。
- **场上气氛与本人立场：** 参会者看到的是人数，例如“在场 6 人，3 人当众表过态：有条件支持 2 人，反对 1 人”，不再说“多数人”。每人还能看到自己上次当众的立场，改变看法时须说明原因。这两项对所有主持方式生效；旧录制仍按原提示词回放。
- **方案方答疑：** `--answerer <persona_id>` 指定一名参会人代表方案方（固定主持词也可用，仅限同场讨论）。他每轮最后发言，收到其他人提出的问题；方案没写的应答“尚未确定”。答疑发言不计入公开立场，全程答疑的人不占表决和共识名额；也不能当场改方案，私下态度照常记录。续开后续轮次时自动沿用。

实际点名和暂停的人记在主持事件的 `call_on`、`resting` 中。人数和次数是设计假设。旧录制回放沿用原提示词。固定主持词（默认）不含以上规则。

## 角色分工

发起者、代表、传话人和沉默者都从实际行为得出，不贴永久标签，也不看模型。同一人可有多种角色，换一场可能不同。

- **选代表：** 先跑分组讨论，再开代表会。只读各组的公开表态和参与意愿，不读内心态度：从选了 `speak` 或 `if_asked` 的人里，优先选立场与组内公开多数一致的人（数值量表取最接近中位数的人），再比意愿和发言次数。没人愿意就记为无人代表，不指派；各组都没人愿意则不开会。提示词会说明谁代表哪一组，首轮每位代表都会被请发言。续开后续轮次时沿用原代表。

```bash
python -m mirosim.cli project run-session --dir runs/hearing --stage-type breakout --session-id b1 --groups 3
python -m mirosim.cli project run-session --dir runs/hearing --representatives-of b1 --session-id reps --dry-run
```

- **传话人：** 传播时人物选择转发后，再按性格里的 `share_propensity` 抽签，抽中才发出（`passed_on`）。只对 `participation: true` 的项目生效，因此同样步数下传播会比旧项目慢。
- **审计报告** 新增“角色分工”、“台上和台下”和“谁可能带动了沉默者”。最后一项只看先后顺序，不是因果；私下态度只汇总，场内只有 1 名沉默者时不单列。
- **去掉某人会怎样：** `stability --without` 从同一份历史出发，比较 A 原名单、B 此人离场、C 原名单重跑，只统计其他人，判定方法与换发言顺序相同。每组只有一轮，调用量为 `顺序数 × (3 × 人数 − 1)`。`past_speeches` 大于 0 表示此人在历史中已发过言，其他人的回忆可能已受影响；要看“从未参加”的情形，请先用 `project fork` 从此人发言前分叉，再用 `--branch` 指定该分支。

```bash
python -m mirosim.cli project stability --dir runs/hearing --without p_xxxxxx --out runs/hearing-without --dry-run
```

## 行业专家与考试

`experts/advertising/` 是第一个行业：3 位虚构的广告专家、40 条带出处的资料、两套各 10 道有公开结论的考题。

```bash
python -m mirosim.cli expert-exam --estimate          # 只报调用次数
python -m mirosim.cli expert-exam --out runs/ad-exam  # 离线演练，答案是随机数
```

- **资料与人物分开**：`knowledge.yaml` 只收真实资料，官方文件摘录原文，新闻和英国裁决只写摘要并留链接。人物经历是虚构的，场上说过的话不会写回资料库。
- **各读各的**：`readers.yaml` 定每位专家读哪些主题，检索先从问题里认出在争什么（比较、限制条件、证据、冒犯等），只给对应主题的资料，最多 6 条；没有对得上的就不给，也不再重复作答。认题靠 `cues` 里的词，没有调用模型，换一种说法可能认错。
- **适用与不适用**：法规和指引都写了 `when` 与 `unless`，随原文一起给专家。这是编者的概括，不是原文，也不是法律意见。
- **两套考题**：默认用 `exam_2.yaml`。`exam.yaml` 是首轮旧题，检索是看过那次结果后改的，只用来查有没有改坏（`--exam exam`），不再当成绩。考题文件名须以 `exam` 开头，结果按考题分目录存放。
- **防止泄题**：考题案例的网址不能出现在资料库里；每题只给答题日期之前的资料；答案不进提示词。
- **怎么评分**：同一人同一题有无资料各答一遍，配对看变对还是变错。新题里有问题、没问题各 5 题，全答“有问题”只能判对 5 题。有无资料的题数可能不同，要看配对结果，不能直接比总分。
- **能说明什么**：新题的答案全部来自监管或裁决机构，其中 9 题是英国裁决，不能说明专家熟悉国内执法。创意好坏没有公开结论，不考。题少，只能看方向。
- **真实调用**：加 `--backend openai --max-calls 次数`，每位专家用 `model_assignment.json` 里的固定模型。不重试，格式不合格记为无效。

专家也能参加项目的同场讨论：

```bash
python -m mirosim.cli project init --dir runs/ad --id ad --title 新套餐宣传 --personas examples/personas \
    --proposal "主打不限流量" --experts experts/advertising --experts-region cn
```

之后的 `run-session`（同场讨论，且不用 `--participants` 或 `--representatives-of` 点名）会自动请上三位专家。加 `--pool` 时他们用各自固定的模型；能发言，不表决。程序按最近的公开发言判断在争什么，取对应资料；引用的出处会显示给在场的人，也写进审计报告。报告另按人物和模型列出发言次数、主动发言意愿、提出的条件和引用。

`--role-material 角色=内容` 可以只给某类角色看材料，角色可重复指定。例如把套餐实情只给专家（`--role-material "expert=用满 100GB 后降到 1Mbps"`），普通人物只看广告，才能看出谁会被误导；`--background` 仍是所有人都看得到的。材料用于同场、分组、私下沟通和摸底，传播环节不用。专家在会上说出来的内容，在场的人就都听到了。

发言不限字数，说多说少按人物自己的习惯，报告列出每人平均字数。模型的输出上限为 8000 token（参会人物）；回答写到上限断掉时，只要发言已写完就保留并标明，缺失的内容不猜。

加新行业时照样建一个目录，用 `--domain` 指定。

## 数据来源与人物卡版本

每条回答记录 `model_id`、`persona_version` 和 `persona_hash`（人物卡内容哈希前 16 位）。总览、审计报告的“数据来源”分别统计人物回答和 AI 主持人中 Mock、真实模型和未标明来源的条数；三类混在一起，或同一人物前后用了不同版本的人物卡时，会醒目提示。旧记录没有这些字段，列为“未标明来源”，不推定。

## 人物结项、继承和补库

项目没有固定的最后一场，用 `archive` 显式标记结项点，自动归纳指定分支的履历和模拟记忆。从本目录执行，`runs/old` 是已有推演结果的项目：

```bash
python -m mirosim.cli project archive --dir runs/old --branch main --out archives/old-main
python -m mirosim.cli project init --dir runs/next --id next --title 后续回访 --as-of 2027-01-01 --personas runs/lib
python -m mirosim.cli project inherit --dir runs/next --from-archive archives/old-main
python -m mirosim.cli project invite --dir runs/next --personas runs/lib --require hist:active_debater
python -m mirosim.cli project fill --dir runs/next --personas runs/lib --frame examples/frame.delivery_policy.yaml --limit 3
```

- 每个归档使用新目录，含冻结的 `MemoryStore` 子世界、履历摘要和 `tags.json`，不改人物卡、手工标签或基准世界。分支只继承分叉点前的祖先事件；按 `persona_id` 关联，请复用同一人物库。归档含模拟私下状态，仅限内部保存。
- 继承是显式复制，只能在新项目首次邀请或运行前做一次，不能倒灌未来经历。CLI 和 Web 邀请自动加载履历（如 `hist:joined:old`）；仅讨论类回合统计发言行为。每人提示仅加入本人最近三段模拟经历，不复制私下独白，不发给主持人。Mock 试验请与正式项目分开。
- `fill` 只认人群框架的结构化分群条件，不把标签推荐或点名的缺额当抽样配额。默认只估算，不改名单。真实生成需再加 `--apply --tier tier-ds-flash --max-calls 6`（本例上限三人，每人预留一次重试）。按分群分批补齐，调用串行、相同批次复用录制，改变种子可重新尝试失败者。请勿并发写同一人物库。
- 只入库质检合格且不重名的新卡，已有模型池分配则补齐新成员。仅显式添加 `--refresh` 且框架缺口归零时才按框架**替换**邀请名单（不保留点名与手工筛选）。否则按原条件另行邀请。检查 `remaining` 与 `failures` 判断缺额是否补齐。

## 目录

```text
mirosim/
├── docs/        设计文档，从 00 读起
│   ├── 00-thinking-and-decisions.md             思路梳理、对 v3.0 的判断、八个关键决策、依据
│   ├── 01-architecture-and-modes.md             分层、核心对象、运行矩阵、三种模式、漏斗、技术选型
│   ├── 02-persona-and-archive.md                人物构成、MBTI 的用法、建库与质检、长期档案与平行世界
│   ├── 03-engines-and-realism.md                调用流程、确定性随机、曝光、传播、十二种失真、对照、可复现
│   ├── 04-scenario-packs.md                     政策、营销、品牌：刺激物、量表、行为、报告结构
│   ├── 05-analysis-evaluation-calibration.md    汇总、配对比较、编码、效度阶梯、校准
│   ├── 06-data-model-and-interfaces.md          表结构、目录、命令行、模型网关、接口、成本
│   ├── 07-implementation-plan.md                分期、验收、风险、合规、第一步
│   └── 08-project-sessions-and-invitations.md   通用项目编排、灵活场次与分叉、人员标签邀请、统一事件时间线
├── schemas/     七份 JSON Schema：人物、记忆、人群框架、刺激物、实验、反应、运行清单
├── config/      MBTI 行为映射表、量表、渠道、模型档位
├── prompts/     七份提示词模板：人物系统提示词、群体反应、研讨发言、人物生成、品质探针、主题编码、记忆提交
├── examples/    三张人物卡、两个人群框架、三个刺激物、三个实验配置、样例反应与记忆
├── experts/     行业专家：资料库、考题、人物卡与阅读范围
├── tools/       validate_examples.py（校验）、derive_behavior.py（行为参数的命令行入口）
├── src/mirosim/ 群体反应模式的骨架代码（见下）
└── tests/
```

## 马上可以运行的部分

```bash
cd mirosim
python -m venv .venv && . .venv/bin/activate
pip install "jsonschema>=4" pyyaml

python tools/validate_examples.py
# 通过：3 张人物卡、3 个刺激物、2 个人群框架、3 个实验配置、样例反应与记忆

python tools/derive_behavior.py examples/personas/p_0a31f7.json --power-gap 0.8
# 输出该人物的硬控制参数与写入提示词的行为描述
```

`validate_examples.py` 除 schema 校验外，还检查 schema 表达不了的约束：MBTI 类型与轴分值是否一致、渠道是否已定义、安慰剂内容是否与原版本逐字相同、量表项是否属于对应场景包、分群占比是否合计为 1、调用量是否超出预算。实施时把它接进 CI。

## 可运行的骨架（群体反应模式）

`src/mirosim/` 下是第一步代码，只为打通流程：确定性随机、按人群框架取人与加权、公共随机数曝光、调用的录制与回放、反应校验与一次重试、调用预算、配对比较。**缺省后端是 `mock`，它按种子给出格式合法的随机答案，输出不是模拟结果。** 真实模型走 OpenAI 兼容接口（见下），代码已有，但还没有用任何真实模型联调过。

```bash
pip install -e ".[dev]"
pytest

python -m mirosim.cli run-panel --experiment examples/experiment.policy.yaml \
    --personas examples/personas --out runs/demo
python -m mirosim.cli run-panel --experiment examples/experiment.policy.yaml \
    --personas examples/personas --out runs/demo --replay     # 不发调用，产物逐字节相同
python -m mirosim.cli contrast --run runs/demo \
    --experiment examples/experiment.policy.yaml --measure pol_fair
```

**取人与加权。** 运行时按实验配置里的人群框架，从 `--personas` 目录里给每个分群取 `n` 人（同一批人用于所有版本与重复），写出 `sample.jsonl`；`contrast` 同时给出加权与不加权两个数。目录里人数不够时不补人，只在 `summary.json` 的 `sample` 里报告缺口（`shortfall`）和抽到了人的分群占比之和（`covered_share`）。`covered_share` 小于 1 时，加权数字只代表这一部分人群。样例目录只有 3 个人物，所以样例实验的 `covered_share` 远小于 1。

**提示词。** 系统提示词与用户消息由 `prompts/persona_system.md`、`prompts/panel_reaction.md` 里的模板渲染，人物卡里的枚举值按 `config/persona_text.yaml` 换成口语说法。引语超过该人物的字数上限时由代码截断并记 `truncated`；`ask_if` 条件题由代码决定问不问；不合格的输出带着原因重试一次。

**真实模型（OpenAI 兼容接口）。** 在 `config/model_tiers.yaml`（或用 `--models` 指定的自己的副本）里给实验所用档位的 `primary` 填上 `model_id` 与 `base_url`，把密钥放进环境变量，然后加 `--backend openai`：

```bash
export MIROSIM_API_KEY=...      # 密钥只从环境变量读，不进录制，也不要写进任何文件
python -m mirosim.cli run-panel --experiment examples/experiment.policy.yaml \
    --personas examples/personas --out runs/real --backend openai
```

接口按老旧、低价模型来设计：只用 `/chat/completions` 的基本参数，缺省不要求 JSON 模式、不传 `seed`，格式由代码校验与一次重试保证；模型把 JSON 包在代码块里、前后多写了话、或带 `<think>` 推理段，都能读出来。限流、服务端错误和超时会退避重试 3 次；再失败就中断，已完成的调用留在 `recording.jsonl` 里，原样重跑从断点接着做，不重复计费。实验配置里的 `budget`（调用数、输入与输出 token）到线后不再发新调用。缺省一次只发一个调用；`--concurrency 8` 让每一格里的人物并发，`--rpm 300` 限制每分钟发出的调用数，按服务商给的额度来定。并发不改变结果文件：`responses.jsonl` 与串行时逐字节相同，只有 `recording.jsonl` 里的行序不同。

**运行清单。** 每次运行在输出目录里写 `manifest.json`（格式见 `schemas/run_manifest.schema.json`）和 `personas.lock.json`：代码版本、各输入文件与配置的 hash、抽中人物的版本与内容 hash、模型与参数、提示词 hash、每一格（版本 × 重复）的状态、录制的调用数与 hash、token 用量。同一个输出目录只放同一套输入的结果：实验内容、刺激物、人群框架、人物、配置、提示词、模型任何一项变了，续跑和回放都会在发调用、写文件之前拒绝，换一个 `--out` 即可。预算不在其内，因预算中断后可以调高预算接着跑。代码版本只记录、不比对。

骨架里还没有的：失败降级到备用模型、人物工厂（库内人数不足时补人）、分群内的多样性控制、记忆读取、多模型族、数据库（产物是 `runs/` 下的 JSONL）、发言概率与转述等其余硬控制、报告。

## 现状与未做

| 已有 | 未做 |
|---|---|
| 设计文档八份 | 推演引擎、模型网关、分析与报告的代码，除上节的骨架外均未写（`docs/06` §2 列出了模块划分，`docs/07` 给出分期） |
| 数据契约、配置、提示词模板 | 探针题库（`prompts/trait_probe.md` 给出了格式与样题，54 道题待编写） |
| 样例数据与校验工具 | 具体模型的选定与单价（`config/model_tiers.yaml` 中留空，第 0 期实测后填写） |
| 行为参数的参考实现 | 与真实数据的任何对照 |

需要特别说明的三点：

1. **没有调用过任何模型。** 样例里的人物反应（`examples/response.sample.json`）是手写的格式示例，不是模型的输出。
2. **MBTI 行为映射表是待检验的设计假设。** `config/mbti_behavior_map.yaml` 中的系数与描述都是初值，第 0 期的首要任务就是检验它们是否起作用（`docs/07` §1）。
3. **系统的预测效度未知。** 所引用的研究以美国受试者为主；在中文语境下模拟结果与现实相差多少，只能靠系统自己的校准环节回答（`docs/05` §6）。在那之前，按设计只允许下定性和排序的结论。
