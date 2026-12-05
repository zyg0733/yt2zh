# yt2zh · 中文配音工作台

把 YouTube 视频、本地音视频或 SRT 做成可校对的中文配音和字幕。适用于需要保留原声、核对术语、逐句调整翻译，再导出成片的创作者与字幕编辑。原生工作台面向 Apple Silicon 和 macOS 15 及以上版本。项目自有源码采用 [MIT 许可证](LICENSE)。

## 从素材到成品

1. 在「新建任务」粘贴视频链接，或选取本地文件。可给视频配上自己的 SRT，也可以只翻译字幕。
2. 需要人工把关时，开启翻译前的原文确认或配音前的译文校对。在校对页听原声、修改分句和时间、指定术语。已有句段可单独复听。
3. 成片后展开「输出检查」，点「逐句核对」，或只核对某一类提示。工作台按时间顺序定位到相关句段，可以切换原声与中文配音试听、修改译文，也可重新生成某一句的配音。
4. 复查生成结果后导出 MP4、音频、中文字幕或双语 SRT。重新打开任务可继续处理，已有可复用的素材和音频会保留。

下载后，任务列表显示标题、封面和时长。自定义名称优先，仍可搜索视频原标题或链接。缺少旧资料时，可在空闲任务的详情里点「补全标题与封面」。

内置文本推理运行时，任务详情显示当前模型、提示词处理、生成数量和速度。翻译会结合句子和上下文区分多义技术词；自定义术语优先。配音超过原声窗口时，如果专用改写模型内存不足而已选的内置主译模型可以运行，工作台会自动压短译句、重新配音并检查实际时长。[本机推理与开发入口](docs/MLX_SERVE.md)

## 从源码构建完整 Mac App

此版本通过 GitHub Releases 发布源码。准备一台 Apple Silicon Mac（macOS 15 或更新版本），安装完整版 Xcode（已验证 16.4），首次打开并完成组件安装。构建还需要 XcodeGen 和带 pip 或 packaging 的 Python 3.11+。如果使用 Homebrew，可执行 `brew install xcodegen python@3.13`。

下载 Release 中的源码并解压到新目录，在包含此 README 的目录里执行：

```bash
BUILD_PYTHON=python3.13 bash app/scripts/build_local.sh
open app/build/Build/Products/Release/yt2zh.app
```

第一条命令按仓库中的两个 SHA-256 锁下载并校验依赖，构建 FFmpeg，将 Python 管线和 MLX 推理运行时装入 App，再做本机 ad-hoc 签名和原生运行检查。首次构建需要联网。内附 FFmpeg、ffprobe、yt-dlp 和 Deno，运行成品无需另装这些工具。可以把生成的 `yt2zh.app` 拖到个人「应用程序」文件夹；本机自建无需 Apple Developer 账号。[主运行时锁](runtime/runtime.lock.json) · [MLX 运行时锁](runtime/alignment.runtime.lock.json)

第一次打开 App，进入「模型中心」。检查已安装的本地模型；缺少某个角色时，点该角色的 Hugging Face 链接，手动下载所需权重，选取模型目录后重新检查。模型保存在 App 外，更换源码构建可以继续使用。[本地模型与四个角色](docs/MLX_SERVE.md)

## 开发模式与字幕示例

开发 Swift 界面时可使用 Debug 工作流。先安装 uv、XcodeGen 和完整版 Xcode；使用在线导入时另行准备 FFmpeg、ffprobe、yt-dlp 和 Deno。

```bash
bash app/scripts/setup_dev.sh
bash app/scripts/build_app.sh
bash app/scripts/launch_dev.sh
```

Debug 界面连接开发 sidecar。若要通过 Debug 运行真实模型，可用 `YT2ZH_ALIGNMENT_PYTHON` 指定已组装好的 MLX 运行时解释器。上面的自建 Release 已包含解释器。[音频运行时规格](runtime/alignment.runtime.spec.json)

也可以先用两句示例字幕体验「导入 → 生成字幕 → 查看任务」，无需 YouTube 链接或模型。以下命令在项目根目录执行，使用显式 Mock，示例输出仅用于熟悉流程。

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './pipeline[server,dev]'
.venv/bin/python -m yt2zh.cli run docs/examples/first-subtitles.srt --mock --output srt --out build/demo/jobs
.venv/bin/python -m yt2zh.cli jobs list --out build/demo/jobs
```

## 模型与服务

新任务默认使用 App 内置推理。语音识别、主翻译、按需缩短过长译句和中文配音都在本机执行。打开「模型中心」即可看到各角色的检查结果，指定已经下载的目录，或前往对应的 Hugging Face 页面手动获取权重。正常出片无需安装或启动 oMLX、LM Studio、MLX-Serve。已有任务保留各自的服务配置，也可以在新任务里显式选择外部引擎。[内置模型和实测配置](docs/MLX_SERVE.md) · [本地接口](docs/PUBLIC_API.md) · [外部服务示例](docs/examples/local-dual-service.json)

模型中心可查看系统资源，并为新任务选择本机已安装的兼容权重。任务的耗时面板会显示实际使用的内置模型、请求量与耗时，主译和缩译还可查看 token 用量及首个 token 的平均等待时间。已有任务继续使用创建时绑定的权重。

任务、草稿、参考音频和生成的配音保存在本机。配置远端服务会把对应角色所需的输入发送到该地址。源码包不含权重、用户媒体或预编译运行时。[第三方材料与分发状态](THIRD_PARTY.md)

## 开发与反馈

Mac 界面使用 SwiftUI、AppKit 和 AVFoundation。Python sidecar 与 CLI 共用任务核心。提交问题时，可附版本、机器配置和最短复现过程。请用可分享的样本，并隐去密钥、私人视频和字幕。[贡献与定向测试](CONTRIBUTING.md) · [HTTP 与数据契约](docs/PUBLIC_API.md)
