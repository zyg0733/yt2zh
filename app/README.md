# macOS 工作台

SwiftUI 与 AppKit 提供原生窗口，AVFoundation 负责原声、配音和字幕播放。项目根目录的[入门说明](../README.md)列出开发依赖及实际构建、启动命令。调试构建通过显式 Python 路径连接开发 sidecar。Release 需要校验过的独立双运行时。

SwiftPM 目标只编译共享 Core。完整 App 使用 XcodeGen 和 Xcode 构建。[贡献与定向测试](../CONTRIBUTING.md)
