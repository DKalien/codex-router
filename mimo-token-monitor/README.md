# MiMo Token Monitor

MiMo Token Plan、WLB、GPT 5 小时/周限额用量及 SuperGPT 账户余额监控桌面悬浮窗。

现役源码位于 [Codex Router 的 lite 分支](https://github.com/DKalien/codex-router/tree/lite/mimo-token-monitor)，
作为 `mimo-token-monitor/` 子项目维护；原独立仓库只保留迁移前的源码和开发历史备份。

## 功能

- 显示个人 Token Plan 的官方套餐标识、已用、总额、剩余积分和 UTC 账期
- **今日估算**从本地日期首次成功刷新时的已用积分开始计算，换日、换账期、切换 Key 或区域以及累计值回退时重新开始
- 额度进度条按剩余量填充，剩余量减少时颜色由绿→黄→红
- MiMo 剩余天数优先取官方账期结束时间，查询失败时使用手填备用日期。总览标题栏和 MiMo 详情显示自动续费状态
- 可拖动、半透明、置顶显示；标题栏图钉按钮可切换置顶状态，默认置顶并自动保存
- **跨窗口边框吸附**：可与 ETF Tracker 悬浮窗相互吸附，主屏和副屏均支持，并兼容不同 DPI 的显示器
- **系统托盘**：最小化到托盘，双击恢复，实时 tooltip，并可直接重启悬浮窗
- **Claude 配置切换**：从托盘在多个 Claude Code 配置模板之间切换，只更新 `~/.claude/settings.json` 的指定 `env` 参数
- **Codex Router 维护**：从托盘查看当前状态、切换 Codex 主代理路由，并开启、关闭或重启路由器
- **单实例运行**：防止重复启动；再次运行会自动恢复并置顶已有窗口
- **WLB 用量显示**：标题栏循环图标可切换 MiMo Token / WLB 模式，支持配置 WLB API（默认 https://codex.wlbclub.com），显示剩余百分比、已用百分比、进度条和状态；接口返回 `reset_at` 时同时显示 7 日窗口重置日期
- **用量总览页面**：第一行左侧为 Mimo 套餐用量及剩余天数，右侧为 API余额（SuperGPT 账户余额），金额右对齐、每 100 原币种为一层血条，在同一条内叠加颜色并在条内右侧显示层数。下方 WLB 日/周限额与 GPT 主/周窗口分别显示重置时分或距重置的剩余时长、右对齐剩余百分比和左右分段进度条
- **Claude HUD 集成**：生成快照文件供 claude-hud 读取显示
- **本地设置数据库**：配置保存在外置 SQLite 文件中，不通过 Git 或网络同步

MiMo 套餐额度、WLB 用量和 SuperGPT 余额请求默认直连，不读取 `HTTP_PROXY`、`HTTPS_PROXY` 或 `ALL_PROXY` 等系统代理环境变量；GPT 用量查询沿用独立的认证与请求链路。若直连被防火墙、网络策略或当前运行环境禁止，相关查询会失败，需要先放行对应域名或恢复可用的网络路径。

## 使用方式

### 方式一：从 Router 启动（推荐）

在 Router 仓库根目录执行：

```powershell
python -m pip install -r mimo-token-monitor\requirements.txt
.\codex-router.ps1 monitor
```

也可让 Windows 快捷方式使用 `pythonw.exe`，参数指向当前 checkout 中的
`mimo-token-monitor/launcher.py`，工作目录设为该子目录，图标使用其中的 `icon.ico`。
源码仓库不自带 `dist/MiMo-Token-Monitor.exe`；需要 EXE 时按下文构建轻量启动器。

嵌套在 Router 中时，启动器默认跳过代码同步，并识别父目录为代码仓库、分支为 `lite`。
通过托盘「检查并更新代码…」检查远端、查看 Router 核心与监控器的变更范围，确认后才在干净工作区快进更新。
执行前会再次核对检查时的远端提交 SHA，远端已变化时需重新检查、确认。
显式设置 `MIMO_TOKEN_MONITOR_CODE_SYNC_ENABLED=1` 可启用启动同步，独立布局默认仍启用且使用 `main` 分支。显式配置的
`MIMO_TOKEN_MONITOR_CODE_REPO_ROOT`、`MIMO_TOKEN_MONITOR_CODE_PROJECT_PATH` 和
`MIMO_TOKEN_MONITOR_CODE_GIT_BRANCH` 优先。启动不会自动提交或推送。
Python 源码变更后重启悬浮窗即可加载；构建的 EXE 只在 `launcher.py` 变化时需要重打包。

### 方式二：直接运行源码

```bash
# 安装依赖（首次运行）
pip install -r requirements.txt

# 运行
python main.py
```

### MiMo 个人 Token Plan 设置

从旧版升级时，请按下列步骤配置个人套餐 Key。悬浮窗已移除小米网页 Cookie 导入、签名和续期，以及用于 MiMo 登录和 GPT 查询的 Playwright/Chromium 组件。MiMo 用量统一按套餐积分展示，旧版的现金余额和按模型用量明细已移除。

1. 在小米个人版套餐控制台确认专属 Base URL 和以 `tp-` 开头的 API Key。悬浮窗设置里的区域应与 Base URL 主机一致：中国 `token-plan-cn.xiaomimimo.com`（默认）、新加坡 `token-plan-sgp.xiaomimimo.com` 或欧洲 `token-plan-ams.xiaomimimo.com`。[个人套餐控制台](https://platform.xiaomimimo.com/#/console/plan-manage)
2. 通过进程环境变量 `MIMO_API_KEY` 提供 Key。以下 PowerShell 示例用遮罩提示读取 Key，在同一终端启动悬浮窗；命令历史中只保留提示命令。未配置 Key 时仍可使用其他监控功能。
3. 打开 MiMo 详情，点击刷新，对照控制台的套餐标识、积分、账期和自动续费状态。悬停可查看官方返回的 UTC 起止时间。

```powershell
$env:MIMO_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'Token Plan Key' -AsSecureString)).Password
.\codex-router.ps1 monitor
```

总览、详情和到期提醒按本地自然日计算剩余天数。悬浮窗将官方账期结束时间 `period.end_at` 从 UTC 转为本地日期，到期当天和之后显示 0 天。查询失败时，即使仍显示上次的积分，也会改用设置中的「备用到期日（手填）」。备用日期留空或无效时，总览省略天数。下次查询成功后自动恢复使用官方账期。

总览标题栏、MiMo 详情和悬停提示根据 `auto_renew` 显示自动续费「开」或「关」。查询失败或字段缺失、无效时显示「未知」。设置中的「续费」按钮只把备用到期日填为今天之后的第 30 天，不会扣款或更改官方自动续费设置。

“今日估算”取本地当天首次成功采样后的已用积分增量。跨过本地午夜后，悬浮窗先显示 `--`，当天首个成功样本记为 0。延迟到午夜后才显示的前一日样本仍归前一日。首次采样前的用量无法回算。[个人套餐额度接口](https://mimo.mi.com/docs/zh-CN/api/asset/credits-get)

同一天内用相同 Key 和区域重启，首次刷新成功后会接着原账期的基线计算。改用另一个符合格式的 Key 或切换到另一个受支持区域时，即便新查询失败也会清除原基线。新账期或累计积分回退时，从当前样本重新计数。升级后的首次估算从官方接口的成功样本开始。

### WLB 设置（可选）

在设置中填写 **API Base URL** 和 **API Key** 后，可通过标题栏循环图标切换到第三方用量显示模式或“总览”页面：

- **Base URL**：默认 https://codex.wlbclub.com；可填写主域名、`/v1` 或完整的 `/v1/usage`，程序会自动避免重复拼接
- **API Key**：与 Codex Router 共用。填写新 Key 并保存后，双方后续请求都会使用它；留空保持现有密钥，不会删除或停用 Router 的 Key。设置窗口不回显已有密钥。
- 切换后悬浮窗显示剩余百分比、已用百分比、7 天窗口和状态；当日、周窗口同时返回时，总览中的日剩余百分比以日、周两者剩余量的较小值计算，原始日/周 `limit` 字段保持不变；接口返回 `reset_at` 或 `reset_after` 时显示重置日期时间，总览中的 WLB 左侧显示日窗口重置时分（如 `WLB - 18:18`，缺失时为 `WLB - --:--`），右侧显示距周重置的剩余时长（满 24 小时按整天显示，如 `5天`；不足 24 小时显示小时和分钟，如 `2小时15分`；缺失时为 `--天`）
- 未配置共享 API Key 时切换会显示提示，不会发送空请求

WLB 和 SuperGPT 的密钥统一保存在 Router 的受保护状态目录中，使用 Router 原有的原子写入和私有文件权限，
首次启动新版会检查旧设置中非空的 Key，默认保留 Router 当前生效值（含环境变量覆盖）。
仅当 Router 没有生效 Key 时写入旧值，值冲突时提示用户选择保留现值或覆盖。迁移只写入密钥，供应商启用状态沿用原值。
成功项清除旧密钥字段，失败项保留供重试并显示错误。可通过 `MIMO_TOKEN_MONITOR_ROUTER_ROOT`
指定 Router 源码目录，默认从安装清单查找；需要本机可用的 Node。
从悬浮窗修改 Key 或运行 `provider-key ... set` 后，Router 下一次请求和悬浮窗下一次刷新会重新读取密钥，无需重启 Router。
读取顺序兼容 Router：对应供应商的环境变量优先，其次读取状态目录和兼容旧目录中的密钥文件；环境变量覆盖了不同 Key 时，
设置保存会明确报错，需先移除覆盖变量。Base URL 仍用于悬浮窗查询接口。

WLB / SuperGPT 的 Base URL 默认仅接受不含内嵌凭据、查询参数或片段的 HTTPS 地址。
旧配置中的非默认域名首次使用前需确认，确认后才向该域名发送共享 Key。两个用量接口均拒绝 HTTP 重定向。

WLB 用量查询的连接和读取超时均为 15 秒，发生超时时最多自动重试一次。
持续失败时保留上次成功额度，并在 tooltip 显示超时类型和重试结果，异常信息按固定分类脱敏。

### 总览与 SuperGPT 余额

总览及详情中的 Mimo、WLB 日/周和 GPT 5 小时/周额度进度条均按剩余比例填充，与百分比文字一致；剩余 100% 为绿色满条、50% 为黄色半条、20% 为红色 20% 长度，0% 为空条。沿用剩余量大于 50% 为绿色、大于 20% 至 50% 为黄色、20% 及以下为红色的阈值；缺失或未知额度显示空条，总览悬停提示继续显示剩余比例。

总览标题为 **Mimo**，进度条与下方 WLB 左侧进度条等宽（111 px，扣除栏间距后均分）；右侧标题为 **API余额**，金额右对齐，下方同一条血条以 **100 原币种**为一层，不增加行数或窗口高度。余额 100 为第一层满条，200 为第二层满条，250 为第二层满色作底、第三层覆盖 50%；多层时条内右侧显示 7pt 小号 `×层数`（保留原条宽）。第一层仍按剩余量使用绿、黄、红；之后各层使用绿、蓝、紫、青循环区分，显示时只绘制上一层底色与当前层覆盖。
余额沿用刷新间隔在独立后台线程查询，可在设置窗口修改 **SuperGPT Base URL** 和 **SuperGPT API Key**。
Base URL 默认 `https://api.supergpt.dev`，支持主域名、`/v1` 或完整 `/v1/usage`，留空恢复默认地址。
API Key 与 WLB 一样使用共享存储；填写新值并保存会更新 Router 的 `supergpt-api-key.secret` 并启用该供应商，
留空保持共享 Key 不变。支持 Router 的状态目录环境变量，不把密钥放入命令行参数或日志；输入框默认隐藏字符。
查询使用 `/v1/usage` 的 `balance` 和 `unit`，不把密钥额度当作充值余额。
余额请求默认直连，连接超时为 6 秒，读取超时为 10 秒。遇到超时、网络断连或响应传输中断时，等半秒重试一次。TLS 安全连接失败或服务端返回 HTTP 错误时直接显示原因。
美元显示 `$`、人民币显示 `¥`，分别按每 100 USD 或 100 CNY 分层，无需汇率换算；缺少数据时显示 `--`，零或负余额仍显示金额，血条为空。失败时保留上次余额、层数、进度和原有颜色，
悬停可查看完整金额、完整层数、每层额度、当前层百分比、最后成功时间和错误原因；过长层数在条内右侧省略显示（完整层数见 tooltip）。切换到 SuperGPT 路由后，余额标题会变绿。

底部状态行只显示一次供应商名称；如果原始错误内容已经带有 `MiMo`、`WLB`、`GPT` 或 `SuperGPT` 前缀，界面会自动去掉重复前缀，完整原因仍保留在 tooltip 中。

### GPT 5 小时与周限额

总览会优先使用本机 Codex 登录信息查询 GPT 5 小时与周限额，也可在设置中填写 ChatGPT Session Cookie 作为备用认证；本地 Codex 会话记录是最后兜底。只有一个窗口且时长为 7 天（`window_minutes=10080` 或 `limit_window_seconds=604800`）时，将其作为周窗口解析；5 小时窗口缺失时显示 `--`，网络来源失败后仍可读取本地周限额记录。会员过期后账号降级为免费版时，接口通常只返回单个 30 天窗口（`limit_window_seconds=2592000`）而没有 7 天窗口；此时仍视为实时查询成功，按窗口实际时长显示（如 `GPT 30天剩余`），缺失的周窗口显示 `--`，不会回退到本地历史数据，tooltip 同时显示 `GPT 套餐: free`。GPT 行使用一条左右分段的进度条，左侧显示 `GPT - HH:MM` 主窗口重置时分，右侧显示距周重置的剩余时长（满 24 小时按整天显示，不足 24 小时显示小时和分钟）；缺失重置数据时分别显示 `GPT - --:--` 与 `--天`。网络、限流或服务端瞬时失败会自动重试一次；刷新仍失败时继续显示上次成功数据，并在 tooltip 中标明具体失败来源。

本地兜底会扫描最近修改的 10 个会话文件，按额度事件自身的时间选择最新快照；缺少有效带时区时间的记录不采用。历史快照只有比当前显示的数据更新时才替换，且始终标明实时查询失败、数据已过期，并保留失败来源。悬停可查看 GPT 数据的实际时间，实时查询恢复后自动清除警告。底部“检查于”表示最近检查时间，不能用来判断各项数据是否更新成功。

GPT 实时查询通过 Requests 复用连接，沿用系统或环境代理。每次请求前后清空会话 Cookie，仅在本次请求头中携带认证信息，并拒绝重定向。连接、超时、限流或服务端暂时失败时按原策略重试一次。

### 构建轻量启动器 EXE

```powershell
.\build-launcher.ps1
```

该脚本会生成 `dist\MiMo-Token-Monitor.exe`，并把 PyInstaller 的 spec 与中间文件放在 `.build-launcher`，不会覆盖完整发行版的 `MiMo-Token-Monitor.spec`。

### 构建独立完整发行版

```bash
pip install pyinstaller
python -m PyInstaller MiMo-Token-Monitor.spec --clean
```

## 操作

- **拖动**：左键拖动窗口位置（除最小化按钮区域外）
- **窗口吸附**：将 ETF Tracker 与 MiMo Token Monitor 的边框拖到约 15 个像素以内，会自动对齐左右/上下边框；两个窗口必须同时可见且未最小化，主屏和副屏均有效
- **置顶按钮**：点击标题栏图钉图标切换置顶/取消置顶；图标高亮表示当前处于置顶状态，取消置顶时显示斜杠
- **标题栏循环图标**：点击标题旁的图标，在 MiMo Token / WLB / 总览之间循环切换；总览会同时展示 Mimo 套餐用量、SuperGPT API余额、WLB 日/周限额和 GPT 双窗口进度
- **双击悬浮窗**：立即刷新数据
- **右键悬浮窗**：刷新 / 设置 / 查看原始数据 / 退出
- **悬停悬浮窗**：显示详细 tooltip
- **最小化按钮**：右上角 `─` 按钮，点击最小化到系统托盘
- **系统托盘**：
  - 双击托盘图标：恢复显示悬浮窗
  - 右键托盘图标：显示主窗口 / 刷新 /
    切换 Claude 配置 / 路由控制 / 重启悬浮窗 / 退出
  - **切换 Claude 配置**：首次运行会把当前 `settings.json` 中的配置保存为
    `API-Claude`。进入二级菜单中的“编辑配置…”即可通过窗口新增、编辑或删除配置，保存后模板会立即刷新。
    配置模板文件为 `C:\Users\你的用户名\.claude\claude_profiles.json`，也可以直接编辑该文件；每个对象只需填写 `name` 和以下 `env` 参数：
    `ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`、
    `ANTHROPIC_DEFAULT_FABLE_MODEL`、`ANTHROPIC_DEFAULT_OPUS_MODEL`、
    `ANTHROPIC_DEFAULT_SONNET_MODEL`、`ANTHROPIC_DEFAULT_HAIKU_MODEL`、
    `CLAUDE_CODE_SUBAGENT_MODEL`。模板格式示例：
    ```json
    [
      {
        "name": "API-GPT",
        "env": {
          "ANTHROPIC_AUTH_TOKEN": "填写 token",
          "ANTHROPIC_BASE_URL": "https://example.com",
          "ANTHROPIC_DEFAULT_FABLE_MODEL": "填写模型名",
          "ANTHROPIC_DEFAULT_OPUS_MODEL": "填写模型名",
          "ANTHROPIC_DEFAULT_SONNET_MODEL": "填写模型名",
          "ANTHROPIC_DEFAULT_HAIKU_MODEL": "填写模型名",
          "CLAUDE_CODE_SUBAGENT_MODEL": "填写模型名"
        }
      }
    ]
    ```
    切换时其他 settings 内容（hooks、权限、插件等）保持不变；Claude Code 已打开的会话通常需要重启后生效。
  - 路由控制：菜单显示“已开启”“已关闭”或“状态未知”。主代理可以选择自动（WLB → GPT → SuperGPT）或手动选择 WLB / SuperGPT / GPT。菜单也可开启、关闭或重启 Codex Router。
  - 重启悬浮窗：退出当前进程并释放单实例锁后启动新实例
  - 悬停托盘图标：显示用量概览

### 托盘菜单异常诊断

托盘父菜单每次弹出前将非零 `contentsMargins` 归零。若弹出后窗口仍大于 `sizeHint`（历史现场为
`196x328` vs `180x200`），会把窗口缩回 `sizeHint` 并按尺寸差移动同样的偏移，保持弹窗右下角
仍贴在原来的托盘/任务栏锚点上；`QWidget::resize()` 只改尺寸、不动左上角，单独收缩会让底边上移，
表现为菜单悬空。比 `sizeHint` 小的弹窗属于屏幕边缘合法夹取，不做位置补偿。
注入边距的回归测试已通过，真实偶发膨胀的触发原因仍待现场证据确认。
诊断文件位于系统临时目录，Windows 可在 PowerShell 执行 `[IO.Path]::GetTempPath()` 查看位置。

| 文件 | 写入时机与内容 |
| --- | --- |
| `mimo-token-monitor-tray-menu-probe-<pid>.log` | 当前进程的启动 `startup`、菜单显示 `menu-show`、首次弹出钩子 `first-popup`、边距归零 `margins-before-popup`，以及收缩补偿 `corrected=旧尺寸@旧位置->新尺寸@新位置` |
| `mimo-token-monitor-tray-menu.log` | 检测到异常时追加 Qt 尺寸、`sizeHint`、条目底部、弹出前控件尺寸 `pre_show`、边距、样式、屏幕/DPR 和 Windows 原生窗口尺寸 |
| `mimo-token-monitor-tray-menu.png` | 菜单显示时检测到异常才截取菜单，覆盖上次异常图片 |

菜单再次出现底部空白时，记录发生时间并查看对应进程的 probe 文件，确认当前版本的菜单钩子是否运行，
再对照异常日志和图片。只有 probe 文件时，表示记录到了菜单事件，尚无异常记录。

### Codex Router 维护

- 需要先安装 Codex Router；程序默认从
  `~/.codex/codex-router/install-manifest.json` 读取当前源码目录。
- “切换到 WLB”“切换到 SuperGPT”和“切换到 GPT”调用 Router 的
  `gpt-route.mjs wlb|supergpt|official`，不重启服务、不自动开启 Router。请先开启路由；
  主代理切换影响所有任务后续的非子代理原生 GPT 请求。
  菜单勾选已确认的当前服务商，总览对应的 WLB / GPT 整行标题文字显示绿色；WLB
  单独页面的标题也同步变绿。SuperGPT 勾选菜单项并高亮余额标题，不高亮现有的官方 GPT / WLB
  用量栏。官方直连时标记 GPT。关闭操作只确认开关时清除旧高亮，等状态查询确认直连。
- 总览左下角显示主代理线路，如“自动 · WLB”“手动 · GPT”或“官方直连”。查询失败或 Router
  未就绪时，保留上次确认的绿色高亮和菜单勾选，黄色“上次 · WLB”表示当前线路尚未重新确认。
  首次查询失败显示“线路未知”，不高亮。再次确认后移除“上次”标记，即使线路没有变化。
  悬停可看线路确认时间和未能确认的原因。右下角“检查于”只表示用量检查时间。
  底部有操作提示或额度错误时，常规线路文字让位，历史高亮仍有黄色标记。
- “自动（WLB → GPT → SuperGPT）”调用 `gpt-route.mjs auto`，仅作用于主代理。
  菜单勾选配置模式 `auto`，用量标题按 Router 返回的 `effectiveMode` 高亮实际档位；首次
  请求尚未判断时不高亮。成功启用后由后续状态轮询读取有效档，失败不提前勾选或猜测路由。
  主代理可用 `route auto` 启用自动模式，按 **WLB → 官方 GPT → SuperGPT** 的顺序选择；
  额度恢复后，后续请求自动回到最高可用档，配置模式始终保持 `auto`。WLB 读取原始 `1d` / `7d`
  窗口，任一额度耗尽即跳过。GPT 同时监控 5 小时和周窗口：5 小时剩余 **≤10%** 或
  周剩余 **≤5%** 时跳过；所有实际存在的窗口均高于阈值时才恢复，缺失窗口不参与判断。
  Node Router 在请求到来时刷新额度，默认缓存 30 秒；没有整机常驻定时器，悬浮窗也不参与额度决策。
  同一请求至多尝试三家、每家一次，只有明确额度失败且尚未输出时才继续降级，SuperGPT 为终点。
  查询失败时保留已有档位；首次无法可靠判断则明确报错，不凭网络、认证或普通限流错误猜测额度。
  `codex-auto-review` 模型使用官方后端。
- 已识别的 Codex 原生 GPT 子代理固定走官方。升级已有源码安装后，可在空闲时重启 Router 以加载分流变更，重新打开悬浮窗以加载托盘菜单。
- 旧版的 Pi 路由菜单已退役。曾使用该功能的用户可按 [Pi 直连迁移说明](../README.md#从旧版-pi-路由恢复直连) 恢复 Pi 原有端点。
- “开启路由”和“关闭路由”复用路由器的 `codex-router.ps1 enable|disable`，因此会
  同步调整 Codex 配置和后台服务；“重启路由器”只重启现有服务。
- 程序启动后、关闭托盘菜单时及每 30 秒，会在后台调用 `node src/status.mjs --json`，
  缓存并在下次打开菜单时显示路由已开启或已关闭；检测失败时显示“状态未知”。菜单
  关闭后的状态刷新会延迟到事件循环下一轮，避免点击启停后被旧状态刷新竞态覆盖。
  菜单可见或已有操作运行时跳过轮询；切换成功后立即刷新高亮和勾选。
  后台状态检查中点击切换，会等待检查完成后串行执行。
- 所有操作均在后台线程执行。执行期间路由菜单会暂时禁用；悬浮窗底部显示“正在…”状态，
  完成后显示成功或失败摘要并在 5 秒后清除，同时保留托盘通知。为避免中途销毁线程，
  操作完成前不能退出程序。
- 路由源码根目录优先取 `MIMO_TOKEN_MONITOR_ROUTER_ROOT`；未设置时读取 `$CODEX_HOME`
  （默认 `~/.codex`）下 `codex-router/install-manifest.json` 的
  `current.sourceRoot`，并校验所需入口文件。状态使用 `node src/status.mjs --json`，
  启停使用
  `codex-router.ps1 enable|disable`，重启使用 `node src/service.mjs restart`。

### 多屏吸附说明

- 两个程序使用固定的原生窗口标题识别彼此，不会吸附到普通应用窗口或设置对话框。
- 跨窗口吸附在主屏和副屏均启用。Win32 窗口矩形使用物理像素；程序会根据当前屏幕的 `devicePixelRatio` 转换为 Qt 坐标，以保持不同 DPI 显示器上的吸附位置一致。
- 吸附后的最终位置会在松开鼠标时保存，重启后从配置恢复。

## 技术栈

- Python + PyQt6
- 通过 HTTPS 查询个人 Token Plan 额度（`GET /v1/platform/token_plan`），使用专属 API Key 认证
- 配置默认存储于本地外置 SQLite，不通过 Git 同步

## Claude HUD 集成

本程序可以为 [claude-hud](https://github.com/DKalien/claude-hud) 生成用量快照，在 Claude Code 状态栏显示 MIMO 用量。

### 配置步骤

1. 在本程序的设置中，填写**快照路径**：
   ```
   ~/.claude/plugins/claude-hud/mimo-snapshot.json
   ```
   Windows 完整路径示例：`C:\Users\你的用户名\.claude\plugins\claude-hud\mimo-snapshot.json`

2. 在 claude-hud 配置中启用 MIMO 显示（`~/.claude/plugins/claude-hud/config.json`）：
   ```json
   {
     "display": {
       "showMimoUsage": true,
       "mimoSnapshotPath": "~/.claude/plugins/claude-hud/mimo-snapshot.json"
     }
   }
   ```

3. 重启 Claude Code，HUD 会显示：
   ```
   Context ███░░░░░░░ 29% │ Usage ██░░░░░░░░ 25% │ MIMO ██░░░░░░░░ 2% │ 1.9B / 82.0B
   ```

### 工作原理

- 配置快照路径后，MiMo 详情、总览和 WLB 单页均会刷新 MiMo 额度。已有 HUD 可继续读取原路径和 JSON 字段，`balance` 和 `balance_currency` 为 `null`，`expires_at` 为手填订阅到期日，留空时为 `null`。
- 本地午夜只将 `daily_used` 更新为 `null`，保留上次 MiMo 检查的 UTC 时间 `updated_at`。新一天首次成功采样后，`daily_used` 为 `"0"`。MiMo 查询失败会记录在 `error` 中，其他服务查询失败时仍显示有效的 MiMo 额度。
- claude-hud 每 ~300ms 读取快照并显示
- 本程序关闭后，快照不再更新，claude-hud 在快照过期后停止显示 MIMO

### 离线验证

在 `mimo-token-monitor` 目录运行 `python -m unittest discover -s tests`。额度测试使用固定的官方成功样本和模拟 HTTP 错误，覆盖本地换日、重启换源、HUD 快照和 GPT 实时查询失败后的历史数据。真实订阅的额度需按上文与小米控制台核对，Windows 资源管理器通知区域中托盘图标的实际显示也需在桌面确认。

## 数据存储

- 配置默认存储在外置 SQLite 文件：`D:\python\data\mimo-token-monitor\settings.db`（单表 `settings`，每行一个配置键）。
- 可通过环境变量 `MIMO_TOKEN_MONITOR_DATA_DIR` 覆盖本地数据目录。
- 首次运行时，如果外置库无配置且旧文件 `~/.mimo-widget/config.json` 存在，会自动读取并迁移；旧文件保留，但不再作为主配置来源。
- 数据库仅在本机读写，不执行 Git 拉取、提交或推送；轻量启动器的源码更新功能不受影响。
- **敏感数据提示**：数据库可能包含手动配置的 ChatGPT Session Cookie，`claude_profiles.json` 包含 Claude Auth Token；WLB / SuperGPT Key 使用 Router 的受保护文件，不再写入 SQLite / JSON。上述本机状态均不得加入 Git 或公开仓库。

可用环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MIMO_API_KEY` | 无 | 个人 Token Plan 专属 Key，仅用于 MiMo 额度查询 |
| `MIMO_TOKEN_MONITOR_DATA_DIR` | `D:\python\data\mimo-token-monitor` | 本地数据目录 |

## 隐私

- 配置与快照文件仅在本地存储。未配置 WLB API Key 时不会请求 WLB 服务
- 配置的 ChatGPT Session Cookie 明文存储在外置 SQLite 数据库（默认 `D:\python\data\mimo-token-monitor\settings.db`）；外置库不可用时可回退到旧 JSON（`~/.mimo-widget/config.json`）。WLB / SuperGPT 密钥由共享存储单独管理，旧字段迁移成功后清除
- MiMo Key 只从进程环境读取，请求发往所选区域的官方套餐主机；启用 WLB 后，会按配置向第三方 Base URL 发送带 Bearer API Key 的用量请求
- WLB / SuperGPT 密钥每次刷新从对应环境变量或 Router 受保护文件读取，不复制进 SQLite、快照或日志；向各自配置的查询地址发送 Bearer API Key。SuperGPT 默认请求 `https://api.supergpt.dev/v1/usage`，不跟随重定向，未配置密钥时不请求
- GPT 5 小时/周限额查询会优先使用本机 Codex 登录访问 `chatgpt.com`；也可能读取已配置的 ChatGPT Session Cookie 或本地 Codex 会话记录作为备用来源。
