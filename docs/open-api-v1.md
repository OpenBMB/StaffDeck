# StaffDeck 数字员工开放 API v1

本文档面向需要通过服务端调用 StaffDeck 数字员工的业务系统。开放 API 复用与对话端、自动任务相同的 AgentLoop/Harness v2 执行内核。

## 环境与接口描述

| 环境 | Base URL | Swagger | OpenAPI |
| --- | --- | --- | --- |
| 测试 | `http://39.102.210.77:10087/api/v1` | `/docs` | `/openapi.json` |
| 10086 | `http://39.102.210.77:10086/api/v1` | `/docs` | `/openapi.json` |

建议外部系统首先接入 10087。文档中的 `$BASE` 表示完整 Base URL。

## 密钥模型

业务调用统一使用：

```http
Authorization: Bearer sd_live_xxx
Content-Type: application/json
```

请求体不传 `tenant_id`。服务端从凭证推导租户、API Client、scope 和员工边界。

### 右上角用户菜单创建账号全量密钥

登录 StaffDeck 后，在整个界面右上角打开当前用户菜单，选择“API 全量密钥”。每个用户只能为自己创建、轮换和禁用账号密钥；管理员也不能从账号管理列表代其他用户生成密钥。这里创建的密钥绑定当前登录账号，而不是绑定单个数字员工。

| 类型 | 使用场景 | 权限边界 |
| --- | --- | --- |
| 账号全量密钥（大密钥） | 将当前 StaffDeck 账号的能力整体接入外部系统 | 可浏览和选择广场员工、创建员工、运行当前账号可访问的员工，并按账号本人权限管理自有员工的 SOP、知识、技能、工具和定时任务 |

权限不是创建时固化的员工 ID 列表，而是在每次请求时根据账号重新计算：

- 管理员账号可访问并管理租户内全部未隐藏员工；
- 普通成员可访问自己创建的员工、总员工和已发布到广场的员工，但只能修改自己创建的员工；
- 账号角色、员工归属、发布或隐藏状态变化后，下一次 API 请求立即按新权限执行。

账号全量密钥仍然不是租户配置密钥：

- 不能超出该账号本人在界面中的管理范围，也不能跨租户；
- 不能读取模型供应商密钥、工具明文凭证或原始模型 COT；
- 不能创建其他账号的密钥，也不能获取租户级审计或租户级用量。

### 员工设置页创建运行密钥

员工卡片右上角的“API 密钥”入口仅创建绑定该员工的运行密钥。它可以创建会话、运行任务、读取 Trace 与产物，但不能读取完整资源配置，也不能调用其他员工。

密钥明文只在创建或轮换时返回一次。StaffDeck 仅保存带服务端 pepper 的摘要和可识别前缀。

### 服务端创建 API Client

需要租户管理员 JWT 进行首次引导：

```bash
curl -X POST "$BASE/api-clients" \
  -H "Authorization: Bearer $ADMIN_JWT" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "ERP integration",
    "scopes": ["credentials:write", "agents:*", "sessions:*", "runs:*"]
  }'
```

随后创建租户密钥或绑定员工的密钥：

```bash
curl -X POST "$BASE/api-clients/$CLIENT_ID/credentials" \
  -H "Authorization: Bearer $ADMIN_JWT" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "finance employee runtime",
    "agent_id": "agent_xxx",
    "scopes": ["agents:read", "capabilities:read", "sessions:read", "sessions:write", "runs:create", "runs:read", "runs:cancel"]
  }'
```

不传 `agent_id` 时创建租户密钥；传入后创建只能访问指定员工的密钥。Credential scope 必须是 API Client scope 的子集。

## 最小调用链

### 1. 创建持续会话

```bash
curl -X POST "$BASE/agents/$AGENT_ID/sessions" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Idempotency-Key: crm-session-10001" \
  -H "Content-Type: application/json" \
  -d '{
    "external_session_id": "crm-session-10001",
    "external_user_id": "customer-9001",
    "title": "订单咨询",
    "metadata": {"channel": "crm"}
  }'
```

保存响应中的 `id` 作为 `$SESSION_ID`。相同 Credential 重复提交相同 `external_session_id` 时返回原会话。

### 2. 发起 Run

对话型调用优先使用同请求 SSE 接口。它会先创建持久化 Run，再在当前 HTTP 响应中持续返回意图、TaskFrame、能力调用和回复增量；响应头 `X-Run-ID` 可用于取消、续传或查询最终结构化结果：

```bash
curl -N -X POST "$BASE/agents/$AGENT_ID/runs:stream" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Idempotency-Key: crm-run-10001" \
  -H "Accept: text/event-stream" \
  -H "Content-Type: application/json" \
  -d "{
    \"input\": \"查询差旅费报销标准\",
    \"session_id\": \"$SESSION_ID\",
    \"session_mode\": \"stateful\"
  }"
```

回复文本通过 `run.output.delta` 增量返回；如最终内容被引用修复，则会收到 `run.output.replace`，完成时收到 `run.output.completed`。SSE 的每个 `data` 都是 JSON。

需要提交后立即返回、由调用方稍后消费事件时，使用异步 Job 接口：

```bash
curl -X POST "$BASE/agents/$AGENT_ID/runs" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Idempotency-Key: crm-run-10001" \
  -H "Content-Type: application/json" \
  -d "{
    \"input\": \"查询差旅费报销标准\",
    \"session_id\": \"$SESSION_ID\",
    \"session_mode\": \"stateful\",
    \"metadata\": {\"business_id\": \"expense-1001\"}
  }"
```

无状态调用不传 `session_id`，并设置 `"session_mode": "stateless"`。接口返回 HTTP 202 和 Run Job：

```json
{
  "id": "apijob_xxx",
  "kind": "run",
  "status": "queued",
  "stage": "queued",
  "progress": 0,
  "agent_id": "agent_xxx"
}
```

### 3. 查询状态和结果

```http
GET /runs/{run_id}
GET /runs/{run_id}/result
POST /runs/{run_id}:cancel
```

Job 状态：`queued`、`running`、`awaiting_input`、`succeeded`、`failed`、`cancelled`。

成功结果包含：

```json
{
  "run_id": "apijob_xxx",
  "agent_id": "agent_xxx",
  "session_id": "session_xxx",
  "reply": "根据报销制度……",
  "citations": [],
  "tool_calls": [],
  "task_results": [],
  "awaiting_input": null,
  "session_state": {},
  "artifacts": []
}
```

### 4. SSE 实时事件

```bash
curl -N "$BASE/runs/$RUN_ID/events" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Accept: text/event-stream"
```

断线后携带 `Last-Event-ID` 续传。公开 Trace 包含意图、TaskFrame、能力选择、工具结果、引用和回复阶段，不包含模型原始 COT。

`POST .../runs:stream` 适合一次 HTTP 连接直接消费回复；`POST .../runs` + `GET .../events` 适合任务队列、断线续传和异步消费者。两种方式使用同一个持久化 Run/Harness v2 内核。

### 5. 下载 Harness 产物

```http
GET /runs/{run_id}/artifacts
GET /runs/{run_id}/artifacts/{task_frame_id}?path=report.md
```

产物路径会进行工作区边界校验，不能通过相对路径访问其他任务或服务器文件。

## 核心资源 API

### 数字员工

```text
GET/POST  /agents
GET/PATCH /agents/{agent_id}
POST      /agents/{agent_id}:archive
GET/PUT   /agents/{agent_id}/models
GET/PUT   /agents/{agent_id}/resources
GET       /agents/{agent_id}/capabilities
```

模型接口只接受和返回已有 `model_config_id`，不会暴露供应商 API Key。

### 开放广场员工

```text
GET  /gallery/agents
GET  /gallery/agents/{agent_id}
POST /gallery/agents/{agent_id}:add
```

`GET /gallery/agents` 只返回已发布、启用且不是总员工的广场员工，每条记录包含 `added`，表示当前账号是否已经选择使用。选择员工时建议携带幂等键：

```bash
curl -X POST "$BASE/gallery/agents/$AGENT_ID:add" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Idempotency-Key: gallery-add-$AGENT_ID"
```

`:add` 将广场员工加入当前账号的可用员工列表，不复制资源。如果需要在“我的数字员工”中新建一份可独立修改的副本，使用已有的创建接口：

```bash
curl -X POST "$BASE/agents" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Idempotency-Key: copy-gallery-$AGENT_ID" \
  -H "Content-Type: application/json" \
  -d "{\"name\":\"我的员工副本\",\"source_mode\":\"copy\",\"copy_from_agent_id\":\"$AGENT_ID\"}"
```

### SOP

```text
GET/POST /agents/{agent_id}/sops
POST     /agents/{agent_id}/sops:generate
POST     /agents/{agent_id}/sops/{sop_id}:rewrite
PUT      /agents/{agent_id}/sops/{sop_id}
PATCH    /agents/{agent_id}/sops/{sop_id}
POST     /sops/{sop_id}:validate
POST     /sops/{sop_id}:publish
GET      /sops/{sop_id}/versions
GET      /sops/{sop_id}/versions/{version}/diff
POST     /sops/{sop_id}/versions/{version}:rollback
```

生成、改写和回滚只产生员工私有草稿。草稿必须显式发布后才能参与意图匹配和执行。

### 知识

```text
GET/POST /agents/{agent_id}/knowledge-bases
PATCH    /agents/{agent_id}/knowledge-bases/{knowledge_base_id}
POST     /agents/{agent_id}/knowledge-bases/{knowledge_base_id}:search
POST     /agents/{agent_id}/knowledge-bases/{knowledge_base_id}/entries
POST     /agents/{agent_id}/knowledge-bases/{knowledge_base_id}/documents
GET      /agents/{agent_id}/knowledge-bases/{knowledge_base_id}/documents
GET      /agents/{agent_id}/knowledge-bases/{knowledge_base_id}/concepts
```

知识检索返回 `citations`。文本批量写入和文件导入返回持久化 Job。

#### 个人知识库（账号级）

个人知识库不绑定任何数字员工，也不进开放广场，只有属主本人可读写。它适合作为外部系统（例如 CMLG Office）**问答 / 改文档的依据**：外部只保存 `knowledge_base_id`，即可长期引用。

```text
GET  /knowledge-bases                               列出「我的知识库」
GET  /knowledge-bases/{knowledge_base_id}           单库状态（status / version / 计数）
GET  /knowledge-bases/{knowledge_base_id}/documents 文档清单（分页）
POST /knowledge:search                              集合检索（不传 ids = 全部个人库）★推荐
POST /knowledge-bases/{knowledge_base_id}:search    单库检索（等价于集合检索 + ids=[id]）
```

> **推荐直接调 `POST /knowledge:search`**：一次请求覆盖当前账号名下**全部未下线的个人知识库**（库内所有文档都在候选范围内，跨库相对排序由服务端完成），不用自己按库循环、也不用自己合并排序。单库端点保留给只关心一个库的调用方，两者返回结构一致。

```bash
# 1) 集合检索：不传 knowledge_base_ids 就是「我的全部知识库」
curl -X POST "$BASE/knowledge:search" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query":"差旅住宿标准","max_chunks":8,"mode":"debug","cache_query":"差旅住宿标准多少"}'

# 2) 只想查其中几个库：传 knowledge_base_ids 限定范围
curl -X POST "$BASE/knowledge:search" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"差旅住宿标准\",\"knowledge_base_ids\":[\"$KB_ID\"]}"

# 3) 单库端点（语法糖，返回值同构）
curl -X POST "$BASE/knowledge-bases/$KB_ID:search" \
  -H "Authorization: Bearer $STAFFDECK_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query":"差旅住宿标准","mode":"debug","max_depth":2}'
```

检索使用的就是 StaffDeck 数字员工「仅知识库问答」的同一条链路（同版本 pin、同路由缓存），所以命中结果与数字员工作答时用的证据一致。

请求体（其余字段一律 422，避免被当成内部参数）：

| 字段 | 说明 |
|---|---|
| `query` | 必填，检索问题 |
| `knowledge_base_ids` | 可选；不传 = 全部未下线个人库，传了只查这些库（不属于你 → 404，已下线 → 409） |
| `max_chunks` / `max_buckets` / `budget_tokens` / `max_depth` | 检索规模与预算，默认即可（`max_chunks` 上限 12） |
| `mode` | `chat`（默认）/ `debug`（额外回 trace，排查用） |
| `need_evidence_pack` | 默认 `true`，回包带原文依据 |
| `cache_query` | 建议传用户原话，提升检索路由缓存命中（省一次模型调用） |
| `model_config_id` | 可选；不传用租户默认模型，没有可用模型时自动退化为词法检索 |

回包关键字段：`citations`（依据片段）、`chunks`、`selected_buckets`、`evidence_pack`、`knowledge_bases[]`（每个被检索库的 `id` / `name` / `version` —— **版本变化即内容有更新，可按它清缓存**）。

`knowledge_base_id` 从哪里拿：用集合接口时**不需要** id（不传就是全部个人库）；确实要限定时，打开 `我的数字员工 → 知识库`，列表行右侧「⋯ → 复制知识库 ID」，或点右上角「API 接入」在弹窗里「复制 ID」。

约束与语义：

- **仅限账号级密钥**（`/me/api-credentials` 创建的密钥）。员工级密钥绑定单个员工，访问这些接口返回 `403 ACCOUNT_KEY_REQUIRED`。
- 非属主访问统一返回 `404 KNOWLEDGE_BASE_NOT_FOUND`，不会暴露知识库是否存在。
- 知识库只能**下线**（`status=archived`）不能删除，所以 `knowledge_base_id` 永远有效：列表仍返回该行，`search` 返回 `409 KNOWLEDGE_BASE_ARCHIVED`，外部可据此提示「知识库已下线」。
- 缓存失效：集合接口回 `knowledge_bases[]`（每个库的 `id`/`name`/`version`），单库接口另外保留 `knowledge_base_id`/`knowledge_base_version`；版本变化即说明内容有更新。
- 需要写入（上传文档 / 批量写条目）时走员工级接口，或把个人库导入到某个数字员工后再写入（个人库本身保持只读引用）。

### 通用技能、工具和 MCP

```text
GET/POST /agents/{agent_id}/general-skills
POST     /agents/{agent_id}/general-skills/{slug}:publish
POST     /agents/{agent_id}/general-skills/{slug}:test

GET/POST /agents/{agent_id}/tools
PUT      /agents/{agent_id}/tools/{tool_id}
POST     /agents/{agent_id}/tools/{tool_id}:test

GET/POST /agents/{agent_id}/mcp-servers
POST     /agents/{agent_id}/mcp-servers/{server_id}:discover
POST     /agents/{agent_id}/mcp-servers/{server_id}:sync
```

工具和 MCP 读取响应会掩码认证头、环境变量和连接凭证。

### 定时任务

```text
GET/POST /agents/{agent_id}/scheduled-tasks
PATCH    /agents/{agent_id}/scheduled-tasks/{task_id}
POST     /agents/{agent_id}/scheduled-tasks/{task_id}:run
GET      /agents/{agent_id}/scheduled-tasks/{task_id}/runs
POST     /agents/{agent_id}/scheduled-tasks/{task_id}:pause
POST     /agents/{agent_id}/scheduled-tasks/{task_id}:resume
POST     /agents/{agent_id}/scheduled-tasks/{task_id}:archive
```

定时任务复用与对话相同的 Harness v2 和 SOP-specific 能力判断。

## OTA 渠道评价分析

把渠道评价（携程 / 美团 / 大众点评等）批量打成「整条极性 + 命中标签」。适用于把导出的点评表交给外部系统做舆情汇总、门店排名、问题归类。

### 权限

```text
scope: ota-review:run
```

只挂在**账号级全量密钥**上。员工级运行密钥（`AGENT_RUNTIME_SCOPES`）不授予该 scope，调用会返回 `403 INSUFFICIENT_SCOPE`，且在打到模型之前就被拒绝。

### 接口

```text
POST /ota-review            批量打标（需 ota-review:run）
GET  /ota-review/catalog    标签库全量树（公开只读，无需 scope）
```

### 请求

```http
POST /api/v1/ota-review
Authorization: Bearer sd_live_...
Content-Type: application/json
```

```json
{
  "reviews": [
    { "id": "r1", "text": "菜品很新鲜，服务员也热情，下次还来", "channel": "携程" },
    { "id": "r2", "text": "停车很方便，就是上菜太慢", "channel": "美团", "store_id": "S-9" }
  ],
  "max_tags": 6
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `reviews` | array | 是 | 1..200 条 |
| `reviews[].id` | string | 否 | 可省略（服务端回填为 `idx-N`）；给了原样回传，用于对齐 |
| `reviews[].text` | string | 是 | 非空；超 1500 字截断，结果标 `truncated` |
| `reviews[].channel` | string | 否 | 渠道标识，原样回显，**不参与判定** |
| `reviews[].store_id` | string | 否 | 门店标识，原样回显，**不参与判定** |
| `max_tags` | int | 否 | 1..6，默认 6；服务端可用配置进一步收紧，实际值见 `:api-access` 的 `max_labels` |

模型由服务端按功能统一配置，**请求体不接受模型选择**。

### 判定口径

整条评价只出一个结论，不是每个标签各带方向：

- **负向** —— 只要包含任何批评、吐槽、抱怨、投诉、诉求。**混合评价（有表扬也有吐槽）也判负向**。
- **正向** —— 完全没有负面内容，且明确表达满意、夸赞、认可、推荐、复购意愿。
- **中性** —— 既无夸赞也无吐槽：客观陈述、信息说明、单纯提问。中性时 `tags` 恒为 `[]`。

**极性与标签解耦**：标签库没覆盖的方面（例如"没停车位"）也可能判出正确极性，此时 `tags` 为空但 `polarity` 不为 `中性`。不要因为 `tags` 为空就认为判定失败。

占位符文本（`-`、`——`、`无`、`此用户未填写评价内容` 等）直接判中性、`tags` 为 `[]`，且不消耗模型调用。

### 响应

```json
{
  "ok": true,
  "catalog_version": "1203",
  "model": { "feature_key": "ota-review", "model_id": "deepseek", "model": "deepseek-v4.1-flash-1017" },
  "results": [
    {
      "id": "r1",
      "text": "菜品很新鲜，服务员也热情，下次还来",
      "polarity": "正向",
      "tags": [
        { "dimension": "菜品与口味", "category": "食材新鲜度", "detail": "食材新鲜", "polarity": "正向" },
        { "dimension": "服务与运营", "category": "服务态度", "detail": "服务态度好", "polarity": "正向" }
      ],
      "reason": "明确夸赞菜品新鲜、服务员热情，并表达复购意愿",
      "truncated": false,
      "low_confidence": false,
      "channel": "携程"
    },
    {
      "id": "r2",
      "text": "停车很方便，就是上菜太慢",
      "polarity": "负向",
      "tags": [
        { "dimension": "服务与运营", "category": "服务响应与效率", "detail": "上菜慢", "polarity": "负向" }
      ],
      "reason": "包含对上菜太慢的吐槽",
      "truncated": false,
      "low_confidence": false,
      "channel": "美团",
      "store_id": "S-9"
    }
  ],
  "usage": { "total": 2, "succeeded": 2, "failed": 0, "prompt_tokens": 1503, "completion_tokens": 30 },
  "warnings": []
}
```

- `ok` —— 批次是否全部成功。**部分条目失败仍返回 200**，此时 `ok=false`，失败条目在 `results[]` 里带 `error` 且 `polarity=null`、`tags=[]`。
- `low_confidence` —— 模型给出了标签但一个都没通过标签库校验，同时极性仍非中性。**不影响极性结论**，只表示标签证据较弱。
- `usage` —— token 统计；`warnings` —— 非致命提示（例如 `catalog_version` 与服务端不一致）。

### 错误码

| 状态 | code | 含义 |
| --- | --- | --- |
| 400 | `INVALID_REQUEST` | `reviews` 为空 / 超 200 条 / `max_tags` 越界 / `text` 非字符串 |
| 401 | `NOT_AUTHENTICATED` | 请求头里没有 `Authorization: Bearer <key>` |
| 401 | `INVALID_API_KEY` | key 格式对但无效、已吊销或已过期（`sd_live_*`） |
| 401 | `INVALID_USER_TOKEN` | 用 WorkBuddy 登录态换的 token 无效（非 `sd_live_` 前缀） |
| 403 | `INSUFFICIENT_SCOPE` | key 缺少 `ota-review:run`（`WWW-Authenticate` 头会回显缺哪个 scope） |
| 409 | `CATALOG_NOT_READY` | 标签库未加载或校验失败，联系平台维护者执行转换脚本 |
| 422 | `VALIDATION_ERROR` | 请求体**结构**不合法（`reviews` 不是数组、`max_tags` 不是整数、多传了 `model_config_id` 等），见下方说明 |
| 503 | `FEATURE_MODEL_NOT_CONFIGURED` | 该功能未配置模型或被停用 |
| 502 / 504 | `UPSTREAM_*` | 上游模型报错或超时，保留上游状态语义，可重试 |

错误统一为 `problem+json`，含 `type` / `title` / `status` / `code` / `detail` / `request_id`。

#### 400 与 422 的分工

这两者容易混，按「**谁发现的**」区分：

- **422 `VALIDATION_ERROR`** —— 请求体在**反序列化阶段**就失败了（字段类型不对、缺必填、多传了未定义字段）。此时业务代码还没执行。`errors[]` 里逐条给出 `path` / `message` / `type`，例如：

  ```json
  {
    "type": "urn:staffdeck:error:validation_error",
    "title": "VALIDATION_ERROR",
    "status": 422,
    "code": "VALIDATION_ERROR",
    "detail": "The request payload is invalid.",
    "request_id": "req_xxx",
    "errors": [
      { "path": "body.model_config_id", "message": "Extra inputs are not permitted", "type": "extra_forbidden" }
    ]
  }
  ```

- **400 `INVALID_REQUEST`** —— 结构合法但**业务规则**不通过（200 条上限、`max_tags` 范围、空文本、占位符之外的校验）。`detail` 是可直接展示给终端用户的中文句子。

  所以「`max_tags: 9`」是 400（整数但越界），「`max_tags: "9"`」是 422（类型不对）。

#### 请求体不接受 `model_config_id`

模型由平台按功能统一配置，请求体**不接受** `model_config_id`。若传了，schema 的 `extra="forbid"` 会让它落进 **422 `VALIDATION_ERROR`**（`type: "extra_forbidden"`），而不是 400 —— 这是「未定义字段」的统一语义，与本 API 其他接口一致。

### 标签库

`GET /api/v1/ota-review/catalog` 公开只读，便于外部系统先对齐口径：

```json
{
  "catalog_version": "1203",
  "content_sha1": "e0dabd52cbc1e48b8a50d8b8b653f373602a4018",
  "stats": { "dimensions": 7, "categories": 24, "details": 54 },
  "dimensions": [
    {
      "dimension": "菜品与口味",
      "dimension_code": "D1",
      "categories": [
        {
          "category": "菜品种类",
          "category_code": "D1-C1",
          "details": [
            {
              "detail": "菜品种类丰富",
              "detail_code": "T001",
              "polarity": "正向",
              "keywords": ["种类丰富", "菜品丰富", "品种多"],
              "examples": ["菜品种类丰富", "菜品丰富", "品种多"]
            }
          ]
        }
      ]
    }
  ]
}
```

标签唯一键是 `detail` 名称（`detail_code` 仅作对外标识）。当前版本 7 个维度 / 24 个分类 / 54 条明细（正向 27 / 负向 27）。`stats` 里另含 `polarity_positive` / `polarity_negative` / `keywords_items` / `examples_items` 等字段，可直接用于对齐。

### 调用示例

```bash
curl -X POST 'https://your-host/api/v1/ota-review' \
  -H 'Authorization: Bearer sd_live_REPLACE_WITH_YOUR_KEY' \
  -H 'Content-Type: application/json' \
  -d '{
    "reviews": [
      {"id": "r1", "text": "菜品很新鲜，服务员也热情，下次还来", "channel": "携程"},
      {"id": "r2", "text": "停车很方便，就是上菜太慢", "channel": "美团"}
    ],
    "max_tags": 6
  }'
```

## 通用协议

### 幂等

创建 Run、会话、SOP 草稿和知识导入时应传：

```http
Idempotency-Key: 外部系统生成的唯一请求 ID
```

相同路径和相同内容返回原资源；同一个 Key 携带不同内容返回 `409 IDEMPOTENCY_CONFLICT`。幂等记录默认保留 24 小时。

### 并发更新

员工、会话和 SOP 草稿读取响应包含 `ETag`。更新时必须传：

```http
If-Match: "当前 ETag"
```

缺失返回 428，资源已经变化时返回 412。

### 错误结构

错误统一使用 `application/problem+json`：

```json
{
  "type": "urn:staffdeck:error:validation_error",
  "title": "VALIDATION_ERROR",
  "status": 422,
  "code": "VALIDATION_ERROR",
  "detail": "The request payload is invalid.",
  "request_id": "req_xxx",
  "errors": []
}
```

客户端可以传 `X-Request-ID`；未传时 StaffDeck 自动生成，并在响应头和错误体中返回。

### Webhook 验签

Webhook 请求包含：

```http
X-StaffDeck-Event-ID: evt_xxx
X-StaffDeck-Timestamp: 1785811200
X-StaffDeck-Signature: v1=<hex-digest>
```

签名内容为：

```text
HMAC-SHA256(webhook_secret, timestamp + "." + raw_request_body)
```

接收方应校验时间戳窗口、签名，并以 Event ID 去重。

## 当前版本边界

- 列表响应使用 `data`/`next_cursor` 结构，但部分接口目前仍固定返回 `next_cursor: null`。
- ETag 和幂等优先覆盖核心写入链路，尚未覆盖每一个管理接口。
- v1 不开放模型供应商密钥、渠道机器人凭证、用户账号和数据库管理。
- 删除操作默认归档；不提供不可恢复的物理删除。
- 公共 API 不输出原始模型 COT，只提供可审计的结构化执行事件。
