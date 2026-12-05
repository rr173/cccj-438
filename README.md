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
  service.py       # 批次、试算、权限、签核工作流和并发校验
  server.py        # stdlib HTTP 路由与 JSON 错误边界
  demo.py          # 可复现种子链与 HTTP 端到端场景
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
