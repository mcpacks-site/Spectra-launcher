import SwiftUI
import AppKit

// Host your own Minecraft server: Spectra downloads the official server software and runs it in the background.

struct HostServer: Identifiable, Hashable {
    let id: String
    var name: String
    let kind: String
    let version: String
    var ramGB: Int
    var port: Int
    let jar: String
    let running: Bool
    let starting: Bool
    let eula: Bool
    let lanIP: String
    let players: Int?
    let maxPlayers: Int?
    let lastExit: Int?
    let props: [String: String]

    init(_ d: [String: Any]) {
        id = d["id"] as? String ?? ""
        name = d["name"] as? String ?? id
        kind = d["kind"] as? String ?? "vanilla"
        version = d["version"] as? String ?? ""
        ramGB = (d["ram_gb"] as? NSNumber)?.intValue ?? 2
        port = (d["port"] as? NSNumber)?.intValue ?? 25565
        jar = d["jar"] as? String ?? ""
        running = (d["running"] as? NSNumber)?.boolValue ?? false
        starting = (d["starting"] as? NSNumber)?.boolValue ?? false
        eula = (d["eula"] as? NSNumber)?.boolValue ?? false
        lanIP = d["lan_ip"] as? String ?? ""
        players = (d["players"] as? NSNumber)?.intValue
        maxPlayers = (d["max_players"] as? NSNumber)?.intValue
        lastExit = (d["last_exit"] as? NSNumber)?.intValue
        var p: [String: String] = [:]
        for (k, v) in (d["props"] as? [String: Any] ?? [:]) { p[k] = "\(v)" }
        props = p
    }

    var address: String { lanIP.isEmpty ? "port \(port)" : "\(lanIP):\(port)" }
}

@MainActor
final class HostModel: ObservableObject {
    let core: CoreClient
    @Published var servers: [HostServer] = []
    @Published var selectedID: String?
    @Published var lines: [String] = []
    @Published var error: String?
    @Published var note = ""
    private var offset = 0
    private var consoleID: String?

    init(core: CoreClient) { self.core = core }

    var current: HostServer? { servers.first { $0.id == selectedID } ?? servers.first }

    func refresh() async {
        guard let ev = try? await core.call(["hosts"]),
              let list = ev.first(where: { $0.type == "hosted_servers" })?.list("servers") else { return }
        servers = list.map(HostServer.init)
        if selectedID == nil || !servers.contains(where: { $0.id == selectedID }) { selectedID = servers.first?.id }
        await pullConsole()
    }

    func pullConsole() async {
        guard let id = current?.id else { lines = []; return }
        if consoleID != id { consoleID = id; offset = 0; lines = [] }
        guard let ev = try? await core.call(["host-console", id, "--since", String(offset)]),
              let e = ev.first(where: { $0.type == "host_console" }) else { return }
        let new = e.raw["lines"] as? [String] ?? []
        offset = e.int("offset")
        if !new.isEmpty { lines = Array((lines + new).suffix(1500)) }
    }

    func select(_ id: String) {
        selectedID = id
        consoleID = nil
        Task { await pullConsole() }
    }

    func run(_ args: [String], note: String = "") {
        if !note.isEmpty { self.note = note }
        Task {
            do {
                let ev = try await core.call(args)
                if let list = ev.first(where: { $0.type == "hosted_servers" })?.list("servers") {
                    servers = list.map(HostServer.init)
                    if !servers.contains(where: { $0.id == selectedID }) { selectedID = servers.first?.id }
                }
            } catch { self.error = error.localizedDescription }
            self.note = ""
            await refresh()
        }
    }

    func start(_ s: HostServer) {
        offset = 0; lines = []
        run(["host-start", s.id], note: "Starting… the first start may download Java.")
    }
    func stop(_ s: HostServer) { run(["host-stop", s.id]) }
    func send(_ s: HostServer, _ text: String) {
        var t = text.trimmingCharacters(in: .whitespaces)
        while t.hasPrefix("/") { t.removeFirst() }
        guard !t.isEmpty else { return }
        run(["host-command", s.id, "--text=\(t)"])
    }

    func delete(_ s: HostServer) {
        let a = NSAlert()
        a.messageText = "Delete “\(s.name)”?"
        a.informativeText = "The server and its world are removed. This can't be undone."
        a.addButton(withTitle: "Delete")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        run(["host-delete", s.id])
    }

    func openFolder(_ s: HostServer) {
        let base = Store.shared.root.isEmpty ? NSHomeDirectory() + "/Library/Application Support/Spectra" : Store.shared.root
        let url = URL(fileURLWithPath: base).appendingPathComponent("hosted_servers/\(s.id)")
        NSWorkspace.shared.open(url)
    }
}

struct HostingView: View {
    @EnvironmentObject var store: Store
    @StateObject private var model = HostModel(core: Store.shared.core)
    @State private var showNew = false
    @State private var showSettings = false
    @State private var command = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("HOSTING").font(.system(size: 12, weight: .bold)).tracking(1).foregroundStyle(T.accent)
                    Text("Servers").font(.system(size: 40, weight: .bold))
                    Text("Host your own Minecraft server. Spectra downloads the official server software for you.")
                        .foregroundStyle(T.dim)
                }
                Spacer()
                Button("New server") { showNew = true }.glassButton(prominent: true).controlSize(.large)
            }

            if model.servers.isEmpty {
                VStack(spacing: 10) {
                    Image(systemName: "server.rack").font(.system(size: 34)).foregroundStyle(T.dim)
                    Text("No servers yet").font(.headline)
                    Text("Create a Vanilla, Fabric or Paper server and play with friends on your network.")
                        .font(.caption).foregroundStyle(T.dim)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity).glass(cornerRadius: 24)
            } else {
                HStack(alignment: .top, spacing: 14) {
                    list
                    detail
                }
            }
        }
        .padding(.horizontal, 6)
        .task {
            while !Task.isCancelled {
                await model.refresh()
                try? await Task.sleep(nanoseconds: 1_500_000_000)
            }
        }
        .sheet(isPresented: $showNew) { NewServerSheet(model: model) }
        .sheet(isPresented: $showSettings) {
            if let s = model.current { HostSettingsSheet(model: model, server: s) }
        }
        .alert("Server", isPresented: Binding(get: { model.error != nil }, set: { if !$0 { model.error = nil } })) {
            Button("OK") { model.error = nil }
        } message: { Text(model.error ?? "") }
    }

    private var list: some View {
        VStack(spacing: 6) {
            ForEach(model.servers) { s in
                Button { model.select(s.id) } label: {
                    HStack(spacing: 10) {
                        Circle().fill(s.running ? Color.green : Color.gray.opacity(0.5)).frame(width: 9, height: 9)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(s.name).font(.system(size: 14, weight: .semibold)).lineLimit(1)
                            Text("\(s.kind.capitalized) \(s.version)").font(.caption).foregroundStyle(T.dim)
                        }
                        Spacer()
                    }
                    .padding(.horizontal, 12).padding(.vertical, 10)
                    .background(RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .fill(model.current?.id == s.id ? T.accent.opacity(0.22) : Color.white.opacity(0.04)))
                }
                .buttonStyle(.plain)
            }
            Spacer()
        }
        .frame(width: 230)
    }

    @ViewBuilder
    private var detail: some View {
        if let s = model.current {
            VStack(alignment: .leading, spacing: 10) {
                Text(s.name).font(.system(size: 24, weight: .bold))
                Text(statusText(s)).font(.callout).foregroundStyle(T.dim)
                if !model.note.isEmpty { Text(model.note).font(.caption).foregroundStyle(T.accent) }
                HStack(spacing: 8) {
                    if s.running {
                        Button("Stop") { model.stop(s) }.glassButton().controlSize(.large)
                    } else {
                        Button("Start") { model.start(s) }.glassButton(prominent: true).controlSize(.large)
                    }
                    Button("Settings") { showSettings = true }.glassButton().controlSize(.large).disabled(s.running)
                    Button("Open folder") { model.openFolder(s) }.glassButton().controlSize(.large)
                    Button("Delete") { model.delete(s) }.glassButton().controlSize(.large).disabled(s.running)
                }
                ScrollViewReader { proxy in
                    ScrollView {
                        Text(model.lines.joined(separator: "\n"))
                            .font(.system(size: 11, design: .monospaced))
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .textSelection(.enabled)
                            .padding(12)
                        Color.clear.frame(height: 1).id("end")
                    }
                    .background(RoundedRectangle(cornerRadius: 14, style: .continuous).fill(Color.black.opacity(0.35)))
                    .onChange(of: model.lines.count) { _ in proxy.scrollTo("end") }
                }
                HStack {
                    TextField("Command, like “op yourname” or “say hello”", text: $command)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { model.send(s, command); command = "" }
                    Button("Send") { model.send(s, command); command = "" }.glassButton()
                        .disabled(!s.running)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
    }

    private func statusText(_ s: HostServer) -> String {
        if s.running {
            let state = s.starting ? "Starting up…" : "Online  ·  \(s.players ?? 0)/\(s.maxPlayers ?? 0) players"
            return "\(state)\nPlayers on your network join with \(s.address). On this Mac use localhost:\(s.port)."
        }
        var t = "Stopped  ·  \(s.jar)\nWhen running, players on your network join with \(s.address)."
        if !s.eula { t += "\nThe Minecraft EULA hasn't been accepted for this server." }
        else if let c = s.lastExit, c != 0 { t += "\nThe last run ended with code \(c). Check the console below." }
        return t
    }
}

struct NewServerSheet: View {
    @ObservedObject var model: HostModel
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var kind = "vanilla"
    @State private var versions: [String] = []
    @State private var version = ""
    @State private var ram = 2
    @State private var port = "25565"
    @State private var eula = false
    @State private var message = ""
    @State private var creating = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Create a server").font(.system(size: 22, weight: .bold))
            Text("Spectra downloads the official server software and runs it on this Mac.").foregroundStyle(T.dim)
            TextField("Name", text: $name).textFieldStyle(.roundedBorder)
            HStack {
                Picker("Type", selection: $kind) {
                    Text("Vanilla").tag("vanilla"); Text("Fabric").tag("fabric"); Text("Paper").tag("paper")
                }
                Picker("Minecraft", selection: $version) {
                    ForEach(versions, id: \.self) { Text($0).tag($0) }
                }
            }
            HStack {
                Stepper("Memory: \(ram) GB", value: $ram, in: 1...32)
                TextField("Port", text: $port).textFieldStyle(.roundedBorder).frame(width: 90)
            }
            Text("Vanilla is Mojang's own server. Fabric lets you add Fabric mods. Paper is faster and supports plugins.")
                .font(.caption).foregroundStyle(T.dim)
            Toggle("I accept the Minecraft EULA", isOn: $eula)
            Link("Read the EULA", destination: URL(string: "https://aka.ms/MinecraftEULA")!).font(.caption)
            if !message.isEmpty { Text(message).font(.caption).foregroundStyle(T.accent) }
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.glassButton()
                Button(creating ? "Downloading…" : "Create server") { create() }
                    .glassButton(prominent: true).disabled(creating || version.isEmpty || !eula)
            }
        }
        .padding(24).frame(width: 480)
        .task(id: kind) { await loadVersions() }
    }

    private func loadVersions() async {
        versions = []; version = ""; message = "Loading versions…"
        do {
            let ev = try await model.core.call(["host-versions", kind])
            versions = ev.first(where: { $0.type == "host_versions" })?.raw["versions"] as? [String] ?? []
            version = versions.first ?? ""
            message = ""
        } catch { message = "Couldn't load versions: \(error.localizedDescription)" }
    }

    private func create() {
        creating = true; message = "Downloading the server…"
        let args = ["host-create", "--name=\(name)", "--kind", kind, "--mc", version, "--ram", String(ram),
                    "--port", port, "--eula", "yes"]
        Task {
            do {
                let ev = try await model.core.call(args)
                if let id = ev.first(where: { $0.type == "host_created" })?.dict("server")?["id"] as? String {
                    model.selectedID = id
                }
                await model.refresh()
                dismiss()
            } catch { message = error.localizedDescription; creating = false }
        }
    }
}

struct HostSettingsSheet: View {
    @ObservedObject var model: HostModel
    let server: HostServer
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var ram = 2
    @State private var port = ""
    @State private var motd = ""
    @State private var maxPlayers = ""
    @State private var difficulty = "easy"
    @State private var gamemode = "survival"
    @State private var onlineMode = true
    @State private var pvp = true
    @State private var whitelist = false
    @State private var flight = false
    @State private var message = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Server settings").font(.system(size: 22, weight: .bold))
            TextField("Name", text: $name).textFieldStyle(.roundedBorder)
            HStack {
                Stepper("Memory: \(ram) GB", value: $ram, in: 1...32)
                TextField("Port", text: $port).textFieldStyle(.roundedBorder).frame(width: 90)
            }
            TextField("Message of the day", text: $motd).textFieldStyle(.roundedBorder)
            TextField("Max players", text: $maxPlayers).textFieldStyle(.roundedBorder)
            Picker("Difficulty", selection: $difficulty) {
                ForEach(["peaceful", "easy", "normal", "hard"], id: \.self) { Text($0.capitalized).tag($0) }
            }
            Picker("Game mode", selection: $gamemode) {
                ForEach(["survival", "creative", "adventure", "spectator"], id: \.self) { Text($0.capitalized).tag($0) }
            }
            Toggle("Require real Minecraft accounts", isOn: $onlineMode)
            Toggle("Players can fight each other", isOn: $pvp)
            Toggle("Only whitelisted players can join", isOn: $whitelist)
            Toggle("Allow flying (needed by some mods)", isOn: $flight)
            if !message.isEmpty { Text(message).font(.caption).foregroundStyle(.red) }
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.glassButton()
                Button("Save") { save() }.glassButton(prominent: true)
            }
        }
        .padding(24).frame(width: 460)
        .onAppear {
            let p = server.props
            name = server.name; ram = server.ramGB; port = p["server-port"] ?? String(server.port)
            motd = p["motd"] ?? ""; maxPlayers = p["max-players"] ?? ""
            difficulty = p["difficulty"] ?? "easy"; gamemode = p["gamemode"] ?? "survival"
            onlineMode = (p["online-mode"] ?? "true") == "true"; pvp = (p["pvp"] ?? "true") == "true"
            whitelist = (p["white-list"] ?? "false") == "true"; flight = (p["allow-flight"] ?? "false") == "true"
        }
    }

    private func save() {
        var props: [String: String] = ["server-port": port, "motd": motd, "difficulty": difficulty, "gamemode": gamemode,
                                       "online-mode": onlineMode ? "true" : "false", "pvp": pvp ? "true" : "false",
                                       "white-list": whitelist ? "true" : "false", "allow-flight": flight ? "true" : "false"]
        if !maxPlayers.isEmpty { props["max-players"] = maxPlayers }
        guard let data = try? JSONSerialization.data(withJSONObject: props), let json = String(data: data, encoding: .utf8) else { return }
        Task {
            do {
                _ = try await model.core.call(["host-update", server.id, "--name=\(name)", "--ram", String(ram), "--props=\(json)"])
                await model.refresh()
                dismiss()
            } catch { message = error.localizedDescription }
        }
    }
}
