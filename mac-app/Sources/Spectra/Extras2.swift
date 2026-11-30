import SwiftUI
import AppKit
import ImageIO

// Pack updates, mod profiles, screenshot gallery, world tools, account skins, "what's new".

struct ShotItem: Identifiable {
    let url: URL
    var id: String { url.absoluteString }
}

struct PackUpdate {
    let supported: Bool
    let available: Bool
    let current: String
    let latest: String
    let notes: String
    let mcChanged: Bool
    let mc: String
    init(_ e: Event) {
        supported = e.bool("supported")
        available = e.bool("available")
        current = e.str("current")
        latest = e.str("latest")
        notes = e.str("notes")
        mcChanged = e.bool("mc_changed")
        mc = e.str("mc")
    }
}

struct ModProfile: Identifiable, Hashable {
    var id: String { name }
    let name: String
    let on: Int
    let off: Int
    init(_ d: [String: Any]) {
        name = d["name"] as? String ?? ""
        on = (d["on"] as? NSNumber)?.intValue ?? 0
        off = (d["off"] as? NSNumber)?.intValue ?? 0
    }
}

struct WorldInfo: Hashable {
    let folder: String
    let name: String
    let seed: Int64?
    let gamemode: String
    let hardcore: Bool
    let difficulty: String
    let version: String
    init(_ d: [String: Any]) {
        folder = d["folder"] as? String ?? ""
        name = d["name"] as? String ?? folder
        seed = (d["seed"] as? NSNumber)?.int64Value
        gamemode = d["gamemode"] as? String ?? ""
        hardcore = (d["hardcore"] as? NSNumber)?.boolValue ?? false
        difficulty = d["difficulty"] as? String ?? ""
        version = d["version"] as? String ?? ""
    }

    var summary: String {
        var bits: [String] = []
        if !gamemode.isEmpty { bits.append(hardcore ? "Hardcore" : gamemode) }
        if !difficulty.isEmpty && !hardcore { bits.append(difficulty) }
        if !version.isEmpty { bits.append(version) }
        if let seed { bits.append("Seed \(seed)") }
        return bits.joined(separator: "  ·  ")
    }
}

struct WhatsNew: Identifiable {
    let id = UUID()
    let version: String
    let lines: [String]
}

// MARK: - Store

extension Store {
    // pack updates
    func checkPack(_ inst: Instance) async {
        guard inst.packTracked else { return }
        if let ev = try? await core.call(["pack-check", inst.id]),
           let e = ev.first(where: { $0.type == "pack_update" }) {
            packUpdates[inst.id] = PackUpdate(e)
        }
    }

    func updatePack(_ inst: Instance) {
        guard let u = packUpdates[inst.id], u.available else { return }
        let a = NSAlert()
        a.messageText = "Update “\(inst.name)” to \(u.latest)?"
        var text = "Your worlds, screenshots and options stay as they are, and Spectra backs up your worlds first. Mods and settings from the pack are replaced; a copy of what it replaces is kept in the instance folder."
        if u.mcChanged { text += "\n\nThis update also moves Minecraft to \(u.mc). Worlds can't always go back to an older version."}
        a.informativeText = text
        a.addButton(withTitle: "Update")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        packUpdates[inst.id] = nil
        runBusy("Updating \(inst.name)…", ["pack-update", inst.id])
    }

    // profiles
    func loadProfiles(_ inst: Instance) async {
        let ev = try? await core.call(["profiles", inst.id])
        profiles = (ev?.first(where: { $0.type == "profiles" })?.list("profiles") ?? []).map(ModProfile.init)
    }

    func saveProfile(_ inst: Instance) {
        let a = NSAlert()
        a.messageText = "Save the current mods as a profile"
        a.informativeText = "A profile remembers which mods are on and off, so you can switch back with one click. Saving with an existing name replaces it."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.placeholderString = "Performance, Shaders, Friends…"
        a.accessoryView = field
        a.addButton(withTitle: "Save")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let name = field.stringValue.trimmingCharacters(in: .whitespaces)
        guard !name.isEmpty else { return }
        Task {
            do {
                let ev = try await core.call(["profile-save", inst.id, "--name", name])
                profiles = (ev.first(where: { $0.type == "profiles" })?.list("profiles") ?? []).map(ModProfile.init)
            } catch { errorMessage = error.localizedDescription }
        }
    }

    func applyProfile(_ inst: Instance, _ p: ModProfile) {
        Task {
            do {
                _ = try await core.call(["profile-apply", inst.id, "--name", p.name])
                await loadContent(inst, "mods", world: nil)
                refresh()
            } catch { errorMessage = error.localizedDescription }
        }
    }

    func deleteProfile(_ inst: Instance, _ p: ModProfile) {
        Task {
            do {
                let ev = try await core.call(["profile-delete", inst.id, "--name", p.name])
                profiles = (ev.first(where: { $0.type == "profiles" })?.list("profiles") ?? []).map(ModProfile.init)
            } catch { errorMessage = error.localizedDescription }
        }
    }

    // worlds
    func loadWorldInfos(_ inst: Instance) async {
        guard let ev = try? await core.call(["world-info", inst.id]),
              let e = ev.first(where: { $0.type == "world_info" }) else { return }
        var out: [String: WorldInfo] = [:]
        for d in e.list("worlds") { let w = WorldInfo(d); out[w.folder] = w }
        worldInfos = out
    }

    func renameWorld(_ inst: Instance, _ w: World) {
        let a = NSAlert()
        a.messageText = "Rename “\(w.name)”"
        a.informativeText = "Close Minecraft first. This renames the folder and the name shown in the game."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.stringValue = w.name
        a.accessoryView = field
        a.addButton(withTitle: "Rename")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let new = field.stringValue.trimmingCharacters(in: .whitespaces)
        guard !new.isEmpty, new != w.name else { return }
        worldAction(inst, ["world-rename", inst.id, "--world", w.name, "--to", new])
        Task { try? await Task.sleep(nanoseconds: 800_000_000); await loadWorldInfos(inst) }
    }

    func restoreAsCopy(_ inst: Instance, _ b: Backup) {
        worldAction(inst, ["world-restore-copy", inst.id, "--backup", b.name])
        Task { try? await Task.sleep(nanoseconds: 800_000_000); await loadWorldInfos(inst) }
    }

    // account skins for the switcher
    func loadAccountSkins() async {
        for a in accounts {
            if let ev = try? await core.call(["skin", "--account", a.id]),
               let e = ev.first(where: { $0.type == "skin" }), !e.str("path").isEmpty {
                accountSkins[a.id] = e.str("path")
            }
        }
        UserDefaults.standard.set(accountSkins, forKey: "spectra.skins")
    }

    // crash -> more memory, then play again
    func applyCrashFix(_ fix: LaunchFix) {
        let id = launchingID
        Task {
            do {
                _ = try await core.call(fix.args)
                refresh()
                crash = nil
                try? await Task.sleep(nanoseconds: 600_000_000)
                if let inst = instances.first(where: { $0.id == id }) { play(inst) }
            } catch { errorMessage = error.localizedDescription }
        }
    }

    // what's new
    func checkWhatsNew() {
        let v = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? ""
        guard !v.isEmpty, Bundle.main.bundleURL.pathExtension == "app" else { return }
        let key = "spectra.lastVersion"
        let last = UserDefaults.standard.string(forKey: key)
        UserDefaults.standard.set(v, forKey: key)
        guard let last, last != v, let lines = Self.changelog(for: v) else { return }     // first install: stay quiet
        whatsNew = WhatsNew(version: v, lines: lines)
    }

    func showWhatsNewNow() {
        let v = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? ""
        whatsNew = WhatsNew(version: v, lines: Self.changelog(for: v) ?? ["No release notes are bundled with this build."])
    }

    static func changelog(for version: String) -> [String]? {
        guard let url = Bundle.main.url(forResource: "CHANGELOG", withExtension: "md"),
              let text = try? String(contentsOf: url, encoding: .utf8) else { return nil }
        var out: [String] = []
        var inside = false
        for line in text.components(separatedBy: "\n") {
            if line.hasPrefix("## ") {
                if inside { break }
                inside = line.dropFirst(3).trimmingCharacters(in: .whitespaces).hasPrefix(version)
                continue
            }
            if inside {
                let t = line.trimmingCharacters(in: .whitespaces)
                if t.hasPrefix("- ") { out.append(String(t.dropFirst(2))) } else if !t.isEmpty { out.append(t) }
            }
        }
        return out.isEmpty ? nil : out
    }
}

// MARK: - Views

struct PackUpdateCard: View {
    @EnvironmentObject var store: Store
    let inst: Instance

    var body: some View {
        Group {
            if let u = store.packUpdates[inst.id], u.available {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Label("Pack update available", systemImage: "arrow.down.circle.fill")
                            .font(.system(size: 15, weight: .bold)).foregroundStyle(T.accent)
                        Spacer()
                        Button("Update to \(u.latest)") { store.updatePack(inst) }
                            .glassButton(prominent: true).controlSize(.small).disabled(store.running)
                    }
                    Text("You have \(u.current.isEmpty ? "an older version" : u.current).")
                        .font(.caption).foregroundStyle(T.dim)
                    if !u.notes.isEmpty {
                        Text(String(u.notes.prefix(400)) + (u.notes.count > 400 ? "…" : ""))
                            .font(.system(size: 12)).foregroundStyle(Color.primary.opacity(0.8))
                    }
                    if u.mcChanged {
                        Text("Heads up: this update changes the Minecraft version to \(u.mc).")
                            .font(.caption).foregroundStyle(T.warn)
                    }
                }
                .padding(16).frame(maxWidth: .infinity, alignment: .leading).glass(cornerRadius: 20)
            }
        }
        .task(id: inst.id) { await store.checkPack(inst) }
    }
}

struct ProfilesMenu: View {
    @EnvironmentObject var store: Store
    let inst: Instance

    var body: some View {
        Menu {
            if store.profiles.isEmpty { Text("No profiles yet") }
            ForEach(store.profiles) { p in
                Button("\(p.name)  (\(p.on) on, \(p.off) off)") { store.applyProfile(inst, p) }
            }
            Divider()
            Button("Save current mods as profile…") { store.saveProfile(inst) }
            if !store.profiles.isEmpty {
                Menu("Delete profile") {
                    ForEach(store.profiles) { p in Button(p.name) { store.deleteProfile(inst, p) } }
                }
            }
        } label: {
            Label("Profiles", systemImage: "square.stack.3d.up")
        }
        .menuStyle(.borderlessButton).fixedSize()
        .disabled(store.running)
        .task(id: inst.id) { await store.loadProfiles(inst) }
    }
}

private final class ThumbCache {
    static let cache = NSCache<NSURL, NSImage>()
}

struct Thumb: View {
    let url: URL
    @State private var img: NSImage?

    var body: some View {
        Group {
            if let img {
                Image(nsImage: img).resizable().scaledToFill()
            } else {
                Rectangle().fill(Color.primary.opacity(0.08))
            }
        }
        .frame(height: 118)
        .frame(maxWidth: .infinity)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .task(id: url) { img = await Self.load(url) }
    }

    static func load(_ url: URL) async -> NSImage? {
        if let hit = ThumbCache.cache.object(forKey: url as NSURL) { return hit }
        let made: NSImage? = await Task.detached(priority: .utility) { () -> NSImage? in
            guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
            let opts: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
                                         kCGImageSourceThumbnailMaxPixelSize: 520,
                                         kCGImageSourceCreateThumbnailWithTransform: true]
            guard let cg = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) else { return nil }
            return NSImage(cgImage: cg, size: .zero)
        }.value
        if let made { ThumbCache.cache.setObject(made, forKey: url as NSURL) }
        return made
    }
}

@MainActor
func screenshotFolder(_ store: Store, _ inst: Instance) -> URL {
    URL(fileURLWithPath: store.root).appendingPathComponent("instances")
        .appendingPathComponent(inst.id).appendingPathComponent("minecraft/screenshots")
}

struct ScreenshotGallery: View {
    @EnvironmentObject var store: Store
    let inst: Instance
    @State private var shots: [URL] = []
    @State private var viewing: ShotItem?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Screenshots · \(shots.count)").font(.system(size: 17, weight: .bold))
                Spacer()
                Button("Open folder") { NSWorkspace.shared.open(screenshotFolder(store, inst)) }
                    .glassButton().controlSize(.small)
            }
            if shots.isEmpty {
                Text("No screenshots yet. Press F2 in the game to take one.").foregroundStyle(Color.primary.opacity(0.8))
            } else {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 190), spacing: 12)], spacing: 12) {
                    ForEach(shots, id: \.self) { url in
                        Thumb(url: url)
                            .onTapGesture { viewing = ShotItem(url: url) }
                            .contextMenu {
                                Button("Copy image") { copyImage(url) }
                                Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([url]) }
                                Button("Move to Trash") { trash(url) }
                            }
                    }
                }
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .glass(cornerRadius: 20)
        .task(id: inst.id) { load() }
        .sheet(item: $viewing) { item in
            ShotViewer(shots: $shots, current: item.url)
        }
    }

    private func load() {
        let files = (try? FileManager.default.contentsOfDirectory(
            at: screenshotFolder(store, inst), includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
        shots = files.filter { ["png", "jpg", "jpeg"].contains($0.pathExtension.lowercased()) }
            .sorted {
                let a = (try? $0.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
                let b = (try? $1.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
                return a > b
            }
    }

    private func trash(_ url: URL) {
        if (try? FileManager.default.trashItem(at: url, resultingItemURL: nil)) != nil { shots.removeAll { $0 == url } }
    }
}

func copyImage(_ url: URL) {
    guard let img = NSImage(contentsOf: url) else { return }
    NSPasteboard.general.clearContents()
    NSPasteboard.general.writeObjects([img])
}

struct ShotViewer: View {
    @Environment(\.dismiss) private var dismiss
    @Binding var shots: [URL]
    @State var current: URL

    private var index: Int { shots.firstIndex(of: current) ?? 0 }

    var body: some View {
        VStack(spacing: 12) {
            if let img = NSImage(contentsOf: current) {
                Image(nsImage: img).resizable().scaledToFit()
                    .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .frame(minWidth: 640, minHeight: 360)
            } else {
                Text("Couldn't open this image.").foregroundStyle(.secondary).frame(minWidth: 640, minHeight: 360)
            }
            HStack(spacing: 10) {
                Button { step(-1) } label: { Image(systemName: "chevron.left") }
                    .keyboardShortcut(.leftArrow, modifiers: []).disabled(index == 0)
                Text("\(index + 1) of \(shots.count)").font(.caption).foregroundStyle(.secondary)
                Button { step(1) } label: { Image(systemName: "chevron.right") }
                    .keyboardShortcut(.rightArrow, modifiers: []).disabled(index >= shots.count - 1)
                Spacer()
                Button("Copy") { copyImage(current) }
                ShareLink(item: current) { Label("Share", systemImage: "square.and.arrow.up") }
                Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([current]) }
                Button("Trash", role: .destructive) { trash() }
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(20)
        .frame(minWidth: 700, minHeight: 480)
    }

    private func step(_ d: Int) {
        let i = index + d
        if shots.indices.contains(i) { current = shots[i] }
    }

    private func trash() {
        let i = index
        guard (try? FileManager.default.trashItem(at: current, resultingItemURL: nil)) != nil else { return }
        shots.remove(at: i)
        if shots.isEmpty { dismiss() } else { current = shots[min(i, shots.count - 1)] }
    }
}

struct WhatsNewSheet: View {
    @Environment(\.dismiss) private var dismiss
    let info: WhatsNew

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label("What's new in Spectra \(info.version)", systemImage: "sparkles").font(.title3.bold())
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    ForEach(info.lines, id: \.self) { l in
                        HStack(alignment: .top, spacing: 8) {
                            Text("•")
                            Text(l).fixedSize(horizontal: false, vertical: true)
                        }
                        .font(.callout)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .frame(maxHeight: 320)
            HStack { Spacer(); Button("Got it") { dismiss() }.glassButton(prominent: true).keyboardShortcut(.defaultAction) }
        }
        .padding(24).frame(width: 480)
    }
}
