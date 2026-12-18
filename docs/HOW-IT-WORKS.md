# Codex Router 工作原理

Codex Router Lite 只包含一个本地 Node 路由器。Codex 继续使用内置的 `openai`
服务商，但由路由器管理的 `openai_base_url` 指向本地路由器。默认安装不写入
`model_catalog_json`，因此 Codex 继续使用并自行更新官方模型目录。路由器根据请求
中的模型 slug、子代理元数据、加密协作内容及主代理路由设置选择上游。

## 请求流程

```mermaid
sequenceDiagram
  participant C as Codex
  participant R as src/router.mjs
  participant N as 原生 Codex 后端
  participant W as WLB Relay
  participant S as SuperGPT

  C->>R: 携带 caller URL 的 Responses 请求
  alt 已识别的子代理显式指定第三方模型，或第三方模型请求携带加密协作内容
    Note over R: 本地拒绝，不访问上游
  else 已识别的原生 GPT 子代理、含加密协作内容的原生 GPT 请求或主代理选择官方
    R->>N: 白名单 Codex 请求头和原生模型
    N-->>R: Responses 响应或数据流
  else GPT 主代理 + route wlb
    R->>W: 同名 GPT 模型和 WLB 密钥
    W-->>R: Responses 响应或数据流
  else GPT 主代理 + route supergpt
    R->>S: /v1/responses、同名 GPT 模型和 SuperGPT 密钥
    S-->>R: Responses 响应或数据流
  else wlb-relay/*（旧命名空间，不含加密协作内容）
    R->>W: /responses、上游 GPT 模型和 WLB 密钥
    W-->>R: Responses 响应或数据流
  end
  R-->>C: 响应或数据流
```

`src/start.mjs` 监督这一个路由器子进程，并以 30 秒为启动预算等待健康检查通过。
监督器使用自适应单次探针超时（最多 10 秒），最后一次探针可能越过启动预算；
服务管理器使用的 `src/router-health.mjs` 才会按整体剩余时间截短每次探针。
成功响应会排空响应体以保持连接可复用；路由器对客户端连接池使用 120 秒 keep-alive，并为中途
断流写入独立的 usage 标记。收到 `SIGINT`/`SIGTERM` 时，路由器停止接收新请求，
在途请求最多 drain 2 秒；已开始的 SSE 会收到本地重启 terminal error 后 clean EOF，
尚未发送响应头的请求返回 503。`src/start.mjs` 的强杀 backstop 会覆盖 drain 和 flush
窗口；`MODEL_ROUTER_SHUTDOWN_DRAIN_MS` 可调整 drain 时长。它还为 Node 的 `fetch`
提供代理环境：默认固定使用 `http://127.0.0.1:7897`，不预先探测端口监听；
显式 `HTTPS_PROXY`、`https_proxy`、`HTTP_PROXY`、`http_proxy` 按此优先级覆盖。
`NO_PROXY` 保留已有自定义值，并补入 `127.0.0.1`、`localhost`、
`codex.wlbclub.com` 和 `api.supergpt.dev`，
官方请求走代理，两个第三方默认 DIRECT（直连）。`CODEX_ROUTER_PROXY_PORTS`
已退役，旧配置请改用 `HTTPS_PROXY`；删除定时探测和端口变化自动重启，代理环境
变更后需重启 Router。子进程启动、健康检查及退出/信号清理保持原语义。请求路径中没有
网关、API 转发器、Python 进程、OAuth 流程、托盘应用或更新器。仓库根目录另有可选的
`mimo-token-monitor/` Python/PyQt6 桌面监控子项目；它通过 `codex-router.ps1 monitor`
或 `bin/model-router codex monitor` 单独启动，不由 `src/start.mjs` 导入，也不参与 Node
路由服务生命周期。

Windows 后台服务由 `src/service-windows.mjs` 通过计划任务管理。后台启动的
`src/start.mjs` 会将监督进程 PID 原子写入 `service.pid`；停止或重启时，服务管理器
先按已登记的 VBS 启动器（兼容旧 CMD wrapper）核对 Node 可执行文件和完整的
`src/start.mjs` 命令行，再结束整个进程树；不会把当前 CLI 的 Node 路径强加给后台。
未知启动器格式拒绝识别，重新安装先停止旧启动器的进程，再写入新启动器。
`status` 只读，即使没有核验到进程也不删除 PID 文件。Windows
无法跨进程投递 `SIGTERM`，因此停止先写入 `shutdown.request` 触发与重启信号相同的
排空流程，等监督进程在 drain/flush 窗口内退出，超时才走强杀兜底；路由器启动时会
清理残留的请求文件，避免上次停止的遗留让新实例一启动就关闭。`start`/`restart` 会
等待 `/health` 通过后才返回就绪。旧启动器
没有 PID 文件时，只按精确的 `wscript -> cmd -> start.mjs` 父子链查找一次，避免误杀
无关的 Node 进程，也避免旧路由器继续占用 4102 端口。进程查询优先 `pwsh.exe`，
失败时回退 `powershell.exe`；任务状态使用 Task Scheduler COM。计划任务停止查询
及 PowerShell 回退共用 10 秒截止时间，未知状态或超时均停止后续启动；单次外部
命令最多 15 秒。通用入口 `src/service.mjs` 异步等待平台子进程，以保持服务操作锁续期。
Windows 的 `start`/`restart` 只由平台管理器执行最多 60 秒的就绪检查；`install`
和 POSIX 的 `start`/`restart` 由通用入口执行最多 60 秒的就绪检查。监督器自身的
30 秒启动预算检查仍保留，因此不能将所有启动调用都视为只有一轮健康检查。


## 桌面监控与迁移

`mimo-token-monitor/` 是同仓库内的 Windows Python/PyQt6 应用，保留 MiMo 套餐、WLB/GPT 用量、
SuperGPT 余额、托盘维护和 Claude HUD 快照。它以独立进程运行，操作 Router 时调用现有 Node 入口。
WLB 和 SuperGPT 查询每次刷新读取与 Router 共用的密钥；设置保存通过 stdin 调用 Router 的
`writeProviderCredential` / `enableProvider`，沿用原子写入和私有 ACL，不把 Key 放进命令行或设置数据库。
首次启动迁移旧设置中的非空 Key 时，默认保留 Router 当前生效值（含环境变量覆盖）。
共享存储缺少 Key 时才写入旧值，值冲突时由用户选择，迁移只写入密钥并保留原供应商启用状态。
成功项清理旧字段，失败项保留供重试并提示错误。

Router 的 `usage-events.jsonl` 继续按实际转发的服务商和模型记账。JSON、SSE 和第三方摘要
共用 `normalizeTokenUsage`。可选字段 `cachedInputTokens`、`cacheWriteInputTokens`、
`reasoningOutputTokens` 记录上游明确给出的读缓存、写缓存、推理子项，零值保留，缺项不补。
输入或输出缺项时添加 `partialUsage`，不把不完整用量纳入费用计算。响应字节和自动选路不受影响。
普通 Responses 计量可额外记录 cacheStage。Router 在进程内根据实际线路、模型与线程标识（缺失时用 prompt_cache_key）
保留最近 4096 组的摘要。成功且有输入的首个零命中观测记为 load，后续零命中记为 miss，有读取记为 reuse。
日志中不写入会话键或摘要。无此标记时，分析仅将明确的正读取归入复用，零读取不推断首轮。

Responses 和压缩请求的计量事件还记录速度枚举。Router 仅读取请求和 JSON / SSE 响应中的
[`service_tier`（服务档位）](https://developers.openai.com/api/reference/resources/responses/methods/create)，
不注入、不改写该字段。SSE 可以分别回报档位与用量。第三方摘要取自真实上游，
不从 Router 合成的压缩响应推测。自动降级和手动回退各记一次线路尝试，内部重试次数仍记在 `retries`。

| 计量字段 | 含义 |
| --- | --- |
| `requestedSpeed` | 请求的 `fast` / `priority` 映射为 `fast`，`standard` / `default` 映射为 `standard`。省略为 `implicit`，显式自动或 null 为 `auto`。其他档位记为 `other` 或 `unknown` |
| `responseSpeed` | 上游响应的归一化档位，缺项时不写。该字段独立保留，不能单独证明官方套餐计费档位 |
| `speed` | 统计分组 `fast`、`standard` 或 `unknown`。官方按请求档位，第三方优先用明确的上游回报 |
| `speedSource` | 分组依据。分别为上游回报 `response`、请求档位 `request`、省略档位推断标准 `implicit` 或无法判定 `unknown` |

官方 `openai` 请求使用 `priority` 时，即使回报 `default` 仍归入快速。
[ChatGPT 登录的 Codex 可在服务端启用快速模式](https://github.com/openai/codex/issues/14204#issuecomment-4033184620)。
自动、其他或无法识别的请求档位归入未知。WLB / SuperGPT 沿用上游回报优先规则，无回报或仅回报 `auto` 时再看请求。
Flex、Scale、Ultrafast 等不合并进快速。不根据耗时或当前设置猜测，不写入原始档位字符串。

Router 回读和悬浮窗重新分析时均从 `requestedSpeed`、`responseSpeed` 重算分组，历史文件保留原样。
仅在勾选「补查本地会话」时，悬浮窗还可对缺失请求档位的官方旧记录进行[本机匹配](../mimo-token-monitor/README.md#速度对比)。
会话推断只存在于分析结果，不修改请求字段和上游回报，不参与第三方速度判定。
监控器独立读取日志，以额度快照区间对账，详见[统计分析说明](../mimo-token-monitor/README.md#token-与额度分析)。

合并布局默认跳过启动代码同步。托盘「检查并更新代码…」先展示 Router 核心和监控器的变更范围，
确认后核对远端提交 SHA，并仅在干净工作区执行快进更新。

启动方式、Python 依赖、旧独立仓库备份与本地数据边界见 [监控器说明](../mimo-token-monitor/README.md)。
从旧目录切到新目录时继续使用同一个 `MIMO_TOKEN_MONITOR_DATA_DIR`，不迁移或覆盖 Cookie、设置和浏览器资料。

## 官方目录与旧模型目录

`src/model-registry.mjs` 从 `config/` 加载两个服务商描述文件及已有模型片段，并验证
服务商 ID、带命名空间的 slug、上游模型名称和已列出的元数据。服务商必须显式声明
`protocol: openai-responses`；旧 Chat/Anthropic 网关协议及其协作工具转换已退役。
自定义注册表若遗漏协议，仅在上游已原生支持 Responses 时补入该字段；其他协议
需要更换兼容的 Responses 服务。仅支持以下服务商：

| 服务商 | 基础 URL 来源 | 凭据文件 |
| --- | --- | --- |
| `wlb-relay` | `config/wlb/wlb.json` | `wlb-api-key.secret` |
| `supergpt-relay` | `config/supergpt/supergpt.json` | `supergpt-api-key.secret` |

本项目不提供模型元数据更新或静态目录生成入口，也不向 Codex 写入
`model_catalog_json`；官方模型选择器由 Codex 自己维护。设置或删除服务商密钥
仅修改凭据及服务商启用状态，不再捕获或重建模型目录。

WLB 的三个命名空间 slug 保留给已有目录或直接请求；原生 GPT
全局路由继续使用官方选择器中的模型名。已有的 `native-models.json` 和
`merged-models.json` 仅保留兼容读取，不会由本项目更新或自动删除。

如果仍使用本安装管理的旧目录配置，重新执行 `codex-router.ps1 enable`
（POSIX：`bin/enable`）移除该配置，再完全重启 Codex。用户自有的目录配置仍受
保护，安装器不会覆盖。`features` 表名、`multi_agent_v2` 键名和其子表支持裸名、
双引号与单引号写法，重复启用及关闭保留原有设置，不重复注入定义。

## 路由和凭据

Router 在验证 caller 后，对旧 `/pi` 与其子路径直接返回 HTTP 410（`pi_route_retired`）。
旧安装的用户可用 `pi status` 检查本地端点，用 `pi disable` 恢复 Pi 自己的配置，再于下次正常启动 Pi 时加载。
这两个迁移命令独立于 Codex 的主代理和子代理路由。

`src/gpt-route.mjs` 将主代理选择写入 `gpt-route.json`。主代理支持 `official`、`wlb`、
`supergpt` 和 `auto`，文件不存在时默认使用 `official`。设置对所有任务共享，从下一次普通主代理请求起生效。使用
`wlb` 或 `supergpt` 时，`src/router.mjs` 将请求中的 `gpt-*` 模型名原样发送给对应
服务商，不依赖旧静态模型名单；SuperGPT 不新增旧命名空间模型条目。官方新增模型
无需修改 Router，模型可用性取决于上游及 API key 分组；上游不支持时返回其错误。在手动模式下，只有主代理的
WLB 请求明确额度耗尽时，才自动保存主代理路由为 `official`，默认立即以原始 Codex 身份重发
当前尚未输出的请求；后续 GPT 主代理请求也走官方。普通限流、认证失败、套餐不包含
API 和已开始输出的流不切换；没有非空官方 `Authorization` 或状态保存失败时不访问
官方。状态损坏或 owner 校验失败时停止切换并报告错误。显式 `wlb-relay/*`
保持原语义；子代理请求不触发自动回退，也不改写主代理状态。主代理额度恢复后需手动运行
`route wlb`。路由文件保持
version 1，并在每次写入时生成新 revision，兼容没有 revision 的旧文件。手动设置
和自动回退共用跨进程锁；回退在锁内核对请求发出时的 route/revision。Windows
在锁内异步设置临时文件的私有 ACL，优先 `pwsh.exe`，失败时回退 `powershell.exe`，
两次尝试共用 10 秒预算；取消或权限设置失败时不替换原状态，并清理临时文件。期间手动
切至 official 后，旧请求读取当前选择并向官方重发，不改写 revision；切至 SuperGPT 或
重复选择 WLB 后，旧请求返回原错误且不覆盖新状态。等待可通过
`CODEX_ROUTER_WLB_FALLBACK_DELAY_MS` 调整，接受 0 至 30000 毫秒的整数，其他值使用
默认 0。客户端取消会终止等待；路由器关闭后不会再向官方重发。这个等待发生在
路由器内，不修改 Codex 客户端的重连间隔；更新源码后需重启服务。正在执行的任务中途切换服务商可能带来
历史上下文兼容风险。SuperGPT 错误直接返回，不使用 WLB 专属回退或修改路由状态。
首次新增服务商配置需重启 Router，之后主代理的 `route official|wlb|supergpt|auto` 可热切换。
`route status` 与 `route subagent status` 只读，`--json` 仅由总状态命令支持。
旧子代理设置命令返回退役错误。`status --json` 的 `subagentRoute` 报告 `mode`、`effectiveMode` 均为 `official`，且 `retired` 为 `true`。

主代理可用 `route auto` 启用自动模式，按 **WLB → 官方 GPT → SuperGPT** 的顺序选择；
额度恢复后，后续请求自动回到最高可用档，配置模式始终保持 `auto`。WLB 读取原始 `1d` / `7d`
窗口，任一额度耗尽即跳过。GPT 同时监控 5 小时和周窗口：5 小时剩余 **≤10%** 或
周剩余 **≤5%** 时跳过；所有实际存在的窗口均高于阈值时才恢复，缺失窗口不参与判断。
Node Router 在请求到来时刷新额度，默认缓存 30 秒；没有整机常驻定时器，悬浮窗也不参与额度决策。
同一请求至多尝试三家、每家一次，只有明确额度失败且尚未输出时才继续降级，SuperGPT 为终点。
查询失败时保留已有档位；首次无法可靠判断则明确报错，不凭网络、认证或普通限流错误猜测额度。
无法定档而返回 503 时，路由器记录脱敏的 `auto-route unavailable` 日志，包含模型和错误链。
`codex-auto-review` 模型使用官方后端。

`status --json` 在自动模式返回 `gptRoute.mode="auto"`、`effectiveMode` 和脱敏的
`auto` 诊断；首次请求前有效档位可能为 `null`。状态查询只读，不主动触发额度刷新。

已识别的原生 `gpt-*` 子代理固定走官方。识别依据为 `x-openai-subagent`（忽略明确的
`false`/`0`）、有效的 `x-codex-parent-thread-id` 或线程 rollout 中的 `source.subagent.thread_spawn`。
rollout 缺失或首行未写完时，后续请求会重新识别。原生 GPT 请求携带加密协作内容时也只走官方，
即使主代理选择了第三方或自动路由。旧 `subagent-route.json` 可保留，Router 会忽略它。
显式第三方模型遇到已识别的 Codex 子代理或加密协作内容时，Router 在本地拒绝请求。这些规则同时覆盖
`/responses`、`/responses/compact` 和 `/responses` 内以 `compaction_trigger` 触发的
压缩 v2；没有独立的 `/responses/compact/v2` 端点。主代理 WLB 额度耗尽转官方同样覆盖
这三种请求，并从原始请求重建官方请求体，保留原端点、模型、工具及官方身份，复用
原生历史清理；WLB 密钥不会带到官方。官方返回错误时直接透传，不循环切换。

官方路由使用白名单 Codex 请求头并保留客户端 `Authorization`，将请求转发给原生
Codex 后端。普通主代理选择 `wlb` 或 `supergpt` 时注入对应密钥并使用同名 GPT 模型。独立的 `/alpha/search` 搜索
请求和图片请求也只会转发给原生后端，并且必须
携带非空的 `Authorization`，否则本地直接返回 `401`，不访问上游。原生 SSE
已经观察到 `response.completed` 后，即使客户端紧接着关闭连接，也按 upstream status
和 Token usage 记录，不再误记为客户端取消或 `0`；尚未完成的 native 流仍记为客户端
取消。GPT-5.6 原生请求会删除旧兼容字段 `prompt_cache_retention`，不影响
`prompt_cache_options`。当会话从第三方模型切回原生 GPT 时，路由器只保留
`encrypted_content` 符合原生 `gAAAAA...` token 形状的 reasoning，并移除仅用于
输出的 `content`；没有原生加密上下文的外部 reasoning 会整项丢弃，避免
`store=false` 请求引用并未在 OpenAI 持久化的外部 `rs_*` item。对于带命名
空间的旧 slug，它会解析服务商，将模型名替换为 `upstreamModel`，
读取对应密钥，再使用服务商的 `Authorization` 请求头直接发送
`POST <provider base URL>/responses`。Codex 的账户和安装凭据不会发送给第三方
服务商。请求查询参数与安全白名单内的协议头会保留。供应商兼容由片段中的
`compatibility` 逐项开启；WLB / SuperGPT 显式保留已有的孤立结果折算、metadata 删除、
流式摘要压缩和错误翻译。完整转换清单及配置迁移见
[请求与响应转换审计](ROUTER-TRANSPARENCY.md)。`/responses/compact` 在开启
`summarizeCompaction` 时生成由路由器管理的续接摘要，摘要始终使用 `stream=true`。
摘要响应含 error、明确的非 completed 状态或空白
摘要时返回 502，不生成替换历史；省略 status 但摘要有效时仍兼容。部分中转即使
`stream=false` 也返回事件流：路由器先按 JSON 解析，失败后按有界 SSE 事件取
`response.completed` / `response.failed`，`error` 事件作为上游错误体交统一翻译
与脱敏，避免解析失败被误报成本地 502。未开启摘要兼容时使用原始 compact 端点或
trigger，并在 32 MiB 有界缓冲内验证有效 compaction 输出后原样交付响应；失败、
不完整、空结果返回 502。未知供应商压缩历史保持原项，Router 自有 `kcr1:` 摘要继续恢复。

供应商级 `compatibility.omitReasoningParameters=true` 会通过共享的顶层参数处理入口，
在普通、原生 compact 与摘要请求中删除 `reasoning` 和 `reasoning_effort`，input 中的
reasoning item 保留。该项默认关闭。旧 keyless 配置需按上游参数能力显式选择 true/false，
尚未设置时 Router 每次启动输出一次迁移提示；keyless 认证使用 `Bearer local` 占位值。
历史剔除逻辑的证据指向旧 LiteLLM 路径，实际直接 Responses 实现需按版本独立验证。

`GET /models` 和 `GET /v1/models` 始终使用官方身份透传到官方上游，并保留请求查询
参数和官方完整响应元数据；WLB 和 SuperGPT 路由不会把模型列表替换成本地简化目录。没有当前
Codex 登录身份时，这两个端点返回 `401`。

上游省略 `content-type` 时，`src/sse-prefix.mjs` 会在最多 512 bytes 的前缀内识别
SSE。字段名可跨 chunk，开头允许 UTF-8 BOM、注释和空行；探测期间缓存的原始字节会
按顺序交回响应处理器。Token 用量统计共用该判定，非 SSE
响应则保持原路径。`src/sse-events.mjs` 共用事件解析支持多行 `data:` 和 CR/LF/CRLF，
包括跨 chunk 的 CRLF；空行 CR 到达即交付事件，不等待后续字节。按固定块积累事件
避免逐 chunk 全量复制，单事件缓存上限 8 MiB。用量统计超限时释放已缓存原字节并
继续透传，跳过该事件解析，在下一事件恢复；未修改的事件始终保持原字节。第三方输入 Token 的兜底估算会扣除 `encrypted_content` 字符串值，
因为这些密文不是模型可见提示词；未知字段仍默认计入，保持向上估算。只有供应商显式
开启 `compatibility.estimateZeroInputTokens` 才会把估算值写回零用量响应，当前两家均未开启。
`CODEX_ROUTER_ZERO_INPUT_ESTIMATE=0` 继续作为强制关闭开关。

响应流以及错误体和压缩响应的缓冲读取连续 300 秒没有任何数据时，
路由器会取消上游读取。SSE 会收到固定的
terminal error；尚未开始的非 SSE 响应会返回 504。该空闲时限可通过
`CODEX_ROUTER_STREAM_IDLE_TIMEOUT_MS` 在 10 毫秒至 15 分钟之间调整，收到每个
chunk 后都会重新计时，因此不会限制持续输出请求的总时长。

普通及压缩请求的第三方上游错误响应体最多读取 64 KiB；路由器会在翻译为 Codex 错误前遮盖
Bearer、token、key、secret、caller capability、查询参数和控制字符，并把错误详情
限制为短文本。可解析的 quoted JSON 字段会替换字段值而保留合法 JSON，避免凭据或
上游内部信息进入客户端响应。

服务商密钥通常保存在受保护的状态目录中（默认为
`~/.codex/codex-router/`）。`provider-key set` 会写入密钥并启用该服务商；环境
变量密钥可供前台进程使用，但后台服务不会自动继承。SuperGPT 使用 `SUPERGPT_API_KEY`
和可选的 `SUPERGPT_BASE_URL`（默认 `https://api.supergpt.dev/v1`）；macOS Keychain
服务名为 `codex-router-supergpt`。应使用 API key，网页控制台 token 不能替代。持久化凭据只从普通文件读取，
符号链接、目录和读取失败的候选会被忽略；Windows 写入会用仅含当前用户
`FullControl` 的非继承 DACL 替换现有 ACL。

请求正文超限后，路由器停止缓存新字节并排空剩余请求，客户端断开仍可中止读取。
zstd 请求异步解压，帧头声明尺寸超出解压上限时提前返回 413；没有声明尺寸的帧仍受
解码器输出上限约束，畸形数据返回 400。该机制属于防御性加固，不能视为已确认修复
Windows 原生解码器崩溃。后台凭据 ACL 与服务管理的非交互 PowerShell 调用隐藏窗口。
compact 响应最多缓冲 32 MiB。数据到达时即检查上限，超限会立即取消上游流。

开启 `compatibility.orphanToolOutputs` 的第三方普通和压缩请求共用历史规范化入口：缺少有效调用 ID 的孤立工具结果无法与
调用配对，严格的标准 Responses HTTP 上游会以 `function_call_output requires
call_id` 拒绝整个请求（如 Codex apps 注入的 `codex_app` / `agent` 命名空间页面
快照）。路由器对任意命名空间的孤立结果保留命名空间、名称及原始输出文本（结构化
输出转为 JSON），转换为可读用户消息；不伪造调用 ID。官方请求和有调用 ID 的
工具结果保持原样。这是历史上下文兼容性降级：折算后的消息不再保留工具结果类型
和调用关联关系。非空调用 ID 但历史中没有对应 `function_call` 的结果不参与折算，
仍原样转发，严格上游可能仍拒绝；折算只覆盖缺失有效调用 ID 的孤立结果，不承担
工具调用配对修复职责。

路由器只监听回环地址，并在读取请求前检查每次安装生成的 caller 凭据。
`src/start.mjs` 设置 `NODE_USE_ENV_PROXY=1` 并将 `HTTP_PROXY`/`HTTPS_PROXY`
传递给上游 fetch。WLB/SuperGPT 默认域名固定 DIRECT；自定义 `SUPERGPT_BASE_URL` 的其他域名
如需直连，应显式加入 `NO_PROXY`。服务商 URL 和 TLS 行为
仍由服务商注册表及 Node 的正常 HTTPS 验证控制。

## 维护和检查

修改模型片段后验证注册表，并按改动范围运行：

```sh
node --input-type=module -e 'await import("./src/model-registry.mjs")'
node --test test/official-catalog.mjs
node --test test/start-proxy.mjs
node --test test/router-fixes.mjs test/response-usage-hardening.mjs test/http-health-bounds.mjs test/credential-file-security.mjs test/graceful-shutdown.mjs test/upstream-hardening.mjs test/windows-service-process.mjs test/service-command.mjs test/gpt-route-async.mjs test/windows-hidden-consoles.mjs
node scripts-check.mjs
```

日常只读检查使用 `codex-router.ps1 status`（Windows）或
`bin/model-router codex status`（POSIX）；它只读取本地健康端点、Codex 配置、官方或
旧模型目录模式、Provider 凭据状态、安装清单和后台服务，不会自动修复或请求上游。
官方目录模式不要求静态模型目录；为了兼容已有安装，旧目录状态检查仍要求
精确的 6 个目录 slug（包括 3 个路由 slug）。健康检查、受管配置、未降级的 Provider 选择以及相应凭据
满足时，退出码才为 0；否则为 1，参数错误为 2。只有总状态命令支持 `--json`，即
`status --json`；`route status` 是只读文本查询，不接受 `--json`。

Codex 会自行更新官方目录。模型片段变更仍需重启路由器才能加载；无需生成目录。

另一台设备不要复制其他设备的状态目录：仅使用官方路由时可直接运行
`.\codex-router.ps1 install`（POSIX 使用 `bin/install`）；需要第三方路由时再在本机
配置对应的 provider key，随后完全重启 Codex。
同一设备更换 checkout 时，POSIX installer 提供显式的所有权转移流程；Windows
installer 目前会拒绝 foreign state owner，应继续从原 checkout 更新或先人工解决
冲突。安装会确保本机 caller secret、配置 Codex endpoint，并登记后台服务，不会默认
写入 `model_catalog_json` 或构建静态目录。

主要文件如下：

| 文件 | 职责 |
| --- | --- |
| `src/router.mjs` | caller 验证、模型分发、原生子代理识别、原生搜索/图片、直接转发、数据流和压缩摘要 |
| `src/response-usage.mjs` | 从 JSON 或 SSE 响应提取 Token 用量并保持响应透传 |
| `src/sse-prefix.mjs` | 有界识别无 `content-type` 的 SSE 并保持探测字节顺序 |
| `src/sse-events.mjs` | 有界 SSE 事件解析、多行 data、CR/LF/CRLF 和原字节还原 |
| `src/gpt-route.mjs` | 读写主代理路由状态，加锁并原子写入 |
| `src/auto-route.mjs` | 请求触发的额度缓存、阈值判断和三档选择 |
| `src/auto-route-state.mjs` | 按路由 revision 保存和读取脱敏有效档位快照 |
| `src/model-registry.mjs` | 加载并验证服务商和模型 |
| `src/start.mjs` | 监督一个路由器子进程并提供代理环境 |
| `src/status.mjs` | 只读汇总路由器、配置、目录模式、主代理路由、固定官方的子代理状态、Provider、安装和服务状态 |
| `src/service-windows.mjs` | 管理 Windows 计划任务，先优雅排空再强杀已验证的监督进程树，启动/重启等待健康检查 |
| `config/wlb/`、`config/supergpt/` | 两个服务商的描述文件及已有模型片段 |
| `test/official-catalog.mjs` | 检查官方目录状态、旧配置迁移、多代理子表去重及密钥操作不重建目录 |
| `test/router-fixes.mjs` | 检查路由、relay 并发/缓存、统计、脱敏、有界错误和流式 idle timeout |
| `test/response-usage-hardening.mjs` | 检查 split/BOM SSE、字节透传和密文 Token 估算 |
| `test/http-health-bounds.mjs` | 检查 zstd 帧头边界、请求 drain/中止、响应超限取消和健康 deadline |
| `test/credential-file-security.mjs` | 检查凭据 symlink/非文件拒绝和 Windows ACL 规范化 |
| `test/graceful-shutdown.mjs` | 检查重启 drain、SSE terminal error、503 fallback、stop 文件触发和 idle keep-alive 快速退出 |
| `test/upstream-hardening.mjs` | 检查健康响应排空、keep-alive 参数、错误 cause 链和断流 usage 标记 |
| `test/start-proxy.mjs` | 检查固定代理、环境变量覆盖、直连名单和无端口探测的启动/退出 |
| `test/windows-service-process.mjs` | 检查 Windows PID 登记、优雅停止与进程树强杀兜底和误杀防护 |
| `test/windows-hidden-consoles.mjs` | 检查后台子进程隐藏窗口及交互输入保持可见 |
| `test/service-command.mjs` | 检查通用服务入口等待时事件循环可用、就绪检查次数和失败返回 |
| `test/auto-route.mjs` | 检查额度窗口、阈值、缓存、降级恢复与查询失败保留 |
| `test/gpt-route-async.mjs` | 检查路由 ACL 异步写入、取消后保留原状态及临时文件清理 |
