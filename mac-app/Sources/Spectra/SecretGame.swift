import SwiftUI
import AppKit

/// A hidden little game. Up Up Down Down Left Right Left Right B A opens it from the main window.
extension Store {
    func installSecretKeys() {
        guard keyMonitor == nil else { return }
        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            let code = event.keyCode
            Task { @MainActor in self?.secretKey(code) }
            return event
        }
    }

    private static let konami: [UInt16] = [126, 126, 125, 125, 123, 124, 123, 124, 11, 0]   // ↑↑↓↓←→←→ B A

    @MainActor
    func secretKey(_ code: UInt16) {
        if showSecret { return }
        if NSApp.keyWindow?.firstResponder is NSTextView { konamiKeys.removeAll(); return }   // typing never counts
        konamiKeys.append(code)
        if konamiKeys.count > Self.konami.count { konamiKeys.removeFirst(konamiKeys.count - Self.konami.count) }
        if konamiKeys == Self.konami {
            konamiKeys.removeAll()
            showSecret = true
        }
    }
}

/// Ghost Catch: catch gems, dodge red glitch blocks. Coordinates are 0...1 across and down the field.
final class GhostCatch: ObservableObject {
    struct Item { var x: Double; var y: Double; var bad: Bool }

    static let playerY = 0.9, playerSpeed = 0.95, playerHalf = 0.07
    static let hitBand = 0.84...0.97

    @Published var tick = 0                    // bumped every frame so the canvas redraws
    var x = 0.5, time = 0.0, flash = 0.0, spawnIn = 0.6
    var score = 0, lives = 3, over = false
    var items: [Item] = []
    var left = false, right = false

    func reset() {
        x = 0.5; score = 0; lives = 3; time = 0; items = []; spawnIn = 0.6; over = false; flash = 0
        left = false; right = false
    }

    private var speed: Double { min(0.95, 0.34 + 0.015 * Double(score)) }
    private var interval: Double { max(0.26, 0.75 - 0.012 * Double(score)) }

    func update(_ rawDt: Double) {
        defer { tick &+= 1 }
        if over { return }
        let dt = min(rawDt, 0.05)
        time += dt
        flash = max(0, flash - dt)
        x += Double((right ? 1 : 0) - (left ? 1 : 0)) * Self.playerSpeed * dt
        x = min(1 - Self.playerHalf, max(Self.playerHalf, x))
        spawnIn -= dt
        if spawnIn <= 0 {
            spawnIn = interval
            let bad = Double.random(in: 0..<1) < min(0.45, 0.25 + 0.006 * Double(score))
            items.append(Item(x: Double.random(in: 0.06...0.94), y: -0.03, bad: bad))
        }
        var keep: [Item] = []
        for var it in items {
            it.y += speed * dt
            if Self.hitBand.contains(it.y) && abs(it.x - x) < Self.playerHalf + 0.03 {
                if it.bad {
                    lives -= 1
                    flash = 0.35
                    if lives <= 0 { over = true }
                } else {
                    score += 1
                }
                continue
            }
            if it.y < 1.05 { keep.append(it) }
        }
        items = keep
    }
}

struct SecretGameSheet: View {
    @EnvironmentObject var store: Store
    @StateObject private var game = GhostCatch()
    @State private var best = UserDefaults.standard.integer(forKey: "spectra.secretBest")
    @State private var monitors: [Any] = []
    @State private var last = Date()
    private let timer = Timer.publish(every: 1.0 / 60.0, on: .main, in: .common).autoconnect()

    var body: some View {
        ZStack {
            let _ = game.tick                                           // redraw every frame
            Canvas { ctx, size in draw(&ctx, size) }
        }
        .frame(width: 440, height: 620)
        .background(Color(red: 0.06, green: 0.06, blue: 0.10))
        .onReceive(timer) { now in
            let wasOver = game.over
            game.update(now.timeIntervalSince(last))
            last = now
            if game.over && !wasOver && game.score > best {
                best = game.score
                UserDefaults.standard.set(best, forKey: "spectra.secretBest")
            }
        }
        .onAppear { last = Date(); attachKeys() }
        .onDisappear { monitors.forEach { NSEvent.removeMonitor($0) }; monitors = [] }
    }

    private func attachKeys() {
        guard monitors.isEmpty else { return }
        let handler: (NSEvent, Bool) -> NSEvent? = { e, down in
            switch e.keyCode {
            case 123, 0: game.left = down
            case 124, 2: game.right = down
            case 49: if down && game.over { game.reset(); last = Date() }
            case 53: if down { store.showSecret = false }
            default: return e
            }
            return nil
        }
        if let m = NSEvent.addLocalMonitorForEvents(matching: .keyDown, handler: { handler($0, true) }) { monitors.append(m) }
        if let m = NSEvent.addLocalMonitorForEvents(matching: .keyUp, handler: { handler($0, false) }) { monitors.append(m) }
    }

    private func draw(_ ctx: inout GraphicsContext, _ size: CGSize) {
        let W = size.width, H = size.height
        if game.flash > 0 {
            ctx.fill(Path(CGRect(origin: .zero, size: size)), with: .color(Color(red: 0.23, green: 0.06, blue: 0.13)))
        }
        for i in 0..<40 {                                              // slow drifting stars
            let sx = Double(i * 97 % 100) / 100 * W
            let sy = (Double(i * 53 % 100) / 100 * H + game.time * Double(6 + i % 5) * 4).truncatingRemainder(dividingBy: H)
            ctx.fill(Path(CGRect(x: sx, y: sy, width: 2, height: 2)), with: .color(.white.opacity(0.18)))
        }
        for it in game.items {
            let x = it.x * W, y = it.y * H
            if it.bad {
                let r = CGRect(x: x - 13, y: y - 13, width: 26, height: 26)
                ctx.fill(Path(r), with: .color(Color(red: 0.95, green: 0.35, blue: 0.40)))
                ctx.stroke(Path(r), with: .color(Color(red: 0.48, green: 0.12, blue: 0.17)), lineWidth: 2)
                var x1 = Path(); x1.move(to: CGPoint(x: x - 7, y: y - 7)); x1.addLine(to: CGPoint(x: x + 7, y: y + 7))
                x1.move(to: CGPoint(x: x - 7, y: y + 7)); x1.addLine(to: CGPoint(x: x + 7, y: y - 7))
                ctx.stroke(x1, with: .color(Color(red: 0.48, green: 0.12, blue: 0.17)), lineWidth: 2)
            } else {
                var d = Path()
                d.move(to: CGPoint(x: x, y: y - 14)); d.addLine(to: CGPoint(x: x + 11, y: y))
                d.addLine(to: CGPoint(x: x, y: y + 14)); d.addLine(to: CGPoint(x: x - 11, y: y)); d.closeSubpath()
                ctx.fill(d, with: .color(T.accent2))
                ctx.stroke(d, with: .color(T.accent), lineWidth: 2)
            }
        }
        // ghost
        let px = game.x * W, py = GhostCatch.playerY * H
        let white = Color(red: 0.95, green: 0.94, blue: 0.98)
        ctx.fill(Path(ellipseIn: CGRect(x: px - 22, y: py - 24, width: 44, height: 36)), with: .color(white))
        var body = Path()
        body.move(to: CGPoint(x: px - 22, y: py - 4)); body.addLine(to: CGPoint(x: px + 22, y: py - 4))
        body.addLine(to: CGPoint(x: px + 22, y: py + 22)); body.addLine(to: CGPoint(x: px + 11, y: py + 12))
        body.addLine(to: CGPoint(x: px, y: py + 22)); body.addLine(to: CGPoint(x: px - 11, y: py + 12))
        body.addLine(to: CGPoint(x: px - 22, y: py + 22)); body.closeSubpath()
        ctx.fill(body, with: .color(white))
        let eye = Color(red: 0.06, green: 0.06, blue: 0.10)
        ctx.fill(Path(ellipseIn: CGRect(x: px - 11, y: py - 12, width: 8, height: 10)), with: .color(eye))
        ctx.fill(Path(ellipseIn: CGRect(x: px + 3, y: py - 12, width: 8, height: 10)), with: .color(eye))
        // HUD
        ctx.draw(Text("GEMS \(game.score)").font(.system(size: 15, weight: .bold)).foregroundColor(.white),
                 at: CGPoint(x: 16, y: 14), anchor: .topLeading)
        ctx.draw(Text("BEST \(best)").font(.system(size: 12)).foregroundColor(.gray),
                 at: CGPoint(x: W - 16, y: 14), anchor: .topTrailing)
        ctx.draw(Text(String(repeating: "♥ ", count: max(game.lives, 0))).font(.system(size: 14)).foregroundColor(Color(red: 0.95, green: 0.35, blue: 0.40)),
                 at: CGPoint(x: W - 16, y: 38), anchor: .topTrailing)
        if game.time < 4 && !game.over {
            ctx.draw(Text("← → or A D to move · Esc to close").font(.system(size: 12)).foregroundColor(.gray),
                     at: CGPoint(x: W / 2, y: H * 0.45), anchor: .center)
        }
        if game.over {
            ctx.fill(Path(CGRect(origin: .zero, size: size)), with: .color(.black.opacity(0.55)))
            ctx.draw(Text("GAME OVER").font(.system(size: 28, weight: .bold)).foregroundColor(.white),
                     at: CGPoint(x: W / 2, y: H * 0.38), anchor: .center)
            ctx.draw(Text("\(game.score) gems · best \(best)").font(.system(size: 15)).foregroundColor(.gray),
                     at: CGPoint(x: W / 2, y: H * 0.46), anchor: .center)
            ctx.draw(Text("Space to play again · Esc to close").font(.system(size: 12)).foregroundColor(.gray),
                     at: CGPoint(x: W / 2, y: H * 0.53), anchor: .center)
        }
    }
}
