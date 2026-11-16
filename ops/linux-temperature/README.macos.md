# macOS 本机温度 MQTT 上报

在 Apple Silicon Mac 上原生运行 `macmon` 和普通用户的 Python 采集脚本。`macos_agent.py` 复用 `agent.py` 的 MQTT 5、TLS 证书校验、QoS 1、SQLite 待发队列、自动重连与断网补报，不依赖 Docker 或 Apple Container。它们运行的 Linux 虚拟机不能直接替代 macOS 宿主机的温度读取接口。

每 60 秒执行一次固定命令 `macmon pipe -s 1 -i 1000`，单次超时 5 秒。只读取 `temp.cpu_temp_avg` 和 `temp.gpu_temp_avg`，分别上报 `cpu_temperature_c` 和 `gpu_temperature_c`，代表整体 CPU/GPU 温度，不是室温或单核心温度。不采集功耗、每核心数值等其他字段。

## 架构

```mermaid
%%{init: {'theme':'base','themeVariables':{'background':'#0b1220','primaryColor':'#15253c','primaryTextColor':'#ffffff','primaryBorderColor':'#6ee7ff','lineColor':'#ffffff','secondaryColor':'#24354b','tertiaryColor':'#15253c','clusterBkg':'#111b2c','clusterBorder':'#a5b4fc','edgeLabelBackground':'#0b1220'}}}%%
flowchart LR
  subgraph MAC["macOS 宿主机 · 普通登录用户"]
    A["macmon 原生读取\nCPU / GPU 整体温度"] --> B["macos_agent.py\nlaunchd · 普通用户 · 每 60 秒"]
    B --> C[("SQLite 待发队列")]
  end
  C -->|"MQTT 5 · TLS · QoS 1"| E["EMQX"]
  E -->|"成功 PUBACK 才删待发"| C
  subgraph SERVER["现有采集服务器"]
    E --> I["ingestor\n先持久化再确认消息"]
    I --> Q[("SQLite 入库队列")]
    Q -->|"加工数据"| L[("本地 PostgreSQL")]
    Q -->|"加工数据"| S[("Supabase PostgreSQL")]
    Q -->|"原始数据"| D[("Cloudflare D1")]
    L --> V["限定只读视图"] --> G["现有 Grafana 设备温度"]
  end
  classDef node fill:#15253c,stroke:#6ee7ff,color:#ffffff,stroke-width:2px
  classDef store fill:#35220c,stroke:#fbbf24,color:#ffffff,stroke-width:2px
  class A,B,E,I,V,G node
  class C,Q,L,S,D store
```

PUBACK 只确认 MQTT 代理接收，不能替代双 PostgreSQL 的实际入库验收。服务器沿用现有保留配置；此程序不修改云端保留时间。

## 依赖与安装

先通过官方 Homebrew 安装 `macmon`，使用现有 Python 创建专用虚拟环境并安装 `paho-mqtt==2.1.0`。不使用 sudo，也不修改系统 Python：

```sh
brew install macmon
base="$HOME/Library/Application Support/one-minihouse-temperature"
mkdir -p "$base"
chmod 700 "$base"
/usr/bin/python3 -m venv "$base/venv"
"$base/venv/bin/python3" -m pip install 'paho-mqtt==2.1.0'
```

复制 [config.macos.example.json](config.macos.example.json) 到未提交的私有配置，填写专用 MQTT 账号及其密码文件。`macmon_path` 仅接受 `/opt/homebrew/bin/macmon` 或 `/usr/local/bin/macmon`。实际主机名、地址、账号、密码和设备身份都不能写入示例或提交。

`agent.py`、`macos_agent.py`、`install-macos.sh` 放在同一目录。先只读检查配置和真实读数，再安装：

```sh
"$base/venv/bin/python3" macos_agent.py --config /absolute/path/private-config.json --check
"$base/venv/bin/python3" macos_agent.py --config /absolute/path/private-config.json --read-once
sh install-macos.sh /absolute/path/private-config.json /absolute/path/mqtt-password "$base/venv/bin/python3"
```

安装器仅写入当前用户专用的 `~/Library/Application Support/one-minihouse-temperature/` 和 `~/Library/LaunchAgents/org.one-minihouse.temperature.plist`。程序、配置、密码为 0600，专用目录为 0700；配置中的密码路径改为安装后的受限文件。更新前备份已有受管理文件到该目录的 `backups/`，SQLite 数据和原 MQTT 凭据不被删除。虚拟环境不自动重建、安装器不自动安装依赖。

安装默认**不启动**，先完成发布账号的限定主题权限及现有入库账号的订阅配置。授权应允许此主机发布自身 `status`、`devices/<device>/state` 和 `telemetry`，拒绝其余发布和全部订阅。

LaunchAgent 在该用户图形会话登录后运行；它不代表机器重启后、无人登录时也会启动。需要无人登录运行属于另行管理的 LaunchDaemon 部署，不能用本安装器声称已经覆盖。

## 无需图形登录：迁移到 LaunchDaemon

已有的普通用户安装可用 `install-macos-daemon.sh` 迁移到 system 域。此步骤需要一次 sudo 权限；**采集进程仍通过 `UserName`、`GroupName` 以原普通用户运行**，不会以 root 读取或发布温度。长期新增的 root 所有文件只有 `/Library/LaunchDaemons/org.one-minihouse.temperature.plist`；现有程序、账号、配置、密码、虚拟环境及 SQLite 均沿用原用户的专用目录。

先核对脚本和目标用户，再在 Mac 上执行：

```sh
sudo /bin/sh /absolute/path/install-macos-daemon.sh "$(id -un)"
```

迁移器只接受既有专用 LaunchAgent 模板和固定专用目录。它先检查用户 UID、文件所有权和权限，并以该普通用户执行 Python 配置检查、Paho 导入及 `macmon --version`；不会以 root 导入用户程序。缺少的专用日志也以原用户创建，避免 launchd 首次创建为 root 所有。准备并 lint 新 plist、记录原状态后，才卸载 GUI 任务并持久禁用它，随后在 system 域启用新任务。`bootout` 返回成功时旧进程可能仍处于 SIGTERMed；每次正常或回滚卸载后都先等待目标任务实际消失，最多 20 秒，避免与新任务重叠。查询还校验返回的域前缀；未知格式或查询错误不会被当作任务不存在。上线检查同时核对真实进程 PID 的 UID/GID，身份不符即失败。

失败会尝试恢复原 system plist、服务加载状态与 GUI 禁用状态，并重新读取实际 loaded/disabled 状态核对原快照，不能只以命令退出码判成功。输出包含初始、最终或回滚后的状态；原来未加载的 GUI 任务不会被描述成已恢复运行。若回滚本身失败，脚本会明确报错，不能据此声称迁移完成。成功后重复执行时，若 plist 和服务身份相同，只核验并返回，不覆盖队列或配置。原 LaunchAgent plist 保留作回退入口。

迁移器需要能读取原用户 GUI 域的禁用状态；首次迁移或重新核验时应保持该用户已登录。GUI 域不可用时，它会在任何服务改动前停止，而不是猜测原状态。这个安装检查前提不影响迁移后的 system 任务在无人图形登录时启动。

```sh
sudo launchctl print system/org.one-minihouse.temperature
cat "$base/data/health.json"
```

更新代码前先 `sudo launchctl bootout system/org.one-minihouse.temperature`，等待 `sudo launchctl print system/org.one-minihouse.temperature` 返回找不到任务，再以普通用户执行原安装器；完成后重新执行 daemon 迁移器。原安装器检测到 GUI 或 system 任一任务已加载时均会拒绝覆盖。不要照普通 LaunchAgent 的启用命令再次开启 GUI 任务。

回退到登录后运行时，在该用户已登录图形会话的情况下执行：

```sh
sudo launchctl bootout system/org.one-minihouse.temperature
sudo launchctl disable system/org.one-minihouse.temperature
```

卸载是异步的。确认 `sudo launchctl print system/org.one-minihouse.temperature` 已返回找不到任务后，再执行以下用户任务启动命令，防止两个发布进程重叠：

```sh
launchctl enable "gui/$(id -u)/org.one-minihouse.temperature"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.one-minihouse.temperature.plist"
```

LaunchDaemon 可以在 macOS 已启动、该用户尚未图形登录时运行，但不能绕过 FileVault：启动卷尚未解锁时，不能保证物理开机后立即采集。系统休眠、断电期间也不会产生新采样；迁移器不关闭 FileVault、不更改登录或电源策略。

## LaunchAgent 的启停、查看与更新

本节仅适用于尚未迁移到 LaunchDaemon 的安装；系统任务的更新和回退见上一节。

```sh
service="gui/$(id -u)/org.one-minihouse.temperature"
plist="$HOME/Library/LaunchAgents/org.one-minihouse.temperature.plist"
launchctl enable "$service"
launchctl bootstrap "gui/$(id -u)" "$plist"
launchctl print "$service"
cat "$base/data/health.json"
tail -n 30 "$base/logs/agent.log"

# 停止并卸载当前会话的任务，保留配置和采集数据
launchctl bootout "$service"
```

更新前先 `bootout`，运行安装器后再 `bootstrap`；安装器发现任务仍加载时会拒绝覆盖。只暂停后续登录自启可执行 `launchctl disable "$service"`，恢复时执行 `enable`。

日志保存在专用 `logs/` 目录，launchd 本身不提供日志轮转，需结合主机现有维护策略检查空间；LaunchDaemon 的日志轮转应继续保留原用户所有权。SQLite 保留原队列边界：最多 7 天或 10 万条，成功 PUBACK 才删待发，超限丢弃最旧待发并记录计数。

## 数据和故障语义

- 信封为 v2，`read_time_utc` 是本机读取完成时间，`sample_time_utc=null`，不伪造内部传感器采样时间。来源固定为 `driver=macos-temperature-mqtt`、`temperature_source=macmon`。
- `macmon` 的零值按未支持或无可用读数处理。仅有限、严格大于 0 且不超过 150 °C 的数值入队；布尔值、字符串、NaN、无穷大和缺字段均列入缺失，不补零、不沿用旧值。
- 部分温度失效时其余有效通道继续采集，当前状态为 degraded。全部无效或命令失败时仅更新缺失状态，不生成空遥测；状态的读取时间为 null。
- 此范围是采集格式保护，不是芯片厂商的安全温度阈值。`macmon` 使用的 Apple 私有接口可能随 macOS 或芯片升级变化，升级后需要重验读数。

## 接入现有 Grafana

复用现有入库程序的标准遥测主题，将新网关分配给尚有订阅余量的 MQTT 连接。每条消息仍先进入持久队列，再双写 PostgreSQL；不为 Mac 新建一套入库或看板服务。

从线上最新 `iot.home_server_temperature_samples` 定义和看板生成私有候选，只追加按站点、网关、设备三项精确匹配的分支。该分支仅接收整体 `cpu_temperature_c`、`gpu_temperature_c`：v2、成功直接读取、有效读取时间、`sample_time_utc=NULL`，数值有限且严格大于 0、不超过 150 °C；已有质量标记须有效。保持视图列顺序、所有者、权限、安全屏障和注释。

若设备面板的图例 SQL 有设备名称白名单，在现有 CPU/GPU 名称映射中补一项，沿用原有图表、底部表格和分类变量。芯片温度仅进入设备的“全部”和“CPU/GPU”，公开用电看板保持原范围。真实身份、数据源 UID、完整视图定义和看板导出留在忽略目录，不提交，也不用脱敏模板覆盖线上资源。

用实际只读账号回归全部标签页、六个温度分类及既有公开用电页，核对新设备的真实消息 ID、时间、单位和双库数值，并继续验证底表及内部视图拒绝访问。在固定时间窗口内比较旧通道，时间、名称、数量、重复键和 NULL 保持精确一致；浮点汇总仅对有限温度数值允许绝对误差 `1e-10 °C`，相对误差为 0，记录实际最大差值，不改生产数值。详见 [Grafana 维护与回归](../grafana/README.md)。

## 验证与回滚

```sh
python3 -m unittest test_agent.py test_macos_agent.py test_macos_daemon.py
```

上线后核对连续采集、真实 PUBACK、服务重启补报及双 PostgreSQL 中相同消息 ID、时间和指标。新增 Grafana 映射前保存线上最新视图和看板，使用实际只读账号回归所有原展示及公开用电页，不用示例覆盖线上配置。

LaunchAgent 文件回退时先 `launchctl bootout "$service"`，等 `launchctl print "$service"` 返回找不到任务后，从安装器打印的备份目录恢复 `program/`、`config.json`、`mqtt_password` 和 `launchagent.plist`（后者复制回 `$plist`），然后 `bootstrap`。数据目录 `data/` 和现有 MQTT 账号保留。首次安装无旧版本时仅停止并禁用任务即可，无需删除 SQLite。

参考：[macmon 源码及使用说明](https://github.com/vladkens/macmon)、[Apple Container](https://github.com/apple/container)、[Apple launchd 任务说明](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)。
