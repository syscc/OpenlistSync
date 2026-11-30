# 内置存储：依赖与分发矩阵

**只使用外部 OpenList / AList 不需要安装存储扩展。** `requirements.txt` 是基础环境；本地目录使用 Python 标准库。FTP/FTPS、SFTP、SMB 和云盘驱动均需 `cryptography` 来密封配置中的凭据（factory 按驱动依赖检查此能力）；SMB 另需 `smbprotocol`（提供 `smbclient`），SFTP 另需 `paramiko`。crypt 加密挂载本身也需要 `cryptography`。缺包时不应提供相应驱动，尤其不能把凭据密封或加密挂载降级为明文。

在项目虚拟环境中按需执行，第二条只接受 wheel，没有匹配项时会报错，不尝试在主机上编译原生库：

```sh
python -m pip install -r requirements.txt
python -m pip install -r requirements-storage.txt  # 仅需 SMB / SFTP / crypt / FTP / 云存储驱动时
python -m pip check
```

## FTP/FTPS 配置与验证

FTP 挂载默认用 21 端口和被动模式。勾选 TLS 后，客户端通过 `AUTH TLS` 升级控制连接，并通过 `PROT P` 保护传输文件和目录列表的数据连接；证书必须受客户端信任，并匹配挂载配置中的主机名或 IP。不支持隐式 FTPS，仅改端口不能切换协议。未勾选 TLS 的普通 FTP 不加密账号和文件内容。

根目录填写登录后可见的远程路径。驱动使用 `MLSD` 获取目录项和类型，服务器及账号需要支持该命令；根目录不是 `/` 时，还需要能列出其父目录以确认根目录存在。SFTP 使用 SSH，是另一种挂载类型。

从仓库根目录运行以下命令。测试单独使用一个虚拟环境，不需要 OpenList 实例、数据库或网盘账号，也不需要在应用环境安装 FTP 服务端：

```sh
ftp_test_dir=$(mktemp -d)
uv venv --no-python-downloads --python .venv/bin/python "$ftp_test_dir/venv"
uv pip install --python "$ftp_test_dir/venv/bin/python" -r tests/integration/requirements-ftp.txt
"$ftp_test_dir/venv/bin/python" -IB tests/integration/ftp_loopback.py
```

测试服务只监听 `127.0.0.1`，使用临时账号、临时目录和只在测试进程内信任的 CA。macOS arm64 上，CPython 3.9.6（LibreSSL 2.8.3）和 3.11.15（OpenSSL 3.5.6）各通过同一组 4 项：普通 FTP 与显式 FTPS 的二进制上传、覆盖、下载和长度不符保全；未知 CA 和受信 CA 签发但主机名不符时均在发送 `USER`、`PASS` 或 `STOR` 前拒绝连接。此测试使用被动模式，独立于 `tests/run_isolated.py`，不能替代对实际 NAS、远程服务器或跨防火墙传输的互通验收。

## SMB 配置与验证

主机、共享名和共享内的目录分别填写。例如 `\\nas\backup\photos` 对应主机 `nas`、共享名 `backup`、根目录 `photos`。端口默认 445，可以指定其他端口。首次上传会先在目标目录独占创建暂存文件；若原本没有目标，发布时不会覆盖传输期间才出现的同名文件。

从仓库根目录运行以下独立测试。临时服务只绑定 `127.0.0.1` 的动态端口，只导出为该次测试创建的目录；账号和密码在内存中随机生成。不需 sudo、系统共享或真实 NAS，也不需要把测试服务端装进应用环境：

```sh
smb_test_dir=$(mktemp -d)
uv venv --no-python-downloads --python .venv/bin/python "$smb_test_dir/venv"
uv pip install --python "$smb_test_dir/venv/bin/python" -r tests/integration/requirements-smb.txt
"$smb_test_dir/venv/bin/python" -IB tests/integration/smb_loopback.py
```

macOS arm64 上，CPython 3.9.6（`smbprotocol` 1.16.1）和 3.11.15（1.17.0）各通过同一组 5 项 SMB2 回环用例：首次写入与覆盖、列目录与分段读取、短流保全、错误密码拒绝、暂存名碰撞和并发新占用。文件内容从共享端和客户端分别核对。服务端使用 Impacket 0.13.1 的文件服务实现；未测实际 Windows、Samba 或 NAS、DFS、域认证及 SMB3 加密。本组不计入 `tests/run_isolated.py`。

## 平台矩阵

“扩展”指分发配置显式安装上述三个可选包；没有完整 wheel 则安装失败，不静默产出缺功能的扩展版。“基础”指保留原平台目标，但不随包提供依赖扩展包的驱动。不代表底层文件系统有额外权限，也不代表已经连通过真实服务。

| 平台 / 架构 | 分发配置 | 本次证据及边界 |
| --- | --- | --- |
| macOS 源码 arm64 | 基础或扩展 | CPython 3.9.6 与 3.11.15 实际从 wheel 安装后可导入驱动库；离线创建阿里云连接池及 SOCKS 代理管理器。没有连接远端。 |
| Linux 源码 | 基础；有完整 wheel 可选扩展 | CPython 3.11 的 x86_64/aarch64 glibc 2.31、musl 目标解析通过；非本机运行结果。 |
| Docker / 镜像中提取的 Linux 程序 | Alpine 3.20；amd64/arm64 扩展，arm/v6、arm/v7、386、s390x、ppc64le 基础 | 64 位两种目标的 musl wheel 元数据解析通过；其余目标未匹配同一套原生依赖（如 PyNaCl 1.6.2 只提供两种 musllinux 架构）。未构建镜像，未运行提取的程序。 |
| Windows PyInstaller | amd64、arm64 配置扩展 | CPython 3.11 amd64 整组解析通过；arm64 仅扩展组通过，含平台专属 `sspilib`。arm64 基础组原有 `PyYAML==6.0.3` 无 CP311 wheel，不能声称整包可构建。未运行 `.exe`。 |
| macOS PyInstaller | amd64、arm64 配置扩展 | CPython 3.11 两组解析通过；Intel 选用 cryptography 48.0.1，arm64 为 49.0.0。未运行打包程序。 |
| Linux StaticX | Debian Bookworm 的 Python 3.11 镜像；amd64/arm64 使用扩展依赖，arm32（arm/v7）使用基础依赖；三个目标均打入 `tzdata` | 此前的 glibc 2.31 结果仅为依赖解析。StaticX 打包设置 `OPENLISTSYNC_STATICX=1` 收集时区资源；包构建成功不等于已验证目标机器上的动态库装载、临时目录权限或运行行为。 |
| Android APK | arm64-v8a、armeabi-v7a 显式选用 p4a 2024.01.21 的 `cffi`、`cryptography` recipe，目标是本地目录与 crypt，不是桌面扩展版 | recipe 提供的 cryptography 2.8 本身没有 `AESSIV`，crypt 依赖应用层兼容路径；实际驱动按运行时导入检测。未打入 Paramiko 或 smbprotocol，不承诺 SFTP/SMB。未构建 APK、未上机验证。 |

Android APK 使用 Buildozer 的 debug 构建。未配置 `ANDROID_DEBUG_KEYSTORE_BASE64` 时，由 Android 构建工具生成本次运行的调试签名；不同构建的证书可能不同。需要支持覆盖安装时，可在 GitHub Actions 配置与已安装 APK 对应的 debug keystore（别名 `androiddebugkey`，采用 Android 默认 debug 口令），不要提交或输出私钥。无论采用哪种方式，CI 都会用 `apksigner verify --print-certs` 验证最终 APK；配置固定密钥时还必须匹配其证书 SHA-256。签名不同的 APK 无法直接覆盖安装；卸载会删除应用私有数据，请先备份。

## 为什么不复制 Python 3.11 的整份锁

- 上游 v0.5.1 锁中的 `smbprotocol==1.17.0`、`urllib3==2.7.0` 要求 Python ≥3.10；直接复制会打断已有 Python 3.9.6。上游没有本项目媒体代理需要的 PySocks。基础 pip 环境保留 `PySocks==1.7.1`、`requests==2.32.3`，将直接使用的 urllib3 限定为 `>=2.6.3,<2.9`。Android 的 Requests 原本不锁版，固定在 Python 3.11 可用的 2.34.2，配 urllib3 2.8.0，不降回桌面旧版。阿里云上传依赖 `_new_conn`、`_dns_host`、连接池和 `blocksize`；升级时要复查这些行为以及 SOCKS 代理，不能仅跑 `pip check`。
- `requirements-storage.txt` 是跨平台直接依赖范围，**不是哈希锁**。`cryptography>=43,<50` 用于 Fernet、AES-GCM/SIV 等；`smbprotocol>=1.15,<2`、`paramiko>=3.5,<5` 允许按解释器和 ABI 选择 wheel。macOS arm64 实测组合（cryptography / smbprotocol / paramiko / urllib3）：3.9.6 为 `49.0.0 / 1.16.1 / 4.0.0 / 2.6.3`，3.11.15 为 `49.0.0 / 1.17.0 / 4.0.0 / 2.8.0`。3.9.6 的系统 SSL 是 LibreSSL 2.8.3，urllib3 报支持警告；这不是该 TLS 环境获得认证。
- SMB 还需要 pyspnego；Windows 还会安装 sspilib。SFTP 带入 bcrypt、PyNaCl（libsodium）和 invoke，加密轮子还涉及 cffi。未请求 Kerberos/GSSAPI extras。用 `requirements-storage.txt` 单独安装，避免将 wheel-only 限制施加给已有基础依赖；不为小众架构添加 Rust 工具链、降低密码库版本或更换基础镜像。

## 复核、许可与发布门槛

无需构建即可用现有 `uv` 复核一个目标的 wheel 元数据（可替换 `--python-platform` 与版本）。这不安装目标运行时，更不是 Docker/Windows/StaticX/Android 测试：

```sh
uv pip compile requirements.txt requirements-storage.txt --no-build --no-cache \
  --no-python-downloads --python-version 3.11 --python-platform x86_64-unknown-linux-musl
```

1. **更新与安全。** 为每个目标保留实际解析的版本清单、wheel 哈希和安全公告审查结论。`dockerfiles/install-storage-wheels.sh` 在扩展目标先验导入，再执行 `pip check` 并打印已安装版本。可安装不等于安全：PyPI 对 cryptography 49.0.0（GHSA-g6cj-pr64-35w5）、Paramiko 4.0.0（GHSA-r374-rxx8-8654）、原有 Requests 2.32.3 和 Python 3.9 可选的 urllib3 2.6.3 均列有公告。Windows arm64 在当前范围内还会回退到 cryptography 46.0.3。**未完成影响判定、修订版本/解释器约束及回归前，不把这些组合视为发布批准。**
2. **第三方许可。** 按已核的 wheel metadata：smbprotocol、pyspnego、cffi 为 MIT；cryptography 为 Apache-2.0 OR BSD-3-Clause；Paramiko 标记 LGPL-2.1；bcrypt、PyNaCl 为 Apache-2.0，PyNaCl 另附 libsodium 许可；invoke 为 BSD-2-Clause，PySocks 为 BSD，Requests 为 Apache-2.0，urllib3 为 MIT。`openlistsync.spec` 按实际安装的扩展递归收集 `.dist-info`（含 wheel 自带许可）。发布方仍须按实际 wheel/内嵌库核对并随附可取阅的 LICENSE/NOTICE、满足 LGPL 源码和替换/重新链接等适用义务；打进单文件并不自动完成合规。
3. **目标环境验收。** 用隔离目录和测试凭据验证：基础环境可启动并使用普通 OpenList，能力列表不暴露缺包驱动；扩展环境另测 SMB/SFTP 连接、主机身份校验、读写及断线处理，crypt 往返与错误口令/损坏密文拒绝。对真正的冻结程序还要在没有开发环境的目标机复验动态扩展和证书。未完成目标机验证，不能认定产物可用。
4. **退回基础配置。** 源码部署可改用干净的基础虚拟环境；回滚前暂停依赖扩展的任务，保留原环境、数据目录、挂载配置与密钥备份。基础版不会替代解密或恢复数据；无需删除数据库或重置密钥。
