import SwiftUI

struct PlaybackBar: View {
    @Bindable var player: TranscriptPlayer
    let estimated: Bool
    let aligning: Bool
    let canFollow: Bool
    @State private var showVolume = false
    @State private var resumeAfterDrag: Bool?

    private func time(_ seconds: Double) -> String {
        let total = Int(seconds)
        return String(format: "%02d:%02d:%02d", total / 3600, total / 60 % 60, total % 60)
    }

    var body: some View {
        VStack(spacing: 0) {
            Divider()
            VStack(spacing: 8) {
                if let error = player.error {
                    Label(error, systemImage: "exclamationmark.circle")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                }
                if player.duration > 0 {
                    timeline
                    controls
                }
            }
            .padding(.horizontal, 26)
            .padding(.vertical, 12)
            .frame(maxWidth: 1088)
        }
        .frame(maxWidth: .infinity)
        .background(.bar)
    }

    private var timeline: some View {
        GeometryReader { proxy in
            let width = max(1, proxy.size.width)
            let progress = min(1, max(0, player.position / player.duration))
            ZStack(alignment: .leading) {
                Capsule().fill(Color.secondary.opacity(0.22)).frame(height: 5)
                Capsule().fill(transcriptorAccent).frame(width: width * progress, height: 5)
                Circle().fill(transcriptorAccent)
                    .frame(width: 13, height: 13)
                    .offset(x: (width - 13) * progress)
            }
            .frame(width: width, height: 20, alignment: .leading)
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0)
                .onChanged { event in
                    if resumeAfterDrag == nil {
                        resumeAfterDrag = player.playing
                        player.pause()
                    }
                    player.seek(event.location.x / width * player.duration)
                }
                .onEnded { event in
                    player.seek(event.location.x / width * player.duration)
                    if resumeAfterDrag == true && player.position < player.duration { player.play() }
                    resumeAfterDrag = nil
                })
        }
        .frame(height: 20)
        .accessibilityElement()
        .accessibilityLabel("播放进度")
        .accessibilityValue(time(player.position))
        .accessibilityAdjustableAction { direction in
            player.seek(player.position + (direction == .increment ? 5 : -5))
        }
    }

    private var controls: some View {
        HStack(spacing: 18) {
            Button {
                if player.playing { player.pause() } else { player.play() }
            } label: {
                Image(systemName: player.playing ? "pause.fill" : "play.fill")
                    .frame(width: 32, height: 32)
                    .foregroundStyle(.white)
                    .background(transcriptorAccent, in: Circle())
            }
            .accessibilityLabel(player.playing ? "暂停" : "播放")
            .help(player.playing ? "暂停" : "播放")

            Button("后退 15 秒", systemImage: "gobackward.15") { player.seek(player.position - 15) }
                .help("后退 15 秒")
            Button("前进 15 秒", systemImage: "goforward.15") { player.seek(player.position + 15) }
                .help("前进 15 秒")
            Button("音量", systemImage: player.volume == 0 ? "speaker.slash" : "speaker.wave.2") {
                showVolume.toggle()
            }
            .help("音量")
            .popover(isPresented: $showVolume) {
                Slider(value: $player.volume, in: 0...1) { Text("音量") }
                    .frame(width: 160).padding()
            }

            HStack(spacing: 5) {
                Text(time(player.position))
                Text("/ " + time(player.duration)).foregroundStyle(.secondary)
            }
            .font(.body.monospacedDigit())
            .fixedSize()

            Spacer(minLength: 4)
            if aligning || estimated {
                Text(aligning ? "正在对齐…" : "部分时间为估算值")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .help(aligning ? "正在本机补齐逐词时间，可继续播放。" : "部分文字缺少匹配的逐词时间，暂按附近片段估算。")
            }
            if canFollow {
                Toggle(isOn: $player.follow) {
                    Label("跟随播放", systemImage: player.follow ? "checkmark.circle.fill" : "circle")
                        .labelStyle(.titleAndIcon)
                }
                .font(.callout)
                .toggleStyle(.button)
                .tint(transcriptorAccent)
                .help("自动滚动至播放中的段落")
            }
            Menu {
                ForEach([Float(0.5), 0.75, 1, 1.25, 1.5, 1.75, 2], id: \.self) { speed in
                    Button {
                        player.rate = speed
                    } label: {
                        if player.rate == speed {
                            Label(String(format: "%g×", speed), systemImage: "checkmark")
                        } else {
                            Text(String(format: "%g×", speed))
                        }
                    }
                }
            } label: {
                Text(String(format: "%g×", player.rate))
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .help("播放速度")
        }
        .buttonStyle(.plain)
        .labelStyle(.iconOnly)
        .font(.system(size: 16, weight: .medium))
    }
}
