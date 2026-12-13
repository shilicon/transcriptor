import AVFoundation
import Observation

// A tick updates the transport and only the rows whose highlight changed.
@MainActor @Observable
final class PlaybackLine {
    let words: [PlaybackMap.Word]
    var highlight: NSRange?

    init(words: [PlaybackMap.Word]) {
        self.words = words
    }
}

@MainActor @Observable
final class TranscriptPlayer {
    private struct Cue {
        let row: Int
        let word: PlaybackMap.Word
    }

    @ObservationIgnored private var audio: AVAudioPlayer?
    @ObservationIgnored private var clock: Task<Void, Never>?
    @ObservationIgnored private var cues: [Cue] = []
    @ObservationIgnored private var active: Int?

    private(set) var lines: [PlaybackLine] = []
    private(set) var position = 0.0
    private(set) var duration = 0.0
    private(set) var playing = false
    private(set) var error: String?
    private(set) var currentParagraph: Int?
    var follow = true
    var volume: Float = 1 { didSet { audio?.volume = volume } }
    var rate: Float = 1 { didSet { audio?.rate = rate } }

    static func audioURL(root: URL?, jobID: String) -> URL? {
        guard let root, jobID.wholeMatch(of: #/[A-Za-z0-9_-]{1,64}/#) != nil else { return nil }
        let jobs = root.appendingPathComponent("data/jobs").resolvingSymlinksInPath()
        let file = jobs.appendingPathComponent(jobID).appendingPathComponent("audio.wav")
        guard file.resolvingSymlinksInPath().path == file.path else { return nil }
        return file
    }

    func load(_ url: URL?) {
        close()
        guard let url, let player = try? AVAudioPlayer(contentsOf: url),
              player.duration.isFinite, player.duration > 0 else {
            error = "找不到或无法读取任务音轨，仍可阅读和编辑逐字稿。"
            return
        }
        player.enableRate = true
        player.rate = rate
        player.volume = volume
        audio = player
        duration = player.duration
    }

    func setMap(_ map: PlaybackMap?) {
        active = nil
        currentParagraph = nil
        lines = (map?.rows ?? []).map(PlaybackLine.init)
        cues = lines.enumerated().flatMap { row, line in
            line.words.map { Cue(row: row, word: $0) }
        }.sorted { $0.word.start < $1.word.start }
        if playing || position > 0 { syncHighlight() }
    }

    func close() {
        pause()
        audio = nil
        position = 0
        duration = 0
        error = nil
        setMap(nil)
    }

    func pause() {
        clock?.cancel()
        clock = nil
        audio?.pause()
        playing = false
    }

    func play(from time: Double? = nil) {
        guard let audio else { return }
        if let time { seek(time) }
        if position >= duration { seek(0) }
        if playing { return }
        guard audio.play() else {
            error = "无法开始播放，请检查音频输出设备。"
            return
        }
        error = nil
        playing = true
        syncHighlight()
        clock = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .milliseconds(33))
                guard !Task.isCancelled, let self, let audio = self.audio else { return }
                if !audio.isPlaying {
                    self.pause()
                    self.position = self.duration
                    self.syncHighlight()
                    return
                }
                self.position = audio.currentTime
                self.syncHighlight()
            }
        }
    }

    func seek(_ seconds: Double) {
        guard let audio, seconds.isFinite else { return }
        position = min(duration, max(0, seconds))
        if position == duration { pause() }
        audio.currentTime = position
        syncHighlight()
    }

    private func syncHighlight() {
        var low = 0, high = cues.count
        while low < high {
            let mid = (low + high) / 2
            if cues[mid].word.start <= position { low = mid + 1 }
            else { high = mid }
        }
        let index = low - 1
        let next = index >= 0 && position < duration && position < cues[index].word.end
            ? index : nil
        guard next != active else { return }
        if let active { lines[cues[active].row].highlight = nil }
        active = next
        if let next {
            let cue = cues[next]
            lines[cue.row].highlight = cue.word.range
            if currentParagraph != cue.row { currentParagraph = cue.row }
        }
    }
}
