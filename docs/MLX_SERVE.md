# 在 Apple Silicon 上使用 yt2zh 的内置推理

在「模型中心」检查语音识别、主译、时长改写和中文配音对应的本地模型。App 自带执行代码，权重可复用其他工具的下载目录。翻译字幕、配音和校对均可在 oMLX、LM Studio 与 MLX-Serve 没有运行时进行。

可自动查找 oMLX、LM Studio、MLX-Serve、yt2zh 以及 Hugging Face 和 Unsloth Studio 已知目录。模型目录须包含完整权重、配置和分词器文件。如果已有 Hub 快照使用指向 blobs 的文件链接，模型中心会提示选择独立文件目录。手动下载时可直接保存到这样的目录，再从对应角色的菜单选择它。

| 角色 | 内置实现及权重 |
|---|---|
| 识别与配音 | 随 App 的 MLX Audio，分别使用 Qwen3-ASR 和带参考文本的 Qwen3-TTS Base。 |
| 主翻译 | 随 App 的 MLX LM。已用本机 Index-Translate-9B-oQ4 生成译文。[社区 MXFP8 转换](https://huggingface.co/mlx-community/Index-Translate-9B-MLX-mxfp8) 是另一种量化，已核对架构配置，未实测其权重。 |
| 时长改写 | 随 App 的 MLX LM 可读取作者发布的四分片 Index-Homura-9B BF16，使用现有译文和原文做短句改写；该版本权重约 17.9 GB。[Homura 模型页](https://huggingface.co/IndexTeam/Index-Homura-9B) |

工作台先检查本地文件，执行时按需加载。内置文本进程通过标准输入输出工作，模型始终以本机目录加载。它使用项目已有的翻译提示词、术语约束和时长校验。模型在开始生成前按实际 token 数及注意力头数选择预填充块大小。短提示保留 MLX LM 默认块大小，长上下文缩小单块，保留完整输入。该计算移植自 MLX-Serve 的注意力临时内存策略。[上游算法](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/engines/mlx/generate/prefill_chunk.zig)

可见答案的解析同样移植自 MLX-Serve，保留预先打开的思考区间和截断情况的处理，防止把模型的思考文字配成语音。[上游固定源码](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/host/chat/reasoning/split.zig) · [第三方许可](../THIRD_PARTY.md)

旧任务或特定外部模型可继续使用显式选择的服务。下列步骤适用于单独配置外部 MLX-Serve 的场景。

## 可选的外部 MLX-Serve

1. 优先复用本机已有的完整原生 MLX 模型。已实测 Index-Translate-9B 的 oQ4 转换可以主译，模型清单中的 ID 取决于引擎目录。缺模型时，主译可查看 mlx-community 发布的 MXFP8 转换，它使用不同量化，本次未实测。改写可查看 Index 作者的 Homura 模型介绍，当前未验证它与此引擎的组合。[主译原生 MLX 权重](https://huggingface.co/mlx-community/Index-Translate-9B-MLX-mxfp8) · [主译作者说明](https://huggingface.co/IndexTeam/Index-Translate-9B) · [改写作者说明](https://huggingface.co/IndexTeam/Index-Homura-9B)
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

## 第三方许可与独立引擎验证

yt2zh 随源码与 App 交付所移植代码的上游版权声明和 MIT 许可。用户单独选择外部 MLX-Serve 时，两者通过本地 HTTP 通信。上游的独立 Mac App 要求 Apple Silicon 和 macOS 26.2 或更高版本，其所含的 MLX、llama.cpp 等组件各有许可与署名。权重许可见各自模型卡。以下签名和推理记录对应上游的独立发行物。[随包许可](../runtime/licenses/MLX-Serve-LICENSE.txt) · [上游安装说明](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/README.md) · [上游 NOTICE](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/NOTICE)

### 上游 v26.11.4 的 macOS 发行物

2026 年 12 月在 arm64、macOS 26.7.1 上核对 GitHub 发行清单和下载文件。DMG 和独立 CLI 的最低系统均为 macOS 26.2。用宿主 macOS 签名服务检查，DMG 内 App、引擎、所有动态库与嵌套框架通过严格签名验证，Gatekeeper 识别为已公证的 Developer ID。独立 CLI 及其六个动态库也逐件通过宿主签名验证。早期受限沙箱检查曾对两种发行物返回签名无效；相同字节在宿主系统验证通过。[官方发行与两个下载入口](https://github.com/ddalcu/mlx-serve/releases/tag/v26.11.4)

| 发行文件 | 字节 | 核实的 SHA-256 |
|---|---:|---|
| MLX-Serve.dmg | 117831884 | `887a58d855c2081d12c2df9a42267cda1642617d8dd836dcdb3a4f2614bb270d` |
| mlx-serve-bin-macos-arm64.tar.gz | 98362127 | `2079e8649b4a25aed267bf43117ef23b026c833453f0cdd0eff2d328aa1e0832` |

### 真实模型结果

在只读挂载的官方 DMG 上独立启动引擎，使用空的私有用户目录、安全策略禁止引擎主动联网，模型取自磁盘上的只读副本。yt2zh App 包内的生产客户端成功读取回环服务的实际模型清单，并在提交生成前阻止了缺少的模型 ID。两次尝试均未下载权重、改动已有推理服务或安装应用。

| 主译权重 | 真实结果 |
|---|---|
| 本机原生 MLX，Index-Translate-9B-oQ4 | 使用清单返回的 `IndexTeam/Index-Translate-9B-oQ4`，包内字幕翻译后端把 “Please close the window.” 译为“请关窗。”。一次冷启动请求耗时 2.14 秒，输入 402 token，输出 7 token，正常结束。上游记录该模型驻留 4.92 GB。这是单句观测。 |
| Index-Translate-9B.Q4_K_S.gguf | 相同版本引擎通过 llama.cpp 成功加载权重，但在首个字幕请求的提示词处理阶段因 `ubatch->embd_state` 断言退出。这个版本和权重组合请选原生 MLX；此结果限于 MLX-Serve 的 GGUF 执行路径。 |

另用 yt2zh 包内正常 CLI 把一段 25.325 秒真实演讲的两句英文字幕译成中文。原生 MLX 服务按配置接收两次请求，分别用于结构化上下文和逐句翻译。6.644 秒后，任务生成中文字幕和双语字幕，两句时间与导入原文一致。自动检查通过。人工复核发现一处领域术语偏差和一处英语词漏译，导出前仍需逐句校对。此任务选用了纯字幕输出。

实际使用本机已有的 `mlx-community/Qwen3-ASR-1.7B-8bit`，包内客户端将一段 8.280 秒的演讲音频发给回环服务。一次转写请求耗时 2.229 秒，英文与该句的来源字幕逐字相同。引擎返回一个整段区间，未给词级时间。工作台按估算时间标注该句。此样本不覆盖长片识别准确率、词级对齐或 Homura 时长改写。上游的模型注册、聊天协议和 llama.cpp 路径可以按固定版本复核。[本地引擎与 GGUF 启动参数](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/docs/cli.md#L30-L56) · [接口协议](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/docs/api.md)
