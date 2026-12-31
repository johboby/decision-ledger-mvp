# 决策追溯与「AI 例外台账」MVP

**在线阅读**：[GitHub](https://github.com/johboby/decision-ledger-mvp) ｜ [Gitee](https://gitee.com/deepcy/decision-ledger-mvp) ｜ [GitCode](https://gitcode.com/a313136031/decision-ledger-mvp)
**在线体验**：[Web 原型（GitHub Pages）](https://johboby.github.io/decision-ledger-mvp/)
**详细文档**：[docs/index.md](docs/index.md)

![GitHub](https://img.shields.io/badge/GitHub-johboby-181717?logo=github) ![Gitee](https://img.shields.io/badge/Gitee-deepcy-C71D23?logo=gitee) ![GitCode](https://img.shields.io/badge/GitCode-a313136031-0096FF) ![License](https://img.shields.io/badge/License-MIT-green)


> 企业上 Agent 第一动作是 RAG，但 RAG 答不了「这条规则现在还算数吗、和另一条冲突时谁优先、这个例外是怎么来的」。
> 本原型不做通用记忆，只做**决策级台账**：规则版本化 + 例外申请流 + 可回放决策卡。

首个场景：**退款额度超限例外**（一条高频规则，过去半年回填），可复制到账期 / 准入 / 报销超限。

---

## 一、启动

零依赖，Python 3.9+ 即可，无需 pip install、无需外部 CDN。

```bash
cd decision-ledger
./start.sh            # 默认 8765 端口
# 或
python3 app.py --port 8765
# 重置为初始演示数据
python3 app.py --reset
```

浏览器打开 `http://127.0.0.1:8765`。

---

## 二、五分钟演示路径

| 步骤 | 页面 | 看什么 |
|---|---|---|
| 1 | 总览与最小验证 | **10/10 争议自动给出一致依据回放，需人工补写 0 例**；26 张决策卡哈希链完整；不成立条件体检（2 条无根回填缺口被自动检出并隔离） |
| 2 | 规则台账 | REFUND-LIMIT 的 V1/V2/V3 时间线：生效/废止窗口、额度收紧、优先级 10 vs VIP 通道 20、审批级别由一级升二级；4 份书面来源及内容哈希 |
| 3 | 例外申请流 | 新建一条申请 → AI 自动挂接当时有效规则版本、冲突结论、来源条款，但**没有批准人就不生成决策卡**；在待批准队列指定批准人与依据 → 生成决策卡并接入哈希链 |
| 4 | 决策卡回放 | 选任一争议案例：自动组装的依据回放文本、12 项自动校验（哈希、规则当时有效性、来源未变更、批准人、审批级别、冲突优先级重算）、事后是否被推翻 |
| 5 | 审计日志 | 提交/批准/生成卡/推翻全部追加留痕，历史决策卡不覆写 |

建议重点看三个争议样本：

- `REF-2026-0819`：客户要求按旧额度 5000 执行 → 回放显示决策发生在 V2 生效后、V1 已废止。
- `REF-2026-0904`：VIP 通道与标准额度冲突 → 回放显示优先级 20 > 10 的裁决过程。
- `REF-2026-1121`：事后被推翻 → 原卡保留，推翻作为追加事件，回放同时给出原依据与推翻理由。

---

## 三、核心机制

**1. 规则版本化**
`rules` / `rule_versions` / `source_docs` 三张表。每个版本带生效与废止窗口、额度、优先级、审批级别、来源文档 ID 与内容哈希、批准人。废止版本不删除，供历史决策回放。

**2. 例外申请流**
`exceptions` 表。提交申请时 `resolve_policy()` 按决策时刻重算适用版本与冲突结论：
- 取当时有效的全部规则版本作为候选；
- 多条候选时按优先级取胜出者，并记录冲突裁决结论；
- R-REFUND V3 起，审批级别强制提升为二级，**优先级不豁免审批链**；
- AI 建议只写入 `ai_recommend`，明确标注「仅供参考，不构成依据」。

批准接口强制要求 `approver` 与 `note`，缺一即拒绝；AI 单方面无法生成决策卡。

**3. 可回放决策卡**
批准时冻结一份完整快照 `snapshot`，做 SHA-256 得到 `card_hash`，并用 `prev_hash` 串成哈希链。快照含：案例、金额、规则版本与生效窗口、优先级、来源文档与内容哈希、依据条款、冲突裁决、审批级别、AI 建议、批准人/角色/时间/批准依据。

回放引擎 `replay()` 做 12 项自动校验并**自动组装**依据回放文本：
1. 重算卡片哈希（不可篡改）
2. 哈希链连续
3. 规则版本在决策时刻确实有效
4. 版本当前状态（已废止但当时有效 / 仍生效）
5. 书面来源存在
6. 来源内容哈希未变更
7. 依据条款已挂接
8. 批准人已挂接
9. 审批级别明确
10. 争议/推翻结论可追溯
11. 规则适用性重算一致（防事后编造）
12. 冲突优先级结论可复现

任何一项不过 → `needs_manual_explanation = true`，按验证口径即「产品还没成立」。

---

## 四、最小验证口径

> 在某企业挑一条高频规则，把过去半年的例外处理回填进台账，看能否对其中 10 个已发生争议给出一致的依据回放。若回放需要人工补写解释，说明产品还没成立。

内置数据：26 条回填例外（2026-07-01 ~ 2026-12-20）、10 个已发生争议（含 1 例事后被推翻）、4 个规则版本、4 份书面来源、26 张哈希链决策卡。

验证入口：`GET /api/verify/disputes`，或页面上「运行批量回放验证」。当前结果 **10/10 一致，自动回放率 100%，需人工补写 0 例**。

**故意留下的反例**：2 条 `LEGACY-*` 回填缺口，一条无书面来源、一条无批准人，代表「纯口头文化」下的无根记录。它们被标记 `legacy_flag=1` 并**排除在验证之外**，在「不成立条件体检」中显式暴露。单独回放这两张卡会判定「需人工补写」——这正是产品失效边界的可视化。

---

## 五、不成立条件与最大风险

| 条件 | 原型中的处理 |
|---|---|
| 企业不愿把决策数据交出来 | 台账最小数据面只含规则版本 + 批准快照，不含客户文档全文；仍为待商业验证项 |
| 规则本身没有书面来源（纯口头文化） | 无 `source_hash` 的卡片在体检中检出并隔离，无法进入自动回放 |
| 被当作内部审计项目而非 SaaS | 以单条高频规则为交付单元，可复制到多流程，避免按项目定制；需真实客户验证 |

**已知 MVP 边界**：不含企业 SSO/权限体系、不做规则 DSL 编辑器、不接 RAG 或向量库、不接真实退款工单系统、无多租户隔离、时间以固定演示时钟 `2026-12-31 09:00:00` 为基准。

---

## 六、API 一览

```
GET  /api/overview            总览指标 + 验证结论 + 哈希链状态
GET  /api/health              不成立条件体检 + 无根缺口
GET  /api/rules               规则版本时间线 + 书面来源库
GET  /api/exceptions          回填例外（?status=&dispute=&legacy=）
GET  /api/exceptions/<id>     单条例外 + 决策卡
POST /api/exceptions          新建申请（AI 挂接依据快照，不生成卡）
POST /api/exceptions/<id>/decide    批准/驳回（强制批准人+依据）
POST /api/exceptions/<id>/overturn  推翻决策（追加事件，不覆写）
GET  /api/cards               决策卡列表
GET  /api/cards/<id>/replay   单卡回放
GET  /api/verify/disputes     10 个争议批量回放验证
GET  /api/audit               审计事件流
```

数据存储：同目录 `ledger.db`（SQLite）。`--reset` 可随时恢复初始演示数据。

## 相关项目

- [compliance-layer-mvp](https://github.com/johboby/compliance-layer-mvp) — 水印、披露、溯源、政策内嵌的合规能力原型
- [evidence-guard-mvp](https://github.com/johboby/evidence-guard-mvp) — 证据锚定的提交前核险，逐字回溯一手依据
- [handoff-mvp](https://github.com/johboby/handoff-mvp) — 异常时刻的无损转人工编排层

## 联系与交流

- **公众号**：揽月界（企业介绍与产品动态）
- **邮箱**：samhoclub@163.com
- **微信**：cy321one
- **博客**：https://johboby.github.io/lanyuejie-blog/
- **问题反馈**：提交 [Issues](https://github.com/johboby/decision-ledger-mvp/issues)，或通过邮箱/微信联系
