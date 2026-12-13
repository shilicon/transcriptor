import AppKit
import Combine
import Foundation
import UniformTypeIdentifiers

struct ExportDestination {
    let url: URL
    let translationLanguage: String?
    let maxChars: Int
    let maxWords: Int
    let removeFillers: Bool

    var includeTranslation: Bool { translationLanguage != nil }
}

@MainActor
final class AppModel: ObservableObject {
    static let shared = AppModel()

    @Published var backendState: BackendManager.State = .idle
    @Published var jobs: [JobSummary] = []
    @Published var selectedJobId: String?
    @Published var job: Job?
    @Published var config: AppConfig?
    @Published var errorMessage: String?
    @Published var isBusy = false
    @Published private(set) var generatingChaptersJobs: Set<String> = []
    @Published private(set) var translatingJobs: Set<String> = []
    @Published private(set) var resegmentingJobs: Set<String> = []

    @Published var editingTranscript = false
    @Published var draftParagraphs: [Paragraph] = [] {
        didSet { draftVersion += 1 }
    }
    @Published var draftSpeakerIds: [String] = [] {
        didSet { draftVersion += 1 }
    }

    var isGeneratingChapters: Bool {
        guard let id = selectedJobId else { return false }
        return generatingChaptersJobs.contains(id)
    }

    var generatingChaptersJobId: String? {
        isGeneratingChapters ? selectedJobId : nil
    }

    var isTranslating: Bool {
        guard let id = selectedJobId else { return false }
        return translatingJobs.contains(id)
    }

    var isResegmenting: Bool {
        guard let id = selectedJobId else { return false }
        return resegmentingJobs.contains(id)
    }

    let backend = BackendManager()
    private var api = APIClient()
    private var pollTask: Task<Void, Never>?
    private var cancellables = Set<AnyCancellable>()
    private var jobsRequestID = 0
    private var jobFetchGeneration = 0
    private var jobUpdateGeneration = 0
    private var mutationGeneration = 0
    private var transcriptSaveGeneration = 0
    private var chapterOperations: [String: UUID] = [:]
    private var draftVersion = 0

    init() {
        backend.$state
            .receive(on: RunLoop.main)
            .sink { [weak self] state in self?.backendState = state }
            .store(in: &cancellables)
    }

    func bootstrap() async {
        await backend.ensureRunning()
        guard backend.state == .ready else { return }
        api.token = backend.sessionToken
        await loadConfig()
        await loadJobs()
    }

    func loadConfig() async {
        do { config = try await api.config() } catch { /* optional */ }
    }

    func loadJobs() async {
        jobsRequestID += 1
        let requestID = jobsRequestID
        do {
            let loaded = try await api.listJobs()
            guard requestID == jobsRequestID else { return }
            jobs = loaded
            if let selected = selectedJobId,
               !jobs.contains(where: { $0.id == selected }) {
                selectedJobId = nil
                job = nil
                editingTranscript = false
                draftParagraphs = []
                draftSpeakerIds = []
                mutationGeneration += 1
                transcriptSaveGeneration += 1
            }
            if selectedJobId == nil, let first = jobs.first(where: { $0.corrupt != true }) {
                selectJob(first.id)
            }
        } catch {
            guard requestID == jobsRequestID else { return }
            errorMessage = error.localizedDescription
        }
    }

    func selectJob(_ id: String?) {
        selectedJobId = id
        pollTask?.cancel()
        pollTask = nil
        jobFetchGeneration += 1
        jobUpdateGeneration += 1
        mutationGeneration += 1
        transcriptSaveGeneration += 1
        draftVersion += 1
        editingTranscript = false
        draftParagraphs = []
        draftSpeakerIds = []
        guard let id else {
            job = nil
            return
        }
        // Do not leave the previous job's detail visible while the new
        // selection is loading: operations based on `job.id` would target A
        // even though the sidebar already points at B.
        job = nil
        Task { await loadJob(id) }
    }

    private func beginMutation() -> Int {
        mutationGeneration += 1
        return mutationGeneration
    }

    private func canApply(_ generation: Int, for jobID: String) -> Bool {
        selectedJobId == jobID && generation == mutationGeneration
    }

    private func refreshIfSuperseded(
        _ mutation: Int,
        update: Int,
        jobID: String
    ) async {
        guard selectedJobId == jobID,
              mutation != mutationGeneration || update != jobUpdateGeneration else {
            return
        }
        await loadJob(jobID)
        await loadJobs()
    }

    private func beginChapterOperation(_ jobID: String) -> UUID {
        let token = UUID()
        chapterOperations[jobID] = token
        generatingChaptersJobs.insert(jobID)
        return token
    }

    private func endChapterOperation(_ jobID: String, token: UUID) {
        guard chapterOperations[jobID] == token else { return }
        chapterOperations.removeValue(forKey: jobID)
        generatingChaptersJobs.remove(jobID)
    }

    func markDraftChanged() {
        draftVersion += 1
    }

    private func adopt(_ updated: Job, for jobID: String) {
        guard selectedJobId == jobID else { return }
        jobUpdateGeneration += 1
        job = updated
    }

    func loadJob(_ id: String) async {
        jobFetchGeneration += 1
        let fetchGeneration = jobFetchGeneration
        let updateGeneration = jobUpdateGeneration
        let mutation = mutationGeneration
        do {
            let loaded = try await api.getJob(id)
            guard selectedJobId == id,
                  fetchGeneration == jobFetchGeneration,
                  updateGeneration == jobUpdateGeneration,
                  mutation == mutationGeneration else { return }
            adopt(loaded, for: id)
            if loaded.statusValue == .queued || loaded.statusValue == .running {
                startPolling(id)
            }
        } catch {
            guard selectedJobId == id,
                  fetchGeneration == jobFetchGeneration,
                  mutation == mutationGeneration else { return }
            errorMessage = error.localizedDescription
            if let apiError = error as? APIError,
               apiError.message.contains("损坏") || apiError.message.contains("不存在") {
                selectedJobId = nil
                job = nil
                editingTranscript = false
                draftParagraphs = []
                draftSpeakerIds = []
            }
        }
    }

    func alignPlayback(for id: String) async {
        let generation = jobFetchGeneration
        // A failed alignment leaves the immediately usable playback map intact.
        // Never adopt an older copy of the transcript or overwrite a draft.
        guard selectedJobId == id, job?.id == id,
              let updated = try? await api.alignPlayback(id),
              !Task.isCancelled, generation == jobFetchGeneration,
              selectedJobId == id, job?.id == id, updated.id == id,
              job?.paragraphs == updated.paragraphs,
              let playback = updated.playback else { return }
        job?.playback = playback
    }

    private func startPolling(_ id: String) {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 1_200_000_000)
                guard let self, !Task.isCancelled else { return }
                let updateGeneration = self.jobUpdateGeneration
                do {
                    let updated = try await self.api.getJob(id)
                    guard self.selectedJobId == id,
                          updateGeneration == self.jobUpdateGeneration else { return }
                    self.adopt(updated, for: id)
                    if updated.statusValue != .queued && updated.statusValue != .running {
                        await self.loadJobs()
                        return
                    }
                } catch {
                    // Keep polling; transient errors are common while the
                    // backend is busy writing job.json.
                }
            }
        }
    }

    func createJob(
        fileURL: URL,
        title: String,
        speakers: String,
        numSpeakers: Int,
        language: String,
        model: String,
        initialPrompt: String,
        aiCorrection: Bool,
        chapters: Bool,
        glossary: Bool,
        deepseekBaseURL: String,
        deepseekModel: String,
        deepseekAPIKey: String
    ) async throws {
        isBusy = true
        defer { isBusy = false }
        let id = try await api.createJob(
            fileURL: fileURL,
            title: title,
            speakers: speakers,
            numSpeakers: numSpeakers,
            language: language,
            model: model,
            initialPrompt: initialPrompt,
            aiCorrection: aiCorrection,
            chapters: chapters,
            glossary: glossary,
            deepseekBaseURL: deepseekBaseURL,
            deepseekModel: deepseekModel,
            deepseekAPIKey: deepseekAPIKey
        )
        await loadJobs()
        selectJob(id)
    }

    func createJobFromURL(
        url: String,
        title: String,
        speakers: String,
        numSpeakers: Int,
        language: String,
        model: String,
        initialPrompt: String,
        aiCorrection: Bool,
        chapters: Bool,
        glossary: Bool,
        deepseekBaseURL: String,
        deepseekModel: String,
        deepseekAPIKey: String
    ) async throws {
        isBusy = true
        defer { isBusy = false }
        let id = try await api.createJobFromURL(
            url: url,
            title: title,
            speakers: speakers,
            numSpeakers: numSpeakers,
            language: language,
            model: model,
            initialPrompt: initialPrompt,
            aiCorrection: aiCorrection,
            chapters: chapters,
            glossary: glossary,
            deepseekBaseURL: deepseekBaseURL,
            deepseekModel: deepseekModel,
            deepseekAPIKey: deepseekAPIKey
        )
        await loadJobs()
        selectJob(id)
    }

    func refreshCurrentJob() async {
        guard let id = job?.id else { return }
        await loadJob(id)
    }

    func saveSpeakers(_ names: [String: String]) async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        do {
            let updated = try await api.updateSpeakers(id, names: names)
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func beginEditing() {
        guard let job, selectedJobId == job.id else { return }
        draftParagraphs = job.paragraphs
        draftSpeakerIds = job.paragraphs.map(\.speakerId)
        editingTranscript = true
        markDraftChanged()
    }

    func cancelEditing() {
        editingTranscript = false
        draftParagraphs = []
        draftSpeakerIds = []
        markDraftChanged()
    }

    func saveTranscript() async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        transcriptSaveGeneration += 1
        let saveGeneration = transcriptSaveGeneration
        let draftVersionAtStart = draftVersion
        let texts = draftParagraphs.map(\.text)
        let speakerIds = draftSpeakerIds
        do {
            let updated = try await api.updateParagraphs(id, texts: texts, speakerIds: speakerIds)
            guard selectedJobId == id,
                  mutation == mutationGeneration,
                  updateGeneration == jobUpdateGeneration,
                  saveGeneration == transcriptSaveGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
            if draftVersion == draftVersionAtStart {
                editingTranscript = false
                draftParagraphs = []
                draftSpeakerIds = []
            }
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func saveChapters(_ chapters: [Chapter]) async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        do {
            let updated = try await api.updateChapters(id, chapters: chapters)
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func basicChapters() async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        let chapterOperation = beginChapterOperation(id)
        defer { endChapterOperation(id, token: chapterOperation) }
        do {
            let updated = try await api.basicChapters(id)
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func autoChapters(
        endpoint: String,
        model: String,
        titleLanguage: String,
        apiKey: String = "",
        instructions: String = ""
    ) async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        let chapterOperation = beginChapterOperation(id)
        defer { endChapterOperation(id, token: chapterOperation) }
        do {
            let updated = try await api.autoChapters(
                id,
                endpoint: endpoint,
                model: model,
                titleLanguage: titleLanguage,
                apiKey: apiKey,
                instructions: instructions
            )
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func deleteCurrentJob() async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        do {
            try await api.deleteJob(id)
            guard selectedJobId == id, mutation == mutationGeneration else {
                await loadJobs()
                return
            }
            selectedJobId = nil
            job = nil
            editingTranscript = false
            draftParagraphs = []
            draftSpeakerIds = []
            jobUpdateGeneration += 1
            jobFetchGeneration += 1
            mutationGeneration += 1
            chapterOperations.removeValue(forKey: id)
            generatingChaptersJobs.remove(id)
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func resegment(
        apiKey: String,
        baseURL: String,
        model: String
    ) async {
        guard let id = job?.id, selectedJobId == id,
              !resegmentingJobs.contains(id) else {
            return
        }
        resegmentingJobs.insert(id)
        defer { resegmentingJobs.remove(id) }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        do {
            let updated = try await api.resegment(
                id,
                apiKey: apiKey,
                baseURL: baseURL,
                model: model
            )
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
        } catch {
            if selectedJobId == id {
                errorMessage = error.localizedDescription
            }
        }
    }

    func translate(
        targetLanguage: String,
        apiKey: String,
        baseURL: String,
        model: String
    ) async {
        guard let id = job?.id, selectedJobId == id,
              !translatingJobs.contains(id) else {
            return
        }
        translatingJobs.insert(id)
        defer { translatingJobs.remove(id) }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        do {
            let updated = try await api.translate(
                id,
                targetLanguage: targetLanguage,
                apiKey: apiKey,
                baseURL: baseURL,
                model: model
            )
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
        } catch {
            if selectedJobId == id {
                errorMessage = error.localizedDescription
            }
        }
    }

    func undoCorrection() async {
        guard let id = job?.id, selectedJobId == id else { return }
        let mutation = beginMutation()
        let updateGeneration = jobUpdateGeneration
        do {
            let updated = try await api.undoCorrection(id)
            guard canApply(mutation, for: id),
                  updateGeneration == jobUpdateGeneration else {
                await refreshIfSuperseded(
                    mutation,
                    update: updateGeneration,
                    jobID: id
                )
                return
            }
            adopt(updated, for: id)
            await loadJobs()
        } catch {
            if selectedJobId == id { errorMessage = error.localizedDescription }
        }
    }

    func exportData(
        _ ext: String,
        includeTranslation: Bool,
        translationLanguage: String?,
        smartSubtitles: Bool = false,
        removeFillers: Bool = false,
        maxWords: Int? = nil,
        maxChars: Int? = nil,
        apiKey: String? = nil,
        onProgress: (@MainActor (SubtitleExportStage) -> Void)? = nil
    ) async throws -> ExportFile {
        guard let id = job?.id, selectedJobId == id else {
            throw APIError(message: "没有选中的任务。")
        }
        return try await api.export(
            id,
            extension: ext,
            includeTranslation: includeTranslation,
            translationLanguage: translationLanguage,
            smartSubtitles: smartSubtitles,
            removeFillers: removeFillers,
            maxWords: maxWords,
            maxChars: maxChars,
            apiKey: apiKey,
            onProgress: onProgress
        )
    }

    func exportDualSubtitles(
        format: String,
        translationLanguage: String,
        smartSubtitles: Bool,
        removeFillers: Bool = false,
        maxWords: Int,
        maxChars: Int,
        apiKey: String?,
        onProgress: (@MainActor (SubtitleExportStage) -> Void)? = nil
    ) async throws -> DualSubtitleExport {
        guard let id = job?.id, selectedJobId == id else {
            throw APIError(message: "没有选中的任务。")
        }
        return try await api.exportDualSubtitles(
            id,
            format: format,
            translationLanguage: translationLanguage,
            smartSubtitles: smartSubtitles,
            removeFillers: removeFillers,
            maxWords: maxWords,
            maxChars: maxChars,
            apiKey: apiKey,
            onProgress: onProgress
        )
    }

    func chooseExportDestination(
        suggestedName: String,
        ext: String,
        translationLanguage: String?,
        defaultMaxChars: Int,
        defaultMaxWords: Int
    ) -> ExportDestination? {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "\(suggestedName).\(ext)"
        panel.canCreateDirectories = true
        panel.isExtensionHidden = false
        // Keep AppKit's standard panel size.  Forcing a narrower content
        // size clips the Save button and makes the dialog look broken.
        panel.styleMask.insert(.resizable)
        if ext == "md" {
            panel.allowedContentTypes = [.plainText]
        } else if ext == "docx" {
            if let type = UTType(filenameExtension: "docx") {
                panel.allowedContentTypes = [type]
            }
        } else if ext == "srt" || ext == "vtt" {
            if let type = UTType(filenameExtension: ext) {
                panel.allowedContentTypes = [type]
            } else {
                panel.allowedContentTypes = [.plainText]
            }
        }

        var translationCheckbox: NSButton?
        var subtitleLanguagePicker: NSPopUpButton?
        var charsField: NSTextField?
        var wordsField: NSTextField?
        var fillersCheckbox: NSButton?
        let isSubtitle = ext == "srt" || ext == "vtt"
        let includeTranslationKey = isSubtitle
            ? "export.includeSubtitleTranslation"
            : "export.includeTranslation"

        if isSubtitle {
            let container = NSView(
                frame: NSRect(
                    x: 0,
                    y: 0,
                    width: 420,
                    height: 138
                )
            )
            let charsLabel = NSTextField(labelWithString: "每行最多字符")
            charsLabel.frame = NSRect(x: 12, y: 18, width: 96, height: 20)
            charsLabel.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
            charsLabel.textColor = .secondaryLabelColor
            let chars = NSTextField(frame: NSRect(x: 110, y: 14, width: 56, height: 24))
            chars.stringValue = String(defaultMaxChars)
            chars.alignment = .right
            chars.toolTip = "包含空格，默认 70"
            let wordsLabel = NSTextField(labelWithString: "目标单词数")
            wordsLabel.frame = NSRect(x: 184, y: 18, width: 96, height: 20)
            wordsLabel.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
            wordsLabel.textColor = .secondaryLabelColor
            let words = NSTextField(frame: NSRect(x: 282, y: 14, width: 48, height: 24))
            words.stringValue = String(defaultMaxWords)
            words.alignment = .right
            words.toolTip = "默认目标 10 个英文单词，可在字符上限内适当超出"
            container.addSubview(charsLabel)
            container.addSubview(chars)
            container.addSubview(wordsLabel)
            container.addSubview(words)
            charsField = chars
            wordsField = words
            let fillers = NSButton(checkboxWithTitle: "AI 去水词（英文原文）", target: nil, action: nil)
            fillers.frame = NSRect(x: 12, y: 76, width: 396, height: 22)
            fillers.state = UserDefaults.standard.bool(forKey: "subtitle.removeFillers") ? .on : .off
            fillers.toolTip = "按上下文去掉 you know、um 等无意义口头填充语，保留有实际含义的表达"
            let fillerNote = NSTextField(labelWithString: "清理英文字幕，字幕译文随之生成；逐字稿保持原样。")
            fillerNote.frame = NSRect(x: 32, y: 50, width: 376, height: 20)
            fillerNote.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
            fillerNote.textColor = .secondaryLabelColor
            container.addSubview(fillers)
            container.addSubview(fillerNote)
            fillersCheckbox = fillers
            let translationLabel = NSTextField(labelWithString: "字幕翻译")
            translationLabel.frame = NSRect(x: 12, y: 110, width: 96, height: 20)
            translationLabel.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
            translationLabel.textColor = .secondaryLabelColor
            let languages = NSPopUpButton(
                frame: NSRect(x: 110, y: 104, width: 160, height: 28),
                pullsDown: false
            )
            languages.addItem(withTitle: "不翻译")
            for language in ["简体中文", "English"] {
                languages.addItem(withTitle: language)
                languages.lastItem?.representedObject = language
            }
            let defaults = UserDefaults.standard
            if defaults.bool(forKey: includeTranslationKey) {
                let savedLanguage = defaults.string(forKey: "subtitle.translationLanguage") ?? "简体中文"
                if let item = languages.itemArray.first(where: { $0.representedObject as? String == savedLanguage }) {
                    languages.select(item)
                }
            }
            languages.toolTip = "选择语言后，同时保存原文和译文字幕，无需先翻译全文"
            container.addSubview(translationLabel)
            container.addSubview(languages)
            subtitleLanguagePicker = languages
            panel.accessoryView = container
        } else if let translationLanguage, !translationLanguage.isEmpty {
            let container = NSView(
                frame: NSRect(x: 0, y: 0, width: 360, height: 44)
            )
            panel.accessoryView = container
        }

        if !isSubtitle, let translationLanguage, !translationLanguage.isEmpty {
            let container = panel.accessoryView ?? NSView(
                frame: NSRect(x: 0, y: 0, width: 360, height: 44)
            )
            let checkbox = NSButton(
                checkboxWithTitle: "包含译文（\(translationLanguage)）",
                target: nil,
                action: nil
            )
            checkbox.frame = NSRect(
                x: 12,
                y: 10,
                width: 336,
                height: 22
            )
            checkbox.toolTip = "取消勾选则只导出原文"
            let defaults = UserDefaults.standard
            let include = defaults.object(
                forKey: includeTranslationKey
            ) as? Bool ?? true
            checkbox.state = include ? .on : .off
            container.addSubview(checkbox)
            panel.accessoryView = container
            translationCheckbox = checkbox
        }

        guard panel.runModal() == .OK, let url = panel.url else {
            return nil
        }
        let selectedLanguage: String?
        if let subtitleLanguagePicker {
            selectedLanguage = subtitleLanguagePicker.selectedItem?.representedObject as? String
            if let selectedLanguage {
                UserDefaults.standard.set(selectedLanguage, forKey: "subtitle.translationLanguage")
            }
        } else {
            selectedLanguage = translationCheckbox?.state == .on ? translationLanguage : nil
        }
        if translationCheckbox != nil || subtitleLanguagePicker != nil {
            UserDefaults.standard.set(
                selectedLanguage != nil,
                forKey: includeTranslationKey
            )
        }
        let maxChars = boundedInteger(
            charsField?.stringValue,
            fallback: defaultMaxChars,
            range: 50...200
        )
        let maxWords = boundedInteger(
            wordsField?.stringValue,
            fallback: defaultMaxWords,
            range: 4...20
        )
        if isSubtitle {
            UserDefaults.standard.set(maxChars, forKey: "subtitle.maxChars")
            UserDefaults.standard.set(maxWords, forKey: "subtitle.maxWords")
            UserDefaults.standard.set(fillersCheckbox?.state == .on, forKey: "subtitle.removeFillers")
        }
        return ExportDestination(
            url: url,
            translationLanguage: selectedLanguage,
            maxChars: maxChars,
            maxWords: maxWords,
            removeFillers: fillersCheckbox?.state == .on
        )
    }

    private func boundedInteger(
        _ text: String?,
        fallback: Int,
        range: ClosedRange<Int>
    ) -> Int {
        guard let text, let value = Int(text.trimmingCharacters(in: .whitespaces)) else {
            return fallback
        }
        return min(max(value, range.lowerBound), range.upperBound)
    }

    func writeExport(
        _ data: Data,
        to url: URL,
        openFinder: Bool = true
    ) throws {
        try data.write(to: url, options: .atomic)
        if openFinder {
            openExportFolder(url)
        }
    }

    func openExportFolder(_ url: URL) {
        // Open Finder at the exported file after every format so the
        // destination is immediately visible.
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }
}
