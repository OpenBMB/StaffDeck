import json
import os as _os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Skill Agent Loop Service"
    database_url: str = "sqlite:///./skill_agent_loop.db"
    app_secret: str = "change-me-in-development"
    demo_model_base_url: str = "http://localhost:52010/v1"
    demo_model_name: str = "qwen3.6-27b"
    demo_model_api_key: str = ""
    model_api_timeout_seconds: float = 600.0
    # 新建/编辑模型时可选用的固定模型列表（JSON 数组字符串）。
    # 例如：MODEL_PRESETS='["gpt-4o","gpt-4o-mini","qwen-max","qwen-plus","deepseek-v3","claude-sonnet-4-5","gemini-2.5-pro"]'
    # 未配置时使用下方默认内置列表，保证前端下拉始终有可选值。
    model_presets: str = '["qwen3.7-plus", "deepseek-v4.1-flash", "qwen3.8-27b"]'
    # 消费组「归属」业务字段的可选值（JSON 数组字符串），与阿里云接口无关。
    # 例如：CONSUMER_GROUP_OWNERS='["重庆项目","复星总部IT","Club Med"]'
    # 未配置时使用下方默认内置列表，保证前端下拉始终有可选值。
    consumer_group_owners: str = '["重庆项目", "总部IT", "Club Med"]'
    model_thinking_mode: str = ""
    model_thinking_models: str = ""
    # Laya 决策服务（Convai Laya Decision API，非自回归决策头）。前端「决策助手」
    # 一律经后端代理调用：该服务未挂 CORS 中间件（OPTIONS 直接 405），浏览器直连
    # 会被预检拦掉；同时地址属服务端内网，不应出现在前端产物里。
    laya_predict_url: str = "http://8.153.146.109:8080/predict"
    laya_timeout_seconds: float = 60.0
    # ---- Laya 决策头接入 SOP 走向决策 / 知识路由（已转正式启用，开关已下线）----
    # 2026-10-26 定案：两条旁路长期跑通、影子模式一致率验收完成，不再保留
    # 「启用 / 影子」两个开关，构造处固定 enabled=True、shadow=False（真正采纳）。
    # 只剩下面这些调参项；要临时止血请改 laya_predict_url 或 short-timeout，
    # 而不是关开关（关了等于让旁路永久空转，历史教训见 docs/config-flags-audit.md）。
    # choice/score 赢家概率、noul 的 max(p,1-p)，低于该值一律回退主模型。
    laya_min_confidence: float = 0.7
    # 路由专用短超时：与页面「决策助手」的 60s 分开，避免拖慢对话链路。
    laya_sop_timeout_seconds: float = 6.0
    # 连续失败达到该次数后本帧熔断，后续节点直接回退 LLM。
    laya_sop_circuit_breaker_failures: int = 3
    # 知识路由：候选数超过该值时直接回退 LLM：Laya 逐候选 noul 需 ceil(N/30) 次调用，
    # 多跳可能比一次 LLM 路由还慢。
    laya_knowledge_max_candidates: int = 30
    # 单次 /predict 携带的问题数上限（≤ 上游 MAX_QUESTIONS=30）。
    laya_knowledge_questions_per_call: int = 30
    # 知识路由专用短超时，与 SOP 旁路、页面「决策助手」60s 各自独立。
    laya_knowledge_timeout_seconds: float = 6.0
    # ---- 证据级语义过滤（2026-12-07，先影子）----
    # 问题：小候选短路会让「全部文档 / 全部桶」直接进候选，词法分又分不清
    # 「电脑键盘」和「电脑端 Outlook」——实测问键盘失灵时，Outlook 手册的 chunk
    # 拿 2.40 分越过 2.0 下限进了证据包（榜首 17.58），3 条证据里 2 条无关。
    # 做法：对已选出的 ≤max_chunks 条证据候选跑一次 Laya 逐候选 noul
    # 「是否与问题相关」，只让 P>=laya_min_confidence 的进证据包；Laya 不可用 /
    # 超时 / 低置信时保持原行为，绝不影响主链路。
    # 先影子（只算不采纳）：把 would_keep / peak / 耗时写进 route_trace 与日志，
    # 人工抽检一轮后再把 shadow 关掉真正采纳。
    knowledge_laya_chunk_filter_enabled: bool = True
    knowledge_laya_chunk_filter_shadow: bool = True
    # 全都没过置信线时的保底：峰值 >= 该值就留概率最高的一条，否则判定
    # 「本轮证据都不相关」并返回空证据（交给现有的联网/拒答链路）。
    knowledge_laya_chunk_filter_keep_one_peak: float = 0.5
    # 对外可访问的站点基址（`PUBLIC_BASE_URL`），用于生成开放 API 的调用示例。
    # 部署在域名 / 公网 IP 后面时填它，决策助手页面「API 接入」里的示例就会用该地址；
    # 留空则前端回退成浏览器当前 origin（本地开发即 http://127.0.0.1:5173）。
    public_base_url: str = ""
    tool_timeout_seconds: float = 8.0
    # ---- 个人微信渠道（腾讯 iLink 协议）----
    # 渠道凭证加密密钥：留空时由 APP_SECRET 派生（仅开发兜底）。
    # 生产必须显式配置，否则换 APP_SECRET 会导致历史 bot_token 全部无法解密。
    channel_secret: str = ""
    # iLink 接入基址。协议只允许官方域，落库前会做白名单校验。
    wechat_ilink_base_url: str = "https://ilinkai.weixin.qq.com"
    # 是否在该进程内启动长轮询线程。多副本部署时应只在一个进程开启，
    # 否则同一 bot_token 会有多个消费者抢同一游标。
    wechat_polling_enabled: bool = True
    # 转人工静默超时（2026-11-20）：人工回复后这么久用户没再说话，就自动结束
    # 人工协助、把会话交回数字员工，并在微信里补一句说明。0 = 关闭该行为。
    wechat_handoff_idle_minutes: int = 30
    # ---- WorkBuddy 账号授权（转发 workbuddy2api-panel 设备流）----
    # 面板内网地址。只允许内网访问：面板的 /internal/v1/oauth/* 是免鉴权入口，
    # 一旦出公网，任何人往账号池里加号都不会被拦。
    workbuddy_panel_base_url: str = "http://localhost:7860"
    # 单次转发超时（秒）。start 要等上游 auth/state，poll 要等 codebuddy 换 token，
    # 都不是秒回的端点；10s 足够，再长前端 5s 轮询会叠请求。
    workbuddy_panel_timeout_seconds: float = 10.0
    # ---- 互联网检索（内部 web_search 能力）----
    # 部署级总闸：False 时 web_search 能力从所有冻结清单中消失，
    # 即使本轮请求带 web_search=True 也不可用（企业内网禁外联用）。
    # 默认 True = 跟随每轮开关（聊天输入框 / 公开 API 参数），那才是
    # 用户点名的「默认关闭、打开则启用」的开关本体。
    web_search_default_enabled: bool = True
    # 单次检索最多返回条数。给模型的引用与正文里都要带来源，条数过多会挤
    # 掉知识库证据的预算，8 条是实测够用且不淹没上下文的值。
    web_search_max_results: int = 8
    # 单次 HTTP 超时（秒）。Bing 中国站实测 0.3~1.2s；设 12s 是为了容忍
    # 内网 egress 代理与跨境线路抖动，同时不让一轮对话卡太久。
    web_search_timeout_seconds: float = 12.0
    # 引擎降级顺序（逗号分隔）。前面的失败或有效结果不足才降级到下一个。
    web_search_engines: str = "bing,baidu_news,so360,sogou"
    # 是否还原百度/搜狗的中转跳转链（每条多一次请求）。关掉能让引用里只有
    # 跳转链，一般不建议关。
    web_search_resolve_redirects: bool = True
    a2a_task_timeout_seconds: float = 600.0
    a2a_poll_interval_seconds: float = 0.5
    tool_base_url: str = "http://localhost:5173"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    general_skill_runtime_python: str = ""
    general_skill_runtime_venv: str = ""
    general_skill_runtime_packages: str = "requests,httpx"
    # Keep runtime dependency installation enabled so published skills can
    # provision their declared baseline libraries on first use. Deployments
    # can still disable it explicitly for locked-down environments.
    general_skill_runtime_auto_install: bool = True
    general_skill_pip_index_url: str = ""
    general_skill_pip_timeout_seconds: int = 180
    general_skill_network_install: bool = True
    public_api_enabled: bool = True
    public_api_key_pepper: str = ""
    public_api_idempotency_ttl_seconds: int = 60 * 60 * 24
    public_api_retention_days: int = 30
    public_api_webhook_timeout_seconds: float = 10.0
    public_api_webhook_max_attempts: int = 6
    # ---- LDAP / AD 域登录 ----
    # 开启后登录优先走域认证：先用服务账号检索用户 DN，再用该 DN + 用户口令 bind 校验，
    # 成功后把域账号信息（显示名/邮箱/部门）同步到本地 users 表（无则新建、有则更新）。
    ldap_enabled: bool = False
    # 域控地址，形如 ldap://10.58.140.10:389 或 ldaps://10.58.140.10:636
    ldap_server_url: str = ""
    # 检索根：多个 OU 用 "|" 分隔，如 "OU=A,DC=fosun,DC=com|OU=B,DC=fosun,DC=com"
    ldap_base_dns: str = ""
    # 域名（fosun.com）：无服务账号时用 userPrincipalName（user@domain）直连 bind
    ldap_domain: str = ""
    # 服务账号（建议配置，用于检索用户 DN）；留空时回退为 UPN 直连 bind
    ldap_bind_dn: str = ""
    ldap_bind_password: str = ""
    # 用户检索过滤模板，{username} 占位（默认支持 sAMAccountName / userPrincipalName / mail 三种登录名）
    ldap_user_filter: str = "(|(sAMAccountName={username})(userPrincipalName={username})(mail={username}))"
    ldap_attr_username: str = "sAMAccountName"
    ldap_attr_display_name: str = "displayName"
    # 部门字段：可填多个，逗号分隔，按顺序取第一个非空值（如 "department,company,division"）
    ldap_attr_department: str = "department"
    # 上述属性都为空时，是否从 DN 的 OU 段解析部门（取最靠近 CN 的那个 OU）
    ldap_department_from_dn: bool = True
    # DN 回退时跳过的 OU（逗号分隔）：如解析到的是集团名这类粗粒度组织，可填在此处
    ldap_department_dn_exclude: str = ""
    ldap_timeout_seconds: int = 8
    # 域账号首次落库时的默认角色
    ldap_default_role: str = "member"
    # LDAP 未命中或不可用时是否回退本地口令（关=强制只走域认证）
    ldap_local_fallback: bool = True

    # ---- Redis（可选底座：缓存 / 分布式锁）----
    # redis_host 留空 = 完全禁用，所有涉及点回退现状行为（无缓存 / PG advisory 锁）。
    # 例外：WorkBuddy 账号绑定（app/workbuddy/store.py）依赖 Redis 记录「谁绑了哪个号」，
    # 未配置时该功能返回 503，不会静默放行（否则会重复往面板账号池里加号）。
    redis_host: str = ""
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str = ""
    # 阿里云 APIG 读端点同步节流 / 用量缓存 TTL（秒）
    aigw_cache_ttl_seconds: int = 30
    # connector 进程锁（Redis 模式）的 TTL 与续期间隔（秒）；
    # 持锁进程崩溃后锁在 TTL 内自动过期，替代 PG advisory lock 的僵死连接问题
    connector_lock_ttl_seconds: int = 30
    # 知识路由决策缓存 TTL（秒）。知识库写路径会按库精准失效，此值仅作兜底，
    # 因此默认给 12 小时以拉高命中率；漏失效时最长 12 小时后自动新鲜。
    knowledge_route_cache_ttl_seconds: int = 12 * 3600
    # Planner 词法快速路径（2026-09-16，2026-10-26 已固化，开关下线）：
    # 当结构性上下文排除了所有路由可能（无 SOP、无 pending 任务、非团队/定时、
    # 无待补槽）时，直接合成 answer_only 计划，跳过 planner LLM（实测省 12-15s）。
    # 已长期稳定运行 40 天，判定逻辑与守卫见 app/core/plan/planner_fastpath.py。
    # Planner 会话续跑短路（qa-optimization I6 增量，2026-10-26）：fast path 只覆盖
    # 「无任何 SOP」的员工；有 SOP 时短追问仍会白走一次 planner LLM（S5 场景实测
    # ~5s）。当无活跃 SOP/待处理任务/待补槽、有对话历史、消息 ≤20 字、且不命中任何
    # SOP trigger_intents 关键词时，直接合成 answer_only 计划。出问题置 False 回滚。
    planner_followup_shortcircuit_enabled: bool = True
    # 记忆捕获跳过无信息轮（qa-optimization I5，2026-10-26）：寒暄（is_smalltalk 词典）
    # 与「无槽位写入、无 handoff、无结构化结果」的纯问答轮不再入队 memory.capture
    # （此前 96 次/7 天、每次 ~3K tokens）。显式记忆请求（消息含「记住」等）永不跳过。
    memory_capture_skip_uninformative_enabled: bool = True

    # ---- 定时任务调度后端（PG 主源 + Redis 仅执行触发）----
    # "rq" = 独立 rq worker 进程经 Redis 调度（默认）；"poll" = 进程内轮询线程（旧实现）。
    # 切回旧实现只需把此值改为 "poll" 并重启，业务代码零改动。
    scheduler_backend: str = "rq"
    scheduled_task_queue: str = "scheduled_tasks"
    scheduled_task_job_timeout_seconds: int = 600
    # SOP 边条件离线编译队列。跑在同一个 rq worker 进程上（见 rq_worker），
    # 但用独立队列名，方便单独扩容 / 观察积压；Redis 不可用时自动降级为
    # 进程内异步队列（app.async_jobs），编译永远不会阻塞用户请求。
    skill_compile_queue: str = "skill_compile"
    skill_compile_job_timeout_seconds: int = 600
    # 知识库文档入库队列。入库是分钟级长任务（解析 + 两次 LLM + 切片落库），
    # 必须离开 web 进程：否则 4 线程的进程内 AsyncJob 池会被长任务占满，其它
    # 后台工作要排队到分钟级才轮到，进程重启还会直接切断正在跑的任务。
    # 跑在同一个 rq worker 进程上（见 rq_worker），独立队列名便于观察积压；
    # 想让入库不占用定时任务的消费能力，多起一个 `uv run rq-worker` 即可。
    knowledge_ingest_queue: str = "knowledge_ingest"
    # 单次入库的 rq job 超时。LLM 两阶段已收紧到最坏 330s（见 output_policy），
    # 但 PDF/DOCX 解析与切片在大文档上仍可能到十分钟级，故给 30 分钟上限——
    # 上限必须明显大于正常耗时，否则 rq worker 会 kill 掉一个其实仍在正常
    # 推进的任务，把「跑得慢」变成「跑失败」。
    knowledge_ingest_job_timeout_seconds: int = 1800
    # 聊天 PDF 附件云端解析队列（MinerU）。50 页扫描件实测 ~46s，网络抖动留
    # 足余量；超时上限同样必须明显大于正常耗时（轮询兜底 10 分钟 + 上传下载）。
    attachment_parse_queue: str = "attachment_parse"
    attachment_parse_job_timeout_seconds: int = 900
    # MinerU 云端单文件解析的轮询上限（秒）；超时视为失败，前端给出可重试提示。
    attachment_parse_poll_timeout_seconds: int = 600

    # MinerU 开放平台 Bearer Token（https://mineru.net）。注意历史上 .env 曾误拼
    # 为 MINUERU_TOKEN；mineru_client 会同时兼容两个键名，新环境请统一 MINERU_TOKEN。
    mineru_token: str = ""
    mineru_api_base: str = "https://mineru.net"

    # ---- Indra OCR 服务（Agent 广场「OCR 助手」）----
    # 契约见仓库根目录 indra.md：POST {base}/v1/ocr，multipart 上传，需 X-API-Key。
    # 必须经后端代理：密钥不能进前端产物，且内网地址浏览器也连不上。
    # 默认值对齐 indra.md 里的本地样例地址；生产环境用 INDRA_OCR_BASE_URL 覆盖。
    indra_ocr_base_url: str = "http://127.0.0.1:8000"
    indra_ocr_api_key: str = ""
    # 扫描件按页识别，一本 200 页的 PDF 可能要几分钟，超时给得比普通接口宽。
    indra_ocr_timeout_seconds: float = 300.0
    # 单次请求的文件数与单文件体积上限：先在服务端挡住滥用，别让上游被打满。
    indra_ocr_max_files: int = 10
    indra_ocr_max_file_mb: int = 50
    # 扫描件 PDF 入库兜底（2026-10-27）：pypdf 只能抽「文字层」，影印/扫描件抽不出
    # 任何字符时直接报「文档没有可用文本内容」。开启后，PDF 文字层为空（或字符数
    # 低于 knowledge_ocr_min_text_chars）时自动改用 Indra OCR 逐页识别再入库。
    # 依赖 indra_ocr_base_url 可达；不可达时退回原有报错，不影响其他格式。
    knowledge_ocr_fallback_enabled: bool = True
    # 知识库配图的兜底追加（2026-11-13）：模型一次都没引用证据里的图时，把
    # 答案**引用了的那几段**的图按序补在末尾（2026-12-07 起只认 [n] 引用，
    # 无引用不补，见 turn_knowledge._answer_grounding）。关掉后只保留「模型
    # 主动引用」这一条路径——适合图文弱的库，避免每段回答都被配上无关截图。
    knowledge_image_appendix_enabled: bool = True
    # 文字层字符数低于此值即判定为「无有效文字层」而走 OCR。纯数字页/封面页
    # 往往只有几十个字符，给 80 的门槛既能跳过空扫描件，又不误判正常短文档。
    knowledge_ocr_min_text_chars: int = 80
    # OCR 识别页数上限（0 = 不限）。扫描件页数多时 OCR 很慢，超限只识别前 N 页
    # 并在正文末尾标注，避免一本几百页的标书把 worker 占满。
    knowledge_ocr_max_pages: int = 300

    # ---- Agent 广场（定制 Agent 清单 / 使用权限）----
    # 前端 `agent-catalog.json` 的路径：后端也读同一份文件做接口级权限校验
    # （见 app.security.agent_app_access）。留空时按「backend/config →
    # frontend-enterprise/src/data → 打包 _MEIPASS/config」顺序探测；
    # 部署环境清单不在上述位置时用本项显式指定。
    agent_catalog_path: str = ""

    # ---- OTA 渠道评价分析（Agent 广场「ota-review」）----
    # 功能键是一等公民：贯穿配置文件 features key、用量表、API 响应与日志。
    ota_review_feature_key: str = "ota-review"
    # 标签库产物路径。留空 = backend/config/ota_tag_catalog.v1203.json。
    # 该产物由 scripts/build_review_tag_catalog.py 从 Excel 生成并随代码提交；
    # 运行期**只读它**（不读 xlsx），并按 mtime 热重载。
    ota_review_catalog_path: str = ""
    # 覆盖配置文件里的 temperature。None = 以配置文件的值为准（默认 0）。
    # 打标是确定性任务，正常不需要改这一项。
    ota_review_temperature: float | None = None
    # 单批上限。超过直接 400 INVALID_REQUEST，由前端分批。
    ota_review_max_batch: int = 200
    # 单条原文上限（字符）。超长截断并在结果里标 truncated，不报错。
    ota_review_max_chars: int = 1500
    # 单条最多标签数（1..6）。6 是业务硬上限，配置只允许收紧。
    ota_review_max_labels: int = 6
    # 批量打标的线程数。默认 6：再多只是把网关打满，单条延迟反而更长。
    ota_review_concurrency: int = 6
    # 一次 LLM 批量调用装多少条评价（条数）。默认 20（用户拍板）：
    # 多条评价塞进一次 user message（items 数组），省 N-1 次往返与并发排队，
    # 并让 provider 的 prefix cache 持续命中 system prompt。
    # =1 仍保留为等价性护栏与回退分支：逐字等价于既有逐条路径（user message
    # 仍是 {"text": ...}），配置不变时行为零变化。
    ota_review_prompt_batch_size: int = 20
    # 批内待送文本累计字符兜底（拼批时累计超限即提前切批），防止单批 payload
    # 过大导致 provider 拒绝或超时。单条超长仍按 ota_review_max_chars 先截断。
    ota_review_prompt_batch_chars: int = 6000

    # ---- OTA 评价 Excel 导入 / HEARTS 同步（v2 增量）----
    # 导入分析走与定时/知识入库同构的 rq 队列，Redis 不可用自动降级 app.async_jobs。
    ota_review_import_queue: str = "ota_review_import"
    # 单份导入的 worker 上限：按 max_batch 分批跑 LLM，十分钟级任务的兜底上限。
    ota_review_import_job_timeout_seconds: int = 1800
    # 单文件 20MB / 单文件 5000 行：超过直接在上传接口报 400，不进解析。
    ota_review_import_max_bytes: int = 20 * 1024 * 1024
    ota_review_import_max_rows: int = 5000
    # 单租户同时运行的导入任务数。挡住「一次拖 10 个文件」把 worker 占满。
    ota_review_import_max_running_per_tenant: int = 3
    # HEARTS 集成配置路径。留空 = backend/config/integrations.json；
    # 真实文件 gitignored，入库模板是 integrations.example.json。
    ota_review_integrations_path: str = ""

    model_config = SettingsConfigDict(
        env_file=_os.environ.get("ULTRARAG_DOTENV", ".env"),
        env_file_encoding="utf-8", extra="ignore",
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def normalized_tool_base_url(self) -> str:
        return self.tool_base_url.rstrip("/")

    @property
    def general_skill_runtime_package_list(self) -> list[str]:
        return [item.strip() for item in self.general_skill_runtime_packages.split(",") if item.strip()]

    @property
    def model_preset_list(self) -> list[str]:
        """解析 MODEL_PRESETS 为模型名列表，忽略空项与非法 JSON。"""
        try:
            items = json.loads(self.model_presets or "[]")
        except (ValueError, TypeError):
            return []
        return [str(item).strip() for item in items if str(item).strip()]

    @property
    def ldap_base_dn_list(self) -> list[str]:
        """LDAP_BASE_DNS 按 "|" 切分为检索根列表，忽略空项。"""
        return [item.strip() for item in (self.ldap_base_dns or "").split("|") if item.strip()]

    @property
    def ldap_department_attr_list(self) -> list[str]:
        """LDAP_ATTR_DEPARTMENT 按 "," 切分为部门候选属性（按顺序取第一个非空值）。"""
        return [item.strip() for item in (self.ldap_attr_department or "").split(",") if item.strip()]

    @property
    def ldap_department_exclude_list(self) -> list[str]:
        """DN 回退解析部门时要跳过的 OU（忽略大小写比较）。"""
        return [item.strip().lower() for item in (self.ldap_department_dn_exclude or "").split(",") if item.strip()]

    @property
    def consumer_group_owner_list(self) -> list[str]:
        """解析 CONSUMER_GROUP_OWNERS 为归属列表，忽略空项与非法 JSON。"""
        try:
            items = json.loads(self.consumer_group_owners or "[]")
        except (ValueError, TypeError):
            return []
        return [str(item).strip() for item in items if str(item).strip()]

    @property
    def web_search_engine_list(self) -> list[str]:
        """解析 WEB_SEARCH_ENGINES 为引擎名列表，忽略空项。"""
        return [item.strip().lower() for item in (self.web_search_engines or "").split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
