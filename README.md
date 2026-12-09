# MediaHub

本地多平台运营工作台。面向个人非商业使用，支持抖音、视频号、小红书、快手、TikTok 自有账号的数据整理及运营分析。

[下载](https://github.com/popowk/MediaHub/releases) · [构建记录](https://github.com/popowk/MediaHub/actions)

## 功能

- 多账号、分组、作品快照、标签及跨平台作品关联。
- 区间增量、覆盖率、周期对比、排行榜、AI 运营报告及历史记录。
- Excel、CSV、Word、Markdown 导出；浏览器打印保存 PDF。
- 多飞书 Webhook、私信元数据通知、异常提醒、定时同步及报告。
- macOS 菜单栏、Windows 托盘、自动主题、更新、备份与日志。
- 统一网页入口、原版工作台切换、共享 AI 模型及可选局域网登录。

## 安装与启动

需要 Python 3.10+（建议 3.12）及 Git，首次安装需联网下载依赖和上游 Chromium。

| 系统 | 启动 |
| --- | --- |
| macOS | 下载 DMG，打开 MediaHub.app；已有安装需先退出旧托盘 |
| Windows | 下载 EXE，安装后从快捷方式启动 |
| 源码 | macOS 双击 setup.command；Windows 双击 setup.cmd |

命令行：`python launch.py --tray`；前台调试：`python launch.py`。修复依赖：`python launch.py --repair --setup-only`。

默认访问 http://127.0.0.1:8001/，右上角切换 CreatorHub，原版后台使用动态本机端口。macOS 包为临时签名，未公证；Windows 安装器不覆盖已有安装，已有版本使用内置更新。

## 配置

- AI 模型：系统设置中配置 OpenAI-compatible Base URL、模型、API Key 和思考强度；本地模型可用 loopback HTTP，远程模型需要 HTTPS。CreatorHub 默认共享该配置，AI 助手需支持 SSE。
- 网络访问：本机设置用户名、至少16字符密码及 CreatorHub 开关，重启服务即可。自动识别私有 IPv4，共用8001端口。HTTP 未加密，仅限可信局域网，禁止公网端口映射。旧 HTTPS 配置在重新保存前保留。
- 更新与备份：选择正式/测试渠道，可选 HTTPS 下载代理。下载校验后从托盘模式安装并重启；开启每日备份可保留最近14份自动备份。
- 通知：添加飞书/Lark Webhook，可设置多个目标及过滤规则；私信只推送平台、账号、时间，不推送正文。

## 数据与安全

统计采用区间两端之前最近的观测值；缺失、来源变化、无新观测不当作零。周期对比仅使用两期同源有效匹配作品。AI 接收匿名聚合证据，不发送账号凭据、私信或作品标题。系统凭据库不可用时，密钥仅保存在运行内存。

本地数据位于安装目录 `data/`，上游在 `.upstream/creatorhub/`。日志在 `data/logs/`，包括启动、同步及维护诊断。数据库备份不包含上游账号登录态或密钥。恢复报表数据不回滚通知投递状态，避免重复推送。

## 更新与开发

更新包由 GitHub Release 提供，校验官方资产 SHA-256 和版本元数据。代码更新先备份，失败时回滚；新版托盘在安装后检查网页服务的进程和版本，若依赖或启动验证失败则回滚本次代码并尝试恢复旧服务（不自动回滚数据库）。新版文件清单仅允许删除已确认属于旧版且未修改的废弃文件。没有清单的未知旧文件、用户数据及上游文件保留。托盘代码更新后需退出重新打开。Git 检出目录使用 Git 更新。

运行测试：`python -m unittest discover -s tests -v`；浏览器测试及模拟性能测试见 CI。实际平台登录、局域网、桌面安装和更新仍需实机验证。

## 上游与许可

CreatorHub 来源：[3441293738/creatorhub](https://github.com/3441293738/creatorhub)。固定版本由引导器从原仓库下载，保留原名称、版权和许可，不在本仓库分发上游源码。原版许可为 source-available，并非通用开源许可；商业使用、再分发等须遵循原作者许可。

架构与边界见 [docs/architecture.md](docs/architecture.md)。

CreatorHub 子路径网关兼容动态 fetch/XHR 路由及原版认证、防重复提交请求头。局域网原版账号界面允许读取运行时目录，但仍禁止相关主机侧操作。转发失败在任务日志中记录安全路由及 HTTP 状态，不记录请求参数、令牌或响应正文。

顶部固定双工作台切换（MediaHub / CreatorHub）；移除 MediaHub 关键词采集页面及专用接口，内嵌 CreatorHub 隐藏关键词采集、通知渠道和 Webhook 入口（包括全部功能模式）。通知统一从 MediaHub 管理；原版历史配置与已有任务不删除、不自动停止，原版后端仍保持原样。

维护页顶部显示更新/备份结果。可单独删除旧备份，或确认后清理历史备份并保留最近3份；最新一份不可单独删除。仅本机可操作，更新/恢复过程中禁止清理，不影响当前数据库；含未知文件或链接的目录不删除。CreatorHub 网关异常返回明确 HTTP 错误并记录安全接口及异常栈，不记录请求密钥或正文。
