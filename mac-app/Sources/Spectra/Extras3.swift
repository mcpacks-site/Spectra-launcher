import SwiftUI
import AppKit

// Snapshots, search across everything, resource pack order, launch options, mod changelogs.

struct SnapshotInfo: Identifiable, Hashable {
    var id: String { name }
    let name: String
    let label: String
    let auto: Bool
    let created: Int
    let size: Int
    init(_ d: [String: Any]) {
        name = d["name"] as? String ?? ""
        label = d["label"] as? String ?? name
        auto = (d["auto"] as? NSNumber)?.boolValue ?? false
        created = (d["created"] as? NSNumber)?.intValue ?? 0
        size = (d["size"] as? NSNumber)?.intValue ?? 0
    }
}

struct SearchHit: Identifiable, Hashable {
    let id = UUID()
    let kind: String
    let instanceID: String
    let instanceName: String
    let label: String
    let detail: String
    init(_ d: [String: Any]) {
        kind = d["kind"] as? String ?? ""
        instanceID = d["instance_id"] as? String ?? ""
        instanceName = d["instance_name"] as? String ?? ""
        label = d["label"] as? String ?? ""
        detail = d["detail"] as? String ?? ""
    }

    var icon: String {
        switch kind {
        case "mod": return "puzzlepiece.extension"
        case "world": return "globe.americas"
        case "server": return "network"
        case "shader": return "sparkles"
        case "resource pack": return "photo.stack"
        default: return "cube"
        }
    }
}

struct PackOrderItem: Identifiable, Hashable {
    let id: String
    let name: String
    var enabled: Bool
    let builtin: Bool
    init(_ d: [String: Any]) {
        id = d["id"] as? String ?? UUID().uuidString
        name = d["name"] as? String ?? id
        enabled = (d["enabled"] as? NSNumber)?.boolValue ?? false
        builtin = (d["builtin"] as? NSNumber)?.boolValue ?? false
    }
}

// MARK: - Store

extension Store {
    func loadSnapshots(_ inst: Instance) async {
        let ev = try? await core.call(["snapshots", inst.id])
        snapshots = (ev?.first(where: { $0.type == "snapshots" })?.list("snapshots") ?? []).map(SnapshotInfo.init)
    }

    func takeSnapshot(_ inst: Instance) {
        let a = NSAlert()
        a.messageText = "Take a snapshot of “\(inst.name)”"
        a.informativeText = "Saves your mods, settings, resource packs, shaders and options so you can roll back later. Worlds are not included (use backups for those)."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.placeholderString = "Before trying shaders"
        a.accessoryView = field
        a.addButton(withTitle: "Save snapshot")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let name = field.stringValue.trimmingCharacters(in: .whitespaces)
        busy = true
        busyLabel = "Saving snapshot…"
        Task {
            do {
                let ev = try await core.call(["snapshot-create", inst.id, "--name", name])
                snapshots = (ev.first(where: { $0.type == "snapshots" })?.list("snapshots") ?? []).map(SnapshotInfo.init)
            } catch { errorMessage = error.localizedDescription }
            busy = false
        }
    }

    func restoreSnapshot(_ inst: Instance, _ s: SnapshotInfo) {
        let a = NSAlert()
        a.messageText = "Roll “\(inst.name)” back to “\(s.label)”?"
        a.informativeText = "Your current mods, settings, packs and options are replaced. Spectra saves an automatic snapshot first, so this can be undone. Worlds aren't touched."
        a.addButton(withTitle: "Roll back")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        busy = true
        busyLabel = "Restoring snapshot…"
        Task {
            do {
                let ev = try await core.call(["snapshot-restore", inst.id, "--snap", s.name])
                snapshots = (ev.first(where: { $0.type == "snapshots" })?.list("snapshots") ?? []).map(SnapshotInfo.init)
                refresh()
            } catch { errorMessage = error.localizedDescription }
            busy = false
        }
    }

    func deleteSnapshot(_ inst: Instance, _ s: SnapshotInfo) {
        Task {
            if let ev = try? await core.call(["snapshot-delete", inst.id, "--snap", s.name]) {
                snapshots = (ev.first(where: { $0.type == "snapshots" })?.list("snapshots") ?? []).map(SnapshotInfo.init)
            }
        }
    }

    func runSearch(_ q: String) async {
        let t = q.trimmingCharacters(in: .whitespaces)
        guard t.count >= 2 else { searchHits = []; return }
        let ev = try? await core.call(["search-all", t])
        if Task.isCancelled { return }
        searchHits = (ev?.first(where: { $0.type == "search_results" })?.list("results") ?? []).map(SearchHit.init)
    }

    func open(_ hit: SearchHit) {
        selectedID = hit.instanceID
        tab = .home
        switch hit.kind {
        case "mod": instTab = .mods
        case "resource pack": instTab = .packs
        case "shader": instTab = .shaders
        case "world": instTab = .worlds
        case "server": instTab = .servers
        default: instTab = .overview
        }
        showSearch = false
    }

    func loadPackOrder(_ inst: Instance) async -> [PackOrderItem] {
        let ev = try? await core.call(["packs-order", inst.id])
        return (ev?.first(where: { $0.type == "pack_order" })?.list("packs") ?? []).map(PackOrderItem.init)
    }

    func savePackOrder(_ inst: Instance, _ items: [PackOrderItem]) async {
        let ids = items.filter { $0.enabled }.map { $0.id }
        guard let data = try? JSONSerialization.data(withJSONObject: ids), let json = String(data: data, encoding: .utf8) else { return }
        do {
            _ = try await core.call(["packs-set-order", inst.id, "--order", json])
        } catch { errorMessage = error.localizedDescription }
    }

    func saveLaunchOptions(_ inst: Instance, pre: String, post: String, env: String, hide: Bool) {
        Task {
            do {
                _ = try await core.call(["update", inst.id, "--pre=\(pre)", "--post=\(post)", "--env=\(env)",
                                         "--hide", hide ? "on" : "off"])
                refresh()
            } catch { errorMessage = error.localizedDescription }
        }
    }
}

// MARK: - Views

struct SnapshotsCard: View {
    @EnvironmentObject var store: Store
    let inst: Instance

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("Snapshots").font(.system(size: 17, weight: .bold))
                Spacer()
                Button("Take snapshot…") { store.takeSnapshot(inst) }
                    .glassButton(prominent: true).controlSize(.small).disabled(store.running || store.busy)
            }
            if store.snapshots.isEmpty {
                Text("Save your mods and settings before you experiment, then roll back with one click. Spectra also takes one automatically before updating mods.")
                    .font(.caption).foregroundStyle(T.dim)
            } else {
                ForEach(store.snapshots.prefix(6)) { s in
                    HStack(spacing: 10) {
                        Image(systemName: s.auto ? "clock.arrow.circlepath" : "camera").foregroundStyle(T.dim)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(s.label).font(.system(size: 13, weight: .semibold)).lineLimit(1)
                            Text("\(dateText(s.created))  ·  \(bytes(s.size))\(s.auto ? "  ·  automatic" : "")")
                                .font(.caption).foregroundStyle(T.dim)
                        }
                        Spacer()
                        Button("Roll back") { store.restoreSnapshot(inst, s) }
                            .glassButton().controlSize(.mini).disabled(store.running || store.busy)
                        Button { store.deleteSnapshot(inst, s) } label: { Image(systemName: "trash") }
                            .buttonStyle(.plain).foregroundStyle(T.dim).help("Delete snapshot")
                    }
                }
            }
        }
        .padding(16).frame(maxWidth: .infinity, alignment: .leading).glass(cornerRadius: 20)
        .task(id: inst.id) { await store.loadSnapshots(inst) }
    }
}

struct GlobalSearchSheet: View {
    @EnvironmentObject var store: Store
    @State private var query = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Image(systemName: "magnifyingglass").foregroundStyle(T.dim)
                TextField("Search instances, mods, worlds, servers…", text: $query)
                    .textFieldStyle(.plain).font(.system(size: 16))
                    .onSubmit { if let first = store.searchHits.first { store.open(first) } }
                Button("Close") { store.showSearch = false }.keyboardShortcut(.cancelAction)
            }
            .padding(12).background(RoundedRectangle(cornerRadius: 12).fill(Color.primary.opacity(0.07)))
            if query.trimmingCharacters(in: .whitespaces).count < 2 {
                Text("Type at least two letters. This looks through every instance you have.")
                    .font(.caption).foregroundStyle(T.dim)
            } else if store.searchHits.isEmpty {
                Text("Nothing found.").foregroundStyle(T.dim)
            } else {
                ScrollView {
                    LazyVStack(spacing: 4) {
                        ForEach(store.searchHits) { h in
                            Button { store.open(h) } label: {
                                HStack(spacing: 10) {
                                    Image(systemName: h.icon).frame(width: 22).foregroundStyle(T.accent)
                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(h.label).font(.system(size: 13, weight: .semibold)).lineLimit(1)
                                        Text("\(h.kind) in \(h.instanceName)\(h.detail.isEmpty ? "" : "  ·  " + h.detail)")
                                            .font(.caption).foregroundStyle(T.dim).lineLimit(1)
                                    }
                                    Spacer()
                                }
                                .padding(8).contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
                .frame(maxHeight: 360)
            }
        }
        .padding(20).frame(width: 560)
        .task(id: query) {
            try? await Task.sleep(nanoseconds: 200_000_000)
            if Task.isCancelled { return }
            await store.runSearch(query)
        }
    }
}

struct PackOrderSheet: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    let inst: Instance
    @State private var items: [PackOrderItem] = []
    @State private var loaded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Resource pack order").font(.title3.bold())
            Text("Packs higher in the list are applied on top. Drag to reorder, and tick the ones to use. Change this while Minecraft is closed.")
                .font(.caption).foregroundStyle(T.dim)
            if loaded && items.isEmpty {
                Text("No resource packs yet. Add some from the “Find” panel.").foregroundStyle(T.dim)
            }
            List {
                ForEach($items) { $item in
                    HStack {
                        Toggle("", isOn: $item.enabled).labelsHidden()
                        Image(systemName: item.builtin ? "shippingbox" : "photo.stack").foregroundStyle(T.dim)
                        Text(item.name).lineLimit(1)
                        Spacer()
                    }
                }
                .onMove { items.move(fromOffsets: $0, toOffset: $1) }
            }
            .frame(height: 300)
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Save") {
                    Task { await store.savePackOrder(inst, items); dismiss() }
                }
                .glassButton(prominent: true).keyboardShortcut(.defaultAction).disabled(store.running)
            }
        }
        .padding(22).frame(width: 480)
        .task {
            items = await store.loadPackOrder(inst)
            loaded = true
        }
    }
}

struct ModUpdateRow: View {
    @EnvironmentObject var store: Store
    let inst: Instance
    let u: ModUpdate
    @State private var open = false

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(u.title).font(.system(size: 12, weight: .semibold)).lineLimit(1)
                Text(u.version.isEmpty ? "\(u.current) → \(u.latest)" : "→ \(u.version)")
                    .font(.caption).foregroundStyle(T.dim).lineLimit(1)
                Spacer()
                if !u.changelog.isEmpty {
                    Button(open ? "Hide notes" : "What changed") { open.toggle() }
                        .buttonStyle(.plain).font(.caption).foregroundStyle(T.accent)
                }
                Button("Update") { store.updateMods(inst, [u]) }.glassButton().controlSize(.mini)
            }
            if open {
                Text(u.changelog).font(.system(size: 11)).foregroundStyle(Color.primary.opacity(0.8))
                    .padding(8).frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.06)))
            }
        }
    }
}

struct LaunchOptionsFields: View {
    @Binding var pre: String
    @Binding var post: String
    @Binding var env: String
    @Binding var hide: Bool

    var body: some View {
        DisclosureGroup("Launch options") {
            VStack(alignment: .leading, spacing: 6) {
                Text("Command before the game starts (a failure stops the launch)").font(.caption).foregroundStyle(.secondary)
                TextField("e.g. ~/scripts/before-minecraft.sh", text: $pre).textFieldStyle(.roundedBorder)
                Text("Command after the game closes").font(.caption).foregroundStyle(.secondary)
                TextField("e.g. ~/scripts/after-minecraft.sh", text: $post).textFieldStyle(.roundedBorder)
                Text("Environment variables, one NAME=value per line").font(.caption).foregroundStyle(.secondary)
                TextEditor(text: $env).font(.system(size: 12, design: .monospaced)).frame(height: 54)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.primary.opacity(0.15)))
                Toggle("Hide Spectra while the game is running", isOn: $hide)
                Text("These commands run as you, with your permissions. Only add ones you trust.")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            .padding(.top, 6)
        }
    }
}
