# yt2zh共享核心与CLI

下载/受管素材 → ASR → 翻译 → TTS → 时长对齐 → MP4 和独立 SRT。CLI 和 HTTP 委托同一 TaskManager，Mac App 通过 HTTP 复用。[API V9](../docs/PUBLIC_API.md) · [示例与开发设置](../README.md)

桌面可按需用内置 MLX 加载已有 ASR、TTS 和对齐模型。外部双服务示例将 ASR/TTS 指向 oMLX，翻译/改写指向 LM Studio。MLX-Serve 可承接主译、改写或转写。模型文件由用户安装。

开发核心依赖 Pydantic，HTTP 使用 server 依赖组。桌面分发使用独立的[运行时规格](../runtime/runtime.spec.json)和[锁文件](../runtime/runtime.lock.json)。

```bash
python -m yt2zh.cli doctor --config ../docs/examples/local-dual-service.json
python -m yt2zh.cli inspect /path/to/input.mp4
python -m yt2zh.cli run /path/to/input.mp4 --config ../docs/examples/local-dual-service.json
python -m yt2zh.cli jobs list
python -m yt2zh.cli jobs show JOB_ID
python -m yt2zh.cli resume JOB_ID
python -m yt2zh.cli quality JOB_ID
python -m yt2zh.cli review get JOB_ID
python -m yt2zh.cli cache status
python -m yt2zh.cli cache cleanup-preview
```

--out指定任务根，素材根独立持久保存。Mock须显式--mock；真实失败不自动切换。JSON结果与stderr进度分开。改稿用revision CAS，导出经过当前性/质量和lease保护。普通恢复不重发未知推理，--retry-unknown是可能重复执行的明确选择。
