# MediaHub

本地新媒体数据与 AI 运营工作台（开发中）。

基于 CreatorHub 的个人本地使用方案。上游源码由用户在本机直接获取，不随本仓库分发；保留其项目标识、版权和许可证。上游：[CreatorHub](https://github.com/3441293738/creatorhub) · [许可证](https://github.com/3441293738/creatorhub/blob/main/LICENSE)。企业内部生产用途须先取得作者书面确认。

## 开发版启动

要求系统已安装 Python 3.10+、Git。首次下载需联网。建议使用新启动入口，它自动创建 MediaHub 独立虚拟环境并安装 Office 导出及系统凭据库依赖；CreatorHub 首次启动仍由其原启动器安装自己的依赖和 Chromium。

```sh
python launch.py
```

macOS 可使用 python3。Windows 可使用 py -3。默认启动两个本地服务：MediaHub 运营工作台 http://127.0.0.1:8001（自动打开浏览器），CreatorHub 账号及采集工作台 http://127.0.0.1:8000（从 MediaHub 顶部进入）。默认两者仅监听本机。关闭浏览器不停止服务；关闭前台启动终端会停止服务。可设置登录自动启动。MediaHub 工作台采用侧边导航，已接入账号列表、自有作品同步、作品数据和关键词任务；支持在 MediaHub 发起添加账号、重新登录及分组编辑；扫码和平台验证在主机浏览器完成。

macOS 可运行 `bash setup.command`，Windows 双击 `setup.cmd`。依赖安装失败时可运行 `python launch.py --repair`。仅准备 MediaHub 依赖可使用 `python launch.py --setup-only`。

### 桌面引导安装包

发布流水线新增 MediaHub-macOS.dmg 和 MediaHub-Windows-Setup.exe 的构建流程，基于已经通过 CI 并发布的自有源码包，校验后生成。macOS App 首次运行将源码复制到 ~/Library/Application Support/MediaHub，随后打开 Terminal 启动托盘控制器；Windows 安装到当前用户 LocalAppData/MediaHub。不会覆盖现有安装，后续使用更新功能。两个引导包均不内置 Python/Git 或 CreatorHub 源码，仍需系统满足上述前置条件。macOS 仅临时签名，未完成 Developer ID 签名和公证；Windows 未完成代码签名。自动构建及真实桌面安装效果需验证。

## 账号、作品与关键词

账号页只读取昵称、备注、分组、状态及计数等必要字段，不读取 Cookie 或浏览器凭据。支持通过原项目的自有作品接口提交同步任务；采集实际执行结果由上游负责。作品页按平台、账号和标题/ID 检索最新作品，查看本地历史快照。关键词页支持五个平台的关键词搜索任务（每任务最多20个关键词，每词1–100条），查看任务状态与最近200条结果。新任务固定关闭媒体下载、评论正文采集和自动互动；发布主号不可用于外部关键词采集。视频号可选本机微信通道。新增主机本地登录入口，抖音、小红书、快手可选创作中心，视频号与 TikTok 使用平台登录；重登可能使旧登录态暂时失效。局域网模式暂不支持直接发起登录，需以默认本机模式启动。账号备注及分组通过上游接口修改。作品历史趋势按指标显示有效快照，缺失值与来源变化不连续绘线。旧后台功能未从源码移除，真实登录和平台调用仍需真机验证。

## 作品数据快照（开发接口）

上游工作台完成自己的作品同步后，MediaHub 每 15 分钟自动读取本地数据库，也可点击「同步快照」。网页支持按时间区间、平台、账号 ID 筛选，展示指标覆盖率、账号汇总、作品明细，并导出 UTF-8 CSV（Excel/WPS 可打开）。

也可手动在 MediaHub 仓库运行：

```sh
python -m mediahub.upstream
```

从本地上游数据库只读导入作品数据，保存到独立的 data/metrics.sqlite。可重复运行；上游记录中的默认零在没有明确证据时记为未知。若上游数据库使用自定义路径，独立工作台可通过 python -m mediahub.web --source <路径> 启动。自动导入仅记录已由 CreatorHub 同步的作品，不会自行触发平台采集。日志在 data/logs/workbench.log（按大小轮转）。

## AI 运营报告（开发版）

可直接在运营工作台底部的 AI 模型设置中填写 Base URL、模型名称及可选密钥。Base URL 与模型名称保存到本地，密钥优先通过 macOS Keychain / Windows Credential Manager 保存；未启用可选依赖时仅保留在当前进程。也可通过启动环境注入。例如本机模型（地址和模型名称按实际服务修改）：

macOS：

```sh
export MEDIAHUB_AI_BASE_URL=http://127.0.0.1:8080/v1
export MEDIAHUB_AI_MODEL=local-model
python3 bootstrap.py
```

Windows PowerShell：

```powershell
$env:MEDIAHUB_AI_BASE_URL = "http://127.0.0.1:8080/v1"
$env:MEDIAHUB_AI_MODEL = "local-model"
py -3 bootstrap.py
```

远程模型使用 HTTPS；如需认证，通过环境变量 MEDIAHUB_AI_API_KEY 注入密钥，不要提交到仓库。系统设置支持标准分析、简报、行动方案三类报告，以及服务默认/低/中/高思考强度。非默认强度使用 reasoning_effort 参数，仅适用于支持该参数的兼容服务；不兼容时选服务默认。页面查询后点击生成 AI 报告；仅发送匿名汇总指标，缺少可比较快照时拒绝生成。支持 Markdown 下载。报告生成成功后自动保存到本地 reports.sqlite，支持查看、删除、下载 Markdown；同时保留匿名统计证据。支持原生 Word、Excel 工作簿（安装可选依赖）和浏览器打印保存 PDF。

## 飞书通知（开发版）

在网页添加多个飞书自定义机器人 Webhook，可选签名密钥。选择目标后手动发送测试消息或已保存报告的匿名统计摘要；分别显示各目标发送结果。Webhook 与签名密钥优先保存在系统凭据库，未启用时仅在内存中保存，不写入日志。可为每个机器人显式开启私信提醒，按平台及账号 ID 过滤。每约30秒读取上游已同步的私信元数据，默认不转发正文、不补推启用前的历史消息；每路由独立去重，HTTP 429 有限退避重试，超时等不明确结果标为待确认，不盲目重发。推送记录可在网页查看。真实平台私信同步仍由 CreatorHub 负责。

## 可选依赖

在运行 MediaHub 的同一个 Python 环境安装：

```sh
python -m pip install -r requirements-optional.txt
```

macOS 使用 python3，Windows 可使用 py -3。包含系统凭据库及 Word、Excel 导出。仅接受原生 Mac/Windows 凭据后端，不使用明文回退；可在页面查看存储状态。PDF 使用浏览器打印保存，不依赖外部 PDF 工具。

## 后台运行与局域网（开发版）

先完成首次启动和账号登录。可选安装当前用户的登录启动项：

```sh
python -m mediahub.autostart install
```

取消使用 `python -m mediahub.autostart remove`。macOS 使用 LaunchAgent，Windows 使用任务计划程序。下次登录后自动启动，不自动打开网页；不等于系统未登录时运行的服务。登录启动项运行托盘控制器；支持有限次数异常退出自动重启（最多3次，5/10/20秒退避，稳定运行5分钟后重置计数）。关闭浏览器不停止服务。托盘可打开工作台、启动、停止、重启、启用或关闭登录启动和退出。仅管理自己启动的进程，不接管独立运行的工作台。

默认仅本机访问。若需要局域网访问运营工作台，可在启动进程前配置以下环境变量：

- MEDIAHUB_LAN_HOST：主机实际私有 IPv4 地址，例如 192.168.1.100
- MEDIAHUB_LAN_CERT：包含对应 IP SAN 的可信 TLS 证书路径
- MEDIAHUB_LAN_KEY：对应私钥路径
- MEDIAHUB_LAN_PASSWORD：至少16字符的独立强密码

用 https://主机IP:8001 访问，用户名 admin。必须使用可信证书，不建议忽略浏览器证书警告。仅在可信局域网内开放防火墙，不做公网端口转发。原 CreatorHub 登录与采集服务仍仅本机访问。当前为单管理员访问模式，尚未支持多用户角色、局域网配置界面和自动配置证书。登录启动项不会自动保存上述环境变量。

## 托盘管理（开发版）

使用 `python launch.py --tray` 启动 macOS 菜单栏 / Windows 系统托盘控制器；双击 setup.command / setup.cmd 默认使用该模式。登录启动项也使用托盘模式。独立前台运行仍可用 `python launch.py`。托盘异常通知受系统通知权限影响，启动输出在 data/logs/launcher.log；该日志可能含原项目启动输出，不加入网页日志中心。当前托盘只管理默认端口启动的服务，未完成网页一键安装与自动重启，真实桌面及异常退出进程树清理待验证。

## 日志中心

网页底部系统日志支持按级别、错误原因、组件、HTTP 状态及关键字查询，导出和确认后清理。错误直接显示原因、模块、操作、阶段、异常类型、HTTP 状态、已识别的服务错误码、SQLite/系统错误码、服务主机、模型及代码调用位置（按实际可用信息显示）。诊断编号仅作为内部关联字段；不再代替错误说明。未知的外部错误正文不直接展示，以免泄露 API Key、Webhook、Cookie 或私信；保留安全的结构化字段供排查。仅管理 MediaHub 自身工作台日志，不读取上游含凭据的原始日志。历史轮转文件超过7天自动删除；当前文件仍受大小轮转限制。

## 更新与备份（开发版）

工作台「系统维护」支持正式版/测试版切换、检查更新、通过可选 HTTPS 国内下载代理暂存更新包。代理格式为 HTTPS 前缀，程序将原始 GitHub 下载地址附在其后；版本信息及 SHA-256 摘要始终来自官方 GitHub Releases API，不从代理获取。仅接受包含有效摘要的发布资产，检查下载大小、哈希及 ZIP 路径安全。下载后保存在 data/updates，不会覆盖正在运行的程序。

GitHub Actions 在 main 最新提交通过 Core CI 后自动尝试发布仅包含 MediaHub 自有代码的测试版 ZIP；正式版通过手动 workflow_dispatch 选择已通过 CI 的 main HEAD 对应版本标签。已提供停机更新与代码回滚命令（需要联网重新核验 GitHub 官方发布摘要）。先停止 MediaHub 和 CreatorHub，再在解压的源码版目录执行：

```sh
python -m mediahub.install_update install data/updates/更新包文件名.zip --stopped
```

更新前自动备份三个 MediaHub 数据库及将被替换的程序文件，检查语法及启动帮助命令；失败则恢复旧代码。输出的 rollback ID 可用于回滚最新一次更新：

```sh
python -m mediahub.install_update rollback 回滚ID --stopped
```

Git 检出目录不允许通过该命令覆盖，使用 Git 更新。更新不会删除上游检出、登录态、用户数据库、未知本地文件或未包含在新包中的旧代码；回滚只恢复代码，不恢复数据库。服务运行时实例锁拒绝更新；独立启动的上游仍需自行停止。暂未实现签名校验、网页一键安装和自动重启、数据库恢复、双端原生安装包。

「备份数据」使用 SQLite online backup API，为作品快照、报告、通知队列各自生成一致性备份并进行 quick_check 和 SHA-256 校验记录，存储在 data/backups。各数据库分别备份，不保证跨库同一时刻；不包括 CreatorHub 原始数据库、浏览器登录状态、模型配置、系统凭据库。当前支持手动备份，恢复与定时备份尚未接入。

## 目标

- 抖音、视频号、小红书、快手、TikTok，多账号隔离、账号分组、自有作品数据及独立历史快照
- 关键词采集，不做下载、二创、发布、自动互动
- AI 运营报告：本地确定性指标计算、模型分析、周期筛选、历史报告、一键导出
- 授权私信通知、多飞书 Webhook 规则、去重重试
- 可选安全局域网访问、后台常驻、双端安装
- 签名更新、正式/测试渠道、可选国内更新代理、回滚
- 脱敏错误日志、诊断包、自动清理

## 状态

已接入独立本地报表工作台及自动快照导入；AI 报告、模型配置、报告历史、Office 导出、多飞书通知及本地私信推送队列已接入，实际模型、飞书调用与系统凭据库仍待真机验证；已加入可选 HTTPS 单管理员局域网模式、登录启动项、托盘控制器、有限异常重启和日志中心；已接入版本检查、校验下载暂存、SQLite 手动备份和源代码发布工作流；双端引导安装包已配置构建，实际产物及安装待验证；网页一键安装与自动重启、部分采集界面已集成；本地登录入口已接入，旧功能裁剪和真实平台采集仍未完成。实际平台数据权限、登录与私信能力均需真机验证。不得将缺失数据视为零。仅在显式配置 HTTPS 与强密码后启用局域网监听。不得提交账号凭据、浏览器配置、数据库、私信或上游源码。
