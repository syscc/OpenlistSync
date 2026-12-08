<div align="center">
  <a href=""><img width="200px" alt="logo" src="web/public/logo.svg"/></a>
  <p><em>OpenlistSync · 多目标文件同步与 MoviePilot 入库联动</em></p>
  <div>
    <a href="https://github.com/syscc/OpenlistSync/blob/main/LICENSE">
      <img src="https://img.shields.io/github/license/syscc/OpenlistSync" alt="License" />
    </a>
    <a href="https://github.com/syscc/OpenlistSync/actions/workflows/build.yml">
      <img src="https://img.shields.io/github/actions/workflow/status/syscc/OpenlistSync/build.yml?branch=main" alt="Build status" />
    </a>
    <a href="https://www.python.org/">
      <img src="https://img.shields.io/badge/backend-python-326c9c.svg" alt="Python" />
    </a>
    <a href="https://vuejs.org/">
      <img src="https://img.shields.io/badge/frontend-vue-42b883.svg" alt="Vue" />
    </a>
    <a href="https://github.com/syscc/OpenlistSync/releases">
      <img src="https://img.shields.io/github/release/syscc/OpenlistSync" alt="latest version" />
    </a>
    <a href="https://github.com/syscc/OpenlistSync/releases">
      <img src="https://img.shields.io/github/downloads/syscc/OpenlistSync/total?color=%239F7AEA&logo=github" alt="Downloads" />
    </a>
    <a href="https://hub.docker.com/r/syscc/openlistsync">
      <img src="https://img.shields.io/docker/pulls/syscc/openlistsync?color=%2348BB78&logo=docker&label=pulls" alt="DockerHub" />
    </a>
  </div>
</div>

---

OpenlistSync 可以按计划或手动将一个源目录同步到多个目标。内置引擎支持本地目录、SMB、FTP/FTPS、SFTP、阿里云盘及加密挂载；B2、R2、OSS 等对象存储通过外部 [OpenList](https://github.com/OpenListTeam/OpenList) 挂载访问，而非内置 S3 直连。接入 [MoviePilot](https://github.com/jxxghp/MoviePilot) 后，入库通知可通过 Webhook 触发影视文件同步，再刷新 OpenList 媒体目录，供 STRM 驱动更新 `.strm` 文件。

本项目源自 [TaoSync](https://github.com/dr34m-cn/taosync) v0.4.0，独立发版。[v0.5.2 功能对照](https://github.com/syscc/OpenlistSync/blob/main/doc/taosync-v0.5.2-matrix.md)列出了已适配的功能及验证范围。`main` 还选择性移植了[上游 v0.5.5 发布后的大目录内存优化](https://github.com/dr34m-cn/taosync/commit/2bc91d4b3660b5ed6086f960121b8d433c7891e8)，并调整了同步后的目录刷新范围；这不是对 v0.5.5 的整版升级。这两项改动不在 OpenlistSync [v0.4.0 发行版](https://github.com/syscc/OpenlistSync/releases/tag/v0.4.0)中。

**如果好用，请 Star！非常感谢！**  [GitHub](https://github.com/syscc/OpenlistSync)  [DockerHub](https://hub.docker.com/r/syscc/openlistsync)

<details>

<summary>Webhook 与自动同步使用方法点击展开截图</summary>

由于更新频繁，截图仅供参考，以实际为准

#### MoviePilot需要用到的插件

1. `聚合消息通知` 用来发消息给 `OpenlistSync`
2. `外部消息转发` 用来通知 `OpenlistSync` 的消息至 `MoviePilot` 可选
3. 关于 `Openlist` 的驱动配置我建议吧所有网盘用别名聚合到一起，只要支持302的网盘均可以，然后 `Strm` 驱动配置到别名路径即可，`保存Strm本地路径` 记得开启选择本地媒体strm路径内

#### 聚合消息通知设置

![聚合消息通知设置](README/聚合消息通知.jpg)

1. 当前使用通知渠道选 `HTTP请求`
2. HTTP请求 请求方法 `POST` 请求URL `http://ip:8023/webhook`
3. 请求头
```
{
  "Content-Type": "application/json"
}
```
4. 请求参数
```
{
  "title": "${title}",
  "text": "${text}",
  "apikey": "如果配置了WEBHOOK_APIKEY则需要此字段"
}
```
5. 消息类型 选择 `整理入库`

#### 外部消息转发设置

![外部消息转发设置](README/外部消息转发.jpg)

1. 启用插件
2. 开启通知
3. 消息类型 `其他`

#### OpenlistSync通知配置

![通知配置](README/通知配置.jpg)

1. 方式选 `自定义`
2. 请求地址 `http://moviepilot_ip:port/api/v1/plugin/MsgNotify/send_json?apikey=api_token`
3. 请求方法 `POST`
4. 请求提类型 `application/json`
5. 标题参数名 `title`
6. 是否需要内容 `需要`
7. 内容参数名 `text`

#### 演示自动同步到网盘并自动入库

![任务自动同步中](README/任务自动同步中.png)

![任务自动同步结束](README/任务自动同步结束.jpg)

![任务通知流程](README/任务通知流程.jpg)

</details>


## 须知
> **重要**
> 可直接使用内置 OpenListSync 引擎同步本地目录，或按需启用网络存储，无需另外部署 OpenList。已有 [OpenList / AList](https://doc.oplist.org/) 仍可作为外部引擎；媒体刮削和 Webhook 自动建作业使用外部 OpenList。

> **警告！不要在外网暴露本系统，否则后果自负！**
> 建议仅在可信网络访问。确需远程访问时，请使用强密码和提供 TLS 的反向代理；程序不提供内置 HTTPS 监听。

> **文件一致性：** 多目标同步期间请保持源文件不变；各目标的成功记录不能证明它们收到了同一版本。移动作业若在最终核验期间超过时限，仍可能执行删源。必须保留源文件时，请用复制而非移动。

## 用途举例

#### 1. 同步备份

把本地文件备份到多个网盘或FTP之类的存储，或者在多个网盘之间同步文件等；

可以定时扫描指定目录下文件差异，让目标目录与源目录相同（全同步模式）；或仅新增存在于源目录，却不存在于目标目录的文件（仅新增模式）

#### 2. 定时下载

可以设置一次性任务（`cron`方式设置年月日时分秒，将在指定时间执行一次），可在闲时自动从特定网盘下载文件到本地

## 特性

* 开源免费，接受任意审查，几乎支持所有常用平台
  * windows-amd64
  * windows-arm64
  * darwin-amd64
  * darwin-arm64
  * linux-amd64
  * linux-arm64
  * linux-386
  * linux-arm-v6
  * linux-arm-v7
  * linux-s390x
  * linux-ppc64le
  * android-arm64-v8a
  * android-armeabi-v7a
* [GitHub Actions](https://docs.github.com/zh/actions) 提供各平台的构建流程；新存储驱动的实际依赖与验证范围见[平台矩阵](doc/storage-platforms.md)。
* Linux 独立程序提供 amd64、arm64、arm32 的 StaticX 构建；Android 客户端提供运行日志与网页双视图，并允许局域网访问后端
* 支持Docker，下载即用
* 前端使用 Vue 3、Vite、Element Plus 与 Pinia，支持亮色/暗色主题、简体中文/English 切换和独立移动端交互；后端响应与任务通知跟随所选语言
* 一级导航聚焦作业管理、媒体名字刮削、引擎管理和系统设置；全局排除与通知渠道统一在系统设置中维护
* 干净卸载，不用的时候删掉即可，无任何残留或依赖，不影响系统里其他程序
* 登录密码不可逆散列保存，支持重置密码，也可在首次创建数据库时通过配置文件或环境变量设置初始管理员密码
* 核心同步功能可在仅连接 OpenList 的环境运行；媒体刮削、通知等外部集成功能仅在配置并使用时访问 TMDb 或对应通知服务
* 大目录作业的待复制队列上限为 `4096` 项，队列满时扫描线程等待。实时进度按请求生成明细，源快照和任务历史分别流式写入 SQLite。这个上限不限制总文件数，也不限制仍随文件数增长的已完成记录和预检清单。
* 文件同步和目录刷新分别通知。配置了对应的 `SYNC_*_TARGETS` 时，未命中的作业不会追加该组媒体目录；未配置时保留旧规则。`{max}` 列举失败或 DST 默认源有部分季目录缺失时，不能只凭成功通知确认整库已刷新。见 [Webhook 刷新规则与示例](https://github.com/syscc/OpenlistSync/blob/main/README.md#webhook-与自动同步)。
* 同时管理外部 OpenList/AList 和一个受保护的内置引擎。内置引擎按本机能力提供本地目录、SMB、FTP/FTPS、SFTP、阿里云盘及加密目录挂载。
* 内置挂载可设置目录扫描缓存保留天数：默认 `30`，`0` 关闭并清除，`-1` 不过期。启用作业扫描缓存后可跨重启复用；在存储端直接改动的文件可能要等缓存到期或重新扫描才可见。周期完整比对、镜像和移动删除前仍核对实时状态。
* 挂载编辑器可直接浏览指定的 SMB 共享、FTP 和 SFTP（先测试并确认指纹），在存储根和已配置路径间切换；可在远程目录、阿里云盘以及 crypt 的底层目录内新建并选中子目录。虚拟引擎根不可新建目录。
* 阿里云盘秒传门槛支持 KB、MB、GB，默认 `10 MB`（按 1024 换算）。仅严格大于门槛的文件尝试秒传，设为 `0` 时包含所有非空文件。单独调整秒传策略、缓存天数或并发数不会清空源快照。
* 内置阿里云盘实时扫描会在列举前后核对目录 ID。查询失败或发现同一路径不再指向原目录时，不返回旧清单，而是丢弃本次作业在该挂载的内存扫描快照。下次判断该路径是文件还是目录时，会重新读取父目录。扫描不会锁定云端目录，期间请尽量避免移动或改名。
* 作业管理，可以新增/删除/启用/禁用/编辑/手动执行作业
* 媒体名字刮削，可以复用已配置的 OpenList 引擎，统一配置默认引擎、TMDb API 服务器、命名模板与改名线程，按 MoviePilot 风格浏览目录、搜索/填写 TMDb ID、预览命名并后台执行媒体目录/文件命名整理；支持根目录最后重命名、强制刷新缓存、任务进度、终止任务、手动执行历史任务、保留重命名日志和任务结果通知
* 系统设置支持配置通用代理服务器，自动识别 HTTP 或 SOCKS 协议；当前用于后端 TMDb API 请求，不影响 OpenList、同步任务和通知请求
* 支持排除项规则，可以排除指定目录或文件不同步
* 支持作业级文件大小过滤，可分别设置最小值和最大值；等于边界的文件仍参与同步
* 仅新增、全同步、移动三种模式
* 移动时复核全部目标和源文件；缺少可比较的内容哈希则保留源文件。目录只允许由支持非递归 `rmdirIfEmpty` 的存储清理。普通 OpenList 的删除接口可能递归，移动文件后保留源目录壳；不要在移动期间并发改写源文件。
* 内置移动还要求源和所有目标挂载的底层位置可比较且确认互相独立。跨本地/SMB/SFTP/FTP 等不同驱动的相对物理位置通常无法互证，系统会拒绝移动并保留源；如需传输，请改用复制模式。内容相同不等于两个副本。
* 源目录快照用于增量执行：首次和定期完整比对，其余运行不遍历无关目标子树；镜像写入前仍列举各目标涉及的父目录，按实际名称检查排除与冲突。每个文件在所有目标成功后保存检查点，失败、中止或配置变化不提交完整基线。
* 作业执行前拒绝源/目标相同、互为父子以及多个目标重叠的路径；同一作业不会并发执行
* 外部引擎共享复制额度，内置引擎按目标挂载限流（1～100，默认 5）。可批量启停定时作业，不影响仅手动作业。
* 镜像遇到仅大小写不同的名称或文件/目录换型，不会先删除旧目标再复制。本地到本地、且目标文件系统支持不覆盖现有名称的重命名时，先暂存并校验，再替换；其他组合报告冲突并保留旧数据。若进程中断或回滚遇到新占用，旧副本可能保存在目标父目录 `.ols-mirror-txn-<32位标识>/previous`。这是保留给恢复的目录，不会被下一次作业自动清扫；先停止相关写入，核对内容后再手工恢复。
* 内置传输中止后若仍未确认停止，会记为失败；在后台写入真正退出前，该引擎拒绝新的作业和写入，其他引擎不受影响。
* 定时同步支持间隔、`cron`、手动调用
* 同步进度、总体进度、同步速度、实时同步文件、预估时间等实时可视化查看
* 任务详情可单独重试失败文件，任务历史展开后可批量重试；重试创建新任务，保留原记录，不发送任务通知或触发媒体刷新。
* 存储可控，合理配置任务记录与日志保留天数，可以控制本程序所占用存储在可控范围内
* 支持普通或高级自定义请求、Server酱、钉钉、企业微信、Lark、Bark、pushPlus 和 PushDeer 通知。接收方可设置备注和仅失败通知；高级请求支持自定义头、请求体以及 `$title`、`$content` 变量。
* 作业联动可在完成或全部成功时立即或延迟执行后续作业；阻止循环，跳过运行中的目标。两种 API 密钥分别用于管理员操作和立即执行作业，默认均关闭。

## 媒体名字刮削

`媒体名字刮削` 菜单用于对 OpenList 中的电影或电视剧目录进行命名整理。它不会新建 OpenList 引擎，而是复用 `引擎管理` 中已经配置好的 OpenList；刮削相关参数统一在 `引擎管理 -> 刮削配置` 中维护。

刮削配置包含：

- 默认打开的 OpenList 引擎；
- TMDb API Key 或 Bearer Token、API 服务器、语言、成人内容开关和超时时间；
- 电影/电视剧命名模板、媒体扩展名、自定义词、制作组、自定义标签；
- 改名线程数、是否允许覆盖、是否刷新目录缓存、重命名日志保留数量。

使用流程：

1. 在左侧浏览或粘贴 OpenList 路径，选择需要整理的媒体目录；媒体文件直接位于转存目录时，也可以单独选中文件，并继续选择智能识别、电影或电视剧，仅预览和处理该文件，不会扫描同级目录。
2. 在右侧选择类型、递归、处理数量，可直接填写 TMDb ID；也可以点击 TMDb ID 输入框右侧搜索按钮，按名称搜索电影或电视剧，选中结果后自动回填 TMDb ID。
3. 点击 `预览命名` 查看原路径、命名后路径、目录重命名和目标冲突。
4. 确认无误后点击 `应用命名`，任务会在后台执行；可在 `重命名任务` 中查看进度、进入详情、终止任务或手动执行历史任务。

执行逻辑：

- 文件先改名并移动到季目录，根目录最后再重命名，避免根目录提前变化导致后续文件路径失效。
- 手动执行历史任务时会强制刷新源/目标根目录及其父目录缓存，减少 OpenList 缓存导致的误判。
- 使用预览结果执行时不会重复为每个文件再次查询 TMDb，优先按预览计划执行。
- `S00`、`S01` 与 `Season 0`、`Season 1` 等目录会识别为季目录；同父级季目录调整会优先重命名目录，并在文件移动后清理空的季目录。
- OpenList 批量移动超时时会刷新源/目标目录做二次核验，实际已完成的文件会补成功日志。
- 任务完成、部分失败、失败或中止后，会复用通知配置发送媒体刮削任务结果。

TMDb API 服务器默认为 `https://api.themoviedb.org`，可选择备用的 `https://api.tmdb.org`，也可输入自定义 HTTP/HTTPS 地址。如果所在网络需要代理，可在 `系统设置 -> 代理服务器` 中填写 `http://host:port` 或 `socks://host:port`；也支持 `user:password` 认证以及 `:password` 形式的仅密码认证。SOCKS5 仅密码认证使用零长度用户名兼容形式，需要代理服务器支持。代理地址保存后默认隐藏认证信息，点击输入框右侧的显示按钮可按需查看完整连接串。代理设置页可使用固定地址 `http://www.google.com/generate_204` 测试延迟；未填写代理地址时会直接连接，当前代理用于后端 TMDb API 请求。

## 使用方法

### 先启动

* 可执行程序

前往[Release](https://github.com/syscc/OpenlistSync/releases)下载对应平台的可执行程序，直接执行

> **提示**
> 开机自启、守护进程等可以参考[OpenList的方式](https://doc.oplist.org/guide/installation/manual#%E5%AE%88%E6%8A%A4%E8%BF%9B%E7%A8%8B)，把其中的 `openlist` 改为 `openlistsync`；注意，本程序**不需要 `server` 参数**

* docker

docker-compose.yaml 示例：

```yaml
version: "3.8"
services:
  openlistsync:
    image: syscc/openlistsync:latest
    container_name: openlistsync
    restart: always
    network_mode: bridge
    ports:
      - "8023:8023"
    user: "1000:1001"
    environment:
      - WEBHOOK_DELAY=60 # Webhook延迟触发秒数 取决是否需要等MoviePilot刮削完成后同步，如果不需要可以设置为3
      # - WEBHOOK_APIKEY= # Webhook API Key；若设置，则请求必须包含 apikey 字段且值匹配；若留空则不校验
      # - WEBHOOK_OPENLIST_NAME=OpenList # Webhook 自动创建任务时使用的 OpenList 引擎备注名；若未配置或留空，默认使用第一个引擎
      - TVsource=/media/电视剧        # 电视剧源根目录
      - MOVsource=/media/电影        # 电影源根目录
      # DST开头变量适用于临时存放（如追新电视剧），整季完结后可删除并同步至SYNC路径，非必要不需要启用！
      # - DST_TV_TARGETS=/shanct/电视剧 # 优先同步电视剧到此集合；支持 ,;: 分隔
      # - DST_MOV_TARGETS=/shanct/电影  # 优先同步电影到此集合；支持 ,;: 分隔
      # - DST_REFRESH_TV=/media/电视剧,/videos/电视剧 # DST 同步时的刷新集合；支持 ,;: 分隔
      # - DST_REFRESH_MOV=/media/电影,/videos/电影    # DST 同步时的刷新集合；支持 ,;: 分隔
      - SYNC_TV_TARGETS=/115/videos/电视剧,/ODC/tv{max}/电视剧   # 回退电视剧同步集合；{max} → 自动匹配最大数字后缀目录
      - SYNC_MOV_TARGETS=/115/videos/电影,/ODC/mov{max}/电影     # 回退电影同步集合；{max} → 自动匹配最大数字后缀目录
      - SYNC_REFRESH_TV=/115/videos/电视剧,/ODC/tv{max}/电视剧,/videos/电视剧 # SYNC 同步时的刷新集合
      - SYNC_REFRESH_MOV=/115/videos/电影,/ODC/mov{max}/电影,/videos/电影   # SYNC 同步时的刷新集合
      - SECOND=true # 启用二级目录（从 webhook 文本“类别：xxx”解析为二级路径，电视剧与电影均支持）
    volumes:
      - ./data:/app/data
```

### 再使用

访问 `http://ip:8023`

如果你没有修改，默认账号为`admin`，密码请到日志中查看输出，登录后请立即前往系统设置修改密码

> **注意**
> 如果没有显示这个日志，可以到同级目录的`data/log/sys_xxx.log`文件查看，通常在第一行

进入「引擎管理」：使用内置引擎时，先添加存储目录（例如命名为 `source` 和 `backup` 的两个本地目录），在「作业管理」选择 `/source/` 与 `/backup/`。使用外部引擎时，添加已有的 OpenList 地址和凭据。内置挂载不能暴露程序、运行数据和受保护的文件系统链接；请用专门的存储目录，不要选程序目录。源码安装详见[存储依赖与平台说明](doc/storage-platforms.md)。

**加密备份与恢复：**先创建底层存储，再用 crypt 挂载指向其中的专用备份目录；同步到 crypt 时写入的是密文，不会自动加密已有明文。保存后密钥、底层目录及目录名加密模式不可随意更改。单独离线保管加密口令，并备份数据库和 `data/secret.key`。迁移时须完整复制所有密文、隐藏文件和长名称的 `tsb-n-…` 配套记录。恢复时用相同口令及目录名模式在新位置挂载密文，将 crypt 作为源复制到空的普通目录，先核对恢复内容。**缺失密钥无法解密，单独恢复数据库也不能替代 `secret.key`。**

例如，`/vault/` 用普通挂载的 `/disk/archive/` 保存密文时，两者及密文目录中的子目录不能互为同步源和目标。无论是否加密目录名，作业都会在写入前拒绝这种配置。恢复可选用密文目录之外的空目录，例如 `/disk/restored/`；不要用同一共享经其他协议挂载后的路径作为恢复目标。

## 配置项

<details>
<summary>点击展开配置项</summary>

配置优先级：`data/config.ini` > 环境变量 > 默认值，按项回退。管理员可在线保存任务保留天数、任务超时、完整比对周期、阿里云授权服务地址和匿名统计开关。其他启动配置需重启。

`data/config.ini`文件示例（如该文件存在，则**优先级最高**）

```ini
[OpenlistSync]
# 初始管理员密码，仅首次创建数据库时生效；RANDOM 或空值表示随机生成
password=RANDOM
# 运行端口号
port=8023
# 登录有效期，单位天
expires=2
# 日志等级：0-DEBUG，1-INFO，2-WARNING，3-ERROR，4-CRITICAL；数值越大，产生的日志越少，推荐1或2
log_level=1
# 控制台日志等级：适用于v0.3.0及之后版本，与上同
console_level=2
# 系统日志保留天数，该天数之前的日志会自动清理，单位天，0表示不自动清理
log_save=7
# 任务记录保留天数，该天数之前的记录会自动清理，单位天，0表示不自动清理
task_save=0
# 任务执行超时时间，单位小时。一定要设置长一点，以免要备份的东西太多
task_timeout=72
# 源目录快照定期完整比对周期，单位天；0 表示关闭周期完整比对
source_full_scan_days=15
# 未指定引擎/挂载额度时的默认并发数，1～100
max_copy=5
```

上边的文件默认不存在，如需要，您可以手动在程序同级目录的`data`目录下创建`config.ini`，并填入上边的内容。注意，文件应使用`UTF-8`编码

| config.ini    | Docker环境变量    | 描述                                                         | 默认值           |
| ------------- | ----------------- | ------------------------------------------------------------ |---------------|
| password      | OPENLISTSYNC_PASSWORD | 初始管理员密码，仅首次创建数据库时生效；`RANDOM` 或空值表示随机生成；兼容 `TAO_PASSWORD`、`TAO_PASSWD` | RANDOM |
| port          | OPENLISTSYNC_PORT     | 运行端口号                                                   | 8023          |
| expires       | OPENLISTSYNC_EXPIRES  | 登录有效期，单位天                                           | 2             |
| log_level     | OPENLISTSYNC_LOG_LEVEL | 日志等级：0-DEBUG，1-INFO，2-WARNING，3-ERROR，4-CRITICAL；数值越大，产生的日志越少，推荐1或2 | 1             |
| console_level | OPENLISTSYNC_CONSOLE_LEVEL | 控制台日志等级：适用于v0.3.0及之后版本；与上同               | 2             |
| log_save      | OPENLISTSYNC_LOG_SAVE | 系统日志保留天数，该天数之前的日志会自动清理，单位天，0表示不自动清理 | 7             |
| task_save     | OPENLISTSYNC_TASK_SAVE | 任务记录保留天数，该天数之前的记录会自动清理，单位天，0表示不自动清理 | 0             |
| task_timeout  | OPENLISTSYNC_TASK_TIMEOUT | 任务执行超时时间，单位小时。一定要设置长一点，以免要备份的东西太多 | 72            |
| source_full_scan_days | OPENLISTSYNC_SOURCE_FULL_SCAN_DAYS | 源目录快照定期完整比对周期，单位天；0 表示关闭周期比对 | 15 |
| max_copy | OPENLISTSYNC_MAX_COPY | 创建存储/引擎未指定并发值时的默认额度；已有额度在引擎管理中修改 | 5 |
| anonymous_stats | OPENLISTSYNC_ANONYMOUS_STATS | 开启后仅向 `https://taoapi.dr34m.cn/v1/stats` 发送成功复制/移动的文件数和字节数。不含文件名、路径、账号或设备标识，不补报、不重试 | `false` |
| aliyun_auth_server | OPENLISTSYNC_ALIYUN_AUTH_SERVER | 阿里云扫码授权服务。只输入可信 HTTPS 地址或回环 HTTP；更换后重新授权 | `https://taoapi.dr34m.cn` |
| -             | TZ                | 时区                                                         | Asia/Shanghai |

匿名统计默认关闭。管理员可在「系统设置 → 运行参数与 API 密钥」中切换「匿名统计」并保存。关闭并保存成功后，尚未开始发送的报告会被丢弃，再次开启也不会补发；已经开始发送的请求无法撤回。

阿里云公用授权服务由第三方运营，可切换为[自建 OAuth 服务](apiServer/README.md)或使用直连模式。切换授权服务不能沿用旧授权。

</details>

## Webhook 与自动同步

- 端点：`POST /webhook`
- 行为：
  - 解析标题中“名称(年份)”并识别类型（是否包含 `Sxx`/`Exx`/`Exx-Exx` → 电视剧）
  - 如果存在同名且启用的作业，默认延迟 30 秒后触发手动执行（可通过 `WEBHOOK_DELAY` 或请求参数 `delay` 覆盖；上方 Compose 示例显式设置为 60 秒）
  - 若不存在同名作业：检查源存在后自动创建仅手动作业并立即执行；优先使用 `WEBHOOK_OPENLIST_NAME` 指定的外部 OpenList 引擎，未配置时使用首个外部引擎
  - 非静默作业成功或部分成功后会单独刷新目录。实际目标与配置根相同或位于其子目录时算命中。`DST_*_TARGETS` 优先：命中时按 DST 规则刷新；否则刷新作业实际目标，命中对应类别的 `SYNC_*_TARGETS` 才追加 `SYNC_REFRESH_*`。**兼容例外：**未配置该类别的 `SYNC_*_TARGETS` 时，仍可能追加媒体刷新目录。
  - 以电影配置为例：未设置 `DST_MOV_TARGETS`、且 `SYNC_MOV_TARGETS=/115/disk{max}/movies` 时，普通作业从 `/sync/tools` 同步到 `/B2/tools`、`/R2/tools`、`/oss/tools`，刷新只访问这三个目标，不会为 `{max}` 探测 `/115`。参与刷新的实际目标返回 404 时仍会报告；有其他路径成功时，缺失的备用媒体路径可以忽略。

> **刷新通知的边界：** `{max}` 父目录列举失败时会回退到“前缀 + 1”，因此可能跳过媒体映射；使用 DST 默认媒体源按季刷新时，一季成功也可能掩盖另一季的 404。这两种情况下，成功通知不代表所有预期目录都已刷新。

### 运行时环境变量

| 变量 | 说明 | 示例 |
|---|---|---|
| `WEBHOOK_DELAY` | Webhook 延迟触发时间（秒） | `60` |
| `WEBHOOK_APIKEY` | Webhook API Key，可选。设置后，Webhook 请求必须包含 `apikey` 字段且值匹配 | `123456` |
| `WEBHOOK_OPENLIST_NAME` | Webhook 自动创建任务时使用的外部 OpenList 引擎备注名；未配置时使用首个外部引擎 | `OpenList` |
| `TVsource` | 电视剧源根 | `/media/电视剧` |
| `MOVsource` | 电影源根 | `/media/电影` |
| `DST_TV_TARGETS` `DST_MOV_TARGETS` | 优先同步根集合（原样使用），存在同名目录时仅同步到这里；仅在末尾追加“名称(年份)”；支持 `,;:` 分隔 | 例如 `/shanct/电视剧` 或 `/shanct/电影` |
| `SYNC_TV_TARGETS` | 电视剧同步目标根集合，用 `,;:` 分隔，支持 `{max}`；仅在末尾追加“名称(年份)” | 例如 `/115/videos/电视剧,/ODC/tv{max}/电视剧` 或 `/115/videos/tv,tv{max}/tv` |
| `SYNC_MOV_TARGETS` | 电影同步目标根集合，支持 `{max}`；仅在末尾追加“名称(年份)” | 例如 `/115/videos/电影,/ODC/mov{max}/电影` 或 `/115/videos/mov,mov{max}/mov` |
| `DST_REFRESH_TV` `DST_REFRESH_MOV` | 当命中 `DST_*` 同步集合时使用的刷新集合；仅在末尾追加“名称(年份)”；支持 `,;:` 分隔 | 例如 `/media/电视剧,/videos/电视剧` 或 `/media/电影,/videos/电影` |
| `SYNC_REFRESH_TV` | 当走 `SYNC_*` 同步集合时使用的刷新集合（仅在末尾追加“名称(年份)”） | 例如 `/115/videos/电视剧,/ODC/tv{max}/电视剧,/videos/电视剧` |
| `SYNC_REFRESH_MOV` | 当走 `SYNC_*` 同步集合时使用的刷新集合（仅在末尾追加“名称(年份)”） | 例如 `/115/videos/电影,/ODC/mov{max}/电影,/videos/电影` |
| `SECOND` | 启用二级目录（从 webhook 文本“类别：xxx”解析为二级路径）；开启后源与目标都将拼接该二级目录；电视剧与电影均支持 | `true` |

- 占位符说明：`{max}` 占位符（支持任意层级）。语法：`前缀{max}`（如 `tv{max}`、`disk{max}`）。系统会自动扫描父目录下（如果未指定父目录则默认为根目录 `/`）以该前缀开头的所有子目录，并选择数字后缀最大的那个。例如：`/ODC/tv{max}/电视剧` 会扫描 `/ODC` 下的 `tv*`，若有 `tv1`~`tv9`，则替换为 `/ODC/tv9/电视剧`。
- 源存在判定：`TVsource` 或 `MOVsource` 下存在 `名称(年份)` 目录才会创建作业。


## 项目目录

```text
OpenlistSync/
├── main.py                         # Tornado 后端入口，注册 Web/API/静态资源路由
├── main_android.py                 # Android WebView 主进程入口
├── buildozer.spec                  # Android arm64-v8a/armeabi-v7a 构建配置
├── openlistsync.spec               # PyInstaller 与 StaticX 共用打包配置
├── requirements.txt                # Python 运行依赖
├── requirements-storage.txt        # 网络存储/加密可选 wheel 依赖
├── apiServer/                       # 可选独立 OAuth 服务和匿名累计量接收端，不代理文件流量
├── Dockerfile                      # 默认 Docker 镜像构建入口
├── docker-compose.yaml             # Docker Compose 示例
├── dockerfiles/                    # 多平台/不同构建方式的 Dockerfile
├── common/                         # 通用配置、数据库连接、日志、语言与工具方法
│   ├── config.py                   # 读取 data/config.ini、环境变量与默认配置
│   ├── androidPaths.py             # Android 私有运行目录和旧数据迁移
│   ├── directoryCache.py           # 挂载目录清单持久缓存，与作业源快照分开
│   ├── httpApp.py                  # 桌面、容器与 Android 共用的 Tornado 路由工厂
│   ├── locales.py                  # YAML 语言包加载、语言识别与回退
│   ├── sqlBase.py                  # SQLite 基础访问封装
│   └── sqlInit.py                  # 数据库初始化与版本迁移
├── locales/                        # 后端简体中文与 English 语言包
├── controller/                     # Tornado API 控制器
│   ├── baseController.py           # 登录态校验与统一响应封装
│   ├── jobController.py            # 作业、任务与引擎接口
│   ├── jobLinksController.py       # 联动规则与派发历史
│   ├── settingsController.py       # 可在线编辑的设置
│   ├── storageController.py        # 内置引擎挂载、授权与浏览
│   ├── mediaScrapingController.py  # 媒体名字刮削配置、浏览、预览、执行与任务接口
│   ├── notifyController.py         # 通知配置接口
│   ├── systemController.py         # 用户、语言、系统配置接口
│   └── webhookController.py        # Webhook 入口
├── mapper/                         # SQLite 数据访问层
│   ├── jobMapper.py                # 作业与任务数据
│   ├── jobLinkMapper.py            # 联动规则与持久派发
│   ├── storageMapper.py            # 内置引擎、存储挂载与拓扑迁移
│   ├── mediaScrapingMapper.py      # 媒体名字刮削任务、执行日志与明细数据
│   ├── notifyMapper.py             # 通知配置数据
│   ├── openlistMapper.py           # OpenList 引擎数据
│   ├── systemConfigMapper.py       # 系统配置数据，如全局排除项和代理服务器
│   └── userMapper.py               # 用户数据
├── media_tools/                    # 媒体整理核心工具
│   └── openlist_media_renamer.py   # OpenList 媒体识别、TMDb 查询、命名预览与重命名执行
├── service/                        # 业务逻辑层
│   ├── main.py                     # Android 后台服务与本机日志页入口
│   ├── mediaScraping/              # 媒体名字刮削配置、预览、后台任务、日志与中止逻辑
│   ├── openlist/                   # OpenList API 客户端与引擎管理
│   ├── engine/                     # 引擎选择、并发额度与作业视图
│   ├── storage/                    # 挂载管理、凭据、路径保护、加密和各驱动
│   │   └── mirrorReplace.py        # 本地镜像冲突的暂存、校验与回滚
│   ├── syncJob/                    # 作业调度、同步执行、任务统计
│   │   └── targetPreflight.py      # 按目标实际拼写逐级检查待写路径
│   ├── notify/                     # 通知发送、自定义模板及渠道响应校验
│   ├── system/                     # 启动初始化、日志清理、用户与系统配置
│   └── webhook/                    # Webhook 解析、自动建作业与刷新
├── web/                            # 当前 Vue 3 + Vite 前端源码
│   ├── public/                     # 公共静态资源；logo.svg 是唯一项目品牌 Logo 源图
│   │   └── logo.svg
│   ├── src/
│   │   ├── api/                    # 前端 API 封装
│   │   ├── router/                 # 前端路由
│   │   ├── store/                  # Pinia 状态
│   │   ├── utils/                  # 前端工具与枚举
│   │   └── views/                  # 页面与组件，含作业管理、媒体名字刮削和集中式系统设置等
│   ├── package.json                # 前端依赖与脚本
│   └── vite.config.js              # Vite 开发服务与代理配置
├── tests/                          # 后端迁移、同步与通知回归；integration/ 含独立 OpenList、FTP/FTPS 和 SMB2 回环测试
├── README/                         # README 引用的截图资源
├── doc/                            # 文档与历史 changelog
└── data/                           # 源码启动脚本与本地运行数据
    ├── start.py                    # 源码模式安装依赖、启动、停止与重启脚本
    ├── openlistsync.db             # SQLite 数据库（本地生成，不提交）
    ├── config.ini                  # 可选运行配置
    ├── secret.key                  # 会话签名与挂载凭据密封所需，须私下备份
    └── log/                        # 运行日志
```


应用安装图标由 `web/public/logo.svg` 统一生成到 `web/dist/native-icons/`，不在源码树或公共网页资源中维护 PNG/ICO 副本。CI 发布流程、Docker 构建会自动生成图标；普通 `npm run build` 只构建网页。手动准备桌面或 Android 包时，在 `web/` 下运行 `npm run build:native`，需预装 librsvg 和 ImageMagick（`rsvg-convert`、`magick` 或 `convert`）及 POSIX shell。Docker 本地构建需先在 `web/` 下运行 `npm ci && npm run build`；若缺少 `web/dist/index.html`，Dockerfile 会明确提示并停止。

## 接口概览

- `GET/POST/PUT/DELETE /svr/openlist` 引擎管理（列表、子目录、增删改）
- `GET/POST/PUT/DELETE /svr/job` 作业管理（列表、详情、手动执行、启用/禁用、中止、删除）
- `GET/POST/DELETE /svr/job/links` 作业联动与调度历史
- `GET/PUT /svr/settings` 运行设置；`GET/PUT /svr/settings/api-key` 管理通用/执行密钥。`Authorization` 直接传入密钥，执行密钥只允许 `PUT /svr/job`，JSON 为 `{"pause":null}` 和可选的正整数 `id`，不能管理挂载或批量启停。
- `GET/POST/PUT/DELETE /svr/storage` 内置引擎挂载、目录浏览、测试连接与云端文件操作；`remoteBrowse` / `remoteMkdir` 用于 SMB、FTP、SFTP，`aliyunBrowse` / `aliyunMkdir` 用于选定云盘。crypt 选择器的 `backingBrowse` / `backingMkdir` 绑定 `engineId`、`mountId` 和 `configVersion`；挂载变更后需重新选择。管理列表不包含已保存的明文凭据。
- `GET/POST/PUT/DELETE /svr/notify` 通知配置（列表、增删改、测试）
- `GET/POST /svr/language` 后端默认语言读取与修改
- `GET/POST /svr/system/config` 系统配置、全局排除项与通用代理服务器
- `GET /svr/system/proxy/reveal` 按需读取已保存的完整代理连接串（需要登录，禁止缓存）
- `POST /svr/system/proxy/test` 使用固定 Google 204 地址测试代理延迟
- `GET/POST/PUT /svr/media/scraping` 媒体名字刮削（配置、浏览 OpenList 路径、TMDb 搜索、预览命名、后台执行、任务列表、任务详情、终止与手动执行）
- `POST /webhook` Webhook 触发（标题解析、自动建作业与刷新）。支持参数 `apikey`（URL参数或Body参数），若服务端配置了 `WEBHOOK_APIKEY` 则必须提供且匹配。

## 排除项规则简单说明

- `OpenlistSync` 的排除项规则是一种类似gitignore的规则；
  - `OpenlistSync` 规定的排除项根目录为同步来源或目标目录，例如你的来源目录为 `/baidu/pan/` ，使用规则 `/123321/*` 将忽略目录 `/baidu/pan/123321/` 下的文件；使用 `/baidu/*` 不会有效果。

```
.*              表示忽略所有 . 开头的文件和目录
*.a             表示忽略所有 .a 结尾的文件
/a.jpg          表示仅仅忽略项目根目录下的 a.jpg 文件，不包括 /abc/a.jpg
data/:          表示忽略data目录下的所有内容，不忽略 data 文件
/data:          表示忽略根目录下的data文件
/*.pdf:         表示忽略/a.pdf，不忽略 /doc/a.pdf
**/a.txt:       表示忽略/a.txt,a/a.txt,a/b/a.txt等
a/**/b.txt:     表示忽略a/b.txt, a/x/b.txt,a/x/y/b.txt等
/mtk/do.doc     表示过滤某个具体文件
fd1/*           表示忽略/fd1/，/fd0/df1/等下所有文件
/fd1/*          表示忽略/fd1/下所有文件，不包括/fd0/fd1/,/fd2/fd1/等
```

## Star随时间

[![Stargazers over time](https://starchart.cc/syscc/OpenlistSync.svg?variant=adaptive)](https://starchart.cc/syscc/OpenlistSync)
