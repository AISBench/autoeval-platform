# GPQA 与 MMMU-Pro 执行容器身份验收

2026-12-10，从原失败轮次的数据库记录取得固定镜像、工具 revision 和只读数据集挂载，通过修改后的 `IsolatedPlanningContainer` 在同一 SSH 节点创建独立预检容器。容器网络模式为 `none`。适配器沿用原任务的工具配置和样本范围，换用临时工作目录及占位 API key。[Issue #6](https://github.com/AISBench/autoeval-platform/issues/6)

| 数据集 | 原镜像 ID | AISBench revision | 单独导入 OpenICLApiInferTask | 完整适配器预检 |
| --- | --- | --- | --- | --- |
| GPQA | `sha256:6e074d466d3e24ee0121b47da0d6d7e06fa1a148d0ac724a80f865e62936edb3` | `525ed1779f50a8ac068b8638771f633a151e769f` | 通过 | 11 通过、0 警告、0 错误 |
| MMMU-Pro | `sha256:8041cc1ce01f088865f1f1c4474c630ba688a1c724b5c92de784ffc69f3504a6` | `031a79318a350732af1ac86b8c58f6ceabc08bd7` | 通过 | 11 通过、0 警告、0 错误 |

两份原镜像都验证了以下行为。

1. 仅补齐 UID/GID 后，容器内 `pwd.getpwuid`、`grp.getgrgid` 可解析身份，输出目录内试写文件在宿主机的属主为 `1008:1008`。`/etc/passwd`、`/etc/group` 均为只读挂载。单独导入和完整预检都没有再出现 `precompile` 重复注册，但 BFCL 导入时尝试在 Python 安装目录下创建 `result`，报 `PermissionError`。完整预检均为 8 项通过、2 项错误。
2. 将镜像支持的 `BFCL_PROJECT_ROOT` 指向 `/tmp/autoeval-bfcl` 后，重新创建容器。用两个全新进程先后单独导入任务类和执行 `autoeval-adaptor --config <临时配置> --preflight-only`，结果如表。两个预检进程均以 0 退出。
3. 验证同一作业身份再次准备时复用原容器，结束后确认临时执行容器已回收。真实模型调用次数为 0，验收范围截至执行前预检。
