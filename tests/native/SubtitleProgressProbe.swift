import Foundation

final class ProgressURLProtocol: URLProtocol {
    static let gate = NSLock()
    static var pending: ProgressURLProtocol?
    static var exportID: String?
    static var stage = "preparing"
    static var polls = 0
    static var failNextPoll = false

    static func locked<T>(_ body: () -> T) -> T {
        gate.lock()
        defer { gate.unlock() }
        return body()
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        precondition(request.value(forHTTPHeaderField: "X-Transcriptor-Token") == "synthetic-session")
        if request.url!.path.contains("/subtitle-progress/") {
            precondition(request.value(forHTTPHeaderField: "X-Transcriptor-DeepSeek-Key") == nil)
            let (stage, failed) = Self.locked {
                if let exportID = Self.exportID {
                    precondition(request.url!.lastPathComponent == exportID)
                }
                Self.polls += 1
                let failed = Self.failNextPoll
                Self.failNextPoll = false
                return (Self.stage, failed)
            }
            respond(status: failed ? 503 : 200, data: Data("{\"stage\":\"\(stage)\"}".utf8))
        } else {
            let exportID = request.value(forHTTPHeaderField: "X-Transcriptor-Export-ID")!
            precondition(UUID(uuidString: exportID) != nil)
            precondition(request.value(forHTTPHeaderField: "X-Transcriptor-DeepSeek-Key") == "synthetic")
            Self.locked {
                Self.exportID = exportID
                Self.pending = self
            }
        }
    }

    func finish(status: Int = 200) {
        let body = request.url!.path.hasSuffix("/dual")
            ? "{\"format\":\"srt\",\"language\":\"Chinese\",\"original\":\"Original\",\"translation\":\"译文\"}"
            : "Original"
        respond(status: status, data: Data(body.utf8))
    }

    private func respond(status: Int, data: Data) {
        let response = HTTPURLResponse(url: request.url!, statusCode: status,
                                       httpVersion: "HTTP/1.1", headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

@main
struct SubtitleProgressProbe {
    @MainActor
    static func waitUntil(_ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            precondition(Date() < deadline, "Progress update did not arrive")
            try await Task.sleep(nanoseconds: 5_000_000)
        }
    }

    @MainActor
    static func main() async throws {
        URLProtocol.registerClass(ProgressURLProtocol.self)
        defer { URLProtocol.unregisterClass(ProgressURLProtocol.self) }
        let api = APIClient(token: "synthetic-session")
        for scenario in ["srt", "vtt", "dual-srt", "dual-vtt", "translation-only", "failed", "cancelled"] {
            ProgressURLProtocol.locked {
                ProgressURLProtocol.pending = nil
                ProgressURLProtocol.exportID = nil
                ProgressURLProtocol.stage = "preparing"
                // The export must survive a temporary status request failure.
                ProgressURLProtocol.failNextPoll = true
            }
            var stages: [SubtitleExportStage] = []
            let update: @MainActor (SubtitleExportStage) -> Void = { stages.append($0) }
            let export = Task {
                if scenario.hasPrefix("dual-") {
                    _ = try await api.exportDualSubtitles("test", format: String(scenario.dropFirst(5)),
                        translationLanguage: "Chinese", smartSubtitles: true, removeFillers: true,
                        maxWords: 10, maxChars: 70, apiKey: "synthetic", onProgress: update)
                } else {
                    _ = try await api.export("test", extension: scenario == "vtt" ? "vtt" : "srt",
                        includeTranslation: scenario == "translation-only", translationLanguage: "Chinese",
                        smartSubtitles: scenario != "translation-only", removeFillers: scenario != "translation-only",
                        apiKey: "synthetic", onProgress: update)
                }
            }
            try await waitUntil { ProgressURLProtocol.locked { ProgressURLProtocol.pending != nil } }
            ProgressURLProtocol.locked { ProgressURLProtocol.stage = "aligning_audio" }
            try await waitUntil { stages.contains(.aligningAudio) }
            precondition(SubtitleExportStage.aligningAudio.message == "正在对齐字幕时间…")
            if scenario != "translation-only" {
                ProgressURLProtocol.locked { ProgressURLProtocol.stage = "removing_fillers" }
                try await waitUntil { stages.contains(.removingFillers) }
                ProgressURLProtocol.locked { ProgressURLProtocol.stage = "segmenting" }
                try await waitUntil { stages.contains(.segmenting) }
                precondition(stages.filter { $0 == .removingFillers || $0 == .segmenting } == [.removingFillers, .segmenting])
            }
            ProgressURLProtocol.locked { ProgressURLProtocol.stage = "translating_subtitles" }
            try await waitUntil { stages.contains(.translatingSubtitles) }
            ProgressURLProtocol.locked { ProgressURLProtocol.stage = "reviewing_subtitle_translation" }
            try await waitUntil { stages.contains(.reviewingSubtitleTranslation) }
            precondition(SubtitleExportStage.translatingSubtitles.message == "正在翻译字幕…")
            precondition(SubtitleExportStage.reviewingSubtitleTranslation.message == "正在进行双语对照复审…")
            if scenario == "cancelled" {
                export.cancel()
            } else {
                ProgressURLProtocol.locked { ProgressURLProtocol.pending }!.finish(status: scenario == "failed" ? 500 : 200)
            }
            do {
                try await export.value
                precondition(scenario != "failed" && scenario != "cancelled")
            } catch {
                precondition(scenario == "failed" || scenario == "cancelled")
            }
            let finalPolls = ProgressURLProtocol.locked { ProgressURLProtocol.polls }
            let finalStages = stages
            ProgressURLProtocol.locked { ProgressURLProtocol.stage = "removing_fillers" }
            try await Task.sleep(nanoseconds: 500_000_000)
            precondition(ProgressURLProtocol.locked { ProgressURLProtocol.polls } == finalPolls)
            precondition(stages == finalStages, "A finished export received stale progress")
        }
        print("Subtitle progress: live stages, single/dual formats, errors and cancellation passed")
    }
}
