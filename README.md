# 公益联盟季度补助汇算后端

一个仅使用 Python 标准库实现的 HTTP 后端，用于跨机构表单协作、整数表达式试算、来源共享权限、固定/跟随引用解析、批次循环判定、冻结签核与审计溯源。

## 1. 核心语义

### 坐标与表达式

所有单元格以以下坐标定位：

```text
(org_id, form_key, version_id, field, row)
```

- `org_id`：机构；
- `form_key`：该机构自有表单标识；
- `version_id`：一次提交并发布的表单版本；
- `field`：字段/列；
- `row`：行号，从 `1` 开始。

单元格可以登记：

1. 整数常数；
2. 规范表达式 AST。

表达式只支持：

- 整数常数；
- 加法 `add`；
- 减法 `sub`；
- 同一列指定行范围的求和 `sum_range`。

规范 AST 示例：

```json
{
  "kind": "add",
  "terms": [
    {"kind": "integer", "value": 1000},
    {
      "kind": "sum_range",
      "ref_id": "r_001",
      "target": {
        "org_id": "alpha",
        "form_key": "grant_rows",
        "field": "amount",
        "start_row": 1,
        "end_row": 3,
        "mode": "fixed",
        "version_id": "fv_alpha_grant_v1"
      }
    }
  ]
}
```

`sum_range.target` 中：

- `mode="fixed"`：固定到 `version_id`；
- `mode="follow"`：每次实时试算选择 `(org_id, form_key)` 的最新公开版本；
- `field` 可省略，表示继承宿主单元格所在列；
- `start_row <= end_row`，求和包含两端。

也支持安全的小型 DSL 字符串，例如：

```text
100 + SUM(alpha.grant_rows.amount[1:3] @fixed:fv_alpha_grant_v1) - 20
SUM(alpha.grant_rows.amount[1:1] @follow)
```

DSL 由手写递归下降解析器解析，不使用 `eval`。

### 固定与跟随

- **固定引用**：目标版本进入冻结解析模式。该版本发布时，系统已为其中所有跟随引用生成 `version_ref_pins`；后续来源发布新版本或改变跟随目标，都不会移动这个固定闭包。固定版本内部的固定引用继续递归冻结。
- **跟随引用**：每次试算选择来源表单当前最新公开版本，并以实时模式递归解析；目标版本内部的固定引用仍使用其发布时冻结的关系，其内部跟随引用继续选择当前最新版。
- **批次前瞻**：提交或 dry-run 一个新批次时，会构造“若通过即产生”的候选版本。若候选表单中的跟随引用指向该表单自身，解析器返回候选版本而不是旧公开版。
- **整批判定**：一个批次可同时包含多个输入修改和引用/跟随关系修改。发布在一个 SQLite 立即写事务中完成；引擎遍历整个候选版本并联合检测循环、缺坐标和共享可见性。有环或当前共享无效时整批拒绝，不写入新版本，已有发布版继续可读。

### 共享与撤回

共享事件是只增的事件流，支持以下作用域：

- 机构间通配被授权方：`grantee_org="*"` 或具体机构；
- 表单级：`form_key`；
- 版本级：`version_id`；
- 列级：`field`；
- 行范围：`start_row/end_row`。

检查某个具体段时，取覆盖该段的最新共享事件；`allow` 可用，`revoke` 不可用。因此：

- 旧的整版本允许之后，可以用较新的版本/行范围撤回覆盖；
- 撤回后再授权同一范围，可以恢复；
- 表单/列级共享可覆盖未来版本，版本级共享只覆盖指定版本。

每次试算和冻结签核都会沿完整依赖链检查每个具体段的当前共享。任何直接或间接依赖被撤回来源的值都返回 `status="unavailable"`，不会复用上一轮数值。

### 签核、并发与审计

试算成功后返回不透明 `trial_token`，其中绑定：

- 根坐标；
- 当时的全局 `state_revision`；
- 完整结果和依赖图指纹。

冻结签核时，服务在写事务中：

1. 校验 token 未被混用；
2. 校验 `state_revision` 未因批次发布或共享更新而变化；
3. 用当前数据重新递归计算整条链；
4. 比较值与图指纹；
5. 检查全部共享段；
6. 原子写入不可变 `signoffs` 并消费 token。

签核后即使来源撤回，签核钱数和签核时证据仍保留。并发的签核、撤回、批次发布由同一把进程锁和 `BEGIN IMMEDIATE`/状态版本串行化；后发生的业务变化会使旧凭据得到 `409 STATE_CHANGED`，客户端必须重新试算。

审计证据保存完整直接/间接来源图。HTTP 读取按调用者裁剪：

- `X-Actor-Role: admin`：完整链；
- 签核机构审计人：签核金额、直接提供机构及其授权段；未被该机构直接授权的间接底层行坐标、值、含坐标的 `ref_id` 和错误明细均被脱敏；
- 来源机构审计人：可看本机构拥有的节点，其他机构底层段脱敏。

## 2. 运行

要求 Python 3.11+，无第三方依赖。

```bash
# 初始化并写入可复现跨机构链，然后启动 HTTP 服务
python3 app.py --host 127.0.0.1 --port 8000 --db /workspace/data/grant.db --seed

# 等价的模块入口：
# python3 -m grant_settlement.server --host 127.0.0.1 --port 8000 --db /workspace/data/grant.db --seed
# 或使用脚本：./scripts/start_demo.sh
```

健康检查：

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/api
```

另一个终端运行内置端到端场景（要求服务已用 `--seed` 启动）：

```bash
python3 -m grant_settlement.demo --check-url http://127.0.0.1:8000
```

直接运行种子数据并在进程内复现：

```bash
python3 -m grant_settlement.demo --db /tmp/grant-demo.db
```

运行测试：

```bash
python3 -m unittest grant_settlement.tests.test_backend -v
```

编译检查：

```bash
python3 -m compileall -q grant_settlement
```

## 3. 演示数据与预期链

`--seed` 写入四个机构：

| 机构 | 表单 | 版本 | 内容 |
|---|---|---|---|
| `delta` | `upstream` | `fv_delta_upstream_v1` | `amount:1 = 700` |
| `alpha` | `grant_rows` | `fv_alpha_grant_v1` | `amount:1=1000`、`amount:2=2000`、`amount:3=SUM(delta.amount[1:1] fixed delta-v1)=700` |
| `beta` | `match_rows` | `fv_beta_match_v1` | `amount:1=500`、`amount:2=SUM(alpha.amount[1:3] fixed alpha-v1)=3700`、`amount:3=SUM(alpha.amount[1:1] follow)` |
| `gamma` | `quarter_settlement` | `fv_gamma_settle_v1` | `total:1=SUM(beta.amount[1:3] follow)`；`dual_two_orgs:2=beta.amount:1 follow + alpha.amount:1 fixed` |

初始实时试算：

```text
gamma.total = 500 + 3700 + 1000 = 5200
gamma.dual_two_orgs = 500 + 1000 = 1500
```

随后发布 `alpha-v2`，将 `amount:1` 改为 `1200` 并增加一个前瞻自跟随行：

- Beta 的固定行 `amount:2` 仍固定 Alpha v1 闭包：`3700`；
- Beta 的跟随行 `amount:3` 选 Alpha v2：`1200`；
- Gamma `total` 变为 `5400`；
- 发布前 dry-run 候选批次可算出新自跟随行 `amount:4 = 1200 + 2000 = 3200`。

撤回 Alpha v2 `amount:1` 对 Beta 的共享后，Gamma 新试算为 `unavailable/SHARING_INVALID`；已签核的 `5200` 仍可读取。恢复授权后新试算恢复为 `5400`，可重新签核。

## 4. HTTP API

所有写接口和试算接口使用请求头标识调用者：

```http
X-Actor-Org: gamma
X-Actor-Role: auditor
```

角色可为 `member`、`auditor`、`owner`、`admin`。也可在 JSON body 中传 `actor_org` / `actor_role` 作为补充。

### 4.1 目录与健康

```text
GET /healthz
GET /api
GET /api/orgs
POST /api/orgs
GET /api/forms?org_id=alpha
POST /api/forms
GET /api/versions?org_id=alpha&form_key=grant_rows
GET /api/versions/{version_id}
```

创建机构：

```bash
curl -X POST http://127.0.0.1:8000/api/orgs \
  -H 'Content-Type: application/json' \
  -d '{"org_id":"neworg","name":"New Organization"}'
```

### 4.2 提交批次

```text
POST /api/batches
```

请求示例：

```json
{
  "org_id": "alpha",
  "form_key": "grant_rows",
  "base_version_id": "fv_alpha_grant_v1",
  "version_id": "fv_alpha_grant_v2",
  "dry_run": false,
  "changes": [
    {"field": "amount", "row": 1, "expression": 1200},
    {
      "field": "amount",
      "row": 4,
      "expression": {
        "kind": "sum_range",
        "target": {
          "org_id": "alpha",
          "form_key": "grant_rows",
          "field": "amount",
          "start_row": 1,
          "end_row": 2,
          "mode": "follow"
        }
      }
    }
  ]
}
```

- `"dry_run": true`：只构造候选版本并返回计算值、pin 和谱系，不发布；
- 默认：校验通过后原子发布，返回 `201` 和新版本；
- 循环或共享不可用返回 `422`，批次记录为 `rejected`；
- 基础版本已被其他批次更新时返回 `409 BASE_VERSION_CHANGED`。

### 4.3 试算

```text
POST /api/trials
```

```bash
curl -X POST http://127.0.0.1:8000/api/trials \
  -H 'Content-Type: application/json' \
  -H 'X-Actor-Org: gamma' \
  -H 'X-Actor-Role: auditor' \
  -d '{
    "root": {
      "org_id": "gamma",
      "form_key": "quarter_settlement",
      "field": "total",
      "row": 1
    }
  }'
```

可用时响应包含：

```json
{
  "trial_token": "ttok_...",
  "signable": true,
  "state_revision": 8,
  "fingerprint": "sha256:...",
  "result": {
    "status": "available",
    "value": 5200,
    "root_node_id": "cell:fv_gamma_settle_v1:total:1",
    "trace": {"nodes": [], "edges": []},
    "direct_sources": []
  }
}
```

不可用时 HTTP 仍可为 `200`，但：

```json
{
  "result": {
    "status": "unavailable",
    "value": null,
    "error": {"code": "SHARING_INVALID", "details": {"denied_segment_count": 1}}
  },
  "trial_token": null,
  "signable": false
}
```

试算也可携带候选批次做前瞻计算：

```json
{
  "root": {"org_id": "alpha", "form_key": "grant_rows", "field": "amount", "row": 4},
  "candidate": {
    "org_id": "alpha",
    "form_key": "grant_rows",
    "base_version_id": "fv_alpha_grant_v1",
    "changes": [
      {"field": "amount", "row": 1, "expression": 1200}
    ]
  }
}
```

候选表单与根表单相同时，候选版本成为根；候选表单是其他机构时，只作为跟随解析的前瞻覆盖。

读取已保存试算：

```text
GET /api/trials?token=ttok_...
```

### 4.4 来源权限更新

```text
POST /api/source-permissions
POST /api/sharing
PUT  /api/source-permissions
GET  /api/source-permissions?source_org=alpha
```

授权整个版本：

```json
{
  "source_org": "alpha",
  "grantee_org": "beta",
  "version_id": "fv_alpha_grant_v1",
  "action": "grant",
  "reason": "季度汇算共享"
}
```

撤回某版本某列的行范围：

```json
{
  "source_org": "alpha",
  "grantee_org": "beta",
  "version_id": "fv_alpha_grant_v2",
  "field": "amount",
  "start_row": 1,
  "end_row": 1,
  "action": "revoke",
  "reason": "来源收回该行共享"
}
```

也可不指定 `version_id`，使规则作用于表单的所有公开版本。权限更新会递增全局 `state_revision`，使旧试算凭据失效。

### 4.5 冻结签核

```text
POST /api/signoffs
POST /api/freeze-signoff
```

```bash
curl -X POST http://127.0.0.1:8000/api/signoffs \
  -H 'Content-Type: application/json' \
  -H 'X-Actor-Org: gamma' \
  -H 'X-Actor-Role: auditor' \
  -d '{
    "trial_token": "ttok_...",
    "idempotency_key": "gamma-q4-total-2026",
    "signer_name": "Gamma auditor"
  }'
```

成功返回 `201`，包含签核摘要和按调用者裁剪的审计视图。重复使用相同 `idempotency_key` 或已消费 token 会返回既有签核（`replayed: true`）。

若试算后发生批次发布或权限更新：

```http
409 Conflict
{"error":{"code":"STATE_CHANGED","message":"... create a fresh trial ..."}}
```

若重新计算发现共享失效：

```http
422 Unprocessable Entity
{"error":{"code":"SHARING_INVALID", ...}}
```

### 4.6 签核读取与审计

```text
GET /api/signoffs
GET /api/signoffs/{signoff_id}
GET /api/signoffs/{signoff_id}/audit
```

签核列表按 `X-Actor-Org` 过滤；`admin` 可列出全部。审计视图包括：

- 冻结金额、签核机构、时间、状态版本和指纹；
- `direct_sources`：根表达式直接引用的机构、版本、列、行范围和金额；
- `audit_basis.indirect_chain`：间接来源节点；
- `audit_basis.lineage`：完整图结构的脱敏 版本；
- `view=full_admin` 仅对 `X-Actor-Role: admin` 返回服务器保存的完整证据。

## 5. 持久化与并发

SQLite 数据库默认位于 `data/grant.db`，启用 WAL 和外键。主要表：

- `orgs`、`forms`；
- `batches`：提交/dry-run/拒绝记录；
- `form_versions`：已发布版本；
- `cells`：坐标单元格与规范 AST；
- `version_ref_pins`：每个发布版本中跟随引用在发布时解析到的具体版本；
- `sharing_events`：只增共享授权/撤回事件；
- `trial_tokens`：试算凭据；
- `signoffs`：不可变冻结签核与完整证据。

HTTP 服务使用 `ThreadingHTTPServer`。进程内 `Storage.lock` 是可重入锁；写事务使用 `BEGIN IMMEDIATE`，试算使用一致性读事务。跨进程部署时 SQLite 的 `timeout=30` 会等待写锁；如需多进程/多副本，可将 `Storage` 替换为 Postgres 实现而保留 `Engine`/`Service` 语义。

## 6. 代码结构

```text
grant_settlement/
  expressions.py   # AST 规范化、安全 DSL 解析、ref_id、指纹
  storage.py       # SQLite schema、事务、仓储
  engine.py        # 固定/跟随递归、循环检测、共享检查、谱系构建
  audit.py         # 直接/间接来源分类与行级脱敏
  allocation.py    # 用途感知的批次联合最大流求解
  service.py       # 批次、试算、权限、签核工作流和并发校验
  disbursement.py  # 资金批次、拨付申请、银行指令与回执
  reconciliation.py# 支出票据与到账回执核销、降额冲减
  recovery.py      # 追缴单、分次还款、补助冲抵结算
  server.py        # stdlib HTTP 路由与 JSON 错误边界
  demo.py          # 可复现种子链与 HTTP 端到端场景
  disbursement_demo.py / reconciliation_demo.py / recovery_demo.py
  tests/           # unittest 语义和 HTTP 集成测试
```

## 7. 已验证场景

`grant_settlement/tests/test_backend.py` 覆盖：

- DSL/AST 与非法表达式；
- 跨两机构表达式和四层引用链；
- 固定闭包与实时跟随在新版本发布后的分歧；
- 批次前瞻候选版本；
- 环批次拒绝且旧版本可读；
- 行范围撤回后试算不可用、旧签核保留、审计脱敏；
- 签核与共享更新并发的线性化；
- 真实 HTTP 服务上的完整 demo 场景。

运行结果：

```text
Ran 10 tests in ~2s
OK
```

## 8. 拨付服务（专项资金 → 签核补助实拨）

在原有签核记录上增加拨付工作流。金额一律为**整数分**（`amount_cents` / `total_cents`）。
联盟财务以 `X-Actor-Role: admin` 办理全部写操作；普通机构只能读取本机构作为收款方的申请进度。

### 8.1 资金批次

财务登记批次，给出总额和允许拨付的「机构、用途」组合：

```text
POST /api/fund-batches
GET  /api/fund-batches            # 仅财务
GET  /api/fund-batches/{id}       # 仅财务
PUT  /api/fund-batches/{id}       # 调整总额/用途范围，仅财务
```

```json
{
  "batch_id": "fb_q4_alliance",
  "total_cents": 500000,
  "offset_enabled": false,
  "scope": [
    {"org_id": "gamma", "purpose": "q4-settle"},
    {"org_id": "beta", "purpose": "q4-match"}
  ],
  "idempotency_key": "batch-q4-2026"
}
```

`offset_enabled` 可选，默认 `false`：关闭的批次只可付银行款；启用后还可承接 §10 的补助冲抵。
运行时可用 `POST /api/fund-batches/{id}/offset-eligibility`（body `{"enabled": true}`）切换。

批次视图含：

- `offset_enabled`：是否允许冲抵出资（旧库启动时自动补列，默认关闭）；
- `bank_unresolved_cents`：已送银行、尚无明确回执的金额；
- `net_paid_cents`：到账金额减去已核实退回金额；
- `offset_cents`：已确认补助冲抵在本批次的永久消耗；
- `balance_cents = total_cents - bank_unresolved_cents - net_paid_cents - offset_cents`；
- `pending_reserved_cents` 与 `available_after_pending_cents`。

调整规则：若新总额低于 `bank_unresolved_cents + net_paid_cents + offset_cents`，返回
`409 BATCH_TOTAL_BELOW_COMMITMENTS`；若把新总额/用途范围代入后，**任一待送申请**
（包括当前由其他批次出资的）不再能与其他待送申请同时付足，返回
`409 ADJUSTMENT_BREAKS_PENDING_REQUESTS`。成功调整会整体重解待送分配的批次归属，
重解供给同样扣除已冲抵金额。
已送明细固定在其原批次，不因后续用途变化而移动；只有仍可重排的待送部分受影响。

### 8.2 受理拨款申请

```text
POST /api/disbursements            # 或 /api/payouts
POST /api/disbursements/{id}/cancel
POST /api/disbursements/{id}/arrange
GET  /api/disbursements?status=    # 财务看全部；机构只看本机构收款
GET  /api/disbursements/{id}
```

```json
{
  "signoff_id": "so_...",
  "purpose": "q4-settle",
  "amount_cents": 100000,
  "idempotency_key": "payout-001"
}
```

- 收款机构自动取签核机构（`signoff.signer_org`），金额必须为正整数分；
- 同一签核单可分次申请，**待送 + 银行未决 + 实付净额**合计不得超过签核金额，
  超出返回 `409 SIGNOFF_EXCEEDED`；
- 单笔申请可拆用多批资金（`allocations` 列出每个批次及其金额）；
- 受理前将**整个待送集合**作为最大流问题同时求解：不仅看新申请还剩多少额度，
  还要保证所有待送申请在各自用途范围内都能同时付足；不可行时拒绝并返回
  `PURPOSE_CAPACITY_SHORTAGE` / `TOTAL_SUPPLY_EXCEEDED` / `PURPOSE_OR_BATCH_UNAVAILABLE`；
- `cancel` 仅针对 `pending`；撤销释放签核额度与批次额度；
- `arrange` 在送付前显式换用合格批次，金额必须与申请金额完全相等，且换用后
  其余待送申请仍须可付足，否则返回 `409 ALLOCATION_REJECTED`。

### 8.3 银行指令

```text
POST /api/bank-instructions
GET  /api/bank-instructions?request_id=
GET  /api/bank-instructions/{id}
```

```json
{"request_ids": ["dreq_...", "dreq_..."], "idempotency_key": "send-001"}
```

指令逐行固定「申请 → 批次 → 金额」（`lines`）；送付后明细不可再变。选择部分申请
送付时同样会验证**剩余待送申请**仍可全部付足，否则
`409 REMAINING_PENDING_UNFUNDABLE`。旧指令和回执永久留档。

### 8.4 模拟银行回执

```text
POST /api/bank-instructions/{id}/receipts
GET  /api/bank-receipts?instruction_id=&request_id=
```

收款/拒付：

```json
{"receipt_no": "bank-arr-001", "line_id": "bil_...", "receipt_type": "arrival", "amount_cents": 60000}
```

- 银行可对一行分次报到账（`arrival`）或拒付（`rejection`）；每次金额不得超过该行
  尚未确认的部分（返回 `409 RECEIPT_EXCEEDS_UNCONFIRMED`）；
- 退回已到账金额需引用原到账回执：`receipt_type="return"`、
  `referenced_receipt_no="bank-arr-001"`；累计退回不得超过该回执未退部分
  （`409 RETURN_EXCEEDS_ARRIVAL`）；
- 拒付和退回同时释放**原资金批次**与**原签核单**的对应额度，可用于新申请；
- 没有明确回执的金额始终占用原批次，不能用其他批次替换；
- 回执号即幂等键：同号同内容重送返回原结果（`replayed: true`），同号改内容返回
  `409 IDEMPOTENCY_CONFLICT`。受理、调整、送付等写操作的 `idempotency_key` 同理。

### 8.5 查询

```text
GET /api/payouts/signoffs               # 本机构（或财务指定 signer_org）的签核拨付进度
GET /api/payouts/signoffs/{signoff_id}  # 单张签核单：签核额、已占用、剩余可申请、
                                        # 待送、银行未决、实付净额、退回、各申请明细
GET /api/signoffs/{id}/disbursement      # 同一进度视图
GET /api/disbursement/overview           # 财务总览：批次、待送、指令、签核进度
```

`remaining_applyable_cents = signed_amount_cents - committed_cents`；其中
`committed = 每张未撤销申请金额 - 已拒付 - 已退回`。

### 8.6 权限

- 所有拨付写操作：`role=admin`（联盟财务）；否则 `403 FINANCE_ADMIN_REQUIRED`；
- 资金批次、资金明细、其他机构的申请与指令：仅财务可读；
- 签核机构（及其审计人）可读自己的申请进度、指令和回执；其他机构读取返回 `403`；
- 机构视图会隐去内部批次编号和银行指令行内部标识，只保留金额、状态和进度；
- 原签核金额和审计证据仍通过 `GET /api/signoffs/{id}` 与 `.../audit` 按原有方式读取。

### 8.7 并发与持久化

受理、撤销、换批、调整、送付、记回执都在同一 `Storage.lock` + `BEGIN IMMEDIATE`
写事务内完成，因此并发结果等价于某个完整先后顺序；重启后未决指令与回执仍可继续处理。
新增表：`fund_batches`（含 `offset_enabled` 列）、`fund_batch_adjustments`、
`disbursement_requests`、`pending_allocations`、`bank_instructions`、
`bank_instruction_lines`、`bank_receipts`、`disbursement_operations`（幂等结果存档）；
追缴冲抵另增 `recovery_orders`、`recovery_payments`、`offset_settlements`、
`offset_settlement_lines`、`recovery_events`，见 §10。

### 8.8 复跑示例

```bash
# 在全新库上直接跑完整拨付剧本
python3 -m grant_settlement.disbursement_demo --db /tmp/grant-disbursement.db

# 或用 --seed 启动 HTTP 服务后，对着服务复跑
python3 app.py --seed --port 8000 --db /tmp/disb-http.db &
python3 -m grant_settlement.disbursement_demo --check-url http://127.0.0.1:8000

# 新增测试
python3 -m unittest grant_settlement.tests.test_disbursement -v

# 全部测试
./scripts/run_tests.sh
```

剧本覆盖：跨批次拆分、签核额度上限、到账/拒付/退回、撤回释放额度、撤销申请、
回执幂等与冲突、机构视角脱敏以及财务专属读取。

## 9. 支出核销（票据 ↔ 到账回执）

公益联盟给机构拨款后，机构用**已到账的补助**和**财务核验过的支出票据**申请核销，
证明这笔钱实际用于项目。金额一律为**整数分**。

### 9.1 票据登记与更正

财务按唯一票号登记票据，给出所属机构和可核销金额；同一票号再次提交即按原票号更正
金额，`0` 表示作废：

```text
POST /api/expenditure-tickets      # 仅财务（role=admin）
GET  /api/expenditure-tickets      # 财务看全部；机构只看本机构
GET  /api/expenditure-tickets/{ticket_no}
```

```json
{
  "ticket_no": "T-A-2026Q4",
  "org_id": "gamma",
  "amount_cents": 800,
  "idempotency_key": "ticket-a-1"
}
```

票据视图含 `amount_cents`（当前可核销额）、`registered_amount_cents`（最初登记额）、
`valid_cents`（当前仍有效的核销总额）、`remaining_cents` 和完整 `corrections` 更正日志。
登记时给 `idempotency_key` 会存档结果；同号改内容返回 `409 IDEMPOTENCY_CONFLICT`，
同号同内容原样重送返回当时结果（`replayed: true`）。

### 9.2 核销申请

机构指定一张**本机构**的签核单，并分别列出要用哪些票据、哪些该签核单的到账回执，
以及各占多少：

```text
POST /api/reconciliations          # 签核机构（member/auditor/owner）发起
GET  /api/reconciliations?status=&signoff_id=
GET  /api/reconciliations/{id}
POST /api/reconciliations/{id}/confirm   # 仅财务
GET  /api/reconciliations/{id}/reductions
GET  /api/reconciliation/overview        # 仅财务
```

```json
{
  "signoff_id": "so_...",
  "tickets":  [{"line_no": 1, "ticket_no": "T-A-2026Q4", "amount_cents": 400}],
  "receipts": [{"line_no": 1, "receipt_no": "arr-...", "amount_cents": 400}],
  "idempotency_key": "apply-1"
}
```

- 两份明细各至少一行；每行金额为正；同一票号或回执号在一份明细中只列一次
  （`409 RECONCILIATION_LINE_DUPLICATE`）；
- 两份明细合计必须相等（`409 RECONCILIATION_TOTAL_MISMATCH`）；
- 申请时只做结构与本机构归属校验：票据须属本机构（`403 TICKET_ORG_MISMATCH`），
  回执须为本机构到账的 `arrival` 回执（`403/409 RECEIPT_ORG_MISMATCH`/`RECEIPT_NOT_ARRIVAL`），
  并拒绝已无剩余额度的票据/回执（`409 TICKET_EXHAUSTED`/`RECEIPT_EXHAUSTED`）；
- 行号与顺序保留在核销单上；
- 申请提交后为 `pending`，**待审不占额度**（`valid_total_cents = 0`）。

财务对**整单**确认：同一张票在机构所有签核单下仍有效的核销总额不得超过该票当前可核销
金额；同一份到账回执的有效核销总额不得超过「到账金额 − 引用该回执的银行退回」。
任一项不足则整单保持 `pending`，返回 `409 RECONCILIATION_QUOTA_SHORT`（`shortfalls`
给出每项的上限、已用、剩余与请求额）：

```bash
curl -X POST http://127.0.0.1:8000/api/reconciliations/reco_xxx/confirm \
  -H 'Content-Type: application/json' \
  -H 'X-Actor-Org: alliance' -H 'X-Actor-Role: admin' \
  -d '{"idempotency_key":"confirm-1"}'
```

确认后明细行的 `valid_cents` 计入额度；`GET /api/reconciliations/{id}/reductions`
返回该单全部冲减记录，`GET /api/reconciliations/{id}` 的 `reductions` 同样内联。

### 9.3 降额与银行退回的冲减

已确认的原单长期保留。票据降额或原有回执接口收到银行退回时，**只有**相应票据/到账回执
的当前有效核销超出新上限才冲减：

- 超额部分从**最近确认且仍用着该项额度**的核销单开始，依次向前扣，直到达标；
- 每笔冲减同时从同一核销单**另一份明细**释放等额额度，从那份明细的**末行向前**扣，
  只扣仍有效的部分；
- 每条冲减记录都携带 `cause_kind`/`cause_ref`/`cause_event_seq` 与 `cause`（更正前后的
  金额，或该回执的到账/已退回/新上限），以及两侧各减了哪些行：
  `quota_lines`（被扣的额度侧）与 `release_lines`（释放的另一侧）；
- 另一侧释放出来的额度可供后续申请；
- 票据以后调高或收到一笔新到账时，已冲减的核销金额**不会自行恢复**。

银行退回沿用 §8.4 的接口，只是引用原到账回执的 `return` 回执现在会同时触发冲减；
返回体中新增 `reconciliation` 块（`event_seq`、`referenced_receipt_no`、`reductions`、
`released_cents`）。退回记录与冲减在同一写事务内一起生效。

### 9.4 并发、顺序与持久化

财务确认、票据更正、银行退回都在同一 `Storage.lock` + `BEGIN IMMEDIATE` 写事务内完成，
且每次写操作在 `reconciliation_events` 中取得一个全局递增 `seq`。因此任意并发结果都能
按一个完整的「先发生什么、后发生什么」顺序解释全部核销金额；退回与其导致的冲减共享同一
`event_seq`。核销写操作带操作号（`idempotency_key`）：成功操作原样重送返回当时结果，
同号改内容返回 `409 IDEMPOTENCY_CONFLICT`。重启后可继续查询原单、当前有效明细与冲减记录。

新增表：`expenditure_tickets`、`expenditure_ticket_corrections`、
`expenditure_reconciliations`、`expenditure_reconciliation_lines`、
`expenditure_reductions`、`expenditure_reduction_lines`、`reconciliation_events`。

### 9.5 权限

- 票据登记与核销确认：`role=admin`（联盟财务）；否则 `403 FINANCE_ADMIN_REQUIRED`；
- 机构只可读取本机构的票据与核销单；读取他机构返回 `403`；
- 财务可查看全部，`GET /api/reconciliation/overview` 额外给出票据、待审、已确认、
  冲减与历史事件全景（机构访问返回 `403 FINANCE_ONLY`）。

### 9.6 复跑示例

```bash
# 在全新库上直接跑完整核销剧本
python3 -m grant_settlement.reconciliation_demo --db /tmp/grant-reconciliation.db

# 或用 --seed 启动 HTTP 服务后，对着服务复跑
python3 app.py --seed --port 8000 --db /tmp/reco-http.db &
python3 -m grant_settlement.reconciliation_demo --check-url http://127.0.0.1:8000

# 新增测试
python3 -m unittest grant_settlement.tests.test_reconciliation -v

# 全部测试
./scripts/run_tests.sh
```

剧本在既有签核与拨付记录上办成一笔核销（先显示待审不占额度，再确认），随后：

1. 第二笔已确认核销；
2. 银行退回 300 分，回执上限从 1200 降到 900，只冲减超出部分，并释放同一单票据侧 300 分
   （末行向前）；
3. 票据从 800 降到 600，再冲减最近确认单据的票据侧 100 分并释放其回执侧 100 分；
4. 票据再调高到 900，已冲减金额不恢复；
5. 展示机构视角只看到本机构票据、财务专属读取受限，以及总览与历史事件。

## 10. 追缴与补助冲抵（用未来应发补助收回机构欠款）

在既有拨付与支出核销之外，新增独立的**追缴单**与**补助冲抵结算**工作流：联盟财务依据
已生效的追缴决定登记唯一追缴单（欠款机构 + 本金，整数分）；机构的实际还款凭唯一收款号
分次登记；财务可把一笔**待送**拨付申请的一部分用于清偿**同一机构**的一张追缴单，冲抵
立即生效，余款才生成普通银行指令。追缴单独立于原来的银行退回与支出核销：还款不是银行
回执，冲抵也不产生银行付款、不进入票据核销。调用者身份仍由 `X-Actor-Org` /
`X-Actor-Role` 携带；全部追缴/冲抵写操作要求 `role=admin`（联盟财务），机构只能读取
本机构相关数据，资金批次明细仍仅财务开放。

### 10.1 追缴单

```text
POST /api/recovery-orders
GET  /api/recovery-orders              # 财务看全部；机构仅本机构
GET  /api/recovery-orders/{recovery_no}
```

```json
{
  "recovery_no": "rcv_gamma_2026q4",
  "decision_ref": "DEC-RECOVERY-2026Q4-01",
  "decision_effective_date": "2026-12-01",
  "debtor_org": "gamma",
  "principal_cents": 12000,
  "idempotency_key": "recovery-order-gamma-q4"
}
```

- `recovery_no` 可省略，省略时生成 `rcv_...`；单号唯一，重复登记返回
  `409 RECOVERY_ORDER_EXISTS`；带 `idempotency_key` 的重送按既有规则原样回放或
  `409 IDEMPOTENCY_CONFLICT`。
- `decision_ref` 是系统外**已生效追缴决定**的编号（必填），`debtor_org` 必须是已登记机构。
- 追缴单视图给出 `principal_cents`、`paid_cents`（实收还款）、`offset_cents`
  （补助冲抵）、`settled_cents`、`remaining_cents`、`status`（`open`/`settled`）、
  `settled_at`，以及完整 `payments` 与 `offset_settlements` 明细。

### 10.2 实际还款（唯一收款号，可分次）

```text
POST /api/recovery-orders/{recovery_no}/payments
POST /api/recovery-payments            # 等价入口，body 中带 recovery_no
GET  /api/recovery-payments?recovery_no=
```

```json
{"receipt_no": "recovery-cash-0001", "amount_cents": 2000}
```

- 每次金额必须为正整数分；`receipt_no` 是唯一收款号，也是天然幂等键：同号同内容重送
  返回当时结果并标 `replayed: true`；同号改内容返回 `409 IDEMPOTENCY_CONFLICT`。
- 累计清偿 = 历次还款 + 历次冲抵，任何时刻不得超过本金；超额返回
  `409 RECOVERY_OVERPAYMENT`，`details` 含 `principal_cents/settled_cents/remaining_cents/
  requested_cents`。
- 本金被还清后单据为 `settled`，此后还款或冲抵均被拒绝。
- 还款写操作与冲抵结算在同一把进程锁 + `BEGIN IMMEDIATE` 事务内对同一欠款余额串行封顶，
  因此并发的还款与冲抵总能按某个完整先后顺序解释。

### 10.3 批次冲抵资格与共用余额

`fund_batches` 新增 `offset_enabled`（INTEGER 布尔，默认 `0`；已存在的数据库启动时自动
`ALTER TABLE` 补列）。创建批次时可传 `"offset_enabled": true`，或事后切换：

```text
POST /api/fund-batches/{batch_id}/offset-eligibility
{"enabled": true, "idempotency_key": "toggle-offset-fb-q4"}
```

- **未设置的批次默认为只可付银行款**；只有 `offset_enabled=true` 且 `scope` 含
  `(欠款机构, 用途)` 的批次能承接冲抵。
- 现金与冲抵都必须符合批次原机构/用途限制，并共用该批次可用余额：

  ```text
  balance_cents = total_cents
                - bank_unresolved_cents
                - net_paid_cents
                - offset_cents
  ```

  批次视图新增 `offset_enabled` 与 `offset_cents`。
- 批次调整的总额下限加入已冲抵：`total >= bank_unresolved + net_paid + offset`，
  否则 `409 BATCH_TOTAL_BELOW_COMMITMENTS`（details 带 `offset_cents` 与
  `minimum_total_cents`）；调整后的待送联合重解同样扣除 `offset_cents`，若会使任一
  待送申请（含其他批次出资的）无法同时付足，返回
  `409 ADJUSTMENT_BREAKS_PENDING_REQUESTS`。
- 结算确认的冲抵批次与金额是不可变行；之后批次改总额/改用途、新增批次或新拨款都仍把
  已冲抵金额计入占用，不会移动或消除历史冲抵。

### 10.4 结算待送申请：冲抵 + 现金余款

```text
POST /api/disbursements/{request_id}/offset-settle
POST /api/offset-settlements           # 等价别名，body 带 request_id
GET  /api/offset-settlements?recovery_no=&request_id=&signoff_id=
```

```json
{
  "recovery_no": "rcv_gamma_2026q4",
  "offset_cents": 6000,
  "offset_allocations": [{"batch_id": "fb_offset_q4", "amount_cents": 6000}],
  "idempotency_key": "offset-settle-r1"
}
```

规则与原子性：

1. 申请必须是 `pending`；追缴单的欠款机构必须等于申请的收款机构，否则
   `409 RECOVERY_ORG_MISMATCH`。
2. 冲抵额为正，且 `offset_cents <= 申请金额`、`offset_cents <= 追缴单尚欠本金`；
   违例分别返回 `409 OFFSET_EXCEEDS_REQUEST`、
   `409 OFFSET_EXCEEDS_RECOVERY_REMAINING`。
3. `offset_allocations` 可选：给出时强制冲抵的批次拆分（各行正金额、同批次合并、
   合计必须等于冲抵额，否则 `400 OFFSET_ALLOCATION_TOTAL_MISMATCH`），并逐批校验
   存在、已启用冲抵、scope 匹配与余额充足；省略时由求解器自动分配。
4. 结算把**冲抵需求（仅合格批次）、本次现金差额 `申请额-冲抵额`、以及全部其他待送
   申请**放进同一个用途感知最大流/最小费用求解（复用 `allocation.py`），一次性保证
   本次现金差额与其他待送申请在各自 scope 下同时有资金兑现。显式强制拆分走
   `allocate_with_forced`，其余申请仍联合求解。
5. 全部写入在一个 `BEGIN IMMEDIATE` 事务内完成：写 `offset_settlements` 与
   `offset_settlement_lines`、立即增加追缴单已清偿额并重算状态、现金余款生成普通
   `bank_instructions`/`bank_instruction_lines`（沿用原表与回执接口）、删除本申请
   旧的 `pending_allocations` 并把其他待送申请的分配重写为联合解。
6. 任一步不可行（无合格批次 `409 OFFSET_BATCH_NOT_ELIGIBLE`、容量/用途不足
   `409 OFFSET_SETTLEMENT_UNFUNDABLE`，details 含 `causing_code`）整笔回滚：申请仍为
   `pending`、追缴欠款不变、资金分配维持原状，失败的幂等键不存档，可修正后用同键重试。
7. 部分冲抵：申请变为 `sent`，响应含新银行指令，现金部分继续走
   `POST /api/bank-instructions/{id}/receipts`。**全额冲抵**（冲抵额=申请额）时不生成
   银行指令，申请状态为 `offset_settled`；普通送付与撤销只接受 `pending`，再送付返回
   `409 REQUEST_NOT_PENDING`。
8. 结算写操作带 `idempotency_key`：同键同内容重放返回当时完整结果（含 `offset_id`、
   `instruction_id` 与 `replayed: true`）；同键改内容返回
   `409 IDEMPOTENCY_CONFLICT`。

响应中的 `offset_settlement` 对财务给出每笔结算在各批次的**冲抵**明细
（`offset_allocations`）与**现金**明细（`cash_allocations`，含指令行号/批次/金额/
状态），并内联完整 `instruction` 视图。

### 10.5 与银行拒付、退回和签核额度的关系

- 冲抵在结算获准的瞬间生效且永久有效；其后现金指令上的 `arrival`/`rejection`/
  `return` 只作用于现金部分：拒付与退回按 §8.4 释放**原现金批次**与**原签核单**的
  对应额度，释放后的额度可用于新申请（回执写入后会重解整个待送集合）。
- 冲抵已清偿的欠款金额、批次 `offset_cents` 不随后续银行拒付或退回而减少；冲抵批次
  行也不会因批次调整而移动。
- 签核进度 `GET /api/payouts/signoffs/{signoff_id}` 新增 `offset_cents`；
  `committed_cents` 仍为「每张未撤销申请金额 − 该申请回执拒付 − 退回」，所以一笔
  含冲抵的申请即使现金部分全部被拒，仍永久保留冲抵部分的签核占用。
- 银行只处理真实付款：冲抵不是银行付款，不产生 `bank_receipts`；§9 支出核销仍只接受
  真实 `arrival` 回执，冲抵金额不能用于票据核销。

### 10.6 查询与权限

- `GET /api/recovery-orders/{recovery_no}` 与列表：财务可见全部并含批次级冲抵/现金
  拆分；欠款机构任意角色（member/auditor/owner）只可见本机构追缴单，机构视图移除
  `offset_allocations` 等批次接线，内联指令改用 `_payee_instruction_view` 脱敏
  （无 `batch_id`），但保留金额、状态、指令号与清偿明细。
- `GET /api/recovery/overview` 仅财务（机构访问 `403 FINANCE_ONLY`）：追缴单、
  还款、冲抵结算、全部批次视图与 `recovery_events` 顺序流。
- 其他机构读取他机构追缴单返回 `403 RECOVERY_READ_FORBIDDEN`；非 admin 办理任何
  追缴/还款/冲抵写操作返回 `403 FINANCE_ADMIN_REQUIRED`。
- 机构的补助进度仍走 §8.5 的 `/api/payouts/signoffs/...` 与 `/api/disbursements/...`
  （本机构收款），其申请视图中的 `offset_settlement` 块同样对机构脱敏批次。

### 10.7 并发、顺序与持久化

新增表：`recovery_orders`、`recovery_payments`、`offset_settlements`、
`offset_settlement_lines`、`recovery_events`；`fund_batches` 增加 `offset_enabled`；
冲抵/资格切换的幂等结果复用 `disbursement_operations`。每次追缴登记、还款、资格切换、
冲抵结算都在 `recovery_events` 取得全局递增 `seq`（并写入记录的 `event_seq`）。
结算与普通送付、还款、批次调整共用同一把可重入锁与 `BEGIN IMMEDIATE` 事务，任意并发
结果都等价于某个完整的「谁先提交」顺序；SQLite 落盘后重启可继续查询单据、明细、事件，
并继续登记还款或处理现金指令回执（测试覆盖重启后续写）。

### 10.8 可复跑 HTTP 示例

```bash
# 全新库进程内完整剧本（带断言）
python3 -m grant_settlement.recovery_demo --db /tmp/grant-recovery.db

# 一键：启动全新 HTTP 服务（端口 8010、临时库）→ 跑 HTTP 剧本 → 自动停服
./scripts/run_recovery_demo.sh

# 或手动两步（也可对 --seed 启动的服务复跑，剧本自带独立机构与签核）
python3 app.py --seed --port 8000 --db /tmp/recovery-http.db &
python3 -m grant_settlement.recovery_demo --check-url http://127.0.0.1:8000

# 新增测试 / 全部测试
python3 -m unittest grant_settlement.tests.test_recovery -v
./scripts/run_tests.sh
```

剧本（单位：分）展示同一笔补助同时清偿欠款与付出现款，以及银行不能全额兑现时剩余可
申请额的变化：

1. 新建机构 `harbor` 并冻结 20000 的补助签核；登记追缴单本金 12000（决定
   `DEC-RECOVERY-2026Q4-*`）。
2. 凭唯一收款号先还 2000（余欠 10000）；演示同号重放、同号改内容冲突、超额 10001 被拒。
3. 建批次 `fb_cash`（9000，默认只付银行）与 `fb_off`（10000，默认关闭冲抵）；
   10000 的拨付申请首次指定 6000 冲抵因无合格批次被拒，申请/欠款/分配零改动。
4. 启用 `fb_off` 冲抵资格后重新结算：6000 冲抵分给 `fb_off`、4000 现金分给 `fb_cash`，
   冲抵立即清偿（余欠 4000），4000 现金余款立即生成银行指令；结算后签核
   `remaining_applyable_cents = 20000 - 10000 = 10000`。
5. 银行对 4000 现金只兑现 1000：`arrival 1000` + `rejection 3000`。被拒 3000 释放
   现金批次与签核额度，`remaining_applyable` 变为 **13000**；冲抵 6000 与欠款余额
   （仍欠 4000）不受影响，`fb_cash` 余额回升到 8000（1000 到账为净付）。
6. 第二笔 4000 申请全额冲抵剩余 4000 欠款：无银行指令、申请状态 `offset_settled`、
   普通送付被拒；追缴单结清；最终签核占用 11000（R1：6000 冲抵 + 1000 到账，拒付
   释放 3000；R2：4000 全冲抵），`remaining_applyable = 9000`。
7. 演示 harbor 机构视角只见本机构单据且批次号被脱敏、他机构 403、财务总览与事件顺序、
   冲抵操作重放/改内容冲突，以及测试中的重启续查与并发还款封顶。
