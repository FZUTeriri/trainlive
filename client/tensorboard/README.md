# TrainLive TensorBoard 采集器

`trainlive-tb-agent` 是 TrainLive 的可选训练侧 Python 包，提供 `trainlive-tb` 命令。采集器读取 TensorBoard 标量、管理本地上传队列，并可通过启动器记录训练的心跳和退出状态。

- 普通用户从 TrainLive 网页的「训练机安装」入口开始，或阅读 [安装与上报手册](../../docs/tensorboard-user-guide.md)。
- 服务端构建离线包见 [部署文档](../../deploy/README.md#发布-tensorboard-训练机安装包)。
- 源码使用 Python 3.9 或更高版本。网页提供的 Linux 离线包按 ARM64、x86_64 和 Python 3.12 分开构建。

开发时可以从仓库根目录执行以下命令。

```bash
python -m pip install -e './client/tensorboard[test]'
python -m unittest discover -s tests/tensorboard -v
```

`config.example.json` 示例使用固定节点配置，`config.api-key.example.json` 用于兼容早期通过个人 API Key 直接上报的配置。新安装使用 `trainlive-tb enroll` 或网页安装器创建可管理的实例。
