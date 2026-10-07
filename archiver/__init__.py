"""trainlive archiver — 节点侧归档 agent + 服务端归档执行器（纯标准库）。

模块划分
--------
- ``archiver.common``      : 清单/哈希/限速/原子写等基础工具（无第三方依赖）
- ``archiver.capacity``    : F6 容量闸门 + 水位
- ``archiver.http_client`` : 纯标准库 HTTPS 客户端（自签 CA / 重试 / 分块 PUT）
- ``archiver.agent``       : 节点侧归档 agent（M2 领作业 → M6 分块上传 → M7 进度 → M8 完成）
- ``archiver.worker``      : 服务端归档执行器（状态机 / 分块落盘 / 独立复核 / 删除二次确认）

设计约束（docs/03-api-contract.md）
-----------------------------------
- 归档默认走「节点侧推送」（F4）：CP0 未挂 ``/share``、容器内无 rsync。
- 必须内容寻址 + 硬链接感知（F5）：同一 ``(st_dev, st_ino)`` 只传一次。
- 容量闸门（F6）：``free - needed > 20% × total``，配额 1.0 TB。
- 数据库与临时文件落盘位置见 F10；本包不直接连数据库（见 ``worker.JobStore``）。
"""

__all__ = ["common", "capacity", "http_client", "agent", "worker"]

VERSION = "0.1.0"
