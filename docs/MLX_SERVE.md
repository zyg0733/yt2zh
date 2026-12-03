# 在 Apple Silicon 上使用 MLX-Serve

yt2zh 可使用用户已经启动的 MLX-Serve 本机服务，执行主翻译、时长改写和语音识别。这三项可分别选择服务。现有任务继续使用创建时保存的配置。

## 连接本机服务

1. 准备本机已下载模型。文本推理可使用上游支持的 MLX 模型目录或 GGUF 文件。Index 团队为本项目默认的主译和改写模型提供多种 GGUF 量化，请从对应模型的文件列表选择合适的一份。[主译 Index-Translate-9B](https://huggingface.co/IndexTeam/Index-Translate-9B-GGUF) · [改写 Index-Homura-9B](https://huggingface.co/IndexTeam/Index-Homura-9B-GGUF)
2. 在 MLX-Serve 打开已经下载的模型。已安装该 CLI 时，也可用下面的命令指定本地模型目录。端口 11234 用于这个独立服务。[上游启动参数](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/docs/cli.md)

   ```sh
   mlx-serve --serve --host 127.0.0.1 --port 11234 --model-dir "$HOME/.mlx-serve/models"
   ```

3. 在 yt2zh 的「新建任务 → 模型与服务」中，为主翻译或时长改写选择「MLX-Serve（本机）」。语音识别要先选外部服务。默认地址为 `http://127.0.0.1:11234/v1`，可在「服务地址与能力声明」修改。若服务要求密钥，在那里填写专属环境变量名，并在启动 yt2zh 的环境中设置其值。
4. 在「检查模型与内存」运行本地预检，展开服务返回的模型清单，复制实际 ID 到相应角色。引擎的 ID 可能和 Hugging Face 仓库名、权重文件名或 LM Studio 中的别名不同。输入项目默认的两个文本模型 ID 时，界面也提供其作者发布的 GGUF 模型页。

## 角色与边界

| 角色 | 本项目如何调用 |
|---|---|
| 主翻译、时长改写 | 使用 `/v1/chat/completions`。文本模型要在清单声明 `chat`。选择「JSON Schema」时另检查 `json_schema`，不满足便提示调整设置。 |
| 语音识别 | 使用 `/v1/audio/transcriptions`，上传 WAV 并读取 `verbose_json`。选择「要求完整词级时间」时，服务需返回覆盖全文的词时间。Qwen3-ASR 在上游通常依赖额外的 ForcedAligner 权重取得这些时间。 |
| 中文配音、独立字幕对齐 | 本项目继续使用原有提供方。MLX-Serve 的 Qwen3-TTS Base 可以提取参考音色，但上游明确说明不读取参考转写文本，不满足当前参考音频和文本共同参与配音的契约。识别结果自带的词时与另行输入已知文本的对齐也有不同语义。 |

MLX-Serve 有用默认模型回答未知模型名称的路径，也支持通过 `模型@服务` 转发到其他机器。yt2zh 每次生成前只读该回环服务的 `/v1/models`，比对本机 ID 与操作能力；缺少模型时在发送字幕或音频前停止。yt2zh 不启动外部引擎，不调用其下载、加载或卸载 API。模型文件由用户和所选引擎管理。[模型路由实现](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/src/host/api/request_model.zig) · [上游接口与音频限制](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/docs/api.md)

## 开源与验证

yt2zh 使用本地 HTTP 协议对接；源码包无需附带 MLX-Serve 或权重。上游 Mac App 要求 Apple Silicon 和 macOS 26.2 或更高版本。引擎自身代码采用 MIT，分发物所含的 MLX、llama.cpp 等组件各有许可与署名。后续若改为随 App 分发，应另外核查精确版本的依赖、许可、平台与签名。权重许可见各自模型卡。[上游安装说明](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/README.md) · [LICENSE](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/LICENSE) · [NOTICE](https://github.com/ddalcu/mlx-serve/blob/db773c8f010fbff385112dcc43a692c33df04483/NOTICE)

本次已核对上述固定提交，并用回环 HTTP 夹具验证聊天、结构化输出、转写请求、缺词时及缺模型阻断。尚需用真实 MLX-Serve 与实际模型组合测量译文、速度、内存和识别质量。

### 已核对的 macOS CLI 发行物

在 Apple Silicon、macOS 26.7.1 上核对上游 v26.11.4 的独立 CLI 压缩包，98,362,127 字节，SHA-256 为 `2079e8649b4a25aed267bf43117ef23b026c833453f0cdd0eff2d328aa1e0832`，与上游记录一致。CLI 的 Mach-O 最低系统为 macOS 26.2。本机对原始可执行文件和多个附带动态库运行 `codesign --verify --strict` 返回签名无效，此次未执行该版本。已有可信安装的用户可按上面的本机接口配置；该特定发行物暂不能作为已验证的首次安装路线。[官方 v26.11.4 发布](https://github.com/ddalcu/mlx-serve/releases/tag/v26.11.4)
