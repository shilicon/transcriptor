import Foundation

final class SubtitleURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        precondition(request.timeoutInterval == 600)
        precondition(request.value(forHTTPHeaderField: "X-Transcriptor-DeepSeek-Key") == "synthetic")
        let query = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!.queryItems!
        let expectedCleanup = request.url!.path.contains("/clean/") ? "true" : "false"
        precondition(query.first { $0.name == "remove_fillers" }?.value == expectedCleanup)
        precondition(!request.url!.absoluteString.contains("synthetic"))
        let report = ["mode": "partial", "message": "部分使用规则分行。"]
        var headers = [String: String]()
        let data: Data
        if request.url!.path.hasSuffix("/dual") {
            let language = query.first { $0.name == "translation_language" }!.value!
            precondition(["简体中文", "English"].contains(language))
            data = try! JSONSerialization.data(withJSONObject: [
                "format": "srt", "language": language, "original": "Original", "translation": "译文",
                "subtitle_report": report,
            ])
        } else {
            precondition(query.first { $0.name == "include_translation" }?.value == "false")
            precondition(query.allSatisfy { $0.name != "translation_language" })
            headers["X-Transcriptor-Subtitle-Report"] = "{\"mode\":\"partial\",\"message\":\"\\u90e8\\u5206\\u4f7f\\u7528\\u89c4\\u5219\\u5206\\u884c\\u3002\"}"
            data = Data("1\n00:00:00,000 --> 00:00:01,000\nOriginal\n".utf8)
        }
        let response = HTTPURLResponse(url: request.url!, statusCode: 200,
                                       httpVersion: "HTTP/1.1", headerFields: headers)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main
struct SubtitleExportProbe {
    @MainActor
    static func main() async throws {
        URLProtocol.registerClass(SubtitleURLProtocol.self)
        defer { URLProtocol.unregisterClass(SubtitleURLProtocol.self) }
        let api = APIClient(token: "synthetic-session")
        for removeFillers in [false, true] {
          let jobID = removeFillers ? "clean" : "test"
          for ext in ["srt", "vtt"] {
            let file = try await api.export(jobID, extension: ext, includeTranslation: false,
                                            translationLanguage: nil, smartSubtitles: !removeFillers, removeFillers: removeFillers,
                                            maxWords: 10, maxChars: 70, apiKey: "synthetic")
            precondition(file.subtitleReport?.mode == "partial")
            precondition(file.subtitleReport?.message == "部分使用规则分行。")
            precondition(String(data: file.data, encoding: .utf8)!.contains("Original"))
            try checkConfirmation(report: file.subtitleReport, ext: ext, tracks: 1)
          }
          for ext in ["srt", "vtt"] {
           for language in ["简体中文", "English"] {
            let dual = try await api.exportDualSubtitles(jobID, format: ext, translationLanguage: language,
                                                     smartSubtitles: !removeFillers, removeFillers: removeFillers, maxWords: 10, maxChars: 70,
                                                     apiKey: "synthetic")
            precondition(dual.subtitleReport?.mode == "partial")
            precondition(dual.subtitleReport?.message == "部分使用规则分行。")
            precondition(dual.original == "Original" && dual.translation == "译文")
            precondition(dual.language == language)
            try checkConfirmation(report: dual.subtitleReport, ext: ext, tracks: 2)
           }
          }
        }
        let reports: [SubtitleExportReport?] = [
            .init(mode: "fallback", message: "未配置 AI API Key。"),
            .init(mode: "partial", message: "AI 分行已完成，部分语义复审未完成。"),
            .init(mode: "partial", message: "AI 去水词未完成，受影响批次保留原文。"),
            .init(mode: "partial", message: "字幕时间对齐未完成，部分字幕仍使用估算时间。"),
            .init(mode: "unrecognized", message: "未知处理结果。"),
            nil,
        ]
        for report in reports {
            for ext in ["srt", "vtt"] {
                for tracks in [1, 2] {
                    try checkConfirmation(report: report, ext: ext, tracks: tracks)
                }
            }
        }
        // Successful AI, intentional skipping and document exports save normally.
        for report: SubtitleExportReport? in [
            .init(mode: "ai", message: "AI 语义分行与复审已完成。"),
            .init(mode: "skipped", message: "当前文本无需英文 AI 分行。"),
            nil,
        ] {
            let confirmation = ExportConfirmation()
            let prepared = PreparedExport(files: [], jobID: "test", subtitleReport: report,
                                          smartSubtitles: report != nil)
            var saved = false
            confirmation.submit(prepared) { _ in saved = true }
            precondition(saved && confirmation.pending == nil)
        }
        print("Subtitle exports: metadata, failure confirmation, cancel and continue passed")
    }

    @MainActor
    static func checkConfirmation(report: SubtitleExportReport?, ext: String, tracks: Int) throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("subtitle-confirmation-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let files = (0..<tracks).map {
            PreparedExport.File(data: Data("new subtitle \($0)".utf8),
                                url: directory.appendingPathComponent("track-\($0).\(ext)"))
        }
        let prepared = PreparedExport(files: files, jobID: "test", subtitleReport: report,
                                      smartSubtitles: true)
        let confirmation = ExportConfirmation()
        var saveCalls = 0
        let save: (PreparedExport) throws -> Void = { export in
            saveCalls += 1
            for file in export.files {
                try file.data.write(to: file.url, options: .atomic)
            }
        }

        // Nothing is written before the user answers; cancel also prevents
        // a later confirmation callback from saving the abandoned result.
        try confirmation.submit(prepared, save: save)
        precondition(confirmation.pending?.jobID == "test")
        precondition(confirmation.pending?.subtitleReport?.message ==
                     (report?.message ?? SubtitleExportReport.unavailable.message))
        precondition(saveCalls == 0)
        confirmation.cancel()
        try confirmation.confirm(save: save)
        precondition(confirmation.pending == nil && saveCalls == 0)
        precondition(files.allSatisfy { !FileManager.default.fileExists(atPath: $0.url.path) })

        // Cancelling an overwrite leaves every original file intact.
        let existing = Data("existing subtitle".utf8)
        for file in files { try existing.write(to: file.url) }
        try confirmation.submit(prepared, save: save)
        confirmation.cancel()
        for file in files {
            let data = try Data(contentsOf: file.url)
            precondition(data == existing)
        }
        precondition(saveCalls == 0)

        // Explicit continuation saves all tracks once.
        try confirmation.submit(prepared, save: save)
        precondition(saveCalls == 0)
        try confirmation.confirm(save: save)
        try confirmation.confirm(save: save)
        precondition(confirmation.pending == nil && saveCalls == 1)
        for file in files {
            let data = try Data(contentsOf: file.url)
            precondition(data == file.data)
        }
    }
}
