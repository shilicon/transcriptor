import Combine
import Foundation

struct PreparedExport {
    struct File {
        let data: Data
        let url: URL
    }

    let files: [File]
    let jobID: String
    let subtitleReport: SubtitleExportReport?

    init(files: [File], jobID: String, subtitleReport: SubtitleExportReport?,
         smartSubtitles: Bool) {
        self.files = files
        self.jobID = jobID
        self.subtitleReport = smartSubtitles
            ? (subtitleReport ?? .unavailable)
            : subtitleReport
    }
}

/// Hold all output files until the user accepts an incomplete AI result.
@MainActor
final class ExportConfirmation: ObservableObject {
    @Published private(set) var pending: PreparedExport?

    func submit(_ export: PreparedExport,
                save: (PreparedExport) throws -> Void) rethrows {
        if export.subtitleReport?.requiresConfirmation == true {
            pending = export
        } else {
            try save(export)
        }
    }

    func confirm(save: (PreparedExport) throws -> Void) rethrows {
        guard let export = pending else { return }
        pending = nil
        try save(export)
    }

    func cancel() {
        pending = nil
    }
}
