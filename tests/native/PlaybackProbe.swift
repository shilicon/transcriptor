import SwiftUI

@main
struct PlaybackProbe {
    @MainActor static func main() throws {
        _ = NSApplication.shared
        let url = URL(fileURLWithPath: CommandLine.arguments[1])
        let player = TranscriptPlayer()
        precondition(TranscriptPlayer.audioURL(root: url, jobID: "../x") == nil)
        player.load(nil)
        precondition(player.error != nil && player.duration == 0)
        player.load(url)
        precondition(player.duration == 4 && player.error == nil)
        let words = [
            PlaybackMap.Word(offset: 0, length: 3, start: 0, end: 0.75),
            PlaybackMap.Word(offset: 4, length: 4, start: 1, end: 2)
        ]
        player.setMap(.init(rows: [words, [.init(offset: 0, length: 1, start: 2, end: 3)]],
                            estimated: false))
        precondition(player.currentParagraph == nil)
        player.seek(0.3)
        precondition(player.lines[0].highlight == words[0].range)
        player.seek(0.9)
        precondition(player.lines[0].highlight == nil)
        player.seek(1)
        precondition(player.lines[0].highlight == words[1].range)
        player.seek(2)
        precondition(player.currentParagraph == 1 && player.lines[0].highlight == nil)
        player.seek(20)
        precondition(player.position == 4 && player.lines[1].highlight == nil)
        player.seek(-10)
        precondition(player.position == 0 && player.lines[0].highlight == words[0].range)

        let text = WordTextView(usingTextLayoutManager: false)
        text.frame = NSRect(x: 0, y: 0, width: 300, height: 60)
        text.string = "One word"
        text.words = words
        text.isEditable = false
        let layout = text.layoutManager!
        let container = text.textContainer!
        layout.ensureLayout(for: container)
        let originalWidth = container.containerSize.width
        let wideHeight = text.measuredHeight(width: 300)
        precondition(text.measuredHeight(width: 32) > wideHeight)
        precondition(container.containerSize.width == originalWidth)
        let box = layout.boundingRect(forGlyphRange: words[1].range, in: container)
        let center = NSPoint(x: box.midX + text.textContainerOrigin.x, y: box.midY + text.textContainerOrigin.y)
        precondition(text.word(at: center) == words[1])
        precondition(text.word(at: NSPoint(x: 270, y: center.y)) == nil)
        text.mark(words[1].range)
        precondition(layout.temporaryAttribute(.foregroundColor, atCharacterIndex: 4, effectiveRange: nil) != nil)
        text.mark(nil)
        precondition(layout.temporaryAttribute(.foregroundColor, atCharacterIndex: 4, effectiveRange: nil) == nil)

        player.volume = 0
        player.rate = 1.5
        player.play(from: 1)
        if player.playing {
            RunLoop.main.run(until: Date().addingTimeInterval(0.35))
            precondition(player.position > 1 && player.position < 2)
            player.pause()
            precondition(!player.playing && player.lines[0].highlight == words[1].range)
            player.play(from: 3.9)
            RunLoop.main.run(until: Date().addingTimeInterval(0.35))
            precondition(!player.playing && player.position == 4)
            player.play()
            precondition(player.position == 0)
            print("silent playback clock: PASS")
        } else {
            precondition(player.error != nil)
            print("silent playback clock: no audio device")
        }
        player.close()
        precondition(!player.playing && player.duration == 0 && player.lines.isEmpty)
        print("playback probes: PASS")
    }
}
