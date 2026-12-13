import SwiftUI

private enum DetailTab: String, CaseIterable {
    case transcript = "逐字稿"
    case chapters = "章节"
}

private struct SubtitleExportWarningView: View {
    let report: SubtitleExportReport
    let cancel: () -> Void
    let continueExport: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Label("字幕处理未全部完成", systemImage: "exclamationmark.triangle.fill")
                .font(.headline)
                .foregroundStyle(.orange)
            ScrollView {
                Text(report.message)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .textSelection(.enabled)
            }
            .frame(maxHeight: 180)
            Text("字幕尚未保存到所选位置。选择“仍然导出”将保存当前结果；选择“取消”则不保存。")
                .font(.callout)
                .foregroundStyle(.secondary)
            HStack {
                Spacer()
                Button("取消", role: .cancel, action: cancel)
                    .keyboardShortcut(.cancelAction)
                Button("仍然导出", action: continueExport)
            }
        }
        .padding(28)
        .frame(width: 460)
        .interactiveDismissDisabled()
    }
}

struct JobDetailView: View {
    let job: Job
    @EnvironmentObject private var model: AppModel

    @State private var selectedTab: DetailTab = .transcript
    @State private var player = TranscriptPlayer()
    @State private var alignmentRequest: UUID?
    @State private var speakerNames: [String: String] = [:]
    @State private var showDeleteConfirm = false
    @State private var showUndoConfirm = false
    @State private var showResegmentConfirm = false
    @State private var exportProgress: ExportProgressInfo?
    @StateObject private var exportConfirmation = ExportConfirmation()
    @State private var exportReport: SubtitleExportReport?
    @State private var exportReportJobID: String?
    @AppStorage("translation.target") private var translationTarget = "简体中文"
    @AppStorage("translation.show") private var showTranslations = true
    @AppStorage("subtitle.maxWords") private var subtitleMaxWords = 10
    @AppStorage("subtitle.maxChars") private var subtitleMaxChars = 70
    @AppStorage("deepseek.baseURL") private var deepseekBaseURL = "https://api.deepseek.com"
    @AppStorage("deepseek.model") private var deepseekModel = "deepseek-flash"

    private var current: Job { model.job ?? job }

    private let translationLanguages = ["简体中文", "English"]

    private var currentTranslation: TranslationSet? {
        current.translations?[translationTarget]
    }

    private var documentExportTranslationLanguage: String? {
        if let texts = currentTranslation?.texts, !texts.isEmpty {
            return translationTarget
        }
        return translationLanguages.first {
            current.translations?[$0]?.texts.isEmpty == false
        }
    }

    private var page: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                header
                if let report = exportReport, exportReportJobID == current.id {
                    Card {
                        VStack(alignment: .leading, spacing: 6) {
                            Label(report.requiresConfirmation ? "字幕已导出（部分处理未完成）" : "字幕已导出", systemImage: report.mode == "ai"
                                  ? "checkmark.circle" : "exclamationmark.circle")
                                .foregroundStyle(report.mode == "ai" ? Color.green : Color.orange)
                            Text(report.message)
                                .font(.caption)
                                .textSelection(.enabled)
                        }
                    }
                }
                if current.statusValue == .queued || current.statusValue == .running {
                    progressCard
                }
                if current.statusValue == .error {
                    errorCard
                }
                if let exportError = current.exportError, !exportError.isEmpty {
                    warningCard(exportError)
                }
                if let warning = current.resegmentWarning, !warning.isEmpty {
                    warningCard(warning, title: "分段提示")
                }
                if current.isDone {
                    if let correction = current.correction, correction.status != "disabled" {
                        correctionCard(correction)
                    }
                    speakersCard
                    contentCard
                }
            }
            .frame(maxWidth: 1040, alignment: .leading)
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .top)
        }
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private var canFollow: Bool {
        selectedTab == .transcript && !model.editingTranscript
    }

    private var alignmentSource: [Paragraph]? {
        guard player.duration > 0, current.playback?.needsAlignment == true else { return nil }
        return current.paragraphs
    }

    var body: some View {
        ScrollViewReader { proxy in
            page
                .onChange(of: canFollow && player.follow ? player.currentParagraph : nil) { _, row in
                    guard let row else { return }
                    withAnimation(.easeOut(duration: 0.2)) {
                        proxy.scrollTo("paragraph-\(row)", anchor: .center)
                    }
                }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if current.isDone && selectedTab == .transcript {
                PlaybackBar(player: player, estimated: current.playback?.estimated == true,
                            aligning: alignmentRequest != nil,
                            canFollow: canFollow)
            }
        }
        .onChange(of: current.isDone, initial: true) { _, done in
            if done {
                player.load(TranscriptPlayer.audioURL(root: model.backend.repoRoot, jobID: current.id))
                player.setMap(current.playback)
            } else {
                player.close()
            }
        }
        .onChange(of: current.playback) { _, map in player.setMap(map) }
        .task(id: alignmentSource) {
            guard alignmentSource != nil else { return }
            let request = UUID()
            alignmentRequest = request
            await model.alignPlayback(for: current.id)
            if alignmentRequest == request { alignmentRequest = nil }
        }
        .onChange(of: selectedTab) { _, _ in player.pause() }
        .onDisappear { player.close() }
        .onAppear {
            syncSpeakerNames()
            if !translationLanguages.contains(translationTarget) {
                translationTarget = translationLanguages[0]
            }
            if current.translations?[translationTarget] == nil,
               let language = translationLanguages.first(
                   where: { current.translations?[$0] != nil }
               ) {
                translationTarget = language
                showTranslations = true
            }
        }
        .onChange(of: current.speakers) { _, _ in syncSpeakerNames() }
        .onChange(of: model.draftParagraphs) { _, _ in model.markDraftChanged() }
        .onChange(of: model.draftSpeakerIds) { _, _ in model.markDraftChanged() }
        .alert("删除这个任务？", isPresented: $showDeleteConfirm) {
            Button("删除", role: .destructive) {
                Task { await model.deleteCurrentJob() }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("音频、逐字稿和导出文件都会从磁盘删除。")
        }
        .alert("撤销 AI 校正？", isPresented: $showUndoConfirm) {
            Button("撤销", role: .destructive) {
                Task { await model.undoCorrection() }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("只会恢复由 AI 自动修改、且之后未被人工编辑的段落。人工修改会保留。")
        }
        .alert("重新分段？", isPresented: $showResegmentConfirm) {
            Button("重新分段", role: .destructive) {
                startResegment()
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("将按当前逐字稿文字重新分段。已有译文会被清除")
        }
        .sheet(item: $exportProgress) { info in
            // Replace the progress content in the same modal so the warning
            // cannot race with a sheet dismissal or be hidden behind it.
            if let report = exportConfirmation.pending?.subtitleReport {
                SubtitleExportWarningView(report: report) {
                    exportConfirmation.cancel()
                    exportProgress = nil
                } continueExport: {
                    defer { exportProgress = nil }
                    do {
                        try exportConfirmation.confirm(save: saveExport)
                    } catch {
                        model.errorMessage = error.localizedDescription
                    }
                }
            } else {
                ExportProgressView(info: exportProgress ?? info)
            }
        }
    }

    private var header: some View {
        Card {
            HStack(alignment: .top, spacing: 18) {
                VStack(alignment: .leading, spacing: 8) {
                    StatusBadge(status: current.statusValue)
                    Text(current.title)
                        .font(.system(size: 27, weight: .bold, design: .rounded))
                        .lineLimit(2)
                    HStack(spacing: 14) {
                        if let duration = current.duration {
                            Label(Format.duration(duration), systemImage: "clock")
                        }
                        Label("\(current.stats?.speakers ?? current.speakers.count) 位说话人", systemImage: "person.2")
                        Label("\(current.stats?.paragraphs ?? current.paragraphs.count) 段", systemImage: "text.alignleft")
                        if let modelName = current.settings?.model {
                            Label(modelName, systemImage: "waveform")
                        }
                        if let source = current.audio?.sourceUrl, let url = URL(string: source) {
                            Link(destination: url) {
                                Label("YouTube 来源", systemImage: "link")
                            }
                        }
                        if let correction = current.correction {
                            Label(correctionLabel(correction), systemImage: "checkmark.seal")
                        }
                        if current.settings?.chapters == false {
                            Label("自动分章已关闭", systemImage: "list.bullet")
                        }
                    }
                    .font(.caption)
                    .foregroundStyle(.secondary)
                }

                Spacer(minLength: 12)

                VStack(alignment: .trailing, spacing: 8) {
                    HStack(spacing: 7) {
                        Button {
                            export("md")
                        } label: {
                            Label("Markdown", systemImage: "doc.text")
                        }
                        Button {
                            export("docx")
                        } label: {
                            Label("Word", systemImage: "doc.richtext")
                        }
                    }
                    .buttonStyle(.bordered)
                    .disabled(!current.isDone)
                    HStack(spacing: 7) {
                        Button {
                            export("srt")
                        } label: {
                            Label("SRT 字幕", systemImage: "captions.bubble")
                        }
                        Button {
                            export("vtt")
                        } label: {
                            Label("VTT 字幕", systemImage: "text.bubble")
                        }
                    }
                    .buttonStyle(.bordered)
                    .disabled(!current.isDone)

                    Button(role: .destructive) {
                        showDeleteConfirm = true
                    } label: {
                        Label("删除任务", systemImage: "trash")
                    }
                    .buttonStyle(.plain)
                    .font(.caption)
                    .foregroundStyle(.red)
                }
            }
        }
    }

    private var progressCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text(current.stage ?? "处理中")
                        .font(.headline)
                    Spacer()
                    Text("\(Int(current.progress ?? 0))%")
                        .font(.system(.body, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                ProgressView(value: max(0, min(100, current.progress ?? 0)), total: 100)
                    .tint(transcriptorAccent)
                Text("转写时间取决于音频长度和模型。页面可以保持打开，也可以稍后回来查看。")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var errorCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 8) {
                Label("处理失败", systemImage: "exclamationmark.triangle")
                    .font(.headline)
                    .foregroundStyle(.red)
                Text(current.error ?? "未知错误")
                    .font(.caption)
                    .textSelection(.enabled)
            }
        }
    }

    private func warningCard(
        _ text: String,
        title: String = "导出提示"
    ) -> some View {
        Card {
            VStack(alignment: .leading, spacing: 6) {
                Label(title, systemImage: "exclamationmark.circle")
                    .font(.headline)
                    .foregroundStyle(.orange)
                Text(text)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
        }
    }

    private func correctionCard(_ correction: CorrectionInfo) -> some View {
        Card {
            HStack(alignment: .top, spacing: 14) {
                Image(systemName: correction.status == "failed" ? "exclamationmark.triangle" : "checkmark.seal")
                    .font(.title2)
                    .foregroundStyle(correction.status == "failed" ? .orange : transcriptorAccent)
                VStack(alignment: .leading, spacing: 4) {
                    Text(correction.status == "failed" ? "AI 校正失败" : "AI 校正")
                        .font(.headline)
                    Text(correctionDetail(correction))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
                Spacer()
                if correction.status == "applied" || correction.status == "partial" {
                    Button("撤销 AI 校正") {
                        showUndoConfirm = true
                    }
                    .buttonStyle(.bordered)
                }
            }
        }
    }

    private func correctionLabel(_ correction: CorrectionInfo) -> String {
        switch correction.status {
        case "applied": return "AI 校正 \(correction.applied ?? 0) 处"
        case "partial": return "AI 校正 \(correction.applied ?? 0) 处（部分失败）"
        case "failed": return "AI 校正失败"
        case "unchanged": return "AI 校正：无明显错误"
        case "undone": return "AI 校正已撤销"
        default: return "AI 校正：关闭"
        }
    }

    private func correctionDetail(_ correction: CorrectionInfo) -> String {
        switch correction.status {
        case "applied":
            return "已自动应用 \(correction.applied ?? 0) 处局部修正（\(correction.model ?? "DeepSeek")）。只修正明显识别错误；原始转写保留，可撤销。"
        case "partial":
            return "已应用 \(correction.applied ?? 0) 处修正，部分批次失败。原始转写保留。\(correction.error ?? "")"
        case "failed":
            return "已保留原始转写。\(correction.error ?? "")"
        case "unchanged":
            return "DeepSeek 没有发现需要自动修正的明显错误。"
        case "undone":
            return "已恢复 AI 修改前的整理文本；人工编辑保留。"
        default:
            return "AI 校正未启用。"
        }
    }

    private var speakersCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 14) {
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 3) {
                        SectionTitle(eyebrow: "说话人", title: "确认说话人姓名")
                        Text("自动按首次发言顺序分配。如果顺序反了，直接改名即可。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("保存姓名") {
                        Task { await model.saveSpeakers(speakerNames) }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(transcriptorAccent)
                }

                HStack(spacing: 14) {
                    ForEach(current.speakers.sorted { $0.id < $1.id }) { speaker in
                        VStack(alignment: .leading, spacing: 6) {
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(Color(hex: speaker.color ?? "#0f766e"))
                                    .frame(width: 8, height: 8)
                                Text(speaker.id)
                                    .font(.caption2.weight(.bold))
                                    .foregroundStyle(.secondary)
                            }
                            TextField(
                                "说话人姓名",
                                text: Binding(
                                    get: { speakerNames[speaker.id] ?? speaker.name },
                                    set: { speakerNames[speaker.id] = $0 }
                                )
                            )
                            .textFieldStyle(.roundedBorder)
                        }
                    }
                }
            }
        }
    }

    private var contentCard: some View {
        Card {
            VStack(alignment: .leading, spacing: 16) {
                HStack {
                    Picker("", selection: $selectedTab) {
                        ForEach(DetailTab.allCases, id: \.self) { tab in
                            Text(tab.rawValue).tag(tab)
                        }
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .frame(width: 220)

                    Spacer()

                    if selectedTab == .transcript {
                        if model.editingTranscript {
                            Button("取消") { model.cancelEditing() }
                            Button("保存逐字稿") {
                                Task { await model.saveTranscript() }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(transcriptorAccent)
                        } else {
                            Button("编辑文字") { model.beginEditing() }
                        }
                    }
                }

                if selectedTab == .transcript && !model.editingTranscript {
                    HStack(spacing: 10) {
                        translationControls

                        Button {
                            showResegmentConfirm = true
                        } label: {
                            if model.isResegmenting {
                                ProgressView()
                                    .controlSize(.small)
                            } else {
                                Label(
                                    "重新分段",
                                    systemImage: "arrow.triangle.2.circlepath"
                                )
                            }
                        }
                        .buttonStyle(.bordered)
                        .disabled(model.isResegmenting || model.isTranslating)

                        Spacer()
                        Text("使用 AI 翻译并校正整份逐字稿，结果会保存在任务中")
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                    }
                }

                Divider()

                switch selectedTab {
                case .transcript:
                    TranscriptView(
                        job: current,
                        player: player,
                        editing: model.editingTranscript,
                        translation: showTranslations && !model.editingTranscript
                            ? currentTranslation?.texts
                            : nil,
                        translationLanguage: translationTarget,
                        draftParagraphs: $model.draftParagraphs,
                        draftSpeakerIds: $model.draftSpeakerIds
                    )
                case .chapters:
                    ChaptersView(job: current)
                        .id(current.id)
                }
            }
        }
    }

    @ViewBuilder
    private var translationControls: some View {
        Menu {
            Section("选择译文或开始翻译") {
                ForEach(translationLanguages, id: \.self) { language in
                    Button {
                        if current.translations?[language] != nil {
                            translationTarget = language
                            showTranslations = true
                        } else {
                            startTranslation(language)
                        }
                    } label: {
                        if language == translationTarget, currentTranslation != nil {
                            Label(language, systemImage: "checkmark")
                        } else {
                            Text(language)
                        }
                    }
                }
            }

            if currentTranslation != nil {
                Divider()
                Button(showTranslations ? "隐藏译文" : "显示译文") {
                    showTranslations.toggle()
                }
                Button("重新翻译为 \(translationTarget)") {
                    startTranslation(translationTarget)
                }
            }
        } label: {
            Label(
                model.isTranslating
                    ? "翻译中…"
                    : (currentTranslation != nil ? "译文：\(translationTarget)" : "翻译"),
                systemImage: "character.bubble"
            )
        }
        .disabled(model.isTranslating || model.isResegmenting)

        if model.isTranslating {
            ProgressView()
                .controlSize(.small)
        }
    }

    private func startResegment() {
        let apiKey = KeychainStore.load(account: KeychainStore.deepSeekAccount)
        let configuredBase = current.settings?.deepseekBaseUrl?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let configuredModel = current.settings?.deepseekModel?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let baseURL = configuredBase.isEmpty ? deepseekBaseURL : configuredBase
        let modelName = configuredModel.isEmpty ? deepseekModel : configuredModel

        Task {
            await model.resegment(
                apiKey: apiKey,
                baseURL: baseURL,
                model: modelName
            )
            translationTarget = translationLanguages[0]
            showTranslations = false
        }
    }

    private func startTranslation(_ language: String) {
        let trimmed = language.trimmingCharacters(in: .whitespacesAndNewlines)
        let target = String(trimmed.prefix(40))
        guard !target.isEmpty else { return }
        let apiKey = KeychainStore.load(account: KeychainStore.deepSeekAccount)
        guard !apiKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            model.errorMessage = "还没有配置 AI API Key。请先在设置中填写。"
            return
        }
        let jobID = current.id
        let configuredBase = current.settings?.deepseekBaseUrl?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let configuredModel = current.settings?.deepseekModel?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let baseURL = configuredBase.isEmpty ? deepseekBaseURL : configuredBase
        let modelName = configuredModel.isEmpty ? deepseekModel : configuredModel

        Task {
            await model.translate(
                targetLanguage: target,
                apiKey: apiKey,
                baseURL: baseURL,
                model: modelName
            )
            guard model.job?.id == jobID,
                  model.job?.translations?[target] != nil else {
                return
            }
            translationTarget = target
            showTranslations = true
        }
    }

    private func syncSpeakerNames() {
        speakerNames = Dictionary(
            uniqueKeysWithValues: current.speakers.map { ($0.id, $0.name) }
        )
    }

    private func export(_ ext: String) {
        let smartSubtitles = ext == "srt" || ext == "vtt"
        guard let destination = model.chooseExportDestination(
            suggestedName: current.title,
            ext: ext,
            translationLanguage: smartSubtitles ? nil : documentExportTranslationLanguage,
            defaultMaxChars: subtitleMaxChars,
            defaultMaxWords: subtitleMaxWords
        ) else {
            return
        }
        let language = destination.translationLanguage
        let includeTranslation = destination.includeTranslation
        let exportingJobID = current.id
        exportReport = nil
        let separateSubtitles = smartSubtitles && includeTranslation
        let apiKey = smartSubtitles
            ? KeychainStore.load(account: KeychainStore.deepSeekAccount)
            : nil
        let progress = smartSubtitles
            ? ExportProgressInfo.subtitles(
                removeFillers: destination.removeFillers,
                includeTranslation: separateSubtitles
            )
            : ExportProgressInfo(message: "正在生成 \(ext.uppercased()) 文件…")
        exportProgress = progress
        let onProgress: @MainActor (SubtitleExportStage) -> Void = { stage in
            guard exportProgress?.id == progress.id,
                  exportConfirmation.pending == nil else { return }
            exportProgress?.advance(to: stage)
        }
        Task {
            defer {
                if exportConfirmation.pending == nil { exportProgress = nil }
            }
            do {
                let prepared: PreparedExport
                if separateSubtitles, let language {
                    let dual = try await model.exportDualSubtitles(
                        format: ext,
                        translationLanguage: language,
                        smartSubtitles: true,
                        removeFillers: destination.removeFillers,
                        maxWords: destination.maxWords,
                        maxChars: destination.maxChars,
                        apiKey: apiKey,
                        onProgress: onProgress
                    )
                    let translationURL = translatedSubtitleURL(
                        for: destination.url,
                        language: dual.language
                    )
                    prepared = PreparedExport(
                        files: [
                            .init(data: Data(dual.original.utf8), url: destination.url),
                            .init(data: Data(dual.translation.utf8), url: translationURL),
                        ],
                        jobID: exportingJobID,
                        subtitleReport: dual.subtitleReport,
                        smartSubtitles: true
                    )
                } else {
                    let file = try await model.exportData(
                        ext,
                        includeTranslation: !smartSubtitles && includeTranslation,
                        translationLanguage: !smartSubtitles && includeTranslation
                            ? language
                            : nil,
                        smartSubtitles: smartSubtitles,
                        removeFillers: destination.removeFillers,
                        maxWords: smartSubtitles ? destination.maxWords : nil,
                        maxChars: smartSubtitles ? destination.maxChars : nil,
                        apiKey: apiKey,
                        onProgress: smartSubtitles ? onProgress : nil
                    )
                    prepared = PreparedExport(
                        files: [.init(data: file.data, url: destination.url)],
                        jobID: exportingJobID,
                        subtitleReport: file.subtitleReport,
                        smartSubtitles: smartSubtitles
                    )
                }
                try exportConfirmation.submit(prepared, save: saveExport)
            } catch {
                model.errorMessage = error.localizedDescription
            }
        }
    }

    private func saveExport(_ export: PreparedExport) throws {
        for file in export.files {
            try model.writeExport(file.data, to: file.url, openFinder: false)
        }
        if let first = export.files.first {
            model.openExportFolder(first.url)
        }
        exportReport = export.subtitleReport
        exportReportJobID = export.jobID
    }

    private func translatedSubtitleURL(
        for url: URL,
        language: String
    ) -> URL {
        let safeLanguage = language
            .replacingOccurrences(of: "/", with: "-")
            .replacingOccurrences(of: ":", with: "-")
        let base = url.deletingPathExtension().lastPathComponent
        let ext = url.pathExtension
        return url.deletingLastPathComponent()
            .appendingPathComponent("\(base).\(safeLanguage).\(ext)")
    }
}
