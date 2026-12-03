import SwiftUI
import AVKit
import Combine

@MainActor
final class ReviewPlayerModel: ObservableObject {
    let owner: UUID
    let session = PlaybackSession.shared
    private var observations = Set<AnyCancellable>()
    // The document and task surfaces only need the current sentence and
    // transport transitions. Only the player deck observes the 20 Hz clock.
    private struct WorkspaceState: Equatable {
        let generation: UUID?
        let activeID: Int?
        let audioTrack: PlaybackAudioTrack?
        let manifestToken: String?
        let shouldFollow: Bool
    }
    init(owner: UUID = UUID()) {
        self.owner = owner
        let notify = { [weak self] in self?.objectWillChange.send() }
        session.$policy.map { policy in
            let owns = policy.owner == owner
            return WorkspaceState(generation: owns ? policy.generation : nil, activeID: owns ? policy.activeID : nil,
                                  audioTrack: owns ? policy.audioTrack : nil,
                                  manifestToken: owns ? policy.manifest?.manifestToken : nil,
                                  shouldFollow: owns && policy.shouldFollow)
        }.removeDuplicates().sink { _ in notify() }.store(in: &observations)
        session.$transportState.removeDuplicates().sink { _ in notify() }.store(in: &observations)
        session.$error.removeDuplicates().sink { _ in notify() }.store(in: &observations)
        session.$isLoading.removeDuplicates().sink { _ in notify() }.store(in: &observations)
    }
    var player: AVPlayer { session.player }
    var ownsPlayback: Bool { session.owns(owner) }
    var error: String? { ownsPlayback || session.policy.owner == nil ? session.error : nil }
    var manifest: MediaManifest? { ownsPlayback ? session.policy.manifest : nil }
    var activeID: Int? { ownsPlayback ? session.policy.activeID : nil }
    func open(client: SidecarClient, jobID: String, reference: Bool = false, expectedRevision: String? = nil, sourceOnly: Bool = false) async -> Bool {
        await session.open(owner: owner, client: client, jobID: jobID, reference: reference, expectedRevision: expectedRevision, sourceOnly: sourceOnly)
    }
    func loadReference(_ url: URL) async -> Bool { await session.openFileReference(owner: owner, url: url) }
    func play(from seconds: Double) { session.seek(seconds, owner: owner, play: true) }
    func play(from seconds: Double, to end: Double) { session.seek(seconds, owner: owner, play: true, end: end) }
    func togglePlayback() { session.toggle(owner: owner) }
    func stop() { if ownsPlayback { session.stop(owner: owner) } }
    func stopAndRelease() async -> Bool { await session.stopAndRelease(owner: owner) }
    func selectAudio(_ track: PlaybackAudioTrack) { session.selectAudio(track, owner: owner) }
    @discardableResult
    func audition(segmentID: Int, track: PlaybackAudioTrack, document: ReviewDocument?,
                  workspaceUnavailable: Bool = false, play: Bool = true) -> String? {
        session.audition(segmentID: segmentID, track: track, owner: owner, document: document,
            workspaceUnavailable: workspaceUnavailable, play: play)
    }
    func setEditing(_ value: Bool) { session.setEditing(value, owner: owner) }
    func pauseFollowing() { session.pauseFollowing(owner: owner) }
    func resumeFollowing() { session.resumeFollowing(owner: owner) }
}

@MainActor
struct ReviewMediaPane: View {
    @ObservedObject var model: ReviewPlayerModel
    var title = "媒体预览"
    var sourceOnly = false
    @State private var fill = false
    @State private var previewSize = MediaPreviewSize.regular
    @StateObject private var theater = ReviewTheater()

    var body: some View {
        VStack(spacing: 0) {
            if let error = model.error {
                ContentUnavailableView("媒体不可用", systemImage: "waveform.slash", description: Text(error))
            } else if model.ownsPlayback, model.player.currentItem != nil {
                if theater.isPresented {
                    Button { theater.dismiss() } label: {
                        Label("返回窗口播放", systemImage: "arrow.down.right.and.arrow.up.left")
                    }.frame(maxWidth: .infinity, minHeight: 160)
                } else {
                    deck(fullScreen: false)
                }
            } else if model.session.isLoading && model.ownsPlayback {
                ProgressView("正在准备媒体…").frame(maxWidth: .infinity, minHeight: 150)
            } else {
                ContentUnavailableView(sourceOnly ? "打开原声后可逐句回听" : "打开媒体后可对照原声与配音",
                                       systemImage: "play.rectangle")
            }
        }
        .onChange(of: model.ownsPlayback) { _, owns in if !owns { theater.close() } }
        .onChange(of: model.error) { _, error in if error != nil { theater.close() } }
        .onDisappear { theater.close() }
    }

    private func deck(fullScreen: Bool) -> some View {
        ReviewPlayerDeck(session: model.session, owner: model.owner, title: title, sourceOnly: sourceOnly,
                         fullScreen: fullScreen, fill: $fill, previewSize: $previewSize,
                         toggleFullScreen: toggleFullScreen)
    }
    private func toggleFullScreen() {
        if theater.isPresented { theater.dismiss() }
        else if model.ownsPlayback { theater.present(title: title, content: deck(fullScreen: true)) }
    }
}

/// A native macOS full-screen Space, including when the review editor is a
/// sheet. Only the rendering surface moves. Its item, lease and clock survive.
@MainActor
private final class ReviewTheater: NSObject, ObservableObject, NSWindowDelegate {
    @Published private(set) var isPresented = false
    private var window: NSWindow?
    private weak var origin: NSWindow?

    func present<Content: View>(title: String, content: Content) {
        guard window == nil else { return }
        origin = NSApp.keyWindow
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 880, height: 560),
                              styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false,
                              screen: origin?.screen)
        self.window = window
        window.title = title
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.collectionBehavior = [.fullScreenPrimary]
        window.contentView = NSHostingView(rootView: content)
        window.center()
        isPresented = true
        window.makeKeyAndOrderFront(nil)
        window.toggleFullScreen(nil)
    }
    func dismiss() {
        guard let window else { return }
        if window.styleMask.contains(.fullScreen) { window.toggleFullScreen(nil) }
        else { close() }
    }
    func close() { window?.close() }
    func windowDidExitFullScreen(_ notification: Notification) { close() }
    func windowDidFailToEnterFullScreen(_ window: NSWindow) { close() }
    func windowWillClose(_ notification: Notification) {
        window?.delegate = nil
        window?.contentView = nil
        window = nil
        isPresented = false
        if origin?.isVisible == true { origin?.makeKeyAndOrderFront(nil) }
        origin = nil
    }
}

@MainActor
private struct ReviewPlayerDeck: View {
    @ObservedObject var session: PlaybackSession
    let owner: UUID
    let title: String
    let sourceOnly: Bool
    let fullScreen: Bool
    @Binding var fill: Bool
    @Binding var previewSize: MediaPreviewSize
    let toggleFullScreen: () -> Void
    @State private var ready = false
    @State private var dragGeneration: UUID?
    @State private var dragTime: Double?

    private var hasVideo: Bool { session.presentationAspectRatio != nil }
    private var shownTime: Double { dragTime ?? session.pendingSeekTarget ?? session.policy.currentSeconds }
    private var clock: String { timecode(shownTime) + " / " + timecode(session.duration) }
    private var playTitle: String {
        if session.playRequested { return "暂停" }
        return session.transportState == .ended ? "重播" : "播放"
    }

    var body: some View {
        VStack(spacing: 0) {
            if fullScreen {
                ZStack { Color.black; stage }.frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ReviewViewport(aspect: session.presentationAspectRatio, maxHeight: previewSize.height * 2) {
                    ZStack { Color.black; stage }
                }
            }
            VStack(alignment: .leading, spacing: 8) {
                timeline
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 12) { transport; Spacer(minLength: 8); secondaryControls }
                    VStack(alignment: .leading, spacing: 8) {
                        HStack { transport; Spacer(minLength: 0) }
                        HStack { secondaryControls; Spacer(minLength: 0) }
                    }
                }
                if !sourceOnly && session.canPlayAudio(.dubbed, owner: owner) {
                    Picker("音轨", selection: Binding(get: { session.policy.audioTrack },
                                                     set: { session.selectAudio($0, owner: owner) })) {
                        Text("原声").tag(PlaybackAudioTrack.original)
                        Text("中文配音").tag(PlaybackAudioTrack.dubbed)
                    }.labelsHidden().pickerStyle(.segmented).fixedSize()
                        .accessibilityLabel("音轨").accessibilityIdentifier("media.audioTrack")
                }
            }
            .padding(.horizontal, 12).padding(.vertical, 10)
            .background(.regularMaterial)
        }
        .clipShape(RoundedRectangle(cornerRadius: fullScreen ? 0 : 10))
        .overlay { if !fullScreen { RoundedRectangle(cornerRadius: 10).strokeBorder(.separator.opacity(0.6)).allowsHitTesting(false) } }
        .onChange(of: session.policy.generation) { _, _ in dragTime = nil; dragGeneration = nil; ready = false }
    }

    private var stage: some View {
        GeometryReader { geometry in
            let bounds = CGRect(origin: .zero, size: geometry.size)
            let aspect = session.presentationAspectRatio
            let picture = aspect.map { AVMakeRect(aspectRatio: CGSize(width: $0, height: 1), insideRect: bounds) }
            let captions = (!fill ? picture : nil) ?? bounds
            ZStack {
                if hasVideo {
                    NativeMediaPlayerView(player: session.player, fill: fill, focusOnAttach: fullScreen,
                        onReady: { ready = $0 }, toggle: { session.toggle(owner: owner) },
                        jump: { session.nudge($0, owner: owner) }, fullScreen: toggleFullScreen)
                        .help("点按画面后可用空格播放或暂停、左右键跳转五秒。双击或按 F 切换全屏。")
                    if !ready {
                        ProgressView("正在显示首帧…").controlSize(.small).colorScheme(.dark)
                            .allowsHitTesting(false)
                    }
                } else {
                    Label("音频预览", systemImage: "waveform").font(.callout.weight(.medium))
                        .foregroundStyle(.white.opacity(0.8)).frame(maxHeight: .infinity, alignment: .top).padding(.top, 14)
                }
                if !sourceOnly {
                    subtitles
                        .padding(.horizontal, 8)
                        .padding(.bottom, min(24, max(5, captions.height * 0.045)))
                        .frame(width: captions.width, height: captions.height, alignment: .bottom)
                        .position(x: captions.midX, y: captions.midY)
                        .allowsHitTesting(false)
                }
            }.frame(width: geometry.size.width, height: geometry.size.height)
        }.clipped().accessibilityLabel(title)
    }

    private var timeline: some View {
        ReviewTimeSlider(value: shownTime, duration: session.duration,
            begin: {
                dragGeneration = session.policy.generation
                dragTime = shownTime
            }, preview: { target in
                if dragGeneration == session.policy.generation { dragTime = target }
            }, commit: { target in
                let valid = dragGeneration == nil || dragGeneration == session.policy.generation
                dragTime = nil
                dragGeneration = nil
                if valid { session.seekFromTimeline(target, owner: owner) }
            }, cancel: { dragTime = nil; dragGeneration = nil })
            .id(session.policy.generation)
            .frame(height: 18)
    }

    @ViewBuilder private var transport: some View {
        HStack(spacing: 5) {
            iconButton("后退五秒", "gobackward.5") { session.nudge(-5, owner: owner) }
            Button { session.toggle(owner: owner) } label: {
                Image(systemName: session.playRequested ? "pause.fill" : (session.transportState == .ended ? "arrow.counterclockwise" : "play.fill"))
                    .frame(width: 22, height: 20)
            }.buttonStyle(.borderedProminent).accessibilityLabel(playTitle)
                .help("\(playTitle)（画面聚焦时按空格）").accessibilityIdentifier("media.toggle")
            iconButton("前进五秒", "goforward.5") { session.nudge(5, owner: owner) }
            Text(verbatim: clock).font(.system(.caption, design: .monospaced)).lineLimit(1).fixedSize()
                .accessibilityValue(Text(String(format: "%.1f / %.1f 秒", shownTime, session.duration)))
                .accessibilityIdentifier("media.clock")
        }
    }
    @ViewBuilder private var secondaryControls: some View {
        HStack(spacing: 8) {
            if session.transportState.isWaiting {
                ProgressView().controlSize(.mini).help(session.transportState.label)
                    .accessibilityLabel(session.transportState.label).accessibilityIdentifier("media.transportStatus")
            }
            iconButton(session.isMuted ? "取消静音" : "静音", session.isMuted ? "speaker.slash.fill" : "speaker.wave.2") {
                session.toggleMute(owner: owner)
            }.accessibilityIdentifier("media.mute")
            Menu {
                Picker("播放速度", selection: Binding(get: { session.playbackRate },
                                                  set: { session.setPlaybackRate($0, owner: owner) })) {
                    ForEach(PlaybackSession.supportedRates, id: \.self) { rate in Text(rateLabel(rate)).tag(rate) }
                }.pickerStyle(.inline)
            } label: { Text(rateLabel(session.playbackRate)).monospacedDigit().fixedSize() }
                .menuStyle(.borderlessButton).fixedSize().accessibilityLabel("播放速度").help("播放速度")
                .accessibilityIdentifier("media.speed")
            if !sourceOnly {
                Menu {
                    Picker("字幕", selection: Binding(get: { session.policy.subtitleMode },
                        set: { session.selectSubtitles($0, owner: owner) })) {
                        Text("原文").tag(PlaybackSubtitleMode.original)
                        Text("中文").tag(PlaybackSubtitleMode.translated)
                        Text("双语").tag(PlaybackSubtitleMode.bilingual)
                        Text("关闭").tag(PlaybackSubtitleMode.hidden)
                    }.pickerStyle(.inline)
                } label: { Image(systemName: "captions.bubble") }
                .menuStyle(.borderlessButton).fixedSize().accessibilityLabel("字幕").help("字幕语言")
                .accessibilityIdentifier("media.subtitleMode")
            }
            if hasVideo {
                Menu {
                    Picker("画面缩放", selection: $fill) {
                        Text("完整显示").tag(false)
                        Text("填充并裁切").tag(true)
                    }.pickerStyle(.inline)
                    if !fullScreen {
                        Divider()
                        Picker("预览区域", selection: $previewSize) {
                            ForEach(MediaPreviewSize.allCases, id: \.self) { size in Text(size.title).tag(size) }
                        }.pickerStyle(.inline)
                    }
                } label: { Image(systemName: "aspectratio") }
                .menuStyle(.borderlessButton).fixedSize().accessibilityLabel("画面缩放与大小").help("画面缩放与大小")
                .accessibilityIdentifier("media.previewSize")
                iconButton(fullScreen ? "退出全屏" : "全屏播放",
                           fullScreen ? "arrow.down.right.and.arrow.up.left" : "arrow.up.left.and.arrow.down.right",
                           action: toggleFullScreen)
                    .accessibilityIdentifier("media.fullScreen")
            }
        }
    }
    private func iconButton(_ label: String, _ icon: String, action: @escaping () -> Void) -> some View {
        Button(action: action) { Image(systemName: icon).frame(minWidth: 19, minHeight: 22) }
            .buttonStyle(.borderless).accessibilityLabel(label).help(label)
    }

    @ViewBuilder private var subtitles: some View {
        if let cue = session.policy.activeCue, session.policy.subtitleMode != .hidden {
            let mode = session.policy.subtitleMode
            let word = session.policy.activeWord
            VStack(spacing: 2) {
                if mode == .original || mode == .bilingual {
                    caption(cue.original, word: session.policy.audioTrack == .original ? word : nil)
                }
                if mode == .translated || mode == .bilingual {
                    caption(cue.translated, word: session.policy.audioTrack == .dubbed ? word : nil)
                }
            }.font(fullScreen ? .title2.weight(.semibold) : .callout.weight(.semibold))
                .multilineTextAlignment(.center).foregroundStyle(.white)
                .padding(.horizontal, 8).padding(.vertical, 4)
                .background(.black.opacity(0.74), in: RoundedRectangle(cornerRadius: 4))
                .accessibilityElement(children: .combine).accessibilityIdentifier("media.activeSubtitle")
        }
    }
    private func caption(_ text: String, word: ManifestWordCue?) -> Text {
        guard let fragments = PlaybackWordPolicy.fragments(text, word: word) else { return Text(text) }
        return Text(fragments.prefix) + Text(fragments.active).foregroundColor(.yellow).bold() + Text(fragments.suffix)
    }
    private func timecode(_ seconds: Double) -> String {
        guard seconds.isFinite, seconds >= 0, seconds < Double(Int.max / 10) else { return "–:––" }
        let tenths = Int((seconds * 10).rounded(.down))
        let whole = tenths / 10
        if session.duration >= 3600 {
            return String(format: "%d:%02d:%02d.%d", whole / 3600, whole / 60 % 60, whole % 60, tenths % 10)
        }
        return String(format: "%d:%02d.%d", whole / 60, whole % 60, tenths % 10)
    }
    private func rateLabel(_ rate: Float) -> String { rate.formatted() + "×" }
}

/// ScrollView proposes an unbounded height. Use the actual oriented picture
/// and cap the workspace allocation for tall media without stretching pixels.
private struct ReviewViewport: Layout {
    let aspect: CGFloat?
    let maxHeight: CGFloat
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = proposal.width.flatMap { $0.isFinite ? $0 : nil } ?? 320
        return CGSize(width: width, height: aspect.map { min(maxHeight, width / $0) } ?? 112)
    }
    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        subviews.first?.place(at: bounds.origin, anchor: .topLeading, proposal: ProposedViewSize(bounds.size))
    }
}

/// The native control draws the timeline and serves keyboard and accessibility
/// actions. Pointer tracking previews the time until a single seek on release.
@MainActor
private struct ReviewTimeSlider: NSViewRepresentable {
    let value: Double
    let duration: Double
    let begin: () -> Void
    let preview: (Double) -> Void
    let commit: (Double) -> Void
    let cancel: () -> Void

    func makeNSView(context: Context) -> ReviewTimelineSlider {
        let slider = ReviewTimelineSlider()
        slider.target = slider
        slider.action = #selector(ReviewTimelineSlider.adjusted)
        slider.setAccessibilityLabel("播放位置")
        slider.setAccessibilityIdentifier("media.timeline")
        return slider
    }
    func updateNSView(_ slider: ReviewTimelineSlider, context: Context) {
        slider.begin = begin
        slider.preview = preview
        slider.commit = commit
        slider.cancel = cancel
        let upper = max(0.01, duration)
        if slider.maxValue != upper { slider.maxValue = upper }
        if slider.isEnabled != (duration > 0) { slider.isEnabled = duration > 0 }
        if !slider.trackingPointer { slider.doubleValue = value }
    }
    static func dismantleNSView(_ slider: ReviewTimelineSlider, coordinator: ()) {
        slider.action = nil
        slider.target = nil
        slider.begin = nil; slider.preview = nil; slider.commit = nil; slider.cancel = nil
    }
}

@MainActor
private final class ReviewTimelineSlider: NSSlider {
    var begin: (() -> Void)?
    var preview: ((Double) -> Void)?
    var commit: ((Double) -> Void)?
    var cancel: (() -> Void)?
    private var knobOffset: CGFloat?
    var trackingPointer: Bool { knobOffset != nil }

    override func mouseDown(with event: NSEvent) {
        guard isEnabled, let cell = cell as? NSSliderCell else { return }
        let point = convert(event.locationInWindow, from: nil)
        let knob = cell.knobRect(flipped: isFlipped)
        // Grabbing an edge of the thumb preserves the grab point. A click on
        // the rest of the track places the thumb directly under the pointer.
        knobOffset = knob.contains(point) ? point.x - knob.midX : 0
        begin?()
        updatePointer(event)
    }

    override func mouseDragged(with event: NSEvent) {
        updatePointer(event)
    }

    override func mouseUp(with event: NSEvent) {
        guard trackingPointer else { return }
        updatePointer(event)
        knobOffset = nil
        commit?(doubleValue)
    }

    private func updatePointer(_ event: NSEvent) {
        guard let knobOffset, let cell = cell as? NSSliderCell else { return }
        let thumbWidth = cell.knobRect(flipped: isFlipped).width
        let travel = bounds.width - thumbWidth
        guard travel > 0 else { return }
        let x = convert(event.locationInWindow, from: nil).x - knobOffset
        let fraction = min(1, max(0, (x - bounds.minX - thumbWidth / 2) / travel))
        let progress = userInterfaceLayoutDirection == .rightToLeft ? 1 - fraction : fraction
        doubleValue = minValue + Double(progress) * (maxValue - minValue)
        preview?(doubleValue)
    }

    override func cancelOperation(_ sender: Any?) {
        guard trackingPointer else { super.cancelOperation(sender); return }
        knobOffset = nil
        cancel?()
    }

    @objc func adjusted() { commit?(doubleValue) }
}
