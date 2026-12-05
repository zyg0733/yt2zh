# 在 Apple Silicon 上使用 yt2zh 的内置推理

在「模型中心」检查语音识别、主译、时长改写和中文配音对应的本地模型。App 自带执行代码，权重可复用其他工具的下载目录。翻译字幕、配音和校对均可在 oMLX、LM Studio 与 MLX-Serve 没有运行时进行。

可自动查找 oMLX、LM Studio、MLX-Serve、yt2zh 以及 Hugging Face 和 Unsloth Studio 已知目录。模型目录须包含完整权重、配置和分词器文件。如果已有 Hub 快照使用指向 blobs 的文件链接，模型中心会提示选择独立文件目录。手动下载时可直接保存到这样的目录，再从对应角色的菜单选择它。

| 角色 | 内置实现及权重 |
|---|---|
| 识别与配音 | 随 App 的 MLX Audio，分别使用 Qwen3-ASR 和带参考文本的 Qwen3-TTS Base。 |
| 主翻译 | 随 App 的 MLX LM，可使用 Index-Translate-9B-oQ4。下载前核对模型架构、量化格式和磁盘空间。[作者模型页](https://huggingface.co/IndexTeam/Index-Translate-9B) |
| 时长改写 | 随 App 的 MLX LM 可读取作者发布的四分片 Index-Homura-9B BF16，使用现有译文和原文做短句改写；该版本权重约 17.9 GB。[Homura 模型页](https://huggingface.co/IndexTeam/Index-Homura-9B) |

工作台先检查本地文件，执行时按需加载。内置文本进程通过标准输入输出工作，模型始终以本机目录加载。它使用项目已有的翻译提示词、术语约束和时长校验。模型在开始生成前按实际 token 数及注意力头数选择预填充块大小。短提示保留 MLX LM 默认块大小，长上下文缩小单块，保留完整输入。该计算移植自 MLX-Serve 的注意力临时内存策略。[上游算法](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/engines/mlx/generate/prefill_chunk.zig)

可见答案的解析同样移植自 MLX-Serve，保留预先打开的思考区间和截断情况的处理，防止把模型的思考文字配成语音。[上游固定源码](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/host/chat/reasoning/split.zig) · [第三方许可](../THIRD_PARTY.md)

旧任务或特定外部模型可继续使用显式选择的服务。下列步骤适用于单独配置外部 MLX-Serve 的场景。

## 可选的外部 MLX-Serve

1. 优先复用本机已有的完整原生 MLX 模型。模型清单中的 ID 取决于引擎目录。可从作者或转换者的页面查看所需模型，选择外部引擎支持的架构与量化。[主译原生 MLX 权重](https://huggingface.co/mlx-community/Index-Translate-9B-MLX-mxfp8) · [主译作者说明](https://huggingface.co/IndexTeam/Index-Translate-9B) · [改写作者说明](https://huggingface.co/IndexTeam/Index-Homura-9B)
2. 在 MLX-Serve 打开已经下载的模型。已安装该 CLI 时，也可用下面的命令指定本地模型目录。端口 11234 用于这个独立服务。[上游启动参数](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/docs/cli.md)

   ```sh
   mlx-serve --serve --host 127.0.0.1 --port 11234 --model-dir "$HOME/.mlx-serve/models"
   ```

3. 在 yt2zh 的「新建任务 → 模型与服务」中，为主翻译或时长改写选择「MLX-Serve（本机）」。语音识别要先选外部服务。默认地址为 `http://127.0.0.1:11234/v1`，可在「服务地址与能力声明」修改。若服务要求密钥，在那里填写专属环境变量名，并在启动 yt2zh 的环境中设置其值。
4. 在「检查模型与内存」运行本地预检，展开服务返回的模型清单，复制实际 ID 到相应角色。引擎的 ID 可能和 Hugging Face 仓库名、权重文件名或 LM Studio 中的别名不同。使用项目默认模型名时，界面按服务给出 Hugging Face 页面。只有 LM Studio 默认指向作者的 GGUF 文件。

### 选择外部 MLX-Serve 时的角色与边界

| 角色 | 本项目如何调用 |
|---|---|
| 主翻译、时长改写 | 使用 `/v1/chat/completions`。文本模型要在清单声明 `chat`。选择「JSON Schema」时另检查 `json_schema`，不满足便提示调整设置。 |
| 语音识别 | 使用 `/v1/audio/transcriptions`，上传 WAV 并读取 `verbose_json`。选择「要求完整词级时间」时，服务需返回覆盖全文的词时间。Qwen3-ASR 在上游通常依赖额外的 ForcedAligner 权重取得这些时间。 |
| 中文配音、独立字幕对齐 | 本项目继续使用原有提供方。MLX-Serve 的 Qwen3-TTS Base 可以提取参考音色，但上游明确说明不读取参考转写文本，不满足当前参考音频和文本共同参与配音的契约。识别结果自带的词时与另行输入已知文本的对齐也有不同语义。 |

MLX-Serve 有用默认模型回答未知模型名称的路径，也支持通过 `模型@服务` 转发到其他机器。yt2zh 每次生成前只读该回环服务的 `/v1/models`，比对本机 ID 与操作能力；缺少模型时在发送字幕或音频前停止。yt2zh 不启动外部引擎，不调用其下载、加载或卸载 API。模型文件由用户和所选引擎管理。[模型路由实现](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/src/host/api/request_model.zig) · [上游接口与音频限制](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/docs/api.md)

## 系统状态与更换权重

在工作台或设置的「模型中心」打开「系统状态」，可以查看 CPU 使用率、系统内存、用户目录所在卷的磁盘空间和 Metal 设备。Apple Silicon 的 GPU 共用系统内存。Metal 建议工作集是设备建议值，当前任务的 MLX 进程峰值单列在任务详情。面板可暂停或手动刷新，关闭后即停止采样。

点击某个角色的「更换模型」，可以选用本机已发现的兼容权重，或指定其他完整目录。换用不同量化版本时，App 会先校验架构、分词器和权重内容，校验成功后应用于随后创建的任务。已创建的任务保存自己的模型路径与 SHA-256。内置主译使用 Index-Translate，时长改写使用 Index-Homura，语音角色分别使用兼容的 Qwen3-ASR 和 Qwen3-TTS Base。

新任务的「运行洞察 → 本任务的内置模型」按实际模型和权重汇总本地请求、耗时及可用的首 token、生成和缓存统计。同一任务的恢复执行会累计记录。ASR 与 TTS 展示实际可测的项目。记录留在任务目录。

## 开发和许可

翻译或时长改写时，任务详情可显示本机文本引擎的模型、载入、提示词处理、生成进度及实际生成速度。切换阶段或结束任务后，实时计数会清除。CLI 和 App 从同一条任务事件流取得这些数值。实时事件只传运行指标。字幕和配音按原有流程保存在本地任务目录。

当原配音超出时间窗且内置专用改写模型暂时装不下，调度器会检查本任务已选的内置主译模型和配音模型能否按预算执行。满足条件时自动改用主译模型压短超时句、重配并重新测量实际音频。资源不足时仍会等待。恢复任务沿用该轮选定的模型，译文完整性、专名保护和音频窗口检查继续生效。

| 开发入口 | 对应职责 |
| --- | --- |
| `pipeline/yt2zh/managed_text.py` | 启停和复用本地工作进程；处理取消、逐请求计数和协议校验。 |
| `pipeline/yt2zh/text_worker.py` | 使用 MLX LM 加载权重和生成。在 MLX 自然处理的块边界识别重复前缀。相同任务与模型最多保留一个 128 MiB 的内存快照，后续完全匹配时复用；短提示走常规预填充。 |
| `pipeline/yt2zh/runtime.py`、`native_rewrite_route.py` | 统一内存准入、可用模型选择以及恢复时的路由记录。 |
| `pipeline/yt2zh/request_state.py`、`app/yt2zh/Models/Contract.swift` | 推理请求、任务事件与桌面显示的共享契约。 |

预填充的内存估算和思考标签解析源自 MLX-Serve；任务级前缀复用、任务事件和配音窗口调度可在本仓库继续开发。更换 MLX LM 版本或模型架构时，需要核验前缀命中与未命中的生成一致性，并分别测量首次载入、首个 token 和持续生成速度。[上游预填充实现](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/engines/mlx/generate/prefill_chunk.zig)

移植的 MLX-Serve 代码沿用其 MIT 许可，版权声明随本项目源码和自建 App 一并提供。[第三方许可说明](../THIRD_PARTY.md) · [MLX-Serve 许可](../runtime/licenses/MLX-Serve-LICENSE.txt)
