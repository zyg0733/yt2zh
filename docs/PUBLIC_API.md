# 配置与本地接口

Mac App 启动本地 Python sidecar，读取其启动握手中的端口和临时令牌。HTTP 业务请求使用 `X-YT2ZH-Token`，服务绑定本机回环。请勿将握手内容放进问题报告。CLI 与桌面使用同一套任务、缓存和校对逻辑。[CLI 入口](../pipeline/yt2zh/cli.py) · [HTTP 路由](../pipeline/yt2zh/server.py)

## 模型设置

任务配置版本为 2，服务配置版本为 1。新任务的语音识别、主翻译、时长改写和中文配音默认使用本机运行时，也可为各角色显式选择其他 provider。参考音色克隆还需要参考音频和对应正文。[完整外部双服务示例](examples/local-dual-service.json)

| 内置能力 | 手动获取的完整模型 |
|---|---|
| 语音识别 | [Qwen3-ASR-1.7B-8bit](https://huggingface.co/mlx-community/Qwen3-ASR-1.7B-8bit) |
| 主翻译 | Index-Translate-9B 的原生 MLX 权重；[模型及量化说明](MLX_SERVE.md) |
| 时长改写 | [Index-Homura-9B](https://huggingface.co/IndexTeam/Index-Homura-9B)，支持作者发布的四分片 BF16 |
| 中文配音与克隆 | [Qwen3-TTS-12Hz-1.7B-Base-8bit](https://huggingface.co/mlx-community/Qwen3-TTS-12Hz-1.7B-Base-8bit)，含 speech tokenizer |
| 字幕对齐 | [Qwen3-ForcedAligner-0.6B-8bit](https://huggingface.co/mlx-community/Qwen3-ForcedAligner-0.6B-8bit) |

在工作台「模型中心」或新建任务时检查本地模型。内置文本角色使用 `managed_mlx_text`，绑定模型 ID、目录和文件指纹，执行时由 App 启动独立进程。可识别 oMLX、LM Studio、mlx-serve 和 Hugging Face / Unsloth Studio 的已知存储位置。也可以显式指定完整目录；这时仅检查所选目录。Hub 快照如果使用指向其他目录的文件链接，内置工作进程需要改选独立文件组成的副本。缺运行环境与缺模型权重会分别提示。

MLX-Serve 是可选的本机 HTTP 服务，通常在 `http://127.0.0.1:11234/v1`。根据它自己的 `GET /v1/models` 清单指定精确的本地模型 ID。接口可用于主译、改写和转写；当前上游 TTS 的 `ref_audio` 方案会忽略本项目克隆所用的参考文本，因此此服务不开放为中文配音提供方。安装服务和准备模型均由使用者显式进行。[连接步骤与文本模型页面](MLX_SERVE.md) · [上游项目](https://github.com/ddalcu/mlx-serve)

## 桌面使用的接口

| 请求 | 用途 |
|---|---|
| `POST /media/inspect` | 在创建任务前检查本地素材、时长、可用音视频轨及空间。 |
| `POST /text/inspect`、`POST /audio/inspect`、`POST /alignment/inspect` | 检查指定角色的文件、运行环境及模型身份。 |
| `GET /runtime/model-candidates/{role}` | 列出本机可选目录。选择时再检查该角色的权重与分词器，绑定通过校验的目录和指纹。 |
| `GET /jobs/{id}/metrics` | 获取排队和阶段时间，以及本任务已观测的内置模型用量。 |
| `POST /jobs`、`GET /jobs`、`GET /jobs/{id}` | 创建、列举或查看任务。可选的 `source_preview` 提供标题、时长和封面摘要。 |
| `GET /jobs/{id}/cover/{digest}` | 获取该任务与摘要匹配的 JPEG。旧任务或缺图时可无可用封面。 |
| `POST /jobs/{id}/source-preview/fill` | 用户为一个空闲的 YouTube 任务显式补全标题与封面。列表读取和播放均不会触发此操作。 |
| `GET /jobs/{id}/source-review`、`GET /jobs/{id}/review` | 读取原文或译文校对基底；写入使用相应修订号以防覆盖并行修改。 |
| `POST /jobs/{id}/media/open` | 为播放打开本机媒体会话，退出时释放对应租约。 |

处理完成、成品属于当前修订、质量检查通过，是三个独立状态。质量警告和未知请求会在校对、导出或恢复时保留。将来源 URL 或文件名保留为任务来源，标题与封面只用于展示。


## 本机模型测量

`native_models` 按实际请求角色、模型 ID 及权重 SHA-256 归集，包括本任务续跑或重新执行时发出的请求。任务还没有相关测量时，返回空数组。自动改用较小模型的缩译计入实际执行模型的 `rewrite` 角色。

`requests` 统计已记录请求，`responses` 统计收到响应的请求，`failed` 和 `unresolved` 保留已知失败及待确认状态。配音达到输出上限可以同时计入收到响应和失败。`elapsed_ms` 是有测量的请求时长之和，包含本机模型准备，不含等待调度。文本请求另计输入、生成及复用的 token。首个 token 的平均等待时间通过 `first_token_total_ms / first_token_samples` 计算，仅使用确实收到首个生成事件的样本。可选的 `worker_peak_bytes` 是模型进程在这些请求期间报告的最高 MLX 分配高水位。请求级测量随任务保存在本机的 `request_attempts.json`，诊断导出省略模型身份和用量。

### 可定位的原声分歧

任务校对返回的句子可带 `asr_readings`。每项的 `selected` 是本次采用的原文读法，`alternate` 是另一种有声学依据的读法。配合 `ASR_CONTEXT_DISAGREEMENT` 的句子编号与时间可定位复听。没有分歧或尚无此项记录的旧任务可以省略该字段。
