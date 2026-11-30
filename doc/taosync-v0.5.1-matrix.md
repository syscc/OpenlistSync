# TaoSync v0.4.0 → v0.5.1：本地覆盖与验收

这份表对照上游 [v0.5.0 更新日志](https://github.com/dr34m-cn/taosync/blob/v0.5.0/doc/changelog/v0.5.0.md)、[v0.5.1 更新日志](https://github.com/dr34m-cn/taosync/blob/v0.5.1/doc/changelog/v0.5.1.md)与实际源码。上游三个标签的提交依次是 `7c7761b0`、`8fb3a6e5`、`40d078e4`；本地比较起点是 `faa5b6cd` 加当前未提交工作树。`version.txt` 是本地发布标签，并非功能基线。规模、分阶段粗估、依赖和决策见[实施计划](taosync-v0.5.1-upgrade-plan.md)。

状态区分「原有」「已接入」「部分验收」「排除」。**已接入表示可定位到本地实现，不等于所有提供商或发布平台通过实测。** 验证列的 `test_*.py` 位于 `tests/`。

| 来源 | 功能 / 状态 | 本地落点与证据 | 验收及差异 |
|---|---|---|---|
| ≤0.4.0 | 原有：Vue 3、Vite、i18n、主题、大小过滤、Android、企业微信/Lark、调度宽限期 | `web/src/`、`buildozer.spec`、`service/notify/`、`test_backend_v040.py` | 不重算为新功能；保留 Element Plus 与 lucide |
| 0.5.0/1 | 已接入：分页、空源与排除保护 | `OpenListClient._directoryEntries`、`JobTask.applyMirrorPlan`；`test_backend_stage1.py`、`test_mirror_cleanup.py` | 同页/跨页重名、数量矛盾、第二目标失败、类型替换、深层排除；真实 OpenList 回环列举 207 项 |
| 0.5.0/1 | 已接入：源快照、增量、检查点与周期修复 | `mapper/jobMapper.py`、`JobTask.sync`、`checkpointSourceFile`、`test_backend_stage2.py` | 首次及到期全比对；默认 15 天，0 关闭。源未变时增量不补目标手动删除项；所有目标成功才推进文件检查点 |
| 0.5.0/1 | 已接入：等长变化与路径冲突 | `common/fileFingerprint.py`、`service/storage/pathIdentity.py`、`test_cross_driver_move.py` | 内容哈希相等不证明有两份文件。内置移动在写入前比较源与所有目标，删源前再逐个比较；底层驱动或远程位置不可比较时拒绝移动。跨驱动普通复制仍可用。SMB/本地别名用同一临时文件模拟，非实机 SMB 验证 |
| 0.5.0/1 | 已接入：镜像大小写/换型冲突、移动复核与清理 | `targetPreflight.py`、`mirrorReplace.py`、`JobTask.finalizeMoves`、`test_target_write_preflight.py` | 镜像只在目标父目录预检后写入，支持的本地冲突替换先暂存/校验；缺少安全原语时保留旧目标。普通删除复查类型、大小和已知版本。OpenList 不具备远端条件删除或原子单目录 rmdir，外部并发改写仍有窗口 |
| 0.5.0 | 已接入：并行、调度与实时状态 | `service/engine/engineService.py`、`common/intervalGate.py`、`test_engine_builtin.py`、`test_job_lifecycle.py` | 单进程作业互斥；单引擎 / 目标挂载共享额度 1～100。缩容不强杀已开始的传输。超时、间隔由运行配置/作业参数控制 |
| 0.5.0 | 已接入：状态查询抖动、取消确认、文件送达后引擎报错 | `CopyItem.checkAndGetStatus/verifyDelivered`、`test_transfer_contract.py`、`test_cancel_quarantine.py` | 超时未确认的内置写入记失败，直到工作线程退出才解除引擎隔离和额度。外部任务仅在先前确认目标不同、刷新后大小匹配且无可比哈希冲突时修正为送达；移动仍独立复核 |
| 0.5.0/1 | 已接入：任务历史、批量启停/展开、作业 ID、传输速度、秒传 | `getLatestJobTaskList/getTaskFileStats`、`web/src/views/pages/home/`、`test_http_app_stage3.py`、`web/tests/` | 最近一次明细统计；与扫描重叠的传输时间也计入分母，扣除秒传字节。批量启停跳过手动作业并返回失败 ID，执行密钥不能调用 |
| 0.5.1 | 已接入：失败文件单项/跨页批量重试 | `JobClient.retryFiles`、`jobMapper.claimRetryItems`、`test_retry_acceptance.py`、`test_mirror_cleanup.py` | SQLite `260734` 将新结果关联到原失败行。真实传输期间可追加，取消后拒绝新增；已成功项不会被旧请求重放。移动在最终复核后判定；删除必须验证原始基线，缺失或同大小替换时保留。重试默认静默 |
| 0.5.0/1 | 已接入：作业编辑、联动、防环、多目标与延迟 | `service/syncJob/jobService.py`、`jobLinks.py`、`mapper/jobLinkMapper.py`、`test_stage3_links.py` | 运行中拒绝编辑；派发先持久化再领取。重启后的不确定执行记中断而不盲目重放；历史写入失败不能释放活动作业锁 |
| 0.5.0/1 | 已接入：登录、改名、两种 API 密钥 | `userService.py`、`controller/baseController.py`、`service/system/apiKey.py`、`test_stage3_auth.py` | PBKDF2 渐进迁移；按 TCP 对端限错，签名 HttpOnly 会话；仅生成/轮换显示密钥，数据库存摘要，执行权限不是管理员权限 |
| 0.5.0 | 已接入：逐项配置回退、在线设置 | `common/config.py`、`controller/settingsController.py`、`test_stage3_runtime.py` | `config.ini > 环境变量 > 默认`；白名单、原子保存，未修改字段不覆盖；不包含证书设置 |
| 0.5.0/1 | 已接入：高级通知、Bark、pushPlus、PushDeer、备注及仅失败 | `service/notify/`、`mapper/notifyMapper.py`、`test_backend_notify_stage3.py` | 保留原方法 0–4；2xx 成功判断、模板、重定向和渠道错误回归均为模拟 HTTP，不声称真实消息送达 |
| 0.5.0 | 已接入：内置引擎及存储挂载 | `mapper/storageMapper.py`、`service/engine/`、`controller/storageController.py`、`web/src/views/pages/engine/` | 保留外部引擎 ID/token/job 引用；按能力显示驱动，秘密不回显；编辑身份字段不能复用旧凭据。`test_mount_storage_schema.py`、`test_mount_credential_binding.py` |
| 0.5.0/1 | 已接入：本地目录、跨盘路径及程序/数据保护 | `drivers/local.py`、`localAccess.py`、`test_driver_local.py` | 实际临时文件系统。受保护目录、链接、非普通文件或属性不明时拒绝危险操作；非本机文件系统语义另验 |
| 0.5.0/1 | 部分验收：FTP / 显式 FTPS | `drivers/ftp.py`、`tests/integration/ftp_loopback.py`、`test_stage4_protocol_regression.py` | 真实回环服务验证 MLSD、二进制往返、覆盖及长度不符时保留原文件。FTPS 强制控制与数据通道加密；未知 CA 或主机名不匹配均在登录前失败。未连接外部 FTP 服务器或 NAS |
| 0.5.0/1 | 部分验收：SMB | `drivers/smb.py`、`tests/integration/smb_loopback.py`、`test_smb_publish_guard.py` | Impacket SMB2 回环验证登录、列目录、读写和文件中段定长读取；短流、暂存名碰撞和目标并发占用均保全文件。共享根及嵌套目录下的冒号文件名只验证客户端改名请求。未验证外部 NAS、DFS、Windows/Samba 或 SMB3 加密 |
| 0.5.0/1 | 部分验收：SFTP | `drivers/sftp.py`、`test_stage4_protocol_regression.py` | 密码/私钥、指纹验证和密钥解析缓存；真实回环 Paramiko 测试，不是生产服务器互通认证 |
| 0.5.0/1 | 部分验收：阿里云盘与独立 OAuth | `drivers/aliyun.py`、`aliyunAuth.py`、`apiServer/`、`test_cloud_task_lifetime.py` | 配置授权服务或直连；大于 10 MiB 可尝试秒传。支持分页、云端移动/改名、令牌 CAS。模拟控制面/回环 HTTP，不使用真实云账号。可自建源码服务，不发布上游镜像 |
| 0.5.1 | 已接入：crypt 加密与恢复 | `backupCipher.py`、`drivers/crypt.py`、`test_stage4_crypt_restore.py`、`test_crypt_backing_identity.py` | 本地作业验证密文和长名记录可迁移、明文逐字节恢复；拒绝对自身密文目录的双向镜像和移动，另有同盘独立目标的成功用例。错误密钥、损坏、缺少记录或取消时保留原目标；丢失密钥不能恢复 |
| 0.5.1 | 已接入：目录选择器、布局、双语与主题 | `home/components/pathSelect.vue`、任务双端详情、`RuntimeSettings.vue`、双端 locale | 引擎根禁止新建；保留旧路径。专用 Vite/后端及 Chromium 已验桌面英文浅色、390px 中文深色、批量启停、展开、挂载、两种密钥、秒传筛选与本地失败项重试；不是所有终端实机认证 |
| 本地专有 | 保留：媒体刮削 / Webhook / 代理 / 全局排除 | `service/{mediaScraping,webhook,system}`、`test_backend_v040.py`、`test_engine_builtin.py` | 媒体/Webhook 只选择外部引擎；代理仅用于原服务，未转接存储流量。外部 TMDb/通知使用模拟 |
| 0.5.0/1 | 部分验收：依赖、Docker、StaticX、Windows/macOS、Android | [平台矩阵](storage-platforms.md)、`requirements-storage.txt`、`.dockerignore`、`openlistsync.spec` | wheel 元数据 / 本机导入 / 配置检查不等于跨平台运行；见平台表中的依赖公告、许可及发布门槛 |
| 0.5.1 | **用户明确排除**：程序内 HTTPS / 页面更新器及授信清单 | 无新 HTTPS listener、证书 API、更新页面/下载执行或上游授信依赖 | HTTPS 反向代理仍可独立使用；自建 OAuth 服务不兼作更新服务 |

## 如何复核

- 源码检出并安装开发依赖后，运行 `.venv/bin/python -B tests/run_isolated.py`。它仅从本地 Git HEAD 提取已跟踪的 `data/start.py`，从临时 cwd 校验模块来源并发现后端测试；不要在真实运行目录上试验升级或清理。
- `tests/integration/openlist_local.py` 需显式指定 `OPENLIST_TEST_BINARY`；它自行启动/关闭独立 OpenList 实例并使用临时存储。`apiServer/test_app.py` 是可选授权服务的独立测试，不计入主后端发现数。
- FTP/FTPS 的 4 项回环集成测试独立运行，不计入后端发现数。测试专用依赖和命令见[FTP/FTPS 配置与验证](storage-platforms.md#ftpftps-配置与验证)。
- `test_smb_publish_guard.py` 的 7 项状态及改名回退单测计入后端总数。SMB2 的 5 项回环测试单独运行，不计入该总数；命令见[SMB 配置与验证](storage-platforms.md#smb-配置与验证)。
- `web/` 下运行 `npm test`、`npm run lint`；`node tests/integration/source_ui.mjs` 从项目根启动独立 Vite `18193` 和临时后端 `18194`，使用已安装的 Playwright 与 Chrome（可通过 `PLAYWRIGHT_MODULE`、`OPENLISTSYNC_TEST_PYTHON` 定位）。测试结束清理端口与临时状态，不访问已有服务。
- 恢复演练见 `test_upgrade_recovery.py`：合成旧库、故障回滚、SQLite `Connection.backup()` 离线恢复并重启迁移。不回滚线上表、不更改发布标签。
