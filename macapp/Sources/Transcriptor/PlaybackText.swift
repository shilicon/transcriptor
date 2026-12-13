import SwiftUI

/// Keep native text selection, line wrapping and UTF-16 hit testing in one layout.
struct PlaybackText: NSViewRepresentable {
    let text: String
    let line: PlaybackLine
    let play: (Double) -> Void

    func makeNSView(context: Context) -> WordTextView {
        let view = WordTextView(usingTextLayoutManager: false)
        view.isEditable = false
        view.isSelectable = true
        view.drawsBackground = false
        view.textContainerInset = .zero
        view.textContainer?.lineFragmentPadding = 0
        view.textContainer?.widthTracksTextView = true
        view.isHorizontallyResizable = false
        view.isVerticallyResizable = false
        view.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return view
    }

    func updateNSView(_ view: WordTextView, context: Context) {
        view.play = play
        view.words = line.words
        if view.string != text {
            view.mark(nil)
            let style = NSMutableParagraphStyle()
            style.lineSpacing = 4
            view.textStorage?.setAttributedString(NSAttributedString(string: text, attributes: [
                .font: NSFont.preferredFont(forTextStyle: .body),
                .foregroundColor: NSColor.labelColor,
                .paragraphStyle: style,
            ]))
        }
        view.mark(line.highlight)
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: WordTextView, context: Context) -> CGSize? {
        guard let width = proposal.width, width.isFinite, width > 0 else { return nil }
        return CGSize(width: width, height: nsView.measuredHeight(width: width))
    }
}

final class WordTextView: NSTextView {
    var words: [PlaybackMap.Word] = []
    var play: ((Double) -> Void)?
    private var markedWord: NSRange?

    // SwiftUI probes several widths, including widths it never assigns.
    // Measuring in the live container would leave it wrapped at the last probe.
    private lazy var measurement: NSLayoutManager = {
        let layout = NSLayoutManager()
        let container = NSTextContainer()
        container.lineFragmentPadding = 0
        layout.addTextContainer(container)
        textStorage?.addLayoutManager(layout)
        return layout
    }()

    func measuredHeight(width: CGFloat) -> CGFloat {
        let container = measurement.textContainers[0]
        container.containerSize = CGSize(width: width, height: CGFloat.greatestFiniteMagnitude)
        measurement.ensureLayout(for: container)
        return ceil(measurement.usedRect(for: container).height) + 2
    }

    func mark(_ range: NSRange?) {
        guard range != markedWord, let layoutManager else { return }
        if let old = markedWord {
            layoutManager.removeTemporaryAttribute(.foregroundColor, forCharacterRange: old)
        }
        markedWord = nil
        if let range, NSMaxRange(range) <= (string as NSString).length {
            markedWord = range
            layoutManager.addTemporaryAttribute(.foregroundColor, value: NSColor.white, forCharacterRange: range)
        }
        needsDisplay = true
    }

    override func drawBackground(in rect: NSRect) {
        super.drawBackground(in: rect)
        guard let range = markedWord, let layoutManager, let textContainer else { return }
        let glyphs = layoutManager.glyphRange(forCharacterRange: range, actualCharacterRange: nil)
        let origin = textContainerOrigin
        NSColor.systemBlue.setFill()
        layoutManager.enumerateEnclosingRects(forGlyphRange: glyphs,
                                               withinSelectedGlyphRange: NSRange(location: NSNotFound, length: 0),
                                               in: textContainer) { box, _ in
            let frame = box.offsetBy(dx: origin.x, dy: origin.y).insetBy(dx: -1, dy: 0)
            NSBezierPath(roundedRect: frame, xRadius: 4, yRadius: 4).fill()
        }
    }

    func word(at point: NSPoint) -> PlaybackMap.Word? {
        guard let layoutManager, let textContainer, layoutManager.numberOfGlyphs > 0 else { return nil }
        let local = NSPoint(x: point.x - textContainerOrigin.x, y: point.y - textContainerOrigin.y)
        let glyph = layoutManager.glyphIndex(for: local, in: textContainer)
        guard glyph < layoutManager.numberOfGlyphs,
              layoutManager.boundingRect(forGlyphRange: NSRange(location: glyph, length: 1),
                                         in: textContainer).contains(local) else { return nil }
        let offset = layoutManager.characterIndexForGlyph(at: glyph)
        return words.first { NSLocationInRange(offset, $0.range) }
    }

    override func mouseDown(with event: NSEvent) {
        let point = convert(event.locationInWindow, from: nil)
        // NSTextView tracks the drag through mouse-up. A selection must never seek.
        super.mouseDown(with: event)
        guard event.clickCount == 1, selectedRange().length == 0,
              event.modifierFlags.intersection([.shift, .option, .control]).isEmpty,
              let word = word(at: point) else { return }
        play?(word.start)
    }
}
