import SwiftUI

struct ExportProgressInfo: Identifiable {
    let id = UUID()
    var message: String
    var milestones: [SubtitleExportStage] = []
    private(set) var stage: SubtitleExportStage = .preparing

    static func subtitles(removeFillers: Bool, includeTranslation: Bool) -> Self {
        var steps: [SubtitleExportStage] = [.aligningAudio]
        if removeFillers { steps.append(.removingFillers) }
        steps.append(.segmenting)
        if includeTranslation {
            steps += [.translatingSubtitles, .reviewingSubtitleTranslation]
        }
        steps.append(.rendering)
        return Self(message: SubtitleExportStage.preparing.message, milestones: steps)
    }

    var currentIndex: Int? { milestones.firstIndex(of: stage) }

    mutating func advance(to next: SubtitleExportStage) {
        // An initial/late poll must not reset a timeline already in progress.
        guard let nextIndex = milestones.firstIndex(of: next),
              nextIndex >= (currentIndex ?? -1) else { return }
        stage = next
        message = next.message
    }
}

struct ExportProgressView: View {
    let info: ExportProgressInfo
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var accent: Color {
        colorScheme == .dark
            ? Color(red: 0.30, green: 0.77, blue: 0.70)
            : transcriptorAccent
    }

    private var width: CGFloat {
        max(380, CGFloat(info.milestones.count) * 96 + 56)
    }

    var body: some View {
        VStack(spacing: 24) {
            VStack(spacing: 16) {
                ProgressView()
                    .controlSize(.large)
                Text(info.message)
                    .font(.headline)
                    .multilineTextAlignment(.center)
            }

            if !info.milestones.isEmpty {
                HStack(alignment: .top, spacing: 0) {
                    ForEach(Array(info.milestones.enumerated()), id: \.element) { index, stage in
                        milestone(stage, at: index)
                    }
                }
                .animation(reduceMotion ? nil : .easeInOut(duration: 0.25), value: info.stage)
                .accessibilityElement(children: .contain)
                .accessibilityLabel("字幕导出进度")
            }
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 30)
        .frame(width: width)
        .interactiveDismissDisabled()
    }

    private func milestone(_ stage: SubtitleExportStage, at index: Int) -> some View {
        let current = info.currentIndex ?? -1
        let completed = index < current
        let active = index == current
        let label = milestoneLabel(stage)

        return VStack(spacing: 10) {
            HStack(spacing: 0) {
                connector(highlighted: index <= current)
                    .opacity(index == 0 ? 0 : 1)
                ZStack {
                    if completed {
                        Circle().fill(accent)
                            .frame(width: 24, height: 24)
                        Image(systemName: "checkmark")
                            .font(.system(size: 11, weight: .bold))
                            .foregroundStyle(colorScheme == .dark ? Color.black.opacity(0.8) : .white)
                    } else if active {
                        Circle().fill(accent.opacity(0.12))
                            .frame(width: 32, height: 32)
                        Circle().strokeBorder(accent, lineWidth: 2)
                            .frame(width: 24, height: 24)
                        Circle().fill(accent)
                            .frame(width: 8, height: 8)
                    } else {
                        Circle().strokeBorder(Color.secondary.opacity(0.25), lineWidth: 1.5)
                            .frame(width: 24, height: 24)
                        Text("\(index + 1)")
                            .font(.system(size: 10, weight: .medium, design: .rounded))
                            .foregroundStyle(.secondary)
                    }
                }
                .frame(width: 36, height: 32)
                connector(highlighted: index < current)
                    .opacity(index == info.milestones.count - 1 ? 0 : 1)
            }
            Text(label)
                .font(.system(size: 11, weight: active ? .semibold : .medium))
                .foregroundStyle(active || completed ? accent : .secondary)
                .lineLimit(1)
                .frame(maxWidth: .infinity)
        }
        .frame(maxWidth: .infinity)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(label)
        .accessibilityValue(completed ? "已完成" : active ? "正在进行" : "等待中")
    }

    private func connector(highlighted: Bool) -> some View {
        Rectangle()
            .fill(highlighted ? accent : Color.secondary.opacity(0.18))
            .frame(height: 2)
    }

    private func milestoneLabel(_ stage: SubtitleExportStage) -> String {
        switch stage {
        case .preparing: return "准备"
        case .aligningAudio: return "时间对齐"
        case .removingFillers: return "去水词"
        case .segmenting: return "AI 语义分行"
        case .translatingSubtitles: return "翻译字幕"
        case .reviewingSubtitleTranslation: return "双语复审"
        case .rendering: return "生成文件"
        }
    }
}
