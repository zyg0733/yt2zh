# 参与 yt2zh 开发

- 原生界面与播放器位于 `app/yt2zh/`。SwiftPM 的 `app/Package.swift` 负责 Core 测试，XcodeGen 的 `app/project.yml` 构建完整 App。
- 管线、任务仓库、模型适配器及 HTTP 接口位于 `pipeline/yt2zh/`。CLI 和 Mac App 共用该实现。开发依赖安装见[首页](README.md)。
- 问题报告请包含 macOS / Xcode 版本、执行方式、输入类型和可重复的操作步骤。模型问题附模型 ID、量化与服务版本。请先移除媒体、绝对路径和密钥。需要讨论安全问题时，请使用 GitHub 提供的私密漏洞报告入口（如果仓库已启用）。

## 定向验证

只运行涉及的文件或类。每次使用新的证据目录。以下命令使用首页「开发模式与字幕示例」里的根目录 `.venv`（Python 3.11+），分别演示 Python 和 Swift Core 的选择方式。

```bash
.venv/bin/python -B tools/run_tests.py --file test_media_inspection.py --output tests_evidence/contributor-inspection-01
.venv/bin/python -B tools/compiler_cache_retention.py run-core --filter MediaInspectionTests --output "$PWD/tests_evidence/contributor-core-01"
```

播放验证在播放器内静音。UI、模型质量、签名及公证各自需要对应环境和真实执行记录。可以用 Mock 开发工作流，但在报告中请注明输入、模式和没有验证的环节。维护者的冻结验证使用独立供应缓存及验收材料。

## 本地源码包

`python3 tools/export_public_source.py --output build/yt2zh-source.zip` 从明确列出的文件生成新归档，保留源码和第三方许可，生成逐文件摘要。更新需要公开的源码路径时同步更新 `docs/public-source-files.txt`。发布仓库或 GitHub Release 是独立动作。

在公开源码工作树执行 `git config --local core.hooksPath tools/git-hooks` 启用提交检查，或在提交前手动运行 `python3 tools/export_public_source.py --check-index`。检查读取 Git 暂存区的实际内容，即使文件随后已在工作区改回也能发现。仅提交维护清单中的产品源码、用户指南、许可和自编示例。请将研究笔记、截图、原始媒体、字幕、模型输出与运行回执保存在本机的 `tests_evidence/`。审查代码差异时也要检查注释和测试样本是否包含真实用户内容。
