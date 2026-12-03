# 第三方材料与分发范围

yt2zh 自有源码使用 [MIT](LICENSE)。以下组件由各自作者授权。模型权重、视频、封面及用户参考声音分别遵循其来源条款。

| 用途 | 在本源码包中的内容 | 上游 |
|---|---|---|
| 视频获取与处理 | yt-dlp、FFmpeg、Deno 的调用代码及供应规格。Deno 的随附许可在 runtime/licenses 中。 | [yt-dlp](https://github.com/yt-dlp/yt-dlp)、[FFmpeg](https://ffmpeg.org/legal.html)、[Deno](https://github.com/denoland/deno) |
| 本地模型 | Apple MLX 及 MLX Audio 的适配代码与模型设置。权重由使用者自行准备。 | [MLX](https://github.com/ml-explore/mlx)、[MLX Audio](https://github.com/Blaizzy/mlx-audio) |
| 内置文本推理 | 本地生成使用 MLX LM。从 David Dalcu 的 MLX-Serve v26.11.4 分别移植了按注意力内存估算调整预填充块大小的算法，以及区分 Qwen 思考区间与可见答复的解析逻辑。许可原文随源码和 Mac App 交付。 | [预填充算法](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/engines/mlx/generate/prefill_chunk.zig) · [思考标签解析](https://github.com/ddalcu/mlx-serve/blob/45df50e9adf7975bf31ee198c7440ec511c6162e/src/host/chat/reasoning/split.zig) · [上游许可证](runtime/licenses/MLX-Serve-LICENSE.txt) |
| 可选本机服务 | 通过本机 HTTP 接口连接独立安装的推理服务。 | [oMLX](https://github.com/jundot/omlx)、[LM Studio](https://lmstudio.ai/)、[MLX-Serve](https://github.com/ddalcu/mlx-serve) |
| 已保留的供应材料 | Deno、SentencePiece、Tokenizers 的许可原文在 [runtime/licenses](runtime/licenses) 中。 | [SentencePiece](https://github.com/google/sentencepiece)、[Tokenizers](https://github.com/huggingface/tokenizers) |

产品流程参考了 VideoLingo 的全文上下文与术语、pyVideoTrans 的阶段校对，以及 Voice-Pro 的参考音频和试听。各项目的代码与素材沿用各自许可证。[VideoLingo](https://github.com/Huanshere/VideoLingo) · [pyVideoTrans](https://github.com/jianchang512/pyvideotrans) · [Voice-Pro](https://github.com/abus-aikorea/voice-pro)

本源码交付不含第三方可执行文件或模型。未来提供签名 App 或 DMG 时，需要另行核实实际链接的组件、随包许可与 NOTICE、签名、公证及干净安装。现有 runtime 锁用于标识输入版本和哈希。
