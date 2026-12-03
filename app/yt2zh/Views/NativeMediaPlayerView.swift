import SwiftUI
import AVKit

/// Keyboard transport is local to the focused canvas. The subtitle editors
/// and the native controls keep their normal text input and key handling.
@MainActor
struct NativeMediaPlayerView: NSViewRepresentable {
    let player: AVPlayer
    var fill = false
    var focusOnAttach = false
    var onReady: (Bool) -> Void = { _ in }
    var toggle: () -> Void = {}
    var jump: (Double) -> Void = { _ in }
    var fullScreen: () -> Void = {}

    func makeNSView(context: Context) -> PlaybackCanvasView {
        let view = PlaybackCanvasView()
        updateNSView(view, context: context)
        return view
    }

    func updateNSView(_ view: PlaybackCanvasView, context: Context) {
        view.onReady = onReady
        view.toggle = toggle
        view.jump = jump
        view.fullScreen = fullScreen
        view.focusOnAttach = focusOnAttach
        view.videoGravity = fill ? .resizeAspectFill : .resizeAspect
        if view.player !== player { view.player = player }
    }

    static func dismantleNSView(_ view: PlaybackCanvasView, coordinator: ()) {
        view.onReady = nil
        view.player = nil
    }
}

@MainActor
final class PlaybackCanvasView: NSView {
    private var readiness: NSKeyValueObservation?
    private var playerLayer: AVPlayerLayer { layer as! AVPlayerLayer }
    var onReady: ((Bool) -> Void)?
    var toggle: (() -> Void)?
    var jump: ((Double) -> Void)?
    var fullScreen: (() -> Void)?
    var focusOnAttach = false
    var player: AVPlayer? {
        get { playerLayer.player }
        set { playerLayer.player = newValue }
    }
    var videoGravity: AVLayerVideoGravity {
        get { playerLayer.videoGravity }
        set { if playerLayer.videoGravity != newValue { playerLayer.videoGravity = newValue } }
    }
    override var acceptsFirstResponder: Bool { true }
    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        if focusOnAttach { window?.makeFirstResponder(self) }
    }
    override func mouseDown(with event: NSEvent) {
        window?.makeFirstResponder(self)
        if event.clickCount == 2 { fullScreen?() }
    }
    override func keyDown(with event: NSEvent) {
        guard event.modifierFlags.intersection([.command, .control, .option, .shift]).isEmpty else {
            super.keyDown(with: event)
            return
        }
        switch event.keyCode {
        case 49: if !event.isARepeat { toggle?() }
        case 123: jump?(-5)
        case 124: jump?(5)
        default:
            if event.charactersIgnoringModifiers?.lowercased() == "f" {
                if !event.isARepeat { fullScreen?() }
            } else { super.keyDown(with: event) }
        }
    }
    override var intrinsicContentSize: NSSize { NSSize(width: 320, height: 180) }
    override func makeBackingLayer() -> CALayer { AVPlayerLayer() }
    init() {
        super.init(frame: .zero)
        wantsLayer = true
        focusRingType = .exterior
        playerLayer.videoGravity = .resizeAspect
        playerLayer.backgroundColor = NSColor.black.cgColor
        playerLayer.masksToBounds = true
        setAccessibilityElement(true)
        setAccessibilityRole(.image)
        setAccessibilityLabel("媒体画面")
        setAccessibilityIdentifier("media.nativePlayer")
        setAccessibilityHelp("聚焦画面后，空格播放或暂停，左右方向键跳转五秒，F 切换全屏。")
        readiness = playerLayer.observe(\.isReadyForDisplay, options: [.initial, .new]) { [weak self] _, _ in
            Task { @MainActor [weak self] in
                guard let self else { return }
                let ready = self.playerLayer.isReadyForDisplay
                self.setAccessibilityValue(ready ? "视频画面已就绪" : "等待视频画面")
                self.onReady?(ready)
            }
        }
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) is unavailable") }
}
