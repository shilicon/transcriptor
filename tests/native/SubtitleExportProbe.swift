import Foundation

final class SubtitleURLProtocol: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        precondition(request.timeoutInterval == 600)
        precondition(request.value(forHTTPHeaderField: "X-Transcriptor-DeepSeek-Key") == "synthetic")
        let report = ["mode": "partial", "message": "部分使用规则分行。"]
        var headers = [String: String]()
        let data: Data
        if request.url!.path.hasSuffix("/dual") {
            data = try! JSONSerialization.data(withJSONObject: [
                "format": "srt", "language": "Chinese", "original": "Original", "translation": "译文",
                "subtitle_report": report,
            ])
        } else {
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
    static func main() async throws {
        URLProtocol.registerClass(SubtitleURLProtocol.self)
        defer { URLProtocol.unregisterClass(SubtitleURLProtocol.self) }
        let api = APIClient(token: "synthetic-session")
        for ext in ["srt", "vtt"] {
            let file = try await api.export("test", extension: ext, includeTranslation: false,
                                            translationLanguage: nil, smartSubtitles: true,
                                            maxWords: 10, maxChars: 70, apiKey: "synthetic")
            precondition(file.subtitleReport?.mode == "partial")
            precondition(file.subtitleReport?.message == "部分使用规则分行。")
            precondition(String(data: file.data, encoding: .utf8)!.contains("Original"))
        }
        let dual = try await api.exportDualSubtitles("test", format: "srt", translationLanguage: "Chinese",
                                                     smartSubtitles: true, maxWords: 10, maxChars: 70,
                                                     apiKey: "synthetic")
        precondition(dual.subtitleReport?.mode == "partial")
        precondition(dual.subtitleReport?.message == "部分使用规则分行。")
        precondition(dual.original == "Original" && dual.translation == "译文")
        print("Subtitle export metadata: SRT, VTT and dual tracks passed")
    }
}
