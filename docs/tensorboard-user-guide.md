# TrainLive 用户手册

在 Linux 训练机或容器里安装 `trainlive-tb`，即可把 TensorBoard 标量上传到 TrainLive。你可以用一个个人 API Key 注册多台机器或多个临时容器，无需管理员预先登记机器，也无需在训练机上使用 `sudo`。

## 1. 准备账号和训练环境

| 用途 | 地址或要求 |
| --- | --- |
| 网页入口 | 管理员提供的 TrainLive 网页地址，例如 `https://trainlive.example.com:15001` |
| 个人 API Key 和实例管理 | 网页右上角「账户」(`/account`) |
| 训练机访问地址 | 管理员提供的 HTTPS 地址。若训练机通过内网访问，使用对应的内网入口 |
| 安装命令和离线包 | 网页的训练机安装页 (`/static/agent-install/index.html`) |
| 训练机或容器 | Linux ARM64 (`aarch64`) 或 `x86_64`，Python 3.12，能使用 `venv`、`bash`、`curl`、`tar` 和 `sha256sum` |

1. 登录 TrainLive，打开右上角「账户」，给 API Key 起一个便于辨认的名字并点击「创建 API Key」。
2. 复制刚生成、以 `tlk_` 开头的 Key。完整值只显示一次。安装时终端会提示输入，输入内容不会回显。
3. 从已受信任的安装页或管理员处取得站点 CA 证书，复制到训练机的 `~/trainlive-ca.crt`。网页地址供浏览器使用。训练终端使用自己实际能访问、且在证书覆盖范围内的地址。

在训练机上可以先确认环境与服务连通性。将本手册命令里的 `https://trainlive.example.com:15001` 替换为训练机实际访问的 HTTPS 地址。

```bash
uname -m
python3.12 --version
curl --cacert "$HOME/trainlive-ca.crt" -fsS \
  'https://trainlive.example.com:15001/healthz'
```

返回 `"ok":true` 后即可安装。如果训练机系统已经信任站点 CA，可以省略 `curl` 的 `--cacert` 参数和安装命令中的 CA 文件参数。

## 2. 一键安装采集器

在**实际运行训练的 Linux 环境**里执行以下命令。把 `log_root` 改成存放各次实验日志的根目录，把 `project` 改成网页上用于归类的项目名。

```bash
(
  set -e
  endpoint='https://trainlive.example.com:15001'
  ca="$HOME/trainlive-ca.crt"
  log_root="$HOME/tensorboard_log/trainlive_runs"
  project='my-training'
  bootstrap=$(mktemp)
  trap 'rm -f -- "$bootstrap"' EXIT
  curl --proto '=https' --cacert "$ca" -fsS -o "$bootstrap" \
    "$endpoint/static/agent-install/bootstrap.sh"
  PYTHON=python3.12 bash "$bootstrap" "$endpoint" "$ca" \
    --logdir "$log_root" --project "$project"
)
```

按提示输入个人 API Key。看到「安装成功」后，程序已注册当前实例、保存配置并启动采集器。离线包的依赖随包分发，训练机只需能访问 TrainLive。

- 多个容器共享同一个 HOME 时，在各自的安装命令末尾加 `--profile worker-a`、`--profile worker-b` 等不同名称。每个 profile 有独立的配置和上传进度，再次使用同一个 profile 会复用原实例。
- 多个训练进程可以共用一个采集器。各进程的 TensorBoard 日志应写到不同的实验子目录。
- 批量安装时，从作业调度器的密钥管理功能向安装进程传入 `TRAINLIVE_API_KEY`。请勿把 Key 写入训练脚本、镜像或 Git。

## 3. 产生并上传训练数据

### 已有训练脚本

开启训练框架的 TensorBoard 日志输出，为每次训练使用独立子目录。安装时 `--logdir` 传根目录，训练框架的日志参数传本次实验的子目录。

```text
~/tensorboard_log/trainlive_runs/
  experiment-001/events.out.tfevents.*
  experiment-002/events.out.tfevents.*
```

例如，若你的 `train.py` 支持 `--logdir`，可以直接运行：

```bash
python train.py --logdir "$HOME/tensorboard_log/trainlive_runs/experiment-001"
```

训练框架也可能使用 `--logging_dir`、`--tensorboard-dir` 或配置文件字段，请使用原框架支持的参数。例如用 PyTorch `SummaryWriter` 时，可把 `train/loss`、`rollout/reward` 和 `perf/throughput` 作为标量 tag 写入同一个实验目录。采集器读取标量并发送指标，原始 event 文件、模型和数据集留在训练机。

### 同时上报训练结束状态

用 `launch` 包住代表**完整训练生命周期**的命令。下例中的 `training` 是安装器默认的日志源名，`experiment-002` 是一个新的实验目录。

```bash
agent="$HOME/.local/share/trainlive-tb/venv/bin/trainlive-tb"
config="$HOME/.config/trainlive-tb/config.json"

"$agent" --config "$config" launch --source training --run experiment-002 -- \
  bash -c 'exec python train.py --logdir "$TRAINLIVE_TB_LOGDIR"'
```

用启动器提供的 `TRAINLIVE_TB_LOGDIR` 作为训练框架的日志目录。如果已有 shell 启动脚本，可以将最后一行替换为 `bash run_training.sh`，在脚本内部读取 `TRAINLIVE_TB_LOGDIR`，并等待整个训练结束。远程调度任务应使用会等待任务最终退出的提交或跟踪命令。

采集器会发送启动器记录的结果。退出码为 `0` 表示已完成，非零退出通常表示失败，收到可处理的中断信号时记为中断。机器掉电或启动器被强制结束时，服务端依据心跳判断任务是否失联。采集器在线和某个训练已完成是两个状态。

## 4. 在网页核对上报结果

1. 打开网页右上角的「账户」，在「训练实例」中确认实例及最近活动时间。实例超过 3 分钟没有活动会显示离线。
2. 打开网页的「训练列表」，按安装时的项目名或实验子目录名找到训练。
3. 进入训练详情，在「训练指标」中切换 `rollout`、`train`、`perf` 等分组。分组取自 tag 中第一个 `/` 之前的内容。每页显示六张指标图，指标更多时用上一页和下一页查看。
4. 如果使用了 `launch`，训练结束且采集器发送成功后，可在训练详情顶部核对最终状态。

## 5. 补传、重启和排查

| 情况 | 操作 |
| --- | --- |
| 安装成功但没有曲线 | 运行下面的 `doctor`。检查训练框架是否产生 `events.out.tfevents.*`，实验目录是否在配置日志根目录下，以及文件中是否有标量。 |
| 想补传旧曲线 | 首次安装且需要扫描全部历史时，在安装命令末尾加 `--history all`。已安装实例可用下文的 `backfill` 单独补传。 |
| 训练结束仍显示运行中 | 检查是否使用 `launch`，其包裹的命令是否等待训练实际退出，以及采集器是否正常工作。 |
| 认证返回 401 或 403 | 检查个人 Key 或实例是否已被撤销，以及正在使用的配置。需要重新注册时，用仍有效的个人 Key 选择一个新的 profile。 |
| TLS 校验失败 | 核对 CA 文件和训练机实际访问的 HTTPS 地址。 |
| 训练机断网或容器重启 | 保留配置和本地 SQLite 队列。恢复网络后，采集器会继续发送未确认的批次。无 systemd 的环境重启后，用管理脚本或容器入口启动采集器。 |

```bash
agent="$HOME/.local/share/trainlive-tb/venv/bin/trainlive-tb"
config="$HOME/.config/trainlive-tb/config.json"
manage="$HOME/.local/share/trainlive-tb/manage.sh"

"$agent" --config "$config" doctor
bash "$manage" status
bash "$manage" start
```

配置了用户 systemd 的环境可用 `systemctl --user status trainlive-tb.service`。使用 `--profile worker-a` 时，上述两个目录名以及 systemd 单元分别使用 `trainlive-tb-worker-a`。无 systemd 的容器也可以用 `"$agent" --config "$config" run` 以前台方式交给容器入口管理，同一份配置只运行一个采集进程。

补传指定目录前，先停止使用同一个配置的采集器。下面使用独立的 `historical` 项目接收历史记录。

```bash
bash "$manage" stop
"$agent" --config "$config" backfill \
  --source training --run experiment-001 --project historical
bash "$manage" start
```

网页账户页支持重命名、撤销和归档实例。撤销单个实例只会关闭该实例的上传权限。撤销个人 API Key 会同时关闭使用它注册的所有实例。历史指标仍可查询。
