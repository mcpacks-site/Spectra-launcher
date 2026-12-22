#!/usr/bin/env python3
"""
Spectra Launcher  -  a free, open-source launcher for Minecraft: Java Edition with Fabric
=========================================================================================
Not an official Minecraft product. Not affiliated with Mojang, Microsoft or the Fabric project.

* Multiple instances, each with its own Minecraft version, mods, memory, Java args
* Downloads Minecraft, libraries, assets, Fabric Loader and Fabric API automatically
* Downloads a matching Java runtime (Eclipse Temurin) if yours is too old
* Mod manager: search Modrinth, install with required dependencies, enable/disable/remove
* Microsoft account sign-in (device-code flow). Only accounts that own
  Minecraft: Java Edition can sign in and launch the game.

Requires Python 3.8+ with tkinter. No third-party packages.
Run:  python fabric_launcher.py

MICROSOFT SIGN-IN
  Uses the Azure app ID in CLIENT_ID below. Mojang must approve the app before the
  Minecraft login step works: https://aka.ms/AppRegInfo
  The Azure app must allow personal Microsoft accounts and "Allow public client flows" = Yes.
"""
import base64
import hashlib
import html
import json
import os
import platform
import queue
import re
import shlex
import shutil
import ssl
import subprocess
import tarfile
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import socket
import uuid
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except ImportError:      # Tk is not installed: the command-line mode (--cli) still works without it
    import types as _types

    class _NoTk:
        def __init__(self, *a, **k):
            raise RuntimeError("Tk is not available on this system.")

    class _TclError(Exception):
        pass

    def _tk_stub(name):
        m = _types.ModuleType(name)
        m.__getattr__ = lambda attr: _TclError if attr == "TclError" else type(attr, (_NoTk,), {})
        return m
    tk, messagebox, ttk = _tk_stub("tkinter"), _tk_stub("messagebox"), _tk_stub("ttk")

# --------------------------------------------------------------------------
# Constants / paths
# --------------------------------------------------------------------------
APP_NAME = "Spectra Launcher"
APP_SLUG = "SpectraLauncher"
APP_VERSION = "2.9"
CLIENT_ID = "952311fd-b915-41d2-8183-9c3b425d7d3c"
UA = f"{APP_SLUG}/{APP_VERSION} (open-source launcher)"
MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
FABRIC_META = "https://meta.fabricmc.net/v2"
FABRIC_MAVEN = "https://maven.fabricmc.net/"
ASSET_URL = "https://resources.download.minecraft.net"
MODRINTH = "https://api.modrinth.com/v2"
FABRIC_API_SLUG = "fabric-api"
QUILT_META = "https://meta.quiltmc.org/v3"
FORGE_PROMOS = "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json"
FORGE_MAVEN = "https://maven.minecraftforge.net"
NEOFORGE_MAVEN = "https://maven.neoforged.net/releases"
NEOFORGE_VERSIONS = "https://maven.neoforged.net/api/maven/versions/releases/net/neoforged/neoforge"
LOADERS = {"vanilla": "Vanilla", "fabric": "Fabric", "quilt": "Quilt", "forge": "Forge", "neoforge": "NeoForge"}
LOADER_INFO = {
    "vanilla": "Plain Minecraft with no mods.",
    "fabric": "Lightweight and fast-updating. Fabric API is kept up to date for you.",
    "quilt": "A community fork of Fabric. It can also run most Fabric mods.",
    "forge": "The long-standing loader with a huge catalog of mods and modpacks.",
    "neoforge": "The modern community fork of Forge, for Minecraft 1.20.2 and newer.",
}
NOWIN = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _os_name():
    return {"Windows": "windows", "Darwin": "osx"}.get(platform.system(), "linux")


OS = _os_name()
MACHINE = platform.machine().lower()
IS_ARM64 = MACHINE in ("arm64", "aarch64")
IS_X86_32 = MACHINE in ("i386", "i686", "x86")


def default_root() -> Path:
    if OS == "windows":
        base = Path(os.environ.get("APPDATA", Path.home()))
    elif OS == "osx":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".local" / "share"
    return base / APP_SLUG


ROOT = default_root()
LIBS = ROOT / "libraries"
ASSETS = ROOT / "assets"
VERSIONS = ROOT / "versions"
INSTANCES = ROOT / "instances"
RUNTIME = ROOT / "runtime"
CONFIG = ROOT / "launcher_config.json"
ACCOUNTS = ROOT / "accounts.json"


# --------------------------------------------------------------------------
# TLS certificates
# Python from python.org on macOS ships without trusted root certificates until the
# user runs "Install Certificates.command". Load a CA bundle ourselves so downloads
# work out of the box. Certificate verification always stays ON.
# --------------------------------------------------------------------------
CA_BUNDLES = (
    "/etc/ssl/cert.pem",                      # macOS system bundle
    "/private/etc/ssl/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",     # Debian/Ubuntu
    "/etc/pki/tls/certs/ca-bundle.crt",       # Fedora/RHEL
    "/etc/ssl/ca-bundle.pem",                 # openSUSE
)


def make_ssl_context():
    try:
        import certifi  # optional; used if installed
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        pass
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs():
        for p in CA_BUNDLES:
            if os.path.exists(p):
                try:
                    ctx.load_verify_locations(cafile=p)
                    break
                except (ssl.SSLError, OSError):
                    continue
    return ctx


urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.HTTPSHandler(context=make_ssl_context())))


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:  # noqa: BLE001
        return default


def save_json(path, data, private=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    if private and os.name != "nt":
        try:
            path.chmod(0o600)
        except OSError:
            pass


def open_path(p):
    p = Path(p)
    p.mkdir(parents=True, exist_ok=True)
    if OS == "windows":
        os.startfile(str(p))  # noqa: S606
    elif OS == "osx":
        subprocess.Popen(["open", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p)])


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def http_get(url, timeout=60):
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise IOError(f"Failed to download {url}: {last}")


_CACHEABLE_HOSTS = ("piston-meta.mojang.com", "launchermeta.mojang.com", "meta.fabricmc.net", "meta.quiltmc.org",
                    "piston-data.mojang.com")
_NET_DOWN_UNTIL = 0.0


def get_json(url):
    """GET json. Version and loader metadata is remembered, so an installed game still starts when the
    connection is down (and starts quickly: after one failure we stop waiting on the network for a minute)."""
    global _NET_DOWN_UNTIL
    host = urllib.parse.urlparse(url).hostname or ""
    cache = None
    if host in _CACHEABLE_HOSTS:
        cache = ROOT / "cache" / (hashlib.sha1(url.encode()).hexdigest() + ".json")
        if time.time() < _NET_DOWN_UNTIL and cache.is_file():
            return json.loads(cache.read_text("utf-8"))
    try:
        text = http_get(url, 30)
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        if cache is not None and cache.is_file():
            _NET_DOWN_UNTIL = time.time() + 60
            return json.loads(cache.read_text("utf-8"))
        raise
    if cache is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(text if isinstance(text, str) else text.decode("utf-8"), "utf-8")
            os.replace(tmp, cache)
        except OSError:
            pass
    return data


def http_json(url, data=None, form=False, headers=None, timeout=30):
    """Single request returning (status, parsed_json). Never raises on HTTP errors."""
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    body = None
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, {"raw": raw.decode("utf-8", "replace")}


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_VERIFIED = None
_VERIFIED_LOCK = threading.Lock()
_VERIFIED_DIRTY = False


def _verified_load():
    global _VERIFIED
    if _VERIFIED is None:
        try:
            data = json.loads((ROOT / "verified.json").read_text("utf-8"))
            _VERIFIED = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _VERIFIED = {}
    return _VERIFIED


def _verified_ok(dest, sha1):
    """Already hashed once and the file hasn't changed since (same size and modification time)?"""
    try:
        st = dest.stat()
        with _VERIFIED_LOCK:
            return _verified_load().get(str(dest)) == [st.st_size, st.st_mtime_ns, sha1]
    except OSError:
        return False


def _verified_mark(dest, sha1):
    global _VERIFIED_DIRTY
    try:
        st = dest.stat()
    except OSError:
        return
    with _VERIFIED_LOCK:
        _verified_load()[str(dest)] = [st.st_size, st.st_mtime_ns, sha1]
        _VERIFIED_DIRTY = True


def flush_verified():
    global _VERIFIED_DIRTY
    with _VERIFIED_LOCK:
        if not _VERIFIED_DIRTY or _VERIFIED is None:
            return
        data = _VERIFIED
        if len(data) > 60000:          # keep the file small; entries are cheap to rebuild
            for k in list(data)[:len(data) - 40000]:
                del data[k]
        try:
            tmp = ROOT / "verified.json.tmp"
            tmp.write_text(json.dumps(data), "utf-8")
            os.replace(tmp, ROOT / "verified.json")
            _VERIFIED_DIRTY = False
        except OSError:
            pass


def download(url, dest, sha1=None, size=None):
    """Download url -> dest unless a valid copy exists. Returns True if downloaded."""
    dest = Path(dest)
    if dest.exists():
        if sha1:
            if _verified_ok(dest, sha1):
                return False
            if sha1_of(dest) == sha1:
                _verified_mark(dest, sha1)
                return False
        elif size is None or dest.stat().st_size == size:
            return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = http_get(url)
    if sha1 and hashlib.sha1(data).hexdigest() != sha1:
        raise IOError(f"Checksum mismatch for {url}")
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    if sha1:
        _verified_mark(dest, sha1)
    return True


# --------------------------------------------------------------------------
# Mojang rules / maven helpers
# --------------------------------------------------------------------------
def _arch_match(arch):
    if arch == "x86":
        return IS_X86_32
    if arch == "arm64":
        return IS_ARM64
    return True


def _rule_matches(rule):
    if "features" in rule and any(rule["features"].values()):
        return False  # we enable no optional features (demo, custom resolution...)
    o = rule.get("os")
    if o:
        if "name" in o and o["name"] != OS:
            return False
        if "arch" in o and not _arch_match(o["arch"]):
            return False
    return True


def rules_ok(rules):
    if not rules:
        return True
    allowed = False
    for r in rules:
        if _rule_matches(r):
            allowed = r.get("action") == "allow"
    return allowed


def maven_path(name):
    ext = "jar"
    if "@" in name:
        name, ext = name.split("@", 1)
    p = name.split(":")
    g, a, v = p[0], p[1], p[2]
    c = p[3] if len(p) > 3 else None
    fn = f"{a}-{v}" + (f"-{c}" if c else "") + f".{ext}"
    return f"{g.replace('.', '/')}/{a}/{v}/{fn}"


def lib_key(name):
    p = name.split("@")[0].split(":")
    return ":".join([p[0], p[1], p[3] if len(p) > 3 else ""])


# --------------------------------------------------------------------------
# Java detection / download
# --------------------------------------------------------------------------
def java_major(exe):
    try:
        r = subprocess.run([str(exe), "-version"], capture_output=True, text=True,
                           timeout=20, creationflags=NOWIN)
        m = re.search(r'version "(\d+)(?:\.(\d+))?', r.stderr + r.stdout)
        if not m:
            return None
        a = int(m.group(1))
        return int(m.group(2) or 0) if a == 1 else a
    except Exception:  # noqa: BLE001
        return None


def find_java_in(folder: Path):
    exe = "java.exe" if OS == "windows" else "java"
    for p in folder.rglob(exe):
        if p.parent.name == "bin" and p.is_file():
            return p
    return None


# --------------------------------------------------------------------------
# Instances
# --------------------------------------------------------------------------
def list_instances():
    out = []
    for f in sorted(INSTANCES.glob("*/instance.json")):
        d = load_json(f, None)
        if d and d.get("id"):
            out.append(d)
    return out


def save_instance(inst):
    save_json(INSTANCES / inst["id"] / "instance.json", inst)


def new_instance_id(name):
    base = re.sub(r"[^\w]+", "-", name).strip("-").lower() or "instance"
    cand, n = base, 2
    while (INSTANCES / cand).exists():
        cand = f"{base}-{n}"
        n += 1
    return cand


def game_dir_of(inst):
    return INSTANCES / inst["id"] / "minecraft"


# --------------------------------------------------------------------------
# Microsoft / Xbox / Minecraft authentication (device-code flow)
# --------------------------------------------------------------------------
MS_BASE = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
MS_SCOPE = "XboxLive.signin offline_access"
XERR = {
    2148916233: "This Microsoft account has no Xbox account. Sign in once at minecraft.net to create one.",
    2148916235: "Xbox Live is not available in your country/region.",
    2148916236: "This account needs adult verification on the Xbox page.",
    2148916237: "This account needs adult verification on the Xbox page.",
    2148916238: "This is a child account; add it to a Microsoft Family and allow multiplayer first.",
}


class AuthError(Exception):
    pass


class MSAuth:
    def __init__(self, client_id=CLIENT_ID):
        self.cid = client_id

    def start_device(self):
        st, j = http_json(f"{MS_BASE}/devicecode", {"client_id": self.cid, "scope": MS_SCOPE}, form=True)
        if st != 200:
            raise AuthError(j.get("error_description") or str(j))
        return j

    def poll_device(self, dc, cancel):
        interval = int(dc.get("interval", 5))
        deadline = time.time() + int(dc.get("expires_in", 900))
        while time.time() < deadline:
            for _ in range(interval * 2):
                if cancel.is_set():
                    raise AuthError("Sign-in cancelled.")
                time.sleep(0.5)
            st, j = http_json(f"{MS_BASE}/token", {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": self.cid, "device_code": dc["device_code"]}, form=True)
            if st == 200:
                return j
            err = j.get("error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            raise AuthError(j.get("error_description") or err or str(j))
        raise AuthError("Sign-in timed out.")

    def refresh(self, refresh_token):
        st, j = http_json(f"{MS_BASE}/token", {
            "grant_type": "refresh_token", "client_id": self.cid,
            "refresh_token": refresh_token, "scope": MS_SCOPE}, form=True)
        if st != 200:
            raise AuthError("Your Microsoft session expired. Please sign in again from Accounts.")
        return j

    def minecraft_account(self, tok):
        """Exchange a Microsoft token response for a Minecraft account dict.
        Fails unless the account owns Minecraft: Java Edition."""
        st, x = http_json("https://user.auth.xboxlive.com/user/authenticate", {
            "Properties": {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com",
                           "RpsTicket": "d=" + tok["access_token"]},
            "RelyingParty": "http://auth.xboxlive.com", "TokenType": "JWT"})
        if st != 200:
            raise AuthError("Xbox Live sign-in failed.")
        xbl = x["Token"]
        st, x = http_json("https://xsts.auth.xboxlive.com/xsts/authorize", {
            "Properties": {"SandboxId": "RETAIL", "UserTokens": [xbl]},
            "RelyingParty": "rp://api.minecraftservices.com/", "TokenType": "JWT"})
        if st != 200:
            raise AuthError(XERR.get(x.get("XErr"), f"Xbox authorization failed ({x.get('XErr')})."))
        xsts, uhs = x["Token"], x["DisplayClaims"]["xui"][0]["uhs"]
        st, m = http_json("https://api.minecraftservices.com/authentication/login_with_xbox",
                          {"identityToken": f"XBL3.0 x={uhs};{xsts}"})
        if st != 200:
            raise AuthError("Minecraft login failed. This launcher may not be approved by Mojang yet. "
                            f"Details: {m.get('errorMessage') or m.get('error') or st}")
        mc_token = m["access_token"]
        st, p = http_json("https://api.minecraftservices.com/minecraft/profile",
                          headers={"Authorization": "Bearer " + mc_token})
        if st == 404:
            raise AuthError("This Microsoft account does not own Minecraft: Java Edition.")
        if st != 200:
            raise AuthError("Could not read your Minecraft profile.")
        return {"type": "msa", "username": p["name"], "uuid": p["id"],
                "access_token": mc_token,
                "expires_at": time.time() + int(m.get("expires_in", 86400)),
                "refresh_token": tok.get("refresh_token", "")}


def acct_key(a):
    return f"{a['type']}:{a.get('uuid') or a['username']}"


def acct_label(a):
    return a["username"]


# --------------------------------------------------------------------------
# Modrinth
# --------------------------------------------------------------------------
def loader_of(inst):
    l = inst.get("loader", "fabric")
    return l if l in LOADERS else "fabric"


def loader_label(inst):
    return LOADERS[loader_of(inst)]


def modrinth_loaders(loader):
    return {"fabric": ["fabric"], "quilt": ["quilt", "fabric"], "forge": ["forge"],
            "neoforge": ["neoforge"]}.get(loader, [])


def _vkey(v):
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v))


def neoforge_mc(v):
    """NeoForge 21.1.172 -> Minecraft 1.21.1 (21.0.x -> 1.21)."""
    p = v.split("-")[0].split(".")
    try:
        major, minor = int(p[0]), int(p[1])
    except (ValueError, IndexError):
        return None
    if major < 26:
        return "1.%d%s" % (major, "" if minor == 0 else ".%d" % minor)
    return "%d.%d" % (major, minor)


def forge_version_for(mc):
    promos = get_json(FORGE_PROMOS).get("promos", {})
    return promos.get(f"{mc}-recommended") or promos.get(f"{mc}-latest")


def neoforge_version_for(mc):
    vs = [v for v in get_json(NEOFORGE_VERSIONS).get("versions", []) if neoforge_mc(v) == mc]
    stable = [v for v in vs if not re.search(r"alpha|beta|snapshot", v)]
    pool = sorted(stable or vs, key=_vkey)
    return pool[-1] if pool else None


def list_game_versions(loader):
    """[(minecraft version, is_release)] newest first, for versions this launcher can start (1.7.10+)."""
    if loader in ("fabric", "quilt"):
        meta = FABRIC_META if loader == "fabric" else QUILT_META
        return [(v["version"], v["stable"]) for v in get_json(f"{meta}/versions/game")]
    out = []
    for v in get_json(MANIFEST_URL)["versions"]:
        out.append((v["id"], v["type"] == "release"))
        if v["id"] == "1.7.10":
            break
    if loader == "vanilla":
        return out
    if loader == "forge":
        have = {k.rsplit("-", 1)[0] for k in get_json(FORGE_PROMOS).get("promos", {})}
    else:
        have = {neoforge_mc(v) for v in get_json(NEOFORGE_VERSIONS).get("versions", [])}
    return [(v, s) for v, s in out if v in have and s]


def install_project(mc, project, mods_dir: Path, installed: dict, log, seen=None, loader="fabric"):
    """Install the newest build of a Modrinth project for this loader + required deps.
    `installed` maps project_id -> filename and is updated in place."""
    seen = seen if seen is not None else set()
    if project in seen:
        return
    seen.add(project)
    q = urllib.parse.urlencode({"game_versions": json.dumps([mc]), "loaders": json.dumps(modrinth_loaders(loader))})
    versions = get_json(f"{MODRINTH}/project/{project}/version?{q}")
    if not versions:
        log(f"No {LOADERS.get(loader, loader)} build of '{project}' for Minecraft {mc}.")
        return
    pick = next((v for v in versions if v.get("version_type") == "release"), versions[0])
    f = next((x for x in pick["files"] if x.get("primary")), pick["files"][0])
    pid = pick["project_id"]
    seen.add(pid)
    mods_dir.mkdir(parents=True, exist_ok=True)
    old = installed.get(pid)
    if old and old != f["filename"]:
        for suffix in ("", ".disabled"):
            p = mods_dir / (old + suffix)
            if p.exists():
                p.unlink()
    new = download(f["url"], mods_dir / f["filename"], f["hashes"].get("sha1"), f.get("size"))
    installed[pid] = f["filename"]
    log(f"{pick.get('name') or project}: {f['filename']} " + ("downloaded." if new else "up to date."))
    for d in pick.get("dependencies", []):
        if d.get("dependency_type") == "required" and d.get("project_id"):
            install_project(mc, d["project_id"], mods_dir, installed, log, seen, loader)


# --------------------------------------------------------------------------
# Modpacks, extra content (resource packs / shaders / datapacks), instance tools
# --------------------------------------------------------------------------
CONTENT_KINDS = {  # Modrinth project type -> (label, folder inside the game directory)
    "resourcepack": ("Resource packs", "resourcepacks"),
    "shader": ("Shaders", "shaderpacks"),
}


def mc_at_least(mc, major, minor):
    m = re.match(r"(\d+)\.(\d+)", mc)
    return True if not m else (int(m.group(1)), int(m.group(2))) >= (major, minor)


def fmt_playtime(s):
    s = int(s or 0)
    if s < 60:
        return "not played yet" if s == 0 else "under a minute"
    h, m = divmod(s // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def _safe_dest(base: Path, rel: str):
    """Resolve rel inside base, refusing paths that escape it (zip-slip)."""
    base = base.resolve()
    dest = (base / rel).resolve()
    if dest != base and base not in dest.parents:
        raise IOError(f"Unsafe path in archive: {rel}")
    return dest


def pick_version(versions):
    return next((v for v in versions if v.get("version_type") == "release"), versions[0])


def install_content(mc, project, dest_dir: Path, log):
    """Download the newest release of a Modrinth resource pack / shader / datapack. Returns the file name."""
    q = urllib.parse.urlencode({"game_versions": json.dumps([mc])})
    versions = get_json(f"{MODRINTH}/project/{project}/version?{q}")
    if not versions:
        log(f"No build of '{project}' for Minecraft {mc}.")
        return None
    pick = pick_version(versions)
    f = next((x for x in pick["files"] if x.get("primary")), pick["files"][0])
    dest_dir.mkdir(parents=True, exist_ok=True)
    new = download(f["url"], dest_dir / f["filename"], f["hashes"].get("sha1"), f.get("size"))
    log(f"{pick.get('name') or project}: {f['filename']} " + ("downloaded." if new else "already installed."))
    return f["filename"]


def install_mrpack(path, log, progress=None):
    """Create an instance from a Modrinth modpack (.mrpack). Returns the new instance."""
    path = Path(path)
    with zipfile.ZipFile(path) as z:
        try:
            idx = json.loads(z.read("modrinth.index.json"))
        except KeyError:
            raise IOError("This is not a Modrinth modpack (modrinth.index.json is missing).")
        deps = idx.get("dependencies", {})
        mc = deps.get("minecraft")
        if not mc:
            raise IOError("The modpack does not say which Minecraft version it uses.")
        loader, lv = "vanilla", None
        for key, name in (("fabric-loader", "fabric"), ("quilt-loader", "quilt"), ("forge", "forge"),
                          ("neoforge", "neoforge")):
            if key in deps:
                loader, lv = name, deps[key]
        name = idx.get("name") or path.stem
        files = [f for f in idx.get("files", []) if (f.get("env") or {}).get("client") != "unsupported"]
        inst = {"id": new_instance_id(name), "name": name, "version": mc, "loader": loader,
                "ram_gb": 6 if len(files) > 60 else 4, "java": "", "jvm_args": "", "auto_fabric_api": False,
                "mods": {}, "modpack": {"name": name, "version": idx.get("versionId", ""),
                                        "files": [f["path"] for f in files]}}
        if lv:
            inst["loader_version"] = lv
        gdir = game_dir_of(inst)
        gdir.mkdir(parents=True, exist_ok=True)
        log(f"Installing modpack '{name}' (Minecraft {mc}, {LOADERS[loader]}, {len(files)} files)...")
        jobs = []
        for f in files:
            dest = _safe_dest(gdir, f["path"])
            jobs.append((f["downloads"], dest, f.get("hashes", {}).get("sha1"), f.get("fileSize")))

        def fetch(job):
            urls, dest, sha1, size = job
            last = None
            for u in urls:
                try:
                    download(u, dest, sha1, size)
                    return
                except Exception as e:  # noqa: BLE001
                    last = e
            raise IOError(f"Could not download {dest.name}: {last}")
        done = 0
        with ThreadPoolExecutor(8) as ex:
            for fut in as_completed([ex.submit(fetch, j) for j in jobs]):
                fut.result()
                done += 1
                if progress and (done % 3 == 0 or done == len(jobs)):
                    progress(done, len(jobs), "Modpack files")
        for prefix in ("overrides/", "client-overrides/"):
            for info in z.infolist():
                if info.filename.startswith(prefix) and not info.is_dir():
                    dest = _safe_dest(gdir, info.filename[len(prefix):])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
    found = modrinth_lookup_by_file(path)
    if found:
        inst["modpack"].update(source="modrinth", project=found["project"], version_id=found["version_id"],
                               version_number=found["version_number"])
    save_instance(inst)
    log(f"Modpack '{name}' is ready.")
    return inst


def install_modrinth_pack(project, log, progress=None):
    versions = get_json(f"{MODRINTH}/project/{project}/version")
    if not versions:
        raise IOError("This modpack has no downloadable versions.")
    pick = pick_version(versions)
    f = next((x for x in pick["files"] if x["filename"].endswith(".mrpack")), None)
    if not f:
        raise IOError("This modpack is not in the Modrinth (.mrpack) format.")
    dest = ROOT / "packs" / f["filename"]
    download(f["url"], dest, f["hashes"].get("sha1"), f.get("size"))
    inst = install_mrpack(dest, log, progress)
    inst["modpack"].update(source="modrinth", project=project, version_id=pick["id"],
                           version_number=pick.get("version_number", ""))
    save_instance(inst)
    return inst


# --------------------------------------------------------------------------
# Performance: curated performance mods and a tuned set of Java flags
# --------------------------------------------------------------------------
PERF_MODS = {   # Modrinth project slugs, per loader
    "fabric": ["sodium", "lithium", "ferrite-core", "modernfix", "immediatelyfast", "entityculling", "dynamic-fps"],
    "quilt": ["sodium", "lithium", "ferrite-core", "modernfix", "immediatelyfast", "entityculling", "dynamic-fps"],
    "neoforge": ["sodium", "lithium", "ferrite-core", "modernfix", "immediatelyfast", "entityculling"],
    "forge": ["embeddium", "ferrite-core", "modernfix", "entityculling"],
}
# "Maximum" adds mods that spread chunk generation over more cores and speed up lighting and culling. They change how
# the game computes things, so they're opt-in; each is skipped (with a note) if it has no build for this version.
PERF_MODS_MAX = {
    "fabric": ["c2me-fabric", "scalablelux", "noisium", "moreculling"],
}
PERF_JVM = ("-XX:+UseG1GC -XX:+ParallelRefProcEnabled -XX:MaxGCPauseMillis=50 -XX:+UnlockExperimentalVMOptions "
            "-XX:+DisableExplicitGC -XX:G1NewSizePercent=20 -XX:G1ReservePercent=20 -XX:G1HeapRegionSize=16M "
            "-XX:+PerfDisableSharedMem")


def install_perf_mods(inst, log, level="balanced"):
    """Install the curated performance mods for this instance's loader (plus their required dependencies).
    level 'max' also adds PERF_MODS_MAX. Returns {'installed': [...], 'failed': [(slug, reason)], 'level': ...}."""
    loader = loader_of(inst)
    slugs = list(PERF_MODS.get(loader) or [])
    if not slugs:
        raise IOError("Vanilla instances can't use performance mods. Create a Fabric, Quilt, Forge or NeoForge instance.")
    if level == "max":
        slugs += PERF_MODS_MAX.get(loader, [])
    mods = inst.setdefault("mods", {})
    seen = set()
    report = {"installed": [], "failed": [], "level": level}
    for slug in slugs:
        try:
            install_project(inst["version"], slug, game_dir_of(inst) / "mods", mods, log, seen, loader)
            report["installed"].append(slug)
        except Exception as e:  # noqa: BLE001
            report["failed"].append((slug, str(e)))
            log(f"WARNING: could not install {slug}: {e}")
    inst["perf_flags"] = True
    inst["perf_level"] = "max" if level == "max" and PERF_MODS_MAX.get(loader) else "balanced"
    save_instance(inst)
    return report


# --------------------------------------------------------------------------
# CurseForge (needs the user's own API key) and imports from other launchers
# --------------------------------------------------------------------------
CURSEFORGE = "https://api.curseforge.com/v1"
CF_GAME = 432
CF_CLASS = {"mods": 6, "modpack": 4471, "resourcepack": 12, "shader": 6552, "datapack": 6945}
CF_FOLDER = {6: "mods", 12: "resourcepacks", 6552: "shaderpacks"}
CF_LOADER = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_KEY = os.environ.get("SPECTRA_CURSEFORGE_KEY", "").strip()


class CFBlocked(IOError):
    """The author turned off third-party downloads for this file."""


def set_cf_key(key):
    global CF_KEY
    CF_KEY = (key or "").strip()


def cf_request(path, params=None, data=None):
    if not CF_KEY:
        raise IOError("Add your CurseForge API key in Settings first.")
    url = CURSEFORGE + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    status, body = http_json(url, data=data, headers={"x-api-key": CF_KEY}, timeout=40)
    if status in (401, 403):
        raise IOError("CurseForge rejected the API key. Check it in Settings.")
    if status == 429:
        raise IOError("CurseForge is rate limiting requests. Try again in a minute.")
    if status >= 400:
        raise IOError(f"CurseForge returned error {status}.")
    return body


def cf_search(kind, query, mc=None, loader=None, limit=25):
    p = {"gameId": CF_GAME, "classId": CF_CLASS[kind], "searchFilter": query, "sortField": 2, "sortOrder": "desc",
         "pageSize": limit}
    if mc and kind != "modpack":
        p["gameVersion"] = mc
    if kind == "mods" and loader in CF_LOADER:
        p["modLoaderType"] = CF_LOADER[loader]
    out = []
    for m in cf_request("/mods/search", p).get("data", []):
        out.append({"id": str(m["id"]), "title": m["name"], "downloads": int(m.get("downloadCount", 0)),
                    "description": m.get("summary", ""), "blocked": m.get("allowModDistribution") is False,
                    "url": (m.get("links") or {}).get("websiteUrl", ""),
                    "icon": (m.get("logo") or {}).get("thumbnailUrl") or "",
                    "author": ((m.get("authors") or [{}])[0] or {}).get("name", ""), "cats": [],
                    "mc": ""})
    return out


def cf_files(mod_id, mc=None, loader=None):
    """Newest-first list of client files for a project that match the Minecraft version and loader."""
    kinds = [None]
    if loader in CF_LOADER:
        kinds = [CF_LOADER[loader]] + ([CF_LOADER["fabric"]] if loader == "quilt" else [])
    for lt in kinds:
        p = {"pageSize": 50}
        if mc:
            p["gameVersion"] = mc
        if lt:
            p["modLoaderType"] = lt
        files = [f for f in cf_request(f"/mods/{mod_id}/files", p).get("data", []) if not f.get("isServerPack")]
        if files:
            return sorted(files, key=lambda f: f.get("fileDate", ""), reverse=True)
    return []


def cf_pick(files):
    return next((f for f in files if f.get("releaseType") == 1), files[0]) if files else None


def cf_site(mod_id):
    try:
        return (cf_request(f"/mods/{mod_id}").get("data", {}).get("links") or {}).get("websiteUrl", "")
    except IOError:
        return ""


def cf_download_file(f, dest_dir: Path, mod_id=None):
    url = f.get("downloadUrl")
    if not url:
        raise CFBlocked(f"{f.get('fileName', 'This file')} can't be downloaded by launchers because its author "
                        f"turned off third-party downloads. Get it from {cf_site(mod_id) if mod_id else 'CurseForge'}"
                        f" and drop it into the {dest_dir.name} folder.")
    sha1 = next((h["value"] for h in f.get("hashes", []) if h.get("algo") == 1), None)
    return download(url, dest_dir / f["fileName"], sha1, f.get("fileLength"))


def cf_install_mod(mc, mod_id, mods_dir: Path, installed: dict, log, seen=None, loader="fabric"):
    """Install the newest build of a CurseForge project plus its required dependencies."""
    seen = seen if seen is not None else set()
    mod_id = str(mod_id)
    if mod_id in seen:
        return
    seen.add(mod_id)
    f = cf_pick(cf_files(mod_id, mc, loader))
    if not f:
        log(f"No {LOADERS.get(loader, loader)} build of CurseForge project {mod_id} for Minecraft {mc}.")
        return
    mods_dir.mkdir(parents=True, exist_ok=True)
    key = f"cf:{mod_id}"
    old = installed.get(key)
    try:
        if old and old != f["fileName"]:
            for suffix in ("", ".disabled"):
                p = mods_dir / (old + suffix)
                if p.exists():
                    p.unlink()
        new = cf_download_file(f, mods_dir, mod_id)
    except CFBlocked as e:
        log(f"WARNING: {e}")
        return
    installed[key] = f["fileName"]
    log(f"{f.get('displayName') or mod_id}: {f['fileName']} " + ("downloaded." if new else "up to date."))
    for d in f.get("dependencies", []):
        if d.get("relationType") == 3:
            cf_install_mod(mc, d["modId"], mods_dir, installed, log, seen, loader)


def cf_install_content(mc, mod_id, dest_dir: Path, log):
    """Resource pack / shader / datapack from CurseForge. Returns the file name or None."""
    f = cf_pick(cf_files(mod_id, mc))
    if not f:
        log(f"No build of CurseForge project {mod_id} for Minecraft {mc}.")
        return None
    try:
        new = cf_download_file(f, dest_dir, mod_id)
    except CFBlocked as e:
        log(f"WARNING: {e}")
        return None
    log(f"{f.get('displayName') or mod_id}: {f['fileName']} " + ("downloaded." if new else "already installed."))
    return f["fileName"]


def _chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def cf_loader_from_id(loader_id):
    """'forge-47.2.0' -> ('forge', '47.2.0')."""
    name, _, ver = (loader_id or "").partition("-")
    return (name, ver) if name in CF_LOADER else ("vanilla", None)


def install_cf_pack(path, log, progress=None):
    """Create an instance from a CurseForge modpack zip (manifest.json + overrides). Returns the instance.
    Files whose authors forbid third-party downloads are listed in inst['pending_manual']."""
    path = Path(path)
    with zipfile.ZipFile(path) as z:
        try:
            man = json.loads(z.read("manifest.json"))
        except KeyError:
            raise IOError("This is not a CurseForge modpack (manifest.json is missing).")
        mc = (man.get("minecraft") or {}).get("version")
        if not mc:
            raise IOError("The modpack does not say which Minecraft version it uses.")
        loaders = (man.get("minecraft") or {}).get("modLoaders") or []
        pick = next((m for m in loaders if m.get("primary")), loaders[0] if loaders else {})
        loader, lv = cf_loader_from_id(pick.get("id"))
        name = man.get("name") or path.stem
        entries = [f for f in man.get("files", []) if f.get("required", True)]
        inst = {"id": new_instance_id(name), "name": name, "version": mc, "loader": loader,
                "ram_gb": 6 if len(entries) > 60 else 4, "java": "", "jvm_args": "", "auto_fabric_api": False,
                "mods": {}, "modpack": {"name": name, "version": str(man.get("version", "")), "source": "curseforge"}}
        if lv:
            inst["loader_version"] = lv
        gdir = game_dir_of(inst)
        gdir.mkdir(parents=True, exist_ok=True)
        log(f"Installing CurseForge pack '{name}' (Minecraft {mc}, {LOADERS[loader]}, {len(entries)} files)...")
        file_ids = [f["fileID"] for f in entries]
        mod_ids = sorted({f["projectID"] for f in entries})
        files, projects = {}, {}
        for part in _chunks(file_ids, 200):
            for f in cf_request("/mods/files", data={"fileIds": part}).get("data", []):
                files[f["id"]] = f
        for part in _chunks(mod_ids, 200):
            for m in cf_request("/mods", data={"modIds": part}).get("data", []):
                projects[m["id"]] = m
        jobs, pending = [], []
        for e in entries:
            f, proj = files.get(e["fileID"]), projects.get(e["projectID"], {})
            folder = CF_FOLDER.get(proj.get("classId"), "mods")
            site = (proj.get("links") or {}).get("websiteUrl", "")
            if not f:
                pending.append({"name": proj.get("name") or str(e["projectID"]), "folder": folder, "url": site,
                                "file": ""})
            elif not f.get("downloadUrl"):
                pending.append({"name": proj.get("name") or f.get("displayName", ""), "folder": folder, "url": site,
                                "file": f.get("fileName", "")})
            else:
                sha1 = next((h["value"] for h in f.get("hashes", []) if h.get("algo") == 1), None)
                jobs.append((f["downloadUrl"], _safe_dest(gdir, f"{folder}/{f['fileName']}"), sha1, f.get("fileLength")))

        def fetch(job):
            url, dest, sha1, size = job
            download(url, dest, sha1, size)
        done = 0
        with ThreadPoolExecutor(8) as ex:
            for fut in as_completed([ex.submit(fetch, j) for j in jobs]):
                fut.result()
                done += 1
                if progress and (done % 3 == 0 or done == len(jobs)):
                    progress(done, len(jobs), "Modpack files")
        prefix = (man.get("overrides") or "overrides").strip("/") + "/"
        for info in z.infolist():
            if info.filename.startswith(prefix) and not info.is_dir():
                dest = _safe_dest(gdir, info.filename[len(prefix):])
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
    if pending:
        inst["pending_manual"] = pending
        for p in pending:
            log(f"WARNING: {p['name']} can't be downloaded automatically. Get it from {p['url'] or 'CurseForge'} "
                f"and put it in the {p['folder']} folder.")
    save_instance(inst)
    log(f"Modpack '{name}' is ready" + (f" ({len(pending)} file(s) need a manual download)." if pending else "."))
    return inst


def install_cf_modpack(mod_id, log, progress=None):
    """Download the newest client file of a CurseForge modpack project and install it."""
    f = cf_pick(cf_files(mod_id))
    if not f:
        raise IOError("This modpack has no downloadable files.")
    dest = ROOT / "packs"
    cf_download_file(f, dest, mod_id)
    return install_cf_pack(dest / f["fileName"], log, progress)


# ---- other launchers: Prism / PolyMC / MultiMC and the CurseForge app
def _cfg_value(text, key):
    m = re.search(rf"^{re.escape(key)}=(.*)$", text, re.M)
    return m.group(1).strip() if m else ""


def read_prism_meta(cfg_text, pack_json):
    """-> (name, mc, loader, loader_version, ram_gb, jvm_args) from instance.cfg + mmc-pack.json."""
    mc, loader, lv = None, "vanilla", None
    for c in pack_json.get("components", []):
        uid, ver = c.get("uid"), c.get("version")
        if uid == "net.minecraft":
            mc = ver
        elif uid == "net.fabricmc.fabric-loader":
            loader, lv = "fabric", ver
        elif uid == "org.quiltmc.quilt-loader":
            loader, lv = "quilt", ver
        elif uid == "net.minecraftforge":
            loader, lv = "forge", ver
        elif uid == "net.neoforged":
            loader, lv = "neoforge", ver
    mem = _cfg_value(cfg_text, "MaxMemAlloc")
    ram = round(int(mem) / 1024, 1) if mem.isdigit() else 4
    return _cfg_value(cfg_text, "name") or "Imported instance", mc, loader, lv, ram, _cfg_value(cfg_text, "JvmArgs")


def _new_imported(name, mc, loader, lv, ram, jvm, source):
    inst = {"id": new_instance_id(name), "name": name, "version": mc, "loader": loader, "ram_gb": max(1, ram),
            "java": "", "jvm_args": jvm, "auto_fabric_api": False, "mods": {}, "modpack": {"name": name, "source": source}}
    if lv:
        inst["loader_version"] = lv
    return inst


def import_prism_zip(path, log=None):
    """Import an instance exported from Prism Launcher, PolyMC or MultiMC."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        cfg = next((n for n in names if n.endswith("instance.cfg") and n.count("/") <= 1), None)
        if not cfg:
            raise IOError("This is not a Prism/MultiMC instance export (instance.cfg is missing).")
        base = cfg[:-len("instance.cfg")]
        try:
            pack = json.loads(z.read(base + "mmc-pack.json"))
        except KeyError:
            raise IOError("The export has no mmc-pack.json, so the Minecraft version is unknown.")
        name, mc, loader, lv, ram, jvm = read_prism_meta(z.read(cfg).decode("utf-8", "replace"), pack)
        if not mc:
            raise IOError("The export does not say which Minecraft version it uses.")
        inst = _new_imported(name, mc, loader, lv, ram, jvm, "prism")
        gdir = game_dir_of(inst)
        gdir.mkdir(parents=True, exist_ok=True)
        for sub in (".minecraft/", "minecraft/"):
            if any(n.startswith(base + sub) for n in names):
                for info in z.infolist():
                    if info.filename.startswith(base + sub) and not info.is_dir():
                        dest = _safe_dest(gdir, info.filename[len(base + sub):])
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with z.open(info) as src, open(dest, "wb") as out:
                            shutil.copyfileobj(src, out)
                break
    save_instance(inst)
    if log:
        log(f"Imported '{name}' (Minecraft {mc}, {LOADERS[loader]}).")
    return inst


COPY_SKIP = shutil.ignore_patterns("logs", "crash-reports", ".cache", "minecraftinstance.json", "*.part")


def _launcher_roots():
    h = Path.home()
    appdata = Path(os.environ.get("APPDATA", h / "AppData" / "Roaming"))
    if OS == "windows":
        prism = [("Prism Launcher", appdata / "PrismLauncher"), ("PolyMC", appdata / "PolyMC")]
        cf = [h / "curseforge" / "minecraft" / "Instances"]
    elif OS == "osx":
        s = h / "Library" / "Application Support"
        prism = [("Prism Launcher", s / "PrismLauncher"), ("PolyMC", s / "PolyMC"), ("MultiMC", s / "MultiMC")]
        cf = [h / "Documents" / "curseforge" / "minecraft" / "Instances", h / "curseforge" / "minecraft" / "Instances"]
    else:
        d = h / ".local" / "share"
        prism = [("Prism Launcher", d / "PrismLauncher"), ("Prism Launcher", h / ".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher"),
                 ("PolyMC", d / "PolyMC"), ("MultiMC", d / "multimc")]
        cf = []
    return prism, cf


def scan_other_launchers():
    """Instances found in launchers installed on this computer: dicts with launcher/name/path/mc/loader/kind."""
    prism, cf = _launcher_roots()
    found = []
    for label, root in prism:
        inst_dir = root / "instances"
        if not inst_dir.is_dir():
            continue
        for d in sorted(inst_dir.iterdir()):
            try:
                if (d / "instance.cfg").is_file() and (d / "mmc-pack.json").is_file():
                    name, mc, loader, *_ = read_prism_meta((d / "instance.cfg").read_text(errors="replace"),
                                                           json.loads((d / "mmc-pack.json").read_text()))
                    found.append({"launcher": label, "name": name, "path": str(d), "mc": mc or "?",
                                  "loader": LOADERS[loader], "kind": "prism"})
            except (OSError, ValueError):
                pass
    for root in cf:
        if not root.is_dir():
            continue
        for d in sorted(root.iterdir()):
            try:
                j = json.loads((d / "minecraftinstance.json").read_text())
                loader, _ = cf_loader_from_id((j.get("baseModLoader") or {}).get("name"))
                found.append({"launcher": "CurseForge app", "name": j.get("name") or d.name, "path": str(d),
                              "mc": j.get("gameVersion", "?"), "loader": LOADERS[loader], "kind": "curseforge"})
            except (OSError, ValueError):
                pass
    return found


def import_launcher_instance(entry, log=None):
    """Copy an instance found by scan_other_launchers() into Spectra."""
    d = Path(entry["path"])
    if entry["kind"] == "prism":
        name, mc, loader, lv, ram, jvm = read_prism_meta((d / "instance.cfg").read_text(errors="replace"),
                                                        json.loads((d / "mmc-pack.json").read_text()))
        src = next((d / s for s in (".minecraft", "minecraft") if (d / s).is_dir()), None)
        inst = _new_imported(name, mc, loader, lv, ram, jvm, "prism")
    else:
        j = json.loads((d / "minecraftinstance.json").read_text())
        loader, lv = cf_loader_from_id((j.get("baseModLoader") or {}).get("name"))
        ram = round(int(j.get("allocatedMemory") or 4096) / 1024, 1)
        inst = _new_imported(j.get("name") or d.name, j["gameVersion"], loader, lv, ram, "", "curseforge")
        src = d
    if not src:
        raise IOError("Could not find this instance's game folder.")
    shutil.copytree(src, game_dir_of(inst), ignore=COPY_SKIP)
    save_instance(inst)
    if log:
        log(f"Imported '{inst['name']}' from {entry['launcher']}.")
    return inst


def detect_pack(path):
    """What kind of modpack/instance file is this? mrpack, curseforge, prism, spectra, or None."""
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "modrinth.index.json" in names:
                return "mrpack"
            if "spectra-export.json" in names:
                return "spectra"
            if "manifest.json" in names:
                return "curseforge"
            if any(n.endswith("instance.cfg") and n.count("/") <= 1 for n in names):
                return "prism"
    except zipfile.BadZipFile:
        pass
    return None


def import_any(path, log, progress=None):
    kind = detect_pack(path)
    if kind == "mrpack":
        return install_mrpack(path, log, progress)
    if kind == "curseforge":
        return install_cf_pack(path, log, progress)
    if kind == "prism":
        return import_prism_zip(path, log)
    if kind == "spectra":
        return import_instance_zip(path)
    raise IOError("Spectra can't read this file. It supports Modrinth (.mrpack), CurseForge, Prism/MultiMC/PolyMC "
                  "and Spectra exports.")


def duplicate_instance(inst, new_name):
    new = dict(inst)
    new.update(id=new_instance_id(new_name), name=new_name)
    for k in ("playtime_s", "last_played"):
        new.pop(k, None)
    shutil.copytree(INSTANCES / inst["id"], INSTANCES / new["id"],
                    ignore=shutil.ignore_patterns("logs", "crash-reports", "backups"))
    save_instance(new)
    return new


def export_instance(inst, dest_zip):
    root = INSTANCES / inst["id"]
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("spectra-export.json", json.dumps({"format": 1, "name": inst["name"]}))
        for p in root.rglob("*"):
            rel = p.relative_to(root)
            if p.is_file() and rel.parts[0] not in ("logs", "crash-reports", "backups"):
                z.write(p, str(rel).replace("\\", "/"))


def import_instance_zip(path):
    with zipfile.ZipFile(path) as z:
        if "spectra-export.json" not in z.namelist():
            raise IOError("This is not a Spectra instance export.")
        inst = json.loads(z.read("instance.json"))
        inst["id"] = new_instance_id(inst.get("name", "Imported"))
        root = INSTANCES / inst["id"]
        for info in z.infolist():
            if info.is_dir() or info.filename in ("spectra-export.json", "instance.json"):
                continue
            dest = _safe_dest(root, info.filename)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    save_instance(inst)
    return inst


def list_worlds(inst):
    saves = game_dir_of(inst) / "saves"
    if not saves.is_dir():
        return []
    return sorted(p.name for p in saves.iterdir() if (p / "level.dat").exists())


def backup_world(inst, world):
    src = game_dir_of(inst) / "saves" / world
    dest_dir = INSTANCES / inst["id"] / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{world}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for p in src.rglob("*"):
            if p.is_file() and p.name != "session.lock":
                z.write(p, str(Path(world) / p.relative_to(src)).replace("\\", "/"))
    return dest


def list_backups(inst):
    d = INSTANCES / inst["id"] / "backups"
    return sorted(d.glob("*.zip"), reverse=True) if d.is_dir() else []


def restore_backup(inst, zip_path):
    saves = game_dir_of(inst) / "saves"
    saves.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        names = {n.split("/")[0] for n in z.namelist() if n.strip("/")}
        for w in names:
            if (saves / w).exists():
                (saves / w).rename(saves / f"{w}-before-restore-{time.strftime('%H%M%S')}")
        for info in z.infolist():
            if info.is_dir():
                continue
            dest = _safe_dest(saves, info.filename)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    return sorted(names)


def list_screenshots(inst, limit=60):
    d = game_dir_of(inst) / "screenshots"
    if not d.is_dir():
        return []
    return sorted(d.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]


# --------------------------------------------------------------------------
# Core installer / launcher
# --------------------------------------------------------------------------
class Core:
    def __init__(self, log, progress):
        self.log = log
        self.progress = progress

    def download_all(self, jobs, label, workers=16):
        total = len(jobs)
        if not total:
            return
        done = 0
        with ThreadPoolExecutor(workers) as ex:
            futs = [ex.submit(download, *j) for j in jobs]
            for f in as_completed(futs):
                f.result()
                done += 1
                if done % 5 == 0 or done == total:
                    self.progress(done, total, label)
        flush_verified()

    def ensure_java(self, required, user_path):
        def fits(m):                       # what a Java *you* pick is allowed to be
            return bool(m) and (m == 8 if required <= 8 else m >= required)

        def exact(m):                      # what Spectra picks by itself: the version Minecraft was built for
            return bool(m) and m == required
        if user_path:
            m = java_major(user_path)
            if fits(m):
                return user_path
            self.log(f"Configured Java is {m or 'invalid'}, need {required}+; looking elsewhere.")
        managed = RUNTIME / str(required)
        if managed.exists():
            j = find_java_in(managed)
            if j and exact(java_major(j)):
                return str(j)
        cands = []
        if os.environ.get("JAVA_HOME"):
            cands.append(Path(os.environ["JAVA_HOME"]) / "bin" / ("java.exe" if OS == "windows" else "java"))
        w = shutil.which("java")
        if w:
            cands.append(w)
        for c in cands:
            if exact(java_major(c)):
                return str(c)
        # A newer Java on the system (say 25 for a game built for 21) can break mods and graphics, so
        # download the matching runtime instead of using it.
        return self.download_java(required, managed)

    def download_java(self, major, dest: Path):
        os_ = {"windows": "windows", "osx": "mac", "linux": "linux"}[OS]
        arch = "aarch64" if IS_ARM64 else ("x64" if not IS_X86_32 else "x32")
        url = (f"https://api.adoptium.net/v3/binary/latest/{major}/ga/{os_}/{arch}"
               f"/jre/hotspot/normal/eclipse")
        self.log(f"Downloading Java {major} runtime (one-time, ~50 MB)...")
        data = http_get(url, 300)
        dest.mkdir(parents=True, exist_ok=True)
        tmp = dest / "download.tmp"
        tmp.write_bytes(data)
        self.log("Extracting Java...")
        if data[:2] == b"PK":
            with zipfile.ZipFile(tmp) as z:
                z.extractall(dest)
        else:
            with tarfile.open(tmp) as t:
                t.extractall(dest)
        tmp.unlink()
        j = find_java_in(dest)
        if not j:
            raise IOError("Could not find java executable after extracting runtime.")
        if OS != "windows":
            j.chmod(0o755)
        return str(j)

    def install_forge_family(self, inst, loader, mc, java):
        """Run the official Forge/NeoForge installer once; returns the installed version id."""
        lv = inst.get("loader_version")
        if loader == "forge":
            lv = lv or forge_version_for(mc)
            url = f"{FORGE_MAVEN}/net/minecraftforge/forge/{mc}-{lv}/forge-{mc}-{lv}-installer.jar"
        else:
            lv = lv or neoforge_version_for(mc)
            url = f"{NEOFORGE_MAVEN}/net/neoforged/neoforge/{lv}/neoforge-{lv}-installer.jar"
        if not lv:
            raise IOError(f"{LOADERS[loader]} has no build for Minecraft {mc}.")
        inst["loader_version"] = lv
        jar = ROOT / "installers" / f"{loader}-{mc}-{lv}-installer.jar"
        self.log(f"Using {LOADERS[loader]} {lv}")
        download(url, jar)
        with zipfile.ZipFile(jar) as z:
            vid = json.loads(z.read("version.json"))["id"]
        vdir = VERSIONS / vid
        marker = vdir / ".spectra_installed"
        if not (marker.exists() and (vdir / f"{vid}.json").exists()):
            profiles = ROOT / "launcher_profiles.json"
            if not profiles.exists():
                profiles.write_text(json.dumps({"profiles": {}, "version": 3}))
            self.log(f"Installing {LOADERS[loader]} {lv} (one-time, this can take a few minutes)...")
            proc = subprocess.Popen([java, "-jar", str(jar), "--installClient", str(ROOT)], cwd=str(ROOT),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace", creationflags=NOWIN)
            tail = []
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    tail = (tail + [line])[-12:]
                    self.log(line)
            if proc.wait() != 0 or not (vdir / f"{vid}.json").exists():
                raise IOError(f"The {LOADERS[loader]} installer failed:\n" + "\n".join(tail[-6:]))
            marker.write_text(lv)
        return vid

    def prepare(self, inst, acct):
        if acct.get("type") != "msa" or not acct.get("access_token"):
            raise IOError("Please sign in with a Microsoft account that owns Minecraft: Java Edition.")
        mc = inst["version"]
        loader = loader_of(inst)
        self.log(f"Preparing '{inst['name']}' (Minecraft {mc}"
                 + ("" if loader == "vanilla" else f" + {LOADERS[loader]}") + ")...")

        manifest = get_json(MANIFEST_URL)
        entry = next((v for v in manifest["versions"] if v["id"] == mc), None)
        if not entry:
            raise IOError(f"Minecraft version {mc} not found in Mojang manifest.")
        vdir = VERSIONS / mc
        vdir.mkdir(parents=True, exist_ok=True)
        vjson_path = vdir / f"{mc}.json"
        download(entry["url"], vjson_path, entry.get("sha1"))
        vanilla = json.loads(vjson_path.read_text())

        client = vanilla["downloads"]["client"]
        client_jar = vdir / f"{mc}.jar"
        self.log("Checking Minecraft client...")
        download(client["url"], client_jar, client["sha1"], client["size"])

        required = vanilla.get("javaVersion", {}).get("majorVersion", 8)
        java = self.ensure_java(required, inst.get("java", "").strip())
        self.log(f"Java: {java}")

        profile, fid = None, mc
        if loader in ("fabric", "quilt"):
            meta = FABRIC_META if loader == "fabric" else QUILT_META
            loaders = get_json(f"{meta}/versions/loader/{mc}")
            if not loaders:
                raise IOError(f"{LOADERS[loader]} does not support Minecraft {mc}.")
            pick = next((l for l in loaders
                         if l["loader"].get("stable", "-" not in l["loader"]["version"])), loaders[0])
            lv = inst.get("loader_version") or pick["loader"]["version"]
            self.log(f"Using {LOADERS[loader]} Loader {lv}")
            profile = get_json(f"{meta}/versions/loader/{mc}/{lv}/profile/json")
            fid = profile["id"]
            fdir = VERSIONS / fid
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / f"{fid}.json").write_text(json.dumps(profile, indent=2))
        elif loader in ("forge", "neoforge"):
            fid = self.install_forge_family(inst, loader, mc, java)
            profile = json.loads((VERSIONS / fid / f"{fid}.json").read_text())

        jobs, cp, natives = [], {}, []
        for lib in vanilla["libraries"]:
            if not rules_ok(lib.get("rules")):
                continue
            dl = lib.get("downloads", {})
            if "natives" in lib:
                key = lib["natives"].get(OS)
                if key:
                    key = key.replace("${arch}", "32" if IS_X86_32 else "64")
                    c = dl.get("classifiers", {}).get(key)
                    if c:
                        p = LIBS / c["path"]
                        jobs.append((c["url"], p, c["sha1"], c["size"]))
                        natives.append((p, lib.get("extract", {}).get("exclude", [])))
            art = dl.get("artifact")
            if art:
                p = LIBS / art["path"]
                jobs.append((art["url"], p, art["sha1"], art["size"]))
                cp[lib_key(lib["name"])] = p
        for lib in (profile or {}).get("libraries", []):
            if not rules_ok(lib.get("rules")):
                continue
            art = lib.get("downloads", {}).get("artifact")
            if art:      # Forge / NeoForge style: explicit path + url (empty url = made by the installer)
                p = LIBS / art["path"]
                if art.get("url"):
                    jobs.append((art["url"], p, art.get("sha1"), art.get("size")))
                elif not p.exists():
                    self.log(f"WARNING: missing generated library {art['path']}")
            else:        # Fabric / Quilt (and old Forge) style: maven name + base url
                rel = maven_path(lib["name"])
                forge_like = loader in ("forge", "neoforge")
                base = lib.get("url") or ("https://libraries.minecraft.net/" if forge_like else FABRIC_MAVEN)
                p = LIBS / rel
                if not (forge_like and p.exists()):
                    jobs.append((base.rstrip("/") + "/" + rel, p, lib.get("sha1"), lib.get("size")))
            cp[lib_key(lib["name"])] = p
        self.log(f"Checking {len(jobs)} libraries...")
        self.download_all(jobs, "Libraries")

        natives_dir = vdir / "natives"
        natives_dir.mkdir(parents=True, exist_ok=True)
        stamp_file = natives_dir / ".spectra-stamp"
        stamp = json.dumps([[str(j), j.stat().st_size] for j, _ in natives])
        try:
            fresh_natives = stamp_file.read_text("utf-8") == stamp
        except OSError:
            fresh_natives = False
        for jar, excludes in ([] if fresh_natives else natives):
            with zipfile.ZipFile(jar) as z:
                for n in z.namelist():
                    if n.endswith("/") or any(n.startswith(e) for e in excludes):
                        continue
                    target = natives_dir / n
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(n) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        if not fresh_natives:
            stamp_file.write_text(stamp, "utf-8")

        ai = vanilla["assetIndex"]
        idx_path = ASSETS / "indexes" / f"{ai['id']}.json"
        download(ai["url"], idx_path, ai["sha1"])
        idx = json.loads(idx_path.read_text())
        objects = idx["objects"]
        ajobs = []
        for o in objects.values():
            h = o["hash"]
            ajobs.append((f"{ASSET_URL}/{h[:2]}/{h}", ASSETS / "objects" / h[:2] / h, None, o["size"]))
        self.log(f"Checking {len(ajobs)} game assets (first run takes a few minutes)...")
        self.download_all(ajobs, "Assets", workers=24)

        game_dir = game_dir_of(inst)
        game_dir.mkdir(parents=True, exist_ok=True)
        game_assets = str(ASSETS)
        if idx.get("virtual") or idx.get("map_to_resources"):    # old versions read plain files, not hashed objects
            target = ASSETS / "virtual" / ai["id"] if idx.get("virtual") else game_dir / "resources"
            game_assets = str(target)
            for rel, o in objects.items():
                out = _safe_dest(target, rel)
                if not out.exists():
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ASSETS / "objects" / o["hash"][:2] / o["hash"], out)
        recent = time.time() - float(inst.get("fabric_api_checked", 0)) < 86400
        have_api = any(p.name.startswith("fabric-api") for p in (game_dir / "mods").glob("*.jar")) if (game_dir / "mods").is_dir() else False
        if loader == "fabric" and inst.get("auto_fabric_api", True) and not (recent and have_api):
            self.log("Checking Fabric API...")
            inst.setdefault("mods", {})
            try:
                install_project(mc, FABRIC_API_SLUG, game_dir / "mods", inst["mods"], self.log, loader="fabric")
                inst["fabric_api_checked"] = time.time()
            except Exception as e:  # noqa: BLE001
                self.log(f"WARNING: could not update Fabric API: {e}")

        classpath = [str(p) for p in cp.values()] + [str(client_jar)]
        subs = {
            "auth_player_name": acct["username"],
            # Forge's ignore list names the client jar "${version_name}.jar", which is the vanilla jar
            "version_name": mc if loader in ("forge", "neoforge") else fid,
            "game_directory": str(game_dir),
            "assets_root": str(ASSETS),
            "assets_index_name": vanilla["assets"],
            "auth_uuid": acct["uuid"],
            "auth_access_token": acct["access_token"],
            "clientid": "",
            "auth_xuid": "0",
            "user_type": "msa" if "arguments" in vanilla else "mojang",
            "game_assets": game_assets,
            "auth_session": "token:" + acct["access_token"],
            "user_properties": "{}",
            "profile_name": acct["username"],
            "version_type": vanilla.get("type", "release"),
            "natives_directory": str(natives_dir),
            "launcher_name": APP_SLUG,
            "launcher_version": APP_VERSION,
            "classpath": os.pathsep.join(classpath),
            "library_directory": str(LIBS),
            "classpath_separator": os.pathsep,
        }

        def expand(args):
            out = []
            for a in args:
                if isinstance(a, str):
                    vals = [a]
                else:
                    if not rules_ok(a.get("rules")):
                        continue
                    v = a["value"]
                    vals = [v] if isinstance(v, str) else v
                for v in vals:
                    out.append(re.sub(r"\$\{(\w+)\}", lambda m: subs.get(m.group(1), m.group(0)), v))
            return out

        if "arguments" in vanilla:
            extra_args = (profile or {}).get("arguments", {})
            jvm = expand(vanilla["arguments"]["jvm"] + extra_args.get("jvm", []))
            game = expand(vanilla["arguments"]["game"] + extra_args.get("game", []))
        else:   # Minecraft 1.12 and older describe the game arguments as one string
            tpl = (profile or {}).get("minecraftArguments") or vanilla.get("minecraftArguments", "")
            jvm = expand(["-Djava.library.path=${natives_directory}", "-cp", "${classpath}"])
            game = expand(tpl.split())
        if inst.get("fullscreen"):
            game += ["--fullscreen"]
        elif int(inst.get("width") or 0) > 0 and int(inst.get("height") or 0) > 0:
            game += ["--width", str(int(inst["width"])), "--height", str(int(inst["height"]))]
        server = (inst.get("server") or "").strip()
        if server:
            if mc_at_least(mc, 1, 20):
                game += ["--quickPlayMultiplayer", server]
            else:
                host, _, port = server.partition(":")
                game += ["--server", host] + (["--port", port] if port else [])
        extra = shlex.split(inst.get("jvm_args", ""), posix=(os.name != "nt"))
        perf = PERF_JVM.split() if inst.get("perf_flags") else []
        cmd = [java, f"-Xmx{int(float(inst.get('ram_gb', 4)) * 1024)}M", *perf, *extra, *jvm,
               (profile or vanilla)["mainClass"], *game]
        return cmd, game_dir


# --------------------------------------------------------------------------
# UI toolkit: theme, fonts and custom-drawn widgets (tkinter only, no extra packages)
# --------------------------------------------------------------------------
import atexit
import colorsys
import math
try:
    import tkinter.font as tkfont
    from tkinter import filedialog, simpledialog
except ImportError:
    tkfont, filedialog, simpledialog = _tk_stub("tkfont"), _tk_stub("filedialog"), _tk_stub("simpledialog")

C = {
    "bg": "#0b100d", "side": "#080c09", "panel": "#101611", "card": "#151d17", "card2": "#1b261f",
    "line": "#243029", "line2": "#31423a", "text": "#ecf3ee", "muted": "#8f9f94", "dim": "#5f6f65",
    "accent": "#4fe39a", "accent2": "#2fc9d4", "ink": "#04130a", "danger": "#ff6b7a", "warn": "#ffc15a",
}
ACCENTS = {   # name -> (accent, accent2)
    "green": ("#4fe39a", "#2fc9d4"), "blue": ("#4aa3ff", "#4a6cff"), "purple": ("#b07bff", "#7a5cff"),
    "pink": ("#ff6fa8", "#ff5d73"), "orange": ("#ffa94d", "#ff7a3d"),
}
THEMES = {
    "dark": {'bg': '#100a1f', 'side': '#0c0718', 'panel': '#150e29', 'card': '#1b1529', 'card2': '#231e31', 'line': '#262033', 'line2': '#363143', 'text': '#f3f0fb', 'muted': '#a59fba', 'dim': '#756e8d', 'ink': '#07140e', 'danger': '#ff6b7a', 'warn': '#ffc15a', 'btn': '#211b2f', 'btn_bd': '#363143', 'dng': '#2a1224', 'dng_bd': '#552443', 'off': '#2d273a', 'track': '#282235', 'track_bd': '#363143', 'sb': '#312c3e', 'sb_hover': '#4e4a59', 'sunk': '#0b0716', 'sunk2': '#110b21', 'sunk_hov': '#150e29', 'shadow': '#07040f', 'log_bg': '#0b0716', 'log_fg': '#cbc5de', 'warn_bg': '#2a2110', 'warn_bd': '#5a4818', 'sw_off': '#2f2a3c', 'sw_off_bd': '#454050', 'knob_off': '#a59fba', 'knob_on': '#ffffff', 'tint': 1.0},
    "light": {'bg': '#f6f4fb', 'side': '#ffffff', 'panel': '#ffffff', 'card': '#ffffff', 'card2': '#f0edf8', 'line': '#e4def1', 'line2': '#cfc7e3', 'text': '#1a1330', 'muted': '#5d5675', 'dim': '#8b84a3', 'ink': '#ffffff', 'danger': '#d63a4e', 'warn': '#a86a00', 'btn': '#ebe7f5', 'btn_bd': '#cfc7e3', 'dng': '#fde8ef', 'dng_bd': '#f1b4c6', 'off': '#e0dbee', 'track': '#dcd6ec', 'track_bd': '#cfc7e3', 'sb': '#cdc5e0', 'sb_hover': '#b3a9cf', 'sunk': '#ece8f6', 'sunk2': '#e2ddf0', 'sunk_hov': '#e5e0f2', 'shadow': '#dcd5ec', 'log_bg': '#faf8fe', 'log_fg': '#2e2547', 'warn_bg': '#fbefd5', 'warn_bd': '#e6cc8c', 'sw_off': '#d8d2e9', 'sw_off_bd': '#c1b8da', 'knob_off': '#ffffff', 'knob_on': '#ffffff', 'tint': 0.0},
}


def build_palette(theme="dark", accent="green"):
    p = dict(THEMES.get(theme, THEMES["dark"]))
    a1, a2 = ACCENTS.get(accent, ACCENTS["green"])
    if theme == "light":     # darker accents keep text readable on a light background
        a1, a2 = mix(a1, "#000000", 0.30), mix(a2, "#000000", 0.30)
    p.update(accent=a1, accent2=a2)
    p["sel"] = mix(p["panel"], a1, 0.22)
    p["nav_on"] = mix(p["side"], a1, 0.12)
    p["nav_on_bd"] = mix(p["side"], a1, 0.28)
    p["nav_hover"] = mix(p["side"], p["text"], 0.06)
    p["signin"] = mix(p["panel"], a1, 0.07)
    p["signin_bd"] = mix(p["panel"], a1, 0.30)
    p["tile_sel"] = mix(p["card"], a1, 0.10)
    return p


def apply_theme(theme="dark", accent="green"):
    C.clear()
    C.update(build_palette(theme, accent))


SPECTRUM = ["#ff5d73", "#ffa94d", "#f6e05e", "#46e08a", "#38d5e8", "#5b8cff", "#a66bff"]


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def rgb_hex(c):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(round(v)))) for v in c)


def mix(a, b, t):
    ca, cb = hex_rgb(a), hex_rgb(b)
    return rgb_hex([ca[i] + (cb[i] - ca[i]) * t for i in range(3)])


apply_theme("dark", "green")


def spectrum_at(t):
    t = max(0.0, min(1.0, t)) * (len(SPECTRUM) - 1)
    i = min(int(t), len(SPECTRUM) - 2)
    return mix(SPECTRUM[i], SPECTRUM[i + 1], t - i)


_FONTS = {}


def _pick(cands, fallback):
    fams = set(tkfont.families())
    return next((f for f in cands if f in fams), fallback)


UI_SCALE = 1.0


def is_steam_deck():
    if os.environ.get("SteamDeck") == "1":
        return True
    try:
        return "steamdeck" in Path("/etc/os-release").read_text().lower()
    except OSError:
        return False


def font(size=10, weight="normal", mono=False):
    if "ui" not in _FONTS:
        _FONTS["ui"] = _pick(("Geist", "Inter", "SF Pro Text", "Segoe UI Variable Text", "Segoe UI", "Helvetica Neue",
                              "Ubuntu", "Cantarell", "Noto Sans", "DejaVu Sans"), "TkDefaultFont")
        _FONTS["mono"] = _pick(("Geist Mono", "SF Mono", "Menlo", "Cascadia Mono", "Consolas", "JetBrains Mono",
                                "DejaVu Sans Mono", "Liberation Mono"), "Courier")
    k = (1.3 if OS == "osx" else 1.0) * UI_SCALE
    return (_FONTS["mono" if mono else "ui"], int(round(size * k)), weight)


_MEASURE = {}


def text_width(text, f):
    if f not in _MEASURE:
        _MEASURE[f] = tkfont.Font(font=f)
    return _MEASURE[f].measure(text)


def fit_text(text, f, maxw):
    if text_width(text, f) <= maxw:
        return text
    while text and text_width(text + "…", f) > maxw:
        text = text[:-1]
    return text + "…"


def rrect(cv, x1, y1, x2, y2, r, **kw):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
           x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


_IMGS = {}


def grad_image(master, w, h, c1, c2, radius=0, corners="all", vertical=False, cache=True):
    """A gradient PhotoImage with optionally rounded (transparent) corners."""
    w, h = int(w), int(h)
    key = (w, h, c1, c2, radius, corners, vertical)
    if cache and key in _IMGS:
        return _IMGS[key]
    img = tk.PhotoImage(master=master, width=w, height=h)
    if vertical:
        rows = ["{" + " ".join([mix(c1, c2, y / max(1, h - 1))] * w) + "}" for y in range(h)]
        img.put(" ".join(rows), to=(0, 0))
    else:
        row = "{" + " ".join(mix(c1, c2, x / max(1, w - 1)) for x in range(w)) + "}"
        img.put(" ".join([row] * h), to=(0, 0))
    if radius:
        r = int(radius)
        for dy in range(r):
            for dx in range(r):
                if (r - dx - 0.5) ** 2 + (r - dy - 0.5) ** 2 > r * r:
                    top, bottom = corners in ("all", "top"), corners in ("all", "bottom")
                    for (px, py, ok) in ((dx, dy, top), (w - 1 - dx, dy, top),
                                         (dx, h - 1 - dy, bottom), (w - 1 - dx, h - 1 - dy, bottom)):
                        if ok:
                            img.transparency_set(px, py, True)
    if cache:
        _IMGS[key] = img
    return img


def spec(cv, x1, y1, x2, y2, r, base, tags=None, k=0.5):
    """Glass edge light: a bright specular line along the top edge and a soft shade along the bottom."""
    cv.create_line(x1 + r * 0.85, y1 + 1.5, x2 - r * 0.85, y1 + 1.5, fill=mix(base, "#ffffff", k), tags=tags)
    cv.create_line(x1 + r * 0.85, y2 - 1.5, x2 - r * 0.85, y2 - 1.5, fill=mix(base, "#000000", 0.22), tags=tags)


def glass_panel(cv, x1, y1, x2, y2, r, base, lift=0.16, tags=None, tint=None):
    """A frosted-glass look: gradient body (lighter at the top), bright rim, specular top edge."""
    if GLASS.paint(cv, x1, y1, x2, y2, r, base, lift, tags, tint):
        return
    w, h = max(2, int(x2 - x1)), max(2, int(y2 - y1))
    top, bot = mix(base, "#ffffff", lift), mix(base, "#ffffff", lift * 0.22)
    cv.create_image(x1, y1, anchor="nw", image=grad_image(cv, w, h, top, bot, r, vertical=True), tags=tags)
    rrect(cv, x1 + 0.5, y1 + 0.5, x2 - 0.5, y2 - 0.5, r, fill="", outline=mix(base, "#ffffff", 0.36), tags=tags)
    spec(cv, x1, y1, x2, y2, r, top, tags, 0.6)


# --------------------------------------------------------------------------
# Liquid glass (optional)
# A small Rust library (spectra_glass) draws the sunset backdrop and the glass panels over it:
# the panels blur what is behind them, bend it near their edges and catch the light. If the
# library isn't next to the launcher, or the setting is off, the older flat glass is drawn.
# --------------------------------------------------------------------------
class GlassEngine:
    ABI = 1
    NAMES = {"windows": "spectra_glass.dll", "osx": "libspectra_glass.dylib", "linux": "libspectra_glass.so"}

    def __init__(self):
        self.lib, self.error, self.enabled = None, "", True
        self._scenes, self._panels = {}, {}
        self._sky = ()

    # ---- loading
    def candidates(self):
        name = self.NAMES.get(OS, "libspectra_glass.so")
        dirs = []
        env = os.environ.get("SPECTRA_GLASS")
        if env:
            dirs.append(Path(env))
        if getattr(sys, "_MEIPASS", None):
            dirs.append(Path(sys._MEIPASS))
        if getattr(sys, "frozen", False):
            dirs.append(Path(sys.executable).parent)
        dirs.append(Path(__file__).resolve().parent)
        out = []
        for d in dirs:
            out.append(d if d.suffix in (".dll", ".so", ".dylib") else d / name)
        return out

    def load(self):
        import ctypes
        self.lib, self.error = None, ""
        for path in self.candidates():
            if not path.is_file():
                continue
            try:
                lib = ctypes.CDLL(str(path))
                lib.sg_abi.restype = ctypes.c_uint32
                if lib.sg_abi() != self.ABI:
                    self.error = "The glass library is from a different version."
                    continue
                self._bind(lib, ctypes)
                self.lib = lib
                return True
            except Exception as e:  # noqa: BLE001
                self.error = f"Couldn't load the glass library: {e}"
        return False

    def _bind(self, lib, ct):
        F, I, U = ct.c_float, ct.c_int32, ct.c_uint32

        class SceneParams(ct.Structure):
            _fields_ = [("abi", U), ("w", I), ("h", I), ("nav_h", I), ("hero_h", I), ("seed", U), ("n_stops", I),
                        ("stars", I), ("stops", F * 20), ("sun_cols", F * 15), ("mid_col", F * 3),
                        ("front_col", F * 3), ("win_col", F * 3)]

        class PanelParams(ct.Structure):
            _fields_ = [("abi", U), ("x", I), ("y", I), ("w", I), ("h", I), ("radius", F), ("bezel", F),
                        ("refract", F), ("chroma", F), ("tint", F * 3), ("tint_a", F), ("rim", F), ("gloss", F),
                        ("frost", F)]

        self.SceneParams, self.PanelParams, self.ct = SceneParams, PanelParams, ct
        sz = ct.c_size_t
        lib.sg_scene.argtypes = [ct.POINTER(SceneParams), ct.c_void_p, sz]
        lib.sg_blur.argtypes = [ct.c_void_p, I, I, I, ct.c_void_p, sz]
        lib.sg_panel.argtypes = [ct.POINTER(PanelParams), ct.c_void_p, ct.c_void_p, I, I, ct.c_void_p, sz]
        for f in (lib.sg_scene, lib.sg_blur, lib.sg_panel):
            f.restype = I

    @property
    def active(self):
        return bool(self.lib and self.enabled)

    # ---- images
    @staticmethod
    def _png(rgba, w, h):
        raw = b"".join(b"\x00" + rgba[y * w * 4:(y + 1) * w * 4] for y in range(h))
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))

    def _photo(self, master, rgba, w, h):
        return tk.PhotoImage(master=master, data=base64.b64encode(self._png(rgba, w, h)))

    # ---- backdrop
    def scene(self, master, w):
        """The backdrop (sky, stars, sun, skyline) at width w, plus its blurred copies. None if drawing failed."""
        ct = self.ct
        w = max(64, ((int(w) + 31) // 32) * 32)
        h = NAVH + HERO
        key = (w, C.get("tint", 1.0), C["bg"])
        hit = self._scenes.get(key)
        if hit:
            return hit
        p = self.SceneParams()
        p.abi, p.w, p.h, p.nav_h, p.hero_h, p.seed = self.ABI, w, h, NAVH, HERO, 0
        stops = sky_stops()
        p.n_stops, p.stars = len(stops), 0 if C.get("tint", 1.0) == 0.0 else 1
        for i, (pos, col) in enumerate(stops):
            p.stops[i * 4] = pos
            for k, v in enumerate(hex_rgb(col)):
                p.stops[i * 4 + 1 + k] = v
        cy = HERO - 70
        halos = [mix(sky_at(NAVH + cy), "#ffb36b", k) for k in (0.10, 0.18, 0.30)] + ["#ffbe73"]
        for i, col in enumerate(halos + ["#ffbe73"]):
            for k, v in enumerate(hex_rgb(col)):
                p.sun_cols[i * 3 + k] = v
        for arr, col in ((p.mid_col, mix(sky_at(NAVH + HERO), C["bg"], 0.55)), (p.front_col, C["bg"]), (p.win_col, "#ffbf6b")):
            for k, v in enumerate(hex_rgb(col)):
                arr[k] = v
        n = w * h * 4
        sharp, soft, frost = (ct.create_string_buffer(n) for _ in range(3))
        if self.lib.sg_scene(ct.byref(p), sharp, n) != 0:
            return None
        if self.lib.sg_blur(sharp, w, h, 3, soft, n) != 0 or self.lib.sg_blur(sharp, w, h, 14, frost, n) != 0:
            return None
        rec = {"key": key, "w": w, "h": h, "soft": soft, "frost": frost, "img": self._photo(master, sharp.raw, w, h)}
        if len(self._scenes) >= 6:
            self._scenes.pop(next(iter(self._scenes)))
            self._panels.clear()
        self._scenes[key] = rec
        return rec

    def backdrop(self, cv, w, ox, oy):
        """Draw the backdrop on a canvas whose top-left sits at (ox, oy) in scene coordinates. False = draw it the old way."""
        cv._glass_scene = None
        if not self.active:
            return False
        try:
            sc = self.scene(cv, w)
        except Exception:  # noqa: BLE001
            sc = None
        if not sc:
            return False
        cv._glass_scene, cv.glass_origin = sc, (ox, oy)
        cv.create_image(-ox, -oy, anchor="nw", image=sc["img"])
        return True

    # ---- panels
    def paint(self, cv, x1, y1, x2, y2, r, base, lift, tags, tint=None):
        sc = getattr(cv, "_glass_scene", None)
        if not (self.active and sc):
            return False
        ox, oy = cv.glass_origin
        w, h = max(2, int(x2 - x1)), max(2, int(y2 - y1))
        key = (sc["key"], int(x1) + ox, int(y1) + oy, w, h, int(r), base, round(lift, 3), tint)
        img = self._panels.get(key)
        if img is None:
            ct = self.ct
            p = self.PanelParams()
            p.abi, p.x, p.y, p.w, p.h = self.ABI, int(x1) + ox, int(y1) + oy, w, h
            p.radius, p.bezel = r, min(16.0, h / 2.0)
            p.refract, p.chroma = 9.0, 0.08
            for k, v in enumerate(hex_rgb(base)):
                p.tint[k] = v
            ta = tint if tint is not None else 0.10 + 1.3 * lift
            if C.get("tint", 1.0) == 0.0:          # the pale light-theme sky needs a darker pane for the white labels
                ta = ta * 1.9 + 0.12
            p.tint_a = max(0.0, min(0.78, ta))
            p.rim, p.gloss, p.frost = 1.0, 0.10 + lift * 0.4, 0.85
            n = w * h * 4
            out = ct.create_string_buffer(n)
            if self.lib.sg_panel(ct.byref(p), sc["soft"], sc["frost"], sc["w"], sc["h"], out, n) != 0:
                return False
            if len(self._panels) > 160:
                self._panels.pop(next(iter(self._panels)))
            img = self._photo(cv, out.raw, w, h)
            self._panels[key] = img
        cv.create_image(x1, y1, anchor="nw", image=img, tags=tags)
        return True


GLASS = GlassEngine()


def _bg_of(w):
    try:
        return w.cget("bg")
    except tk.TclError:
        return C["bg"]


def lbl(master, text="", size=10, weight="normal", color=None, mono=False, **kw):
    kw.setdefault("bg", _bg_of(master))
    return tk.Label(master, text=text, font=font(size, weight, mono), fg=color or C["text"], bd=0,
                    highlightthickness=0, **kw)


def entry(master, var, width=24, bg=None):
    f = tk.Frame(master, bg=C["line"], padx=1, pady=1)
    inner = tk.Frame(f, bg=bg or C["card2"])
    inner.pack(fill="x")
    inner.bind("<Button-1>", lambda _e: e.focus_set())
    e = tk.Entry(inner, textvariable=var, bg=bg or C["card2"], fg=C["text"], insertbackground=C["accent"],
                 relief="flat", bd=0, highlightthickness=0, font=font(10), width=width,
                 selectbackground=C["accent2"], selectforeground=C["ink"])
    e.pack(fill="x", padx=12, pady=9)
    e.bind("<FocusIn>", lambda _e: f.configure(bg=C["accent"]))
    e.bind("<FocusOut>", lambda _e: f.configure(bg=C["line"]))
    f.entry = e
    return f


def setup_style(root):
    s = ttk.Style(root)
    s.theme_use("clam")
    s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    s.configure("Treeview", background=C["card"], fieldbackground=C["card"], foreground=C["text"],
                rowheight=34, borderwidth=0, relief="flat", font=font(10))
    s.configure("Treeview.Heading", background=C["panel"], foreground=C["dim"], relief="flat",
                borderwidth=0, font=font(8, "bold"), padding=(8, 8))
    s.map("Treeview", background=[("selected", C["sel"])], foreground=[("selected", C["text"])])
    s.map("Treeview.Heading", background=[("active", C["panel"])])
    s.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    for o in ("Vertical", "Horizontal"):
        s.configure(f"{o}.TScrollbar", background=C["sb"], troughcolor=C["bg"], bordercolor=C["bg"],
                    arrowcolor=C["bg"], lightcolor=C["sb"], darkcolor=C["sb"], relief="flat",
                    gripcount=0, arrowsize=10)
        s.map(f"{o}.TScrollbar", background=[("active", C["sb_hover"])])
    s.configure("TCombobox", fieldbackground=C["card2"], background=C["card2"], foreground=C["text"],
                arrowcolor=C["muted"], bordercolor=C["line"], lightcolor=C["line"], darkcolor=C["line"],
                padding=8, relief="flat")
    s.map("TCombobox", fieldbackground=[("readonly", C["card2"])], foreground=[("readonly", C["text"])],
          selectbackground=[("readonly", C["card2"])], selectforeground=[("readonly", C["text"])],
          bordercolor=[("focus", C["accent"])])
    root.option_add("*TCombobox*Listbox.background", C["card2"])
    root.option_add("*TCombobox*Listbox.foreground", C["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", C["accent2"])
    root.option_add("*TCombobox*Listbox.selectForeground", C["ink"])
    root.option_add("*TCombobox*Listbox.font", font(10))
    root.option_add("*TCombobox*Listbox.borderWidth", 0)


# ---- icons / logo / avatar -------------------------------------------------
def draw_icon(cv, kind, cx, cy, size, color, tag="icon"):
    s = size / 2
    if kind == "grid":
        g = size * 0.1
        for dx in (-1, 1):
            for dy in (-1, 1):
                x, y = cx + dx * (s * 0.5), cy + dy * (s * 0.5)
                rrect(cv, x - s * 0.42, y - s * 0.42, x + s * 0.42, y + s * 0.42, 3, fill=color, outline="", tags=tag)
    elif kind == "user":
        cv.create_oval(cx - s * 0.38, cy - s * 0.85, cx + s * 0.38, cy - s * 0.09, outline=color, width=2, tags=tag)
        cv.create_arc(cx - s * 0.8, cy + s * 0.1, cx + s * 0.8, cy + s * 1.7, start=0, extent=180,
                      style="arc", outline=color, width=2, tags=tag)
    elif kind == "term":
        rrect(cv, cx - s * 0.9, cy - s * 0.75, cx + s * 0.9, cy + s * 0.75, 4, fill="", outline=color, width=2, tags=tag)
        cv.create_line(cx - s * 0.5, cy - s * 0.25, cx - s * 0.1, cy, cx - s * 0.5, cy + s * 0.25,
                       fill=color, width=2, tags=tag)
        cv.create_line(cx + s * 0.05, cy + s * 0.3, cx + s * 0.5, cy + s * 0.3, fill=color, width=2, tags=tag)
    elif kind == "info":
        cv.create_oval(cx - s * 0.85, cy - s * 0.85, cx + s * 0.85, cy + s * 0.85, outline=color, width=2, tags=tag)
        cv.create_line(cx, cy - s * 0.05, cx, cy + s * 0.42, fill=color, width=2, tags=tag)
        cv.create_oval(cx - 1.5, cy - s * 0.42 - 1.5, cx + 1.5, cy - s * 0.42 + 1.5, fill=color, outline=color, tags=tag)
    elif kind == "plus":
        cv.create_line(cx - s * 0.6, cy, cx + s * 0.6, cy, fill=color, width=2, capstyle="round", tags=tag)
        cv.create_line(cx, cy - s * 0.6, cx, cy + s * 0.6, fill=color, width=2, capstyle="round", tags=tag)
    elif kind == "pack":
        for dx, dy in ((-0.45, -0.45), (0.45, -0.45), (-0.45, 0.45)):
            rrect(cv, cx + (dx - 0.38) * s, cy + (dy - 0.38) * s, cx + (dx + 0.38) * s, cy + (dy + 0.38) * s, 3,
                  fill="", outline=color, width=2, tags=tag)
        cv.create_line(cx + 0.1 * s, cy + 0.45 * s, cx + 0.8 * s, cy + 0.45 * s, fill=color, width=2, capstyle="round", tags=tag)
        cv.create_line(cx + 0.45 * s, cy + 0.1 * s, cx + 0.45 * s, cy + 0.8 * s, fill=color, width=2, capstyle="round", tags=tag)
    elif kind == "gear":
        cv.create_oval(cx - s * 0.32, cy - s * 0.32, cx + s * 0.32, cy + s * 0.32, outline=color, width=2, tags=tag)
        for k in range(8):
            ang = k * math.pi / 4
            cv.create_line(cx + math.cos(ang) * s * 0.55, cy + math.sin(ang) * s * 0.55,
                           cx + math.cos(ang) * s * 0.85, cy + math.sin(ang) * s * 0.85, fill=color, width=3,
                           capstyle="round", tags=tag)
        cv.create_oval(cx - s * 0.56, cy - s * 0.56, cx + s * 0.56, cy + s * 0.56, outline=color, width=2, tags=tag)
    elif kind == "skin":
        rrect(cv, cx - s * 0.45, cy - s * 0.9, cx + s * 0.45, cy - s * 0.1, 3, fill="", outline=color, width=2, tags=tag)
        rrect(cv, cx - s * 0.75, cy - s * 0.02, cx + s * 0.75, cy + s * 0.9, 3, fill="", outline=color, width=2, tags=tag)
    elif kind == "cursor":
        cv.create_polygon(cx - s * 0.55, cy - s * 0.8, cx - s * 0.55, cy + s * 0.7, cx - s * 0.15, cy + s * 0.35,
                          cx + s * 0.2, cy + s * 0.85, cx + s * 0.45, cy + s * 0.72, cx + s * 0.12, cy + s * 0.2,
                          cx + s * 0.7, cy + s * 0.2, fill="", outline=color, width=2, joinstyle="round", tags=tag)
    elif kind == "play":
        cv.create_polygon(cx - s * 0.32, cy - s * 0.5, cx - s * 0.32, cy + s * 0.5, cx + s * 0.55, cy,
                          fill=color, outline=color, joinstyle="round", tags=tag)


def draw_logo(cv, x, y, size, tag="logo"):
    """The Spectra prism mark, drawn from polygons."""
    k = size / 100.0
    A, B, Cc, G = (50, 8), (6, 88), (94, 88), (50, 62)

    def P(*pts):
        out = []
        for px, py in pts:
            out += [x + px * k, y + py * k]
        return out
    cv.create_polygon(P(A, B, G), fill="#4fe3c1", outline="", tags=tag)
    cv.create_polygon(P(A, Cc, G), fill="#7a7bff", outline="", tags=tag)
    cv.create_polygon(P(B, Cc, G), fill="#ff8fb0", outline="", tags=tag)
    w = max(1, int(size / 22))
    cv.create_polygon(P(A, B, Cc), fill="", outline="#f4fff8", width=w, joinstyle="round", tags=tag)
    for pt in (G,):
        for e in (A, B, Cc):
            cv.create_line(P(pt, e), fill="#f4fff8", width=max(1, w - 1), tags=tag)


def draw_avatar(cv, x, y, size, seed, tag="av"):
    """A small generated pixel-art face (not a real skin) so every account looks distinct."""
    h = hashlib.md5(seed.encode()).digest()
    skin = ("#f1c7a4", "#e0a67a", "#c98b62", "#8d5a3c", "#f6d9c0")[h[0] % 5]
    hair = ("#3b2417", "#1d1d1f", "#6b3f1d", "#caa14a", "#8a3d2f", "#3b4b8f")[h[1] % 6]
    eye = ("#3b6cff", "#2a2a2a", "#2f9e5a")[h[2] % 3]
    shirt = ("#2f9e8f", "#7a5cff", "#e0605b", "#3d8bff", "#e0a030")[h[3] % 5]
    mouth = mix(skin, "#000000", 0.35)
    grid = [[skin] * 8 for _ in range(8)]
    for c in range(8):
        grid[0][c] = hair
        grid[1][c] = hair if (c in (0, 7) or h[4] % 2) else skin
        grid[6][c] = shirt
        grid[7][c] = shirt
    grid[2][0] = grid[2][7] = hair
    grid[3][1] = grid[3][6] = "#ffffff"
    grid[3][2] = grid[3][5] = eye
    grid[5][3] = grid[5][4] = mouth
    p = size / 8.0
    for r in range(8):
        for c in range(8):
            cv.create_rectangle(x + c * p, y + r * p, x + (c + 1) * p, y + (r + 1) * p,
                                fill=grid[r][c], outline=grid[r][c], tags=tag)
    cv.create_rectangle(x, y, x + size, y + size, outline=C["line2"], tags=tag)


# ---- widgets -------------------------------------------------------------
class Btn(tk.Canvas):
    @staticmethod
    def styles():
        return {
            "primary": dict(c1=C["accent"], c2=C["accent2"], fg=C["ink"]),
            "secondary": dict(fill=C["btn"], bd=C["btn_bd"], fg=C["text"]),
            "ghost": dict(fill=None, bd=None, fg=C["muted"]),
            "danger": dict(fill=C["dng"], bd=C["dng_bd"], fg=C["danger"]),
        }

    def __init__(self, master, text, command=None, style="secondary", w=None, h=38, size=10,
                 weight="bold", r=10, bg=None, icon=None):
        self.text, self.command, self.style, self.r, self.icon = text, command, style, r, icon
        self.fnt = font(size, weight)
        pad = 34 + (20 if icon else 0)
        self.bw = int(w or text_width(text, self.fnt) + pad)
        self.bh = int(h * UI_SCALE)
        super().__init__(master, width=self.bw, height=self.bh, bg=bg or _bg_of(master),
                         highlightthickness=0, bd=0, cursor="hand2")
        self.hover = self.down = False
        self.enabled = True
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False, down=False))
        self.bind("<ButtonPress-1>", lambda _e: self._set(down=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.draw()

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.draw()

    def _release(self, e):
        was = self.down
        self._set(down=False)
        if was and self.enabled and 0 <= e.x <= self.bw and 0 <= e.y <= self.bh and self.command:
            self.command()

    def configure_text(self, text):
        self.text = text
        self.draw()

    def set_enabled(self, on):
        self.enabled = on
        self.config(cursor="hand2" if on else "arrow")
        self.draw()

    def draw(self):
        self.delete("all")
        st = self.styles()[self.style]
        w, h, r = self.bw, self.bh, self.r
        lift = 0.10 if (self.hover and self.enabled) else 0.0
        off = 1 if (self.down and self.enabled) else 0
        fg = st["fg"]
        if self.style == "primary":
            c1, c2 = st["c1"], st["c2"]
            if not self.enabled:
                c1, c2, fg = C["off"], C["off"], C["dim"]
            else:
                c1, c2 = mix(c1, "#ffffff", lift), mix(c2, "#ffffff", lift)
            self.create_image(0, off, anchor="nw", image=grad_image(self, w, h - 1, c1, c2, r))
            if self.enabled:
                spec(self, 0, off, w, h + off, r, mix(c1, "#ffffff", 0.2), None, 0.55)
        else:
            fill, bd = st["fill"], st["bd"]
            if self.style == "ghost":
                fill = C["card2"] if self.hover else None
                bd = None
            elif self.hover and self.enabled:
                fill, bd = mix(fill, "#ffffff", 0.07), mix(bd, "#ffffff", 0.15)
            if not self.enabled:
                fg = C["dim"]
            if fill and self.style == "secondary":
                top = mix(fill, "#ffffff", 0.10 if not self.hover else 0.16)
                self.create_image(1, 1 + off, anchor="nw", image=grad_image(self, w - 2, h - 2, top, fill, r, vertical=True))
                rrect(self, 0.5, 0.5 + off, w - 0.5, h - 0.5 + off, r, fill="", outline=mix(bd, "#ffffff", 0.18))
                spec(self, 0, off, w, h + off, r, top, None, 0.45)
            elif fill:
                rrect(self, 1, 1 + off, w - 1, h - 1 + off, r, fill=fill, outline=bd or fill)
        cx = w / 2 + (10 if self.icon else 0)
        self.create_text(cx, h / 2 + off, text=self.text, fill=fg, font=self.fnt)
        if self.icon:
            tw = text_width(self.text, self.fnt)
            draw_icon(self, self.icon, cx - tw / 2 - 14, h / 2 + off, 14, fg)


class Switch(tk.Canvas):
    def __init__(self, master, var, command=None, bg=None):
        super().__init__(master, width=46, height=26, bg=bg or _bg_of(master), highlightthickness=0, bd=0,
                         cursor="hand2")
        self.var, self.command = var, command
        self.bind("<Button-1>", self._toggle)
        var.trace_add("write", lambda *_: self.draw())
        self.draw()

    def _toggle(self, _e):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def draw(self):
        self.delete("all")
        on = bool(self.var.get())
        if on:
            self.create_image(1, 1, anchor="nw", image=grad_image(self, 44, 24, C["accent"], C["accent2"], 12))
        else:
            rrect(self, 1, 1, 45, 25, 12, fill=C["sw_off"], outline=C["sw_off_bd"])
        x = 33 if on else 13
        self.create_oval(x - 9, 13 - 9, x + 9, 13 + 9, fill=C["knob_on"] if on else C["knob_off"], outline="")


class Slider(tk.Canvas):
    def __init__(self, master, var, lo, hi, step=0.5, width=320, bg=None):
        super().__init__(master, width=width, height=30, bg=bg or _bg_of(master), highlightthickness=0, bd=0,
                         cursor="hand2")
        self.var, self.lo, self.hi, self.step, self.sw = var, lo, hi, step, width
        self.bind("<Button-1>", self._drag)
        self.bind("<B1-Motion>", self._drag)
        var.trace_add("write", lambda *_: self.draw())
        self.bind("<Configure>", lambda e: (setattr(self, "sw", e.width), self.draw()))
        self.draw()

    def _drag(self, e):
        t = (e.x - 12) / max(1, self.sw - 24)
        v = self.lo + max(0.0, min(1.0, t)) * (self.hi - self.lo)
        self.var.set(round(round(v / self.step) * self.step, 2))

    def draw(self):
        self.delete("all")
        try:
            v = float(self.var.get())
        except (tk.TclError, ValueError):
            v = self.lo
        t = max(0.0, min(1.0, (v - self.lo) / (self.hi - self.lo)))
        x0, x1 = 12, self.sw - 12
        xv = x0 + t * (x1 - x0)
        rrect(self, x0 - 4, 11, x1 + 4, 19, 4, fill=C["track"], outline=C["track_bd"])
        if xv > x0:
            self.create_image(x0 - 4, 11, anchor="nw",
                              image=grad_image(self, int(xv - x0 + 4), 8, C["accent2"], C["accent"], 4))
        self.create_oval(xv - 9, 15 - 9, xv + 9, 15 + 9, fill="#ffffff", outline=C["accent"], width=2)


class Meter(tk.Canvas):
    """Progress bar with a spectrum gradient; supports an indeterminate shimmer."""

    def __init__(self, master, height=10, bg=None):
        super().__init__(master, height=height, bg=bg or _bg_of(master), highlightthickness=0, bd=0)
        self.bh, self.frac, self.indet, self._job, self._phase = height, 0.0, False, None, 0.0
        self.bind("<Configure>", lambda _e: self.draw())

    def set(self, frac):
        self.frac, self.indet = max(0.0, min(1.0, frac)), False
        self.draw()

    def indeterminate(self, on=True):
        self.indet = on
        if on and not self._job:
            self._tick()
        self.draw()

    def _tick(self):
        if not self.indet:
            self._job = None
            return
        self._phase = (self._phase + 0.018) % 1.4
        self.draw()
        self._job = self.after(30, self._tick)

    def _fill(self, x0, x1, total):
        step = 4
        x = x0
        while x < x1:
            nx = min(x + step, x1)
            col = spectrum_at(x / max(1, total))
            self.create_rectangle(x, 1, nx + 1, self.bh - 1, fill=col, outline=col)
            x = nx

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.bh
        if w < 10:
            return
        rrect(self, 0, 0, w, h, h / 2, fill=C["track"], outline=C["track_bd"])
        if self.indet:
            a = (self._phase - 0.4) * w
            x0, x1 = max(4, a), min(w - 4, a + 0.4 * w)
            if x1 > x0:
                self._fill(int(x0), int(x1), w)
        elif self.frac > 0:
            x1 = max(h, self.frac * w)
            self._fill(int(h / 2), int(x1 - h / 2), w)
            c = spectrum_at(0)
            self.create_oval(1, 1, h - 1, h - 1, fill=c, outline=c)
            c2 = spectrum_at(x1 / w)
            self.create_oval(x1 - h + 1, 1, x1 - 1, h - 1, fill=c2, outline=c2)


class Card(tk.Canvas):
    """A rounded panel. Put children in `.body`."""

    def __init__(self, master, height, fill=None, outline=None, radius=16, pad=18, bg=None):
        self.fill, self.outline, self.radius, self.pad = fill or C["card"], outline or C["line"], radius, pad
        super().__init__(master, height=height, bg=bg or _bg_of(master), highlightthickness=0, bd=0)
        self.body = tk.Frame(self, bg=self.fill)
        self._win = self.create_window(pad, pad, anchor="nw", window=self.body)
        self.bind("<Configure>", self._redraw)

    def _redraw(self, e):
        self.delete("bg")
        rrect(self, 1, 1, e.width - 2, e.height - 2, self.radius, fill=self.fill, outline=self.outline, tags="bg")
        spec(self, 1, 1, e.width - 2, e.height - 2, self.radius, mix(self.fill, "#ffffff", 0.14), "bg", 0.7)
        self.tag_lower("bg")
        self.itemconfigure(self._win, width=max(1, e.width - 2 * self.pad), height=max(1, e.height - 2 * self.pad))


class NavItem(tk.Canvas):
    """A pill in the top navigation bar."""

    def __init__(self, master, text, icon, command):
        self.text, self.icon, self.command = text, icon, command
        self.fnt = font(10, "bold")
        self.bw = text_width(text, self.fnt) + 24
        super().__init__(master, width=self.bw, height=36, bg=C["side"], highlightthickness=0, bd=0, cursor="hand2")
        self.active = self.hover = False
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False))
        self.bind("<Button-1>", lambda _e: self.command())
        self.draw()

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.draw()

    def draw(self):
        self.delete("all")
        w = self.bw
        if self.active:
            rrect(self, 1, 1, w - 1, 35, 11, fill=C["nav_on"], outline=C["nav_on_bd"])
        elif self.hover:
            rrect(self, 1, 1, w - 1, 35, 11, fill=C["nav_hover"], outline=C["nav_hover"])
        col = C["accent"] if self.active else (C["text"] if self.hover else C["muted"])
        self.create_text(w / 2, 18, text=self.text, fill=col, font=self.fnt)


class SmoothScroll:
    """Eased, pixel-accurate mouse-wheel scrolling for a Canvas (Tk's own 'units' jump by a fifth of the window).

    One global wheel handler finds the widget under the pointer and walks up to the nearest scrollable canvas, so
    scrolling keeps working when the pointer is over buttons, labels and cards inside the canvas."""
    NOTCH = 70
    _installed = None

    def __init__(self, cv):
        self.cv, self.target, self._job = cv, None, None
        cv.configure(yscrollincrement=1)
        cv._smooth = self
        SmoothScroll.install(cv)

    @classmethod
    def install(cls, widget):
        root = widget.winfo_toplevel()
        if cls._installed is root.tk:
            return
        cls._installed = root.tk
        cls.root = root
        root.bind_all("<MouseWheel>", cls._on_wheel, add="+")
        try:    # Tk 8.7 / 9 on macOS reports trackpad swipes as TouchpadScroll instead of MouseWheel
            root.bind_all("<TouchpadScroll>", cls._on_touch, add="+")
        except tk.TclError:
            pass
        root.bind_all("<Button-4>", lambda e: cls._dispatch(e, -1), add="+")
        root.bind_all("<Button-5>", lambda e: cls._dispatch(e, 1), add="+")

    @classmethod
    def _find(cls, e):
        try:
            w = cls.root.winfo_containing(e.x_root, e.y_root)
        except Exception:  # noqa: BLE001
            w = None
        while w is not None:
            sm = getattr(w, "_smooth", None)
            if sm is not None:
                return sm
            w = getattr(w, "master", None)
        return None

    @classmethod
    def _on_wheel(cls, e):
        try:
            sm = cls._find(e)
            if sm:
                sm.wheel(e)
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def _on_touch(cls, e):
        try:
            sm = cls._find(e)
            if sm:
                d = cls.root.tk.call("tk::PreciseScrollDeltas", e.delta)
                parts = cls.root.tk.splitlist(d) if not isinstance(d, (list, tuple)) else d
                sm.by(-float(parts[1]) * 1.4)
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def _dispatch(cls, e, sign):
        try:
            sm = cls._find(e)
            if sm:
                sm.by(sign * cls.NOTCH)
        except Exception:  # noqa: BLE001
            pass

    def attach(self):
        pass

    def enable(self, on):
        pass

    def wheel(self, e):
        if OS == "osx":
            px = max(-300.0, min(300.0, -e.delta * 18.0))
        else:
            px = -e.delta / 120.0 * self.NOTCH
        self.by(px)

    def limit(self):
        try:
            y2 = float(str(self.cv.cget("scrollregion")).split()[3])
        except (ValueError, IndexError):
            return 0.0
        return max(0.0, y2 - self.cv.winfo_height())

    def by(self, px):
        base = self.target if self.target is not None else self.cv.canvasy(0)
        self.target = min(max(base + px, 0.0), self.limit())
        if self._job is None:
            self._tick()

    def _tick(self):
        self._job = None
        if self.target is None:
            return
        diff = self.target - self.cv.canvasy(0)
        if abs(diff) < 1.0:
            self.target = None
            return
        move = diff * 0.3
        if abs(move) < 1:
            move = 1 if diff > 0 else -1
        self.cv.yview_scroll(int(round(move)), "units")
        self._job = self.cv.after(12, self._tick)


class Dialog(tk.Toplevel):
    def __init__(self, app, title, w, h):
        super().__init__(app.root)
        self.app = app
        self.title(title)
        self.configure(bg=C["panel"], cursor=getattr(app, "cursor_tk", ""))
        r = app.root
        w, h = int(w * UI_SCALE), int(h * UI_SCALE)
        x = r.winfo_rootx() + max(0, (r.winfo_width() - w) // 2)
        y = r.winfo_rooty() + max(0, (r.winfo_height() - h) // 3)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.transient(r)
        self.after(60, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_set()
        except tk.TclError:
            pass


def field_label(master, text):
    return lbl(master, text.upper(), 8, "bold", C["dim"])


def hint(master, text, wrap=380):
    return lbl(master, text, 9, color=C["muted"], wraplength=wrap, justify="left")


def pill(master, text, fg, fill, bd=None):
    f = font(8, "bold")
    w = text_width(text, f) + 22
    cv = tk.Canvas(master, width=w, height=24, bg=_bg_of(master), highlightthickness=0, bd=0)
    rrect(cv, 1, 1, w - 1, 23, 11, fill=fill, outline=bd or fill)
    cv.create_text(w / 2, 12, text=text, fill=fg, font=f)
    return cv


def switch_row(master, text, var, sub=None):
    row = tk.Frame(master, bg=_bg_of(master))
    left = tk.Frame(row, bg=_bg_of(master))
    left.pack(side="left", fill="x", expand=True)
    lbl(left, text, 10).pack(anchor="w")
    if sub:
        hint(left, sub, 330).pack(anchor="w")
    Switch(row, var).pack(side="right")
    return row


class Tabs(tk.Canvas):
    def __init__(self, master, names, command, bg=None):
        super().__init__(master, height=44, bg=bg or _bg_of(master), highlightthickness=0, bd=0, cursor="hand2")
        self.names, self.command, self.active, self.rects = names, command, 0, []
        self.bind("<Configure>", lambda _e: self.draw())
        self.bind("<Button-1>", self._click)

    def _click(self, e):
        for i, (x1, x2) in enumerate(self.rects):
            if x1 <= e.x <= x2 and i != self.active:
                self.active = i
                self.draw()
                self.command(i)

    def draw(self):
        self.delete("all")
        f = font(10, "bold")
        x, self.rects = 0, []
        for i, n in enumerate(self.names):
            w = text_width(n, f) + 36
            on = i == self.active
            self.create_text(x + w / 2, 20, text=n, fill=C["text"] if on else C["muted"], font=f)
            if on:
                self.create_rectangle(x + 10, 40, x + w - 10, 43, fill=C["accent"], outline=C["accent"])
            self.rects.append((x, x + w))
            x += w
        self.create_line(0, 43, self.winfo_width(), 43, fill=C["line"])
        self.tag_raise("all")


def tree_box(master, columns, heads, widths, stretch_col, height=8):
    box = tk.Frame(master, bg=C["line"], padx=1, pady=1)
    inner = tk.Frame(box, bg=C["card"])
    inner.pack(fill="both", expand=True)
    tv = ttk.Treeview(inner, columns=columns, show="headings", height=height, selectmode="extended")
    for c, t, w in zip(columns, heads, widths):
        tv.heading(c, text=t, anchor="w")
        tv.column(c, width=w, anchor="w", stretch=(c == stretch_col))
    sb = ttk.Scrollbar(inner, orient="vertical", command=tv.yview)
    tv.configure(yscrollcommand=sb.set)
    tv.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")
    return box, tv


# --------------------------------------------------------------------------
# Dialogs
# --------------------------------------------------------------------------
class AddInstanceDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, "New instance", 560, 780)
        self.loader = "fabric"
        b = tk.Frame(self, bg=C["panel"])
        b.pack(fill="both", expand=True, padx=32, pady=28)
        lbl(b, "New instance", 20, "bold").pack(anchor="w")
        self.info = hint(b, "", 480)
        self.info.pack(anchor="w", pady=(4, 16))
        field_label(b, "Name").pack(anchor="w", pady=(0, 6))
        self.name = tk.StringVar(value="New instance")
        e = entry(b, self.name)
        e.pack(fill="x")
        e.entry.focus_set()
        e.entry.select_range(0, "end")
        field_label(b, "Game type").pack(anchor="w", pady=(16, 6))
        row = tk.Frame(b, bg=C["panel"])
        row.pack(anchor="w")
        self.lbtns = {}
        for key, name in LOADERS.items():
            btn = Btn(row, name, lambda k=key: self.set_loader(k), "secondary", h=34, size=9, w=92)
            btn.pack(side="left", padx=(0, 5))
            self.lbtns[key] = btn
        field_label(b, "Minecraft version").pack(anchor="w", pady=(16, 6))
        self.ver = tk.StringVar()
        self.box = ttk.Combobox(b, textvariable=self.ver, state="readonly", font=font(10))
        self.box.pack(fill="x")
        self.snap = tk.BooleanVar(value=False)
        self.api = tk.BooleanVar(value=True)
        self.sw = tk.Frame(b, bg=C["panel"])
        self.sw.pack(fill="x", pady=(18, 0))
        self.snap_row = switch_row(self.sw, "Show snapshots", self.snap, "Include development snapshots in the list.")
        self.snap_row.pack(fill="x", pady=6)
        self.snap.trace_add("write", lambda *_: self.refresh())
        self.api_row = switch_row(self.sw, "Install Fabric API", self.api,
                                  "Most Fabric mods need it. Kept up to date automatically.")
        self.api_row.pack(fill="x", pady=6)
        self.boost = tk.BooleanVar(value=True)
        self.boost_row = switch_row(self.sw, "Spectra Boost", self.boost,
                                    "Adds Sodium, Lithium and other performance mods, plus tuned Java flags.")
        self.boost_row.pack(fill="x", pady=6)
        btns = tk.Frame(b, bg=C["panel"])
        btns.pack(side="bottom", fill="x")
        Btn(btns, "Create instance", self.create, "primary", h=44, size=10).pack(side="right")
        Btn(btns, "Cancel", self.destroy, "ghost", h=44).pack(side="right", padx=(0, 8))
        self.bind("<Return>", lambda _e: self.create())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.set_loader("fabric")

    def set_loader(self, key):
        self.loader = key
        for k, btn in self.lbtns.items():
            btn.style = "primary" if k == key else "secondary"
            btn.draw()
        self.info.config(text=LOADER_INFO[key] + " A matching Java is set up for you the first time you play.")
        if key == "fabric":
            self.api_row.pack(fill="x", pady=6)
        else:
            self.api_row.pack_forget()
        if key == "vanilla":
            self.boost_row.pack_forget()
        else:
            self.boost_row.pack(fill="x", pady=6)
        if key in ("forge", "neoforge"):
            self.snap_row.pack_forget()
        else:
            self.snap_row.pack(fill="x", pady=6, before=self.api_row if key == "fabric" else None)
        self.refresh()

    def refresh(self):
        loader = self.loader
        if loader == "fabric" and self.app.game_versions:
            self.fill(self.app.game_versions)
            return
        cached = self.app.loader_versions.get(loader)
        if cached is not None:
            self.fill(cached)
            return
        self.box.configure(values=[])
        self.ver.set("Loading…")

        def done(items):
            self.app.loader_versions[loader] = items
            if self.winfo_exists() and self.loader == loader:
                self.fill(items)

        def fail(e):
            if self.winfo_exists() and self.loader == loader:
                self.ver.set("")
                self.app.toast(f"Could not load {LOADERS[loader]} versions", "err")
        self.app.bg(lambda: list_game_versions(loader), done, fail)

    def fill(self, items):
        vs = [v for v, stable in items if stable or (self.snap.get() and self.loader in ("vanilla", "fabric", "quilt"))]
        self.box.configure(values=vs)
        if vs and self.ver.get() not in vs:
            self.ver.set(vs[0])
        elif not vs:
            self.ver.set("")

    def create(self):
        name = self.name.get().strip()
        if not name or not self.ver.get() or self.ver.get() == "Loading…":
            messagebox.showwarning("New instance", "Enter a name and pick a version.", parent=self)
            return
        inst = {"id": new_instance_id(name), "name": name, "version": self.ver.get(), "loader": self.loader,
                "ram_gb": 4, "java": "", "jvm_args": "",
                "auto_fabric_api": self.api.get() and self.loader == "fabric", "mods": {}}
        boost = self.boost.get() and self.loader in PERF_MODS
        if boost:
            inst["perf_flags"] = True
        save_instance(inst)
        game_dir_of(inst).mkdir(parents=True, exist_ok=True)
        self.app.refresh_instances(select=inst["id"])
        if boost:
            self.app.toast(f"Created {name}. Adding performance mods…")
            self.app.bg(lambda: install_perf_mods(inst, self.app.log),
                        lambda _r: self.app.toast(f"{name} is ready with Spectra Boost"),
                        lambda e: self.app.log(f"WARNING: Spectra Boost failed: {e}"))
        else:
            self.app.toast(f"Created {name}")
        self.destroy()




class EditInstanceDialog(Dialog):
    HUES = (None, 0.0, 0.06, 0.12, 0.33, 0.5, 0.6, 0.75, 0.88)

    def __init__(self, app, inst, tab=0):
        super().__init__(app, f"{inst['name']}", 1040, 700)
        self.inst = inst
        top = tk.Frame(self, bg=C["panel"])
        top.pack(fill="x", padx=32, pady=(26, 0))
        self.title_lbl = lbl(top, inst["name"], 20, "bold")
        self.title_lbl.pack(anchor="w")
        lbl(top, f"Minecraft {inst['version']}  ·  {loader_label(inst)}  ·  " + (
            f"played {fmt_playtime(inst['playtime_s'])}" if inst.get("playtime_s") else "not played yet"),
            10, color=C["muted"]).pack(anchor="w", pady=(2, 10))
        self.modded = loader_of(inst) != "vanilla"
        self.builders = [("settings", "Settings", self.build_settings)]
        if self.modded:
            self.builders.append(("mods", "Mods", lambda p: ContentTab(p, self, "mods")))
        self.builders.append(("resourcepack", "Resource packs", lambda p: ContentTab(p, self, "resourcepack")))
        if self.modded:
            self.builders.append(("shader", "Shaders", lambda p: ContentTab(p, self, "shader")))
        self.builders += [("datapack", "Datapacks", lambda p: ContentTab(p, self, "datapack")),
                          ("worlds", "Worlds", lambda p: WorldsTab(p, self)),
                          ("servers", "Servers", lambda p: ServersTab(p, self)),
                          ("snapshots", "Snapshots", lambda p: SnapshotsTab(p, self)),
                          ("launch", "Launch options", lambda p: LaunchOptionsTab(p, self)),
                          ("screenshots", "Screenshots", lambda p: ScreenshotsTab(p, self))]
        self.frames = [None] * len(self.builders)
        self.tabs = Tabs(self, [b[1] for b in self.builders], self.switch)
        self.tabs.pack(fill="x", padx=32)
        self.stage = tk.Frame(self, bg=C["panel"])
        self.stage.pack(fill="both", expand=True, padx=32, pady=(18, 24))
        if isinstance(tab, str):
            keys = [b[0] for b in self.builders]
            tab = keys.index(tab) if tab in keys else 0
        tab = min(tab, len(self.frames) - 1)
        self.tabs.active = tab
        self.switch(tab)
        self.bind("<Escape>", lambda _e: self.destroy())

    def switch(self, i):
        for f in self.frames:
            if f is not None:
                f.pack_forget()
        if self.frames[i] is None:
            self.frames[i] = self.builders[i][2](self.stage)
        self.frames[i].pack(fill="both", expand=True)

    # ---- settings tab
    def build_settings(self, parent):
        f = tk.Frame(parent, bg=C["panel"])
        i = self.inst
        self.v_name = tk.StringVar(value=i["name"])
        self.v_ram = tk.DoubleVar(value=float(i.get("ram_gb", 4)))
        self.v_java = tk.StringVar(value=i.get("java", ""))
        self.v_args = tk.StringVar(value=i.get("jvm_args", ""))
        self.v_api = tk.BooleanVar(value=i.get("auto_fabric_api", True))
        self.v_perf = tk.BooleanVar(value=bool(i.get("perf_flags")))
        self.v_w = tk.StringVar(value=str(i.get("width") or ""))
        self.v_h = tk.StringVar(value=str(i.get("height") or ""))
        self.v_full = tk.BooleanVar(value=bool(i.get("fullscreen")))
        self.v_server = tk.StringVar(value=i.get("server", ""))
        self.hue = i.get("hue")
        f.grid_columnconfigure(0, weight=1, uniform="s")
        f.grid_columnconfigure(1, weight=1, uniform="s")
        col = tk.Frame(f, bg=C["panel"])
        col.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        col.grid_columnconfigure(0, weight=1)
        field_label(col, "Name").grid(row=0, column=0, sticky="w", pady=(0, 6))
        entry(col, self.v_name).grid(row=1, column=0, sticky="ew")

        field_label(col, "Memory").grid(row=2, column=0, sticky="w", pady=(20, 4))
        mem = tk.Frame(col, bg=C["panel"])
        mem.grid(row=3, column=0, sticky="ew")
        self.mem_lbl = lbl(mem, "", 12, "bold", C["accent"], width=9, anchor="e")
        self.mem_lbl.pack(side="right")
        Slider(mem, self.v_ram, 1, 32, 0.5).pack(side="left", fill="x", expand=True)
        self.v_ram.trace_add("write", lambda *_: self.mem_lbl.config(text=f"{self._ram():g} GB"))
        self.mem_lbl.config(text=f"{self._ram():g} GB")

        field_label(col, "Java path (optional)").grid(row=4, column=0, sticky="w", pady=(18, 6))
        jr = tk.Frame(col, bg=C["panel"])
        jr.grid(row=5, column=0, sticky="ew")
        Btn(jr, "Browse", self.browse, "secondary", h=38).pack(side="right", padx=(8, 0))
        entry(jr, self.v_java).pack(side="left", fill="x", expand=True)
        hint(col, "Leave empty and Spectra downloads a matching Java for you.", 420).grid(row=6, column=0, sticky="w", pady=(6, 0))

        field_label(col, "Extra JVM arguments").grid(row=7, column=0, sticky="w", pady=(18, 6))
        entry(col, self.v_args).grid(row=8, column=0, sticky="ew")
        if loader_of(self.inst) == "fabric":
            switch_row(col, "Keep Fabric API installed and up to date", self.v_api).grid(row=9, column=0, sticky="ew", pady=(18, 0))
        switch_row(col, "Optimized Java flags", self.v_perf, "Smoother frame times on most computers.").grid(
            row=10, column=0, sticky="ew", pady=(14, 0))

        col2 = tk.Frame(f, bg=C["panel"])
        col2.grid(row=0, column=1, sticky="nsew", padx=(16, 0))
        col2.grid_columnconfigure(0, weight=1)
        field_label(col2, "Game window").grid(row=0, column=0, sticky="w", pady=(0, 6))
        wr = tk.Frame(col2, bg=C["panel"])
        wr.grid(row=1, column=0, sticky="w")
        e1 = entry(wr, self.v_w, width=7)
        e1.pack(side="left")
        lbl(wr, "  ×  ", 11, color=C["muted"]).pack(side="left")
        e2 = entry(wr, self.v_h, width=7)
        e2.pack(side="left")
        lbl(wr, "   pixels, empty = default", 9, color=C["dim"]).pack(side="left")
        switch_row(col2, "Start in fullscreen", self.v_full).grid(row=2, column=0, sticky="ew", pady=(14, 0))

        field_label(col2, "Join a server on launch").grid(row=3, column=0, sticky="w", pady=(20, 6))
        entry(col2, self.v_server).grid(row=4, column=0, sticky="ew")
        hint(col2, "For example play.example.net or 192.168.1.5:25565. Leave empty to open the main menu.", 420).grid(
            row=5, column=0, sticky="w", pady=(6, 0))

        field_label(col2, "Card colour").grid(row=6, column=0, sticky="w", pady=(20, 8))
        self.hue_row = tk.Frame(col2, bg=C["panel"])
        self.hue_row.grid(row=7, column=0, sticky="w")
        self.draw_hues()
        field_label(col2, "Icon").grid(row=8, column=0, sticky="w", pady=(20, 8))
        ir = tk.Frame(col2, bg=C["panel"])
        ir.grid(row=9, column=0, sticky="w")
        self.icon_prev = tk.Canvas(ir, width=48, height=48, bg=C["panel"], highlightthickness=0, bd=0)
        self.icon_prev.pack(side="left", padx=(0, 12))
        Btn(ir, "Choose image…", self.pick_icon, "secondary", h=36, size=9).pack(side="left")
        Btn(ir, "Use default", self.reset_icon, "ghost", h=36, size=9).pack(side="left", padx=(6, 0))
        self.draw_icon_prev()
        Btn(f, "Save changes", self.save, "primary", h=44).grid(row=1, column=0, columnspan=2, sticky="e", pady=(14, 0))
        f.grid_rowconfigure(0, weight=1)
        return f

    def draw_hues(self):
        for w in self.hue_row.winfo_children():
            w.destroy()
        for h in self.HUES:
            cv = tk.Canvas(self.hue_row, width=34, height=34, bg=C["panel"], highlightthickness=0, bd=0, cursor="hand2")
            cv.pack(side="left", padx=(0, 8))
            on = (h == self.hue)
            ring = C["text"] if on else C["panel"]
            if h is None:
                cv.create_oval(3, 3, 31, 31, fill=C["sunk"], outline=ring if on else C["line2"], width=3 if on else 1, dash=() if on else (3, 3))
                cv.create_text(17, 17, text="A", fill=C["muted"], font=font(9, "bold"))
            else:
                c1, c2 = inst_colors(self.inst["id"], h)
                cv.create_oval(3, 3, 31, 31, fill=c2, outline=ring, width=3)
                cv.create_arc(3, 3, 31, 31, start=45, extent=180, fill=c1, outline="")
            cv.bind("<Button-1>", lambda _e, h=h: self.set_hue(h))

    def draw_icon_prev(self):
        cv = self.icon_prev
        cv.delete("all")
        cv.create_image(4, 4, anchor="nw", image=inst_icon(cv, dict(self.inst, hue=self.hue), 40, 10))

    def pick_icon(self):
        p = filedialog.askopenfilename(parent=self, title="Choose an icon (PNG or GIF)", filetypes=ICON_TYPES)
        if not p:
            return
        try:
            probe = tk.PhotoImage(master=self, file=p)
            if probe.width() < 8 or probe.height() < 8:
                raise tk.TclError("too small")
        except tk.TclError:
            self.app.toast("Pick a PNG or GIF image", "err")
            return
        ext = ".gif" if p.lower().endswith(".gif") else ".png"
        name = f"icon-{int(time.time())}{ext}"
        try:
            shutil.copyfile(p, INSTANCES / self.inst["id"] / name)
        except OSError as e:
            self.app.toast(f"Could not copy the image: {e}", "err")
            return
        self.drop_icon()
        self.inst["icon"] = name
        save_instance(self.inst)
        self.draw_icon_prev()
        self.app.refresh_instances(select=self.inst["id"])
        self.app.toast("Icon updated")

    def drop_icon(self):
        old = custom_icon_path(self.inst)
        if old:
            try:
                old.unlink()
            except OSError:
                pass
        self.inst.pop("icon", None)

    def reset_icon(self):
        if not self.inst.get("icon"):
            return
        self.drop_icon()
        save_instance(self.inst)
        self.draw_icon_prev()
        self.app.refresh_instances(select=self.inst["id"])
        self.app.toast("Icon reset")

    def set_hue(self, h):
        self.hue = h
        self.draw_hues()
        self.draw_icon_prev()

    def _ram(self):
        try:
            return float(self.v_ram.get())
        except (tk.TclError, ValueError):
            return 4.0

    def browse(self):
        p = filedialog.askopenfilename(parent=self, title="Select the java executable")
        if p:
            self.v_java.set(p)

    @staticmethod
    def _int(s):
        try:
            return max(0, int(str(s).strip()))
        except ValueError:
            return 0

    def save(self):
        self.inst.update(name=self.v_name.get().strip() or self.inst["name"], ram_gb=self._ram(),
                         java=self.v_java.get().strip(), jvm_args=self.v_args.get().strip(),
                         auto_fabric_api=self.v_api.get(), perf_flags=self.v_perf.get(), width=self._int(self.v_w.get()),
                         height=self._int(self.v_h.get()), fullscreen=self.v_full.get(),
                         server=self.v_server.get().strip())
        if self.hue is None:
            self.inst.pop("hue", None)
        else:
            self.inst["hue"] = self.hue
        save_instance(self.inst)
        self.app.refresh_instances(select=self.inst["id"])
        self.title_lbl.config(text=self.inst["name"])
        self.app.toast("Instance saved")


# --------------------------------------------------------------------------
# Instance grid (cards drawn on a canvas)
# --------------------------------------------------------------------------
def inst_colors(seed, hue=None):
    h = int(hashlib.md5(seed.encode()).hexdigest()[:6], 16)
    hue = (h % 360) / 360.0 if hue is None else float(hue)
    a = colorsys.hsv_to_rgb(hue, 0.62, 0.86)
    b = colorsys.hsv_to_rgb((hue + 0.14) % 1.0, 0.78, 0.40)
    return rgb_hex([v * 255 for v in a]), rgb_hex([v * 255 for v in b])


ICON_TYPES = (("Images", "*.png *.gif"), ("PNG", "*.png"), ("GIF", "*.gif"))


def custom_icon_path(inst):
    name = inst.get("icon")
    if not name:
        return None
    p = INSTANCES / inst["id"] / name
    return p if p.is_file() else None


def inst_icon(master, inst, size, radius):
    """The instance's icon image: its custom picture if one was chosen, otherwise the generated gradient."""
    p = custom_icon_path(inst)
    if p:
        key = ("icon", str(p), p.stat().st_mtime, size, radius)
        if key in _IMGS:
            return _IMGS[key]
        try:
            src = tk.PhotoImage(master=master, file=str(p))
            w, h = src.width(), src.height()
            s = min(w, h)
            x0, y0 = (w - s) // 2, (h - s) // 2
            sq = tk.PhotoImage(master=master, width=s, height=s)
            sq.tk.call(sq.name, "copy", src.name, "-from", x0, y0, x0 + s, y0 + s, "-to", 0, 0)
            k = max(1, s // size)
            if k > 1:
                sq = sq.subsample(k)
            d = s // k
            if d != size:
                q = 8
                pz = max(1, min(q, round(q * size / d)))
                sq = sq.zoom(pz).subsample(q)
            out = tk.PhotoImage(master=master, width=size, height=size)
            ox = (size - sq.width()) // 2
            oy = (size - sq.height()) // 2
            out.tk.call(out.name, "copy", sq.name, "-from", 0, 0, min(sq.width(), size), min(sq.height(), size),
                        "-to", max(0, ox), max(0, oy))
            r = int(radius)
            for dy in range(r):
                for dx in range(r):
                    if (r - dx - 0.5) ** 2 + (r - dy - 0.5) ** 2 > r * r:
                        for px, py in ((dx, dy), (size - 1 - dx, dy), (dx, size - 1 - dy), (size - 1 - dx, size - 1 - dy)):
                            out.transparency_set(px, py, True)
            _IMGS[key] = out
            return out
        except (tk.TclError, OSError):
            pass
    c1, c2 = inst_colors(inst["id"], inst.get("hue"))
    return grad_image(master, size, size, c1, c2, radius)


NAVH, HERO = 64, 300


def sky_stops():
    if C.get("tint", 1.0) == 0.0:
        return [(0.0, "#7f9cf2"), (0.45, "#b39af0"), (0.75, "#f4a3b5"), (1.0, "#ffd0a0")]
    return [(0.0, "#0d0824"), (0.4, "#241150"), (0.7, "#6a2a78"), (0.88, "#d4566f"), (1.0, "#ff9b5e")]


def sky_at(y):
    """Colour of the sunset sky at a vertical position (0 .. NAVH + HERO)."""
    stops = sky_stops()
    f = max(0.0, min(1.0, y / float(NAVH + HERO)))
    for (a, ca), (b, cb) in zip(stops, stops[1:]):
        if f <= b:
            return mix(ca, cb, (f - a) / (b - a))
    return stops[-1][1]


def paint_sky(cv, y0, y1, w, off):
    """Paint the slice y0..y1 of the sky (canvas y = sky y - off), with stars in the dark theme."""
    step = 4
    for y in range(y0, y1, step):
        cv.create_rectangle(0, y - off, w + 2, y + step - off, fill=sky_at(y + step / 2.0), outline="")
    if C.get("tint", 1.0) == 0.0:
        return
    import random
    rng = random.Random(11)
    for _ in range(90):
        sx, sy, br = rng.random(), rng.random() * 0.7 * (NAVH + HERO), rng.random()
        if y0 <= sy < y1:
            s = 1 if br < 0.7 else 2
            x = sx * w
            cv.create_rectangle(x, sy - off, x + s, sy - off + s, outline="",
                                fill=mix(sky_at(sy), "#ffffff", 0.35 + 0.55 * br * (1 - sy / (NAVH + HERO))))


def paint_horizon(cv, w, off):
    """Sun and pixel skyline at the bottom of the hero (hero canvas coordinates: sky y - NAVH)."""
    import random
    cx, cy = w * 0.74, HERO - 70
    for r, k in ((150, 0.10), (120, 0.18), (96, 0.30), (78, 1.0)):
        col = mix(sky_at(NAVH + cy), "#ffb36b", k) if k < 1 else "#ffbe73"
        cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col, outline="")
    rng = random.Random(5)
    layers = ((mix(sky_at(NAVH + HERO), C["bg"], 0.55), 78, 0), (C["bg"], 52, 1))
    for col, maxh, front in layers:
        x = -rng.randint(0, 30)
        while x < w:
            bw = rng.randint(22, 58)
            bh = rng.randint(14, maxh)
            cv.create_rectangle(x, HERO - bh, x + bw, HERO + 2, fill=col, outline="")
            if front and bh > 26:
                for wy in range(HERO - bh + 8, HERO - 8, 12):
                    for wx in range(int(x) + 6, int(x) + bw - 6, 10):
                        if rng.random() < 0.22:
                            cv.create_rectangle(wx, wy, wx + 3, wy + 4, fill="#ffbf6b", outline="")
            x += bw + rng.randint(0, 6)


class TopBar(tk.Canvas):
    """Sky strip with the pill navigation and the account chip."""
    ITEMS = (("instances", "Home"), ("library", "Library"), ("modpacks", "Discover"), ("skins", "Skins"),
             ("hosting", "Servers"), ("cursor", "Cursor"), ("console", "Console"), ("settings", "Settings"))

    def __init__(self, master, app):
        super().__init__(master, height=NAVH, bg=sky_at(32), highlightthickness=0, bd=0)
        self.app, self.active, self.hover = app, "instances", None
        self.bind("<Configure>", lambda _e: self.draw())

    def set_active(self, name):
        self.active = name
        self.draw()

    def _hover(self, key):
        if key != self.hover:
            self.hover = key
            self.draw()

    def draw(self):
        cv = self
        cv.delete("all")
        w = max(cv.winfo_width(), 700)
        if not GLASS.backdrop(cv, w, 0, 0):
            paint_sky(cv, 0, NAVH, w, 0)
        base = mix(sky_at(32), "#000000", 0.5)
        f = font(10, "bold")
        widths = [text_width(t, f) + 30 for _k, t in self.ITEMS]
        x0, y0, y1 = 24, 12, NAVH - 12
        glass_panel(cv, x0, y0, x0 + sum(widths) + 8, y1, 20, base, 0.13)
        x = x0 + 4
        for (key, text), wd in zip(self.ITEMS, widths):
            tag = "nav_" + key
            act, hov = key == self.active, key == self.hover
            if act:
                glass_panel(cv, x, y0 + 4, x + wd, y1 - 4, 16, mix(base, C["accent"], 0.85 if GLASS.active else 0.5), 0.14, tag, tint=0.62)
            elif hov:
                glass_panel(cv, x, y0 + 4, x + wd, y1 - 4, 16, mix(base, "#ffffff", 0.06), 0.10, tag, tint=0.16)
            cv.create_text(x + wd / 2, NAVH / 2, text=text, fill="#ffffff" if (act or hov) else "#c9c2e0", font=f, tags=tag)
            cv.tag_bind(tag, "<Button-1>", lambda _e, k=key: self.app.show_page(k))
            cv.tag_bind(tag, "<Enter>", lambda _e, k=key: (self.config(cursor="hand2"), self._hover(k)))
            cv.tag_bind(tag, "<Leave>", lambda _e: (self.config(cursor=""), self._hover(None)))
            x += wd
        # account chip
        a = self.app.current_account()
        cw = 176
        cx0 = w - 24 - cw
        hov = self.hover == "chip"
        glass_panel(cv, cx0, 10, cx0 + cw, NAVH - 10, 22, base, 0.20 if hov else 0.13, "chip")
        if a:
            draw_avatar(cv, cx0 + 8, 16, 32, acct_key(a), tag="chip")
            cv.create_text(cx0 + 50, 26, text=fit_text(a["username"], font(9, "bold"), cw - 62), anchor="w",
                           fill="#ffffff", font=font(9, "bold"), tags="chip")
            cv.create_text(cx0 + 50, 40, text="Microsoft account", anchor="w", fill="#c9c2e0", font=font(7), tags="chip")
        else:
            cv.create_oval(cx0 + 8, 16, cx0 + 40, 48, fill=mix(base, "#ffffff", 0.12), outline="", tags="chip")
            draw_icon(cv, "user", cx0 + 24, 32, 14, "#c9c2e0")
            cv.create_text(cx0 + 50, 26, text="Not signed in", anchor="w", fill="#ffffff", font=font(9, "bold"), tags="chip")
            cv.create_text(cx0 + 50, 40, text="Click to sign in", anchor="w", fill="#ffd9a8", font=font(7), tags="chip")
        cv.tag_bind("chip", "<Button-1>", lambda _e: self.app.show_page("accounts"))
        cv.tag_bind("chip", "<Enter>", lambda _e: (self.config(cursor="hand2"), self._hover("chip")))
        cv.tag_bind("chip", "<Leave>", lambda _e: (self.config(cursor=""), self._hover(None)))


class InstanceList(tk.Canvas):
    """The sidebar list of instances."""
    RH, GAP = 58, 4

    def __init__(self, master, app):
        super().__init__(master, bg=C["side"], highlightthickness=0, bd=0)
        self.app, self.hit, self.hover, self._job = app, [], None, None
        self.smooth = SmoothScroll(self)
        self.smooth.attach()
        self.bind("<Configure>", lambda _e: self.schedule())
        self.bind("<Motion>", lambda e: self._set_hover(self._at(e)))
        self.bind("<Leave>", lambda _e: self._set_hover(None), add="+")
        self.bind("<Button-1>", self._click)
        self.bind("<Double-Button-1>", self._double)
        for seq in ("<Button-3>", "<Button-2>", "<Control-Button-1>"):
            self.bind(seq, self._context)

    def schedule(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(25, self.draw)

    def draw(self):
        self._job = None
        cv = self
        cv.delete("all")
        self.hit = []
        w = max(cv.winfo_width(), 200)
        insts = self.app.instances
        if not insts:
            cv.create_text(w / 2, 60, text="No instances yet", fill=C["muted"], font=font(10, "bold"))
            cv.create_text(w / 2, 84, text="Press + to create one", fill=C["dim"], font=font(9))
            cv.configure(scrollregion=(0, 0, w, cv.winfo_height()))
            return
        y = 4
        for inst in insts:
            iid = inst["id"]
            sel, hov = iid == self.app.sel_id, self.hover == iid
            if sel:
                rrect(cv, 8, y, w - 8, y + self.RH, 14, fill=C["nav_on"], outline=C["nav_on_bd"])
                spec(cv, 8, y, w - 8, y + self.RH, 14, mix(C["nav_on"], "#ffffff", 0.18), None, 0.7)
            elif hov:
                rrect(cv, 8, y, w - 8, y + self.RH, 14, fill=C["nav_hover"], outline=C["nav_hover"])
            cv.create_image(18, y + 9, anchor="nw", image=inst_icon(cv, inst, 40, 10))
            if not inst.get("icon"):
                cv.create_text(38, y + 29, text=inst["version"].split("-")[0][:6], fill="#ffffff", font=font(8, "bold"))
            cv.create_text(68, y + 21, text=fit_text(inst["name"], font(10, "bold"), w - 68 - 24), anchor="w",
                           fill=C["text"] if (sel or hov) else mix(C["text"], C["muted"], 0.25), font=font(10, "bold"))
            cv.create_text(68, y + 39, text=fit_text(f"{inst['version']}  ·  {loader_label(inst)}", font(8), w - 68 - 24),
                           anchor="w", fill=C["muted"], font=font(8))
            if sel and self.app.busy:
                cv.create_oval(w - 26, y + 24, w - 18, y + 32, fill=C["accent"], outline="")
            elif inst.get("favorite"):
                cv.create_text(w - 22, y + 29, text="\u2605", fill=C["accent"], font=font(10))
            self.hit.append((8, y, w - 8, y + self.RH, iid))
            y += self.RH + self.GAP
        cv.configure(scrollregion=(0, 0, w, max(y + 4, cv.winfo_height())))

    def _at(self, e):
        x, y = self.canvasx(e.x), self.canvasy(e.y)
        for x1, y1, x2, y2, iid in self.hit:
            if x1 <= x <= x2 and y1 <= y <= y2:
                return iid
        return None

    def _set_hover(self, iid):
        if iid != self.hover:
            self.hover = iid
            self.config(cursor="hand2" if iid else "")
            self.draw()

    def _click(self, e):
        iid = self._at(e)
        if iid:
            self.app.select(iid)

    def _double(self, e):
        iid = self._at(e)
        if iid:
            self.app.select(iid)
            self.app.launch(iid)

    def _context(self, e):
        iid = self._at(e)
        if iid:
            self.app.select(iid)
            self.app.card_menu(e, iid)


class HomePage(tk.Frame):
    """Hero banner for the selected instance with Play, plus an overview underneath."""

    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app, self._job, self._imgs = app, None, []
        self.hero = tk.Canvas(self, height=HERO, bg=C["bg"], highlightthickness=0, bd=0)
        self.hero.pack(fill="x")
        self.scroll = ScrollFrame(self)
        self.scroll.pack(fill="both", expand=True)
        self.body = self.scroll.body
        bgc = sky_at(NAVH + 198)
        app.hero_play = Btn(self.hero, "PLAY", app.launch, "primary", w=176, h=52, size=12, r=16, bg=bgc, icon="play")
        self.ver_box = tk.Canvas(self.hero, width=210, height=52, bg=bgc, highlightthickness=0, bd=0, cursor="hand2")
        self.ver_box.bind("<Button-1>", lambda _e: app.edit_instance(app.sel_id))
        self.folder_btn = Btn(self.hero, "Open folder", lambda: app.open_instance(), "secondary", w=132, h=52, r=16, bg=bgc)
        self.new_btn = Btn(self.hero, "New instance", app.add_instance, "primary", w=190, h=52, r=16, bg=bgc, icon="plus")
        self.hero.bind("<Configure>", lambda _e: self.schedule())

    def schedule(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(30, self.draw_hero)

    def draw_hero(self):
        self._job = None
        cv = self.hero
        cv.delete("all")
        w = max(cv.winfo_width(), 700)
        if not GLASS.backdrop(cv, w, 0, NAVH):
            paint_sky(cv, NAVH, NAVH + HERO, w, NAVH)
            paint_horizon(cv, w, NAVH)
        inst = self.app.instance_by_id(self.app.sel_id)
        shade = mix(sky_at(NAVH + 40), "#000000", 0.5)

        def chip(x, text):
            fw = text_width(text, font(8, "bold")) + 22
            glass_panel(cv, x, 24, x + fw, 48, 12, shade, 0.14)
            cv.create_text(x + fw / 2, 36, text=text, fill="#e9e4ff", font=font(8, "bold"))
            return x + fw + 8

        def title(x, y, text, size):
            f = font(size, "bold")
            cv.create_text(x + 2, y + 2, text=text, anchor="w", fill=mix(sky_at(NAVH + y), "#000000", 0.55), font=f)
            cv.create_text(x, y, text=text, anchor="w", fill="#ffffff", font=f)

        if inst:
            x = chip(40, loader_label(inst).upper())
            x = chip(x, f"MINECRAFT {inst['version']}")
            chip(x, f"{inst.get('ram_gb', 4):g} GB")
            c1, _c2 = inst_colors(inst["id"], inst.get("hue"))
            if not inst.get("icon"):
                cv.create_rectangle(38, 66, 126, 154, fill=mix(c1, "#ffffff", 0.25), outline="")
            cv.create_image(40, 68, anchor="nw", image=inst_icon(cv, inst, 84, 16))
            if not inst.get("icon"):
                cv.create_text(82, 110, text=inst["version"].split("-")[0][:7], fill="#ffffff", font=font(11, "bold"))
            title(144, 96, fit_text(inst["name"], font(30, "bold"), max(200, w - 144 - 40)), 30)
            bits = [f"Played {fmt_playtime(inst['playtime_s'])}" if inst.get("playtime_s") else "Not played yet"]
            if inst.get("last_played"):
                bits.append("Last played " + time.strftime("%b %d", time.localtime(inst["last_played"])))
            cv.create_text(144, 134, text="   ·   ".join(bits), anchor="w", fill="#f1e8ff", font=font(10))
            cv.create_window(40, 172, anchor="nw", window=self.app.hero_play)
            vb = self.ver_box
            vb.delete("all")
            vb._glass_scene = getattr(cv, "_glass_scene", None)
            vb.glass_origin = (228, NAVH + 172)
            glass_panel(vb, 0, 0, 210, 52, 16, shade, 0.16)
            vb.create_text(18, 17, text="VERSION", anchor="w", fill="#c9c2e0", font=font(7, "bold"))
            vb.create_text(18, 35, text=fit_text(f"{inst['version']}  ·  {loader_label(inst)}", font(10, "bold"), 176),
                           anchor="w", fill="#ffffff", font=font(10, "bold"))
            cv.create_window(228, 172, anchor="nw", window=vb)
            cv.create_window(450, 172, anchor="nw", window=self.folder_btn)
        else:
            chip(40, "WELCOME")
            title(40, 96, "Welcome to Spectra", 30)
            cv.create_text(42, 134, text="Create an instance and pick a Minecraft version. Java is set up for you.",
                           anchor="w", fill="#f1e8ff", font=font(10))
            cv.create_window(40, 172, anchor="nw", window=self.new_btn)

    def refresh(self):
        self.draw_hero()
        self.build_body()

    def build_body(self):
        app = self.app
        for ch in self.body.winfo_children():
            ch.destroy()
        self._imgs = []
        inst = app.instance_by_id(app.sel_id)
        row = tk.Frame(self.body, bg=C["bg"])
        row.pack(fill="x", padx=32, pady=(16, 6))
        for text, tab in (("Overview", None), ("Mods", "mods"), ("Worlds", "worlds"),
                          ("Screenshots", "screenshots"), ("Settings", 0)):
            if tab is None:
                cmd = lambda: None
            else:
                cmd = lambda t=tab: app.edit_instance(app.sel_id, tab=t) if app.sel_id else app.toast("Create an instance first", "err")
            n = NavItem(row, text, "", cmd)
            n.configure(bg=C["bg"])
            n._set(active=tab is None)
            n.pack(side="left", padx=(0, 4))
        if not inst:
            self._steps()
            return
        tiles = tk.Frame(self.body, bg=C["bg"])
        tiles.pack(fill="x", padx=32, pady=(8, 0))
        data = (("PLAYTIME", fmt_playtime(inst["playtime_s"]) if inst.get("playtime_s") else "None yet"),
                ("MODS INSTALLED", str(len(inst.get("mods", {})))),
                ("MEMORY", f"{inst.get('ram_gb', 4):g} GB"))
        for i, (k, v) in enumerate(data):
            tiles.grid_columnconfigure(i, weight=1, uniform="t")
            self._tile(tiles, k, v).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
        if (inst.get("modpack") or {}).get("project"):
            holder = tk.Frame(self.body, bg=C["bg"])
            holder.pack(fill="x", padx=32, pady=(14, 0))

            def pack_done(info, holder=holder, iid=inst["id"]):
                if not holder.winfo_exists() or not info.get("available"):
                    return
                pb = tk.Frame(holder, bg=C["accent"], padx=1, pady=1)
                pb.pack(fill="x")
                pin = tk.Frame(pb, bg=C["card"], padx=20, pady=14)
                pin.pack(fill="x")
                top = tk.Frame(pin, bg=C["card"])
                top.pack(fill="x")
                lbl(top, f"Pack update available: {info.get('current') or 'older'} \u2192 {info['latest']}", 11, "bold",
                    bg=C["card"]).pack(side="left")
                Btn(top, "Update pack", lambda: app.update_pack(iid, info), "primary", h=34, bg=C["card"]).pack(side="right")
                if info.get("notes"):
                    hint(pin, info["notes"][:300] + ("\u2026" if len(info["notes"]) > 300 else ""), 700).pack(anchor="w", pady=(6, 0))
                if info.get("mc_changed"):
                    lbl(pin, f"This update changes Minecraft to {info.get('mc')}.", 9, color=C["danger"], bg=C["card"]).pack(anchor="w", pady=(4, 0))
            app.bg(lambda inst=inst: check_pack_update(inst), pack_done, lambda _e: None)
        box = tk.Frame(self.body, bg=C["line"], padx=1, pady=1)
        box.pack(fill="x", padx=32, pady=(14, 0))
        inner = tk.Frame(box, bg=C["card"], padx=20, pady=16)
        inner.pack(fill="x")
        lbl(inner, "Screenshots", 12, "bold", bg=C["card"]).pack(anchor="w")
        strip = tk.Frame(inner, bg=C["card"])
        strip.pack(fill="x", pady=(10, 0))
        shots = []
        try:
            d = game_dir_of(inst) / "screenshots"
            shots = sorted(d.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)[:4]
        except OSError:
            pass
        shown = 0
        for p in shots:
            try:
                img = tk.PhotoImage(file=str(p))
                img = img.subsample(max(1, -(-img.width() // 220)))
            except tk.TclError:
                continue
            self._imgs.append(img)
            tk.Label(strip, image=img, bd=0, bg=C["card"]).pack(side="left", padx=(0, 10))
            shown += 1
        if not shown:
            lbl(strip, "No screenshots yet. Press F2 in the game to take one.", 10, color=C["muted"], bg=C["card"]).pack(anchor="w")
        lbl(self.body, "Not an official Minecraft product. Not affiliated with Mojang or Microsoft.", 8, color=C["dim"]
            ).pack(anchor="w", padx=32, pady=(14, 20))

    def _tile(self, parent, k, v):
        box = tk.Frame(parent, bg=C["line"], padx=1, pady=1)
        inner = tk.Frame(box, bg=C["card"], padx=18, pady=14)
        inner.pack(fill="x")
        lbl(inner, k, 8, "bold", C["dim"], bg=C["card"]).pack(anchor="w")
        lbl(inner, v, 16, "bold", bg=C["card"]).pack(anchor="w", pady=(4, 0))
        return box

    def _steps(self):
        box = tk.Frame(self.body, bg=C["line"], padx=1, pady=1)
        box.pack(fill="x", padx=32, pady=(10, 0))
        inner = tk.Frame(box, bg=C["card"], padx=22, pady=18)
        inner.pack(fill="x")
        lbl(inner, "Get started", 12, "bold", bg=C["card"]).pack(anchor="w")
        for n, t in enumerate(("Sign in with your Microsoft account (the chip at the top right).",
                               "Press + in the sidebar to create an instance and pick a version and loader.",
                               "Press Play. Java and the game files are downloaded automatically."), 1):
            lbl(inner, f"{n}.  {t}", 10, color=C["muted"], bg=C["card"], anchor="w", justify="left").pack(anchor="w", pady=(8, 0))


# --------------------------------------------------------------------------
# Accounts page
# --------------------------------------------------------------------------
class AccountsPage(tk.Frame):
    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app = app
        self.cancel = threading.Event()
        self.code = self.url = ""
        _, right, _ = app.header(self, "Accounts",
                                 "Sign in with the Microsoft account that owns Minecraft: Java Edition.")
        Btn(right, "Add Microsoft account", self.add_ms, "primary", h=42, icon="plus").pack(side="right")
        self.signin = Card(self, height=212, fill=C["signin"], outline=C["signin_bd"], pad=24)
        sb = self.signin.body
        lbl(sb, "SIGN IN WITH MICROSOFT", 8, "bold", C["accent"], bg=C["signin"]).pack(anchor="w")
        self.code_lbl = lbl(sb, "", 30, "bold", C["text"], mono=True, bg=C["signin"])
        self.code_lbl.pack(anchor="w", pady=(8, 2))
        self.sub_lbl = lbl(sb, "", 10, color=C["muted"], bg=C["signin"], wraplength=640, justify="left")
        self.sub_lbl.pack(anchor="w")
        row = tk.Frame(sb, bg=C["signin"])
        row.pack(anchor="w", pady=(16, 0))
        Btn(row, "Copy code", self.copy, "secondary", h=36, bg=C["signin"]).pack(side="left")
        Btn(row, "Open sign-in page", self.reopen, "secondary", h=36, bg=C["signin"]).pack(side="left", padx=8)
        Btn(row, "Cancel", self.cancel_signin, "ghost", h=36, bg=C["signin"]).pack(side="left")
        self.listf = tk.Frame(self, bg=C["bg"])
        self.listf.pack(fill="x", padx=32, pady=(8, 0))
        self.reload()

    def reload(self):
        for w in self.listf.winfo_children():
            w.destroy()
        app = self.app
        if not app.accounts:
            c = Card(self.listf, height=120)
            c.pack(fill="x", pady=6)
            lbl(c.body, "No accounts yet", 13, "bold", bg=C["card"]).pack(anchor="w", pady=(8, 2))
            lbl(c.body, "Click “Add Microsoft account” to sign in. A Microsoft page opens and the code is copied to your clipboard.",
                10, color=C["muted"], bg=C["card"]).pack(anchor="w")
            return
        cur = app.current_account()
        for a in app.accounts:
            card = Card(self.listf, height=86)
            card.pack(fill="x", pady=6)
            b = card.body
            b.grid_columnconfigure(1, weight=1)
            b.grid_rowconfigure(0, weight=1)
            av = tk.Canvas(b, width=48, height=48, bg=C["card"], highlightthickness=0, bd=0)
            av.grid(row=0, column=0, padx=(0, 16), sticky="w")
            draw_avatar(av, 0, 0, 47, acct_key(a))
            mid = tk.Frame(b, bg=C["card"])
            mid.grid(row=0, column=1, sticky="w")
            lbl(mid, a["username"], 13, "bold", bg=C["card"]).pack(anchor="w")
            lbl(mid, "Microsoft account", 9,
                color=C["muted"], bg=C["card"]).pack(anchor="w")
            right = tk.Frame(b, bg=C["card"])
            right.grid(row=0, column=2, sticky="e")
            if cur and acct_key(a) == acct_key(cur):
                pill(right, "DEFAULT", C["ink"], C["accent"]).pack(side="left", padx=(0, 10))
            else:
                Btn(right, "Make default", lambda a=a: self.set_default(a), "secondary", h=34, bg=C["card"]).pack(
                    side="left", padx=(0, 8))
            Btn(right, "Remove", lambda a=a: self.remove(a), "danger", h=34, bg=C["card"]).pack(side="left")

    def set_default(self, a):
        self.app.cfg["account"] = acct_key(a)
        self.app.save_cfg()
        self.app.refresh_accounts()
        self.reload()

    def remove(self, a):
        if messagebox.askyesno("Remove account", f"Remove {a['username']}?"):
            self.app.accounts.remove(a)
            self.app.save_accounts()
            self.app.refresh_accounts()
            self.reload()


    # ---- Microsoft sign-in
    def show_signin(self, code, sub):
        self.code_lbl.config(text=code, fg=C["text"])
        self.sub_lbl.config(text=sub)
        self.signin.pack(fill="x", padx=32, pady=(4, 8), before=self.listf)

    def cancel_signin(self):
        self.cancel.set()
        self.signin.pack_forget()

    def copy(self):
        if self.code:
            self.clipboard_clear()
            self.clipboard_append(self.code)
            self.app.toast("Code copied")

    def reopen(self):
        if self.url:
            webbrowser.open(self.url)

    def add_ms(self):
        self.cancel.set()
        self.cancel = cancel = threading.Event()
        auth = MSAuth()
        self.code = self.url = ""
        self.show_signin("· · · · · ·", "Contacting Microsoft…")

        def got_code(dc):
            if cancel.is_set() or not self.winfo_exists():
                return
            url, code = dc["verification_uri"], dc["user_code"]
            self.code, self.url = code, url
            self.show_signin(code, f"A Microsoft page is opening at {url}. Paste or type this code there "
                                   "(it was copied to your clipboard), then sign in. Waiting for you to finish…")
            self.clipboard_clear()
            self.clipboard_append(code)
            webbrowser.open(url)
            self.app.bg(lambda: auth.minecraft_account(auth.poll_device(dc, cancel)),
                        self.signed_in, self.failed)

        self.app.bg(auth.start_device, got_code, self.failed)

    def signed_in(self, acct):
        self.app.add_account(acct)
        if self.winfo_exists():
            self.signin.pack_forget()
            self.reload()
        self.app.toast(f"Signed in as {acct['username']}")

    def failed(self, err):
        if self.cancel.is_set() or not self.winfo_exists():
            return
        self.code_lbl.config(text="Sign-in failed", fg=C["danger"])
        self.sub_lbl.config(text=str(err))


# --------------------------------------------------------------------------
# Cursor customisation
#   launcher only        - Tk cursor on Spectra's own windows (all systems)
#   launcher + Minecraft - also installs the "Cursors Extended" Fabric mod in your instances
#   entire system        - Windows only: swaps the Windows arrow cursor while Spectra is open
# --------------------------------------------------------------------------
CURSOR_MOD_SLUG = "minecraft-cursor"      # Modrinth: "Cursors Extended" (client-side, MIT)
ARROW_ART = (
    "k...............", "kk..............", "kwk.............", "kwwk............",
    "kwwwk...........", "kwwwwk..........", "kwwwwwk.........", "kwwwwwwk........",
    "kwwwwwwwk.......", "kwwwwwkkkk......", "kwwkwwk.........", "kwk.kwwk........",
    "kk..kwwk........", "k....kwwk.......", ".....kwwk.......", "......kk........",
)


def _dilate(shape, n=16):
    out = set()
    for (x, y) in shape:
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                p = (x + dx, y + dy)
                if 0 <= p[0] < n and 0 <= p[1] < n and p not in shape:
                    out.add(p)
    return out


def cursor_art(style):
    """Returns (grid 16x16 of colour-or-None, hotspot) for a built-in cursor style."""
    n = 16
    grid = [[None] * n for _ in range(n)]
    if style in ("default", "classic", "spectra"):
        for y, row in enumerate(ARROW_ART):
            for x, ch in enumerate(row):
                if ch == "k":
                    grid[y][x] = "#06140c" if style == "spectra" else "#000000"
                elif ch == "w":
                    grid[y][x] = mix(C["accent"], "#5b8cff", y / 15.0) if style == "spectra" else "#ffffff"
        return grid, (0, 0)
    shape = set()
    if style == "crosshair":
        for i in range(1, 15):
            if not 6 <= i <= 9:
                shape.add((i, 7))
                shape.add((7, i))
    elif style == "plus":
        for i in range(2, 14):
            for t in (7, 8):
                shape.add((i, t))
                shape.add((t, i))
    elif style in ("ring", "target"):
        for y in range(n):
            for x in range(n):
                d = math.hypot(x - 7.5, y - 7.5)
                if 4.2 <= d <= 5.6 or d <= 1.0:
                    shape.add((x, y))
    for (x, y) in _dilate(shape):
        grid[y][x] = "#000000"
    for (x, y) in shape:
        grid[y][x] = "#ffffff" if style != "ring" else C["accent"]
    return grid, (8, 8)


def make_cur(style):
    """Build a Windows .cur file (32x32, 32-bit colour) from the built-in art."""
    import struct
    grid, (hx, hy) = cursor_art(style)
    n, s = 16, 2
    w = h = n * s
    rows = []
    for y in range(h):
        row = bytearray()
        for x in range(w):
            c = grid[y // s][x // s]
            if c is None:
                row += b"\x00\x00\x00\x00"
            else:
                r, g, b = hex_rgb(c)
                row += bytes((b, g, r, 255))
        rows.append(bytes(row))
    pixels = b"".join(reversed(rows))                    # BMP is bottom-up
    mask = bytes(((w + 31) // 32) * 4 * h)
    header = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, len(pixels) + len(mask), 0, 0, 0, 0)
    img = header + pixels + mask
    entry = struct.pack("<BBBBHHII", w, h, 0, 0, hx * s, hy * s, len(img), 22)
    return struct.pack("<HHH", 0, 2, 1) + entry + img


# (id, label, description, tk cursor name, art style) per system
if OS == "windows":
    CURSOR_STYLES = [("default", "System default", "", "default"), ("spectra", "Spectra", "", "spectra"),
                     ("classic", "Classic", "", "classic"), ("crosshair", "Crosshair", "", "crosshair"),
                     ("ring", "Ring", "", "ring"), ("plus", "Plus", "", "plus")]
elif OS == "osx":
    CURSOR_STYLES = [("default", "System default", "arrow", "default"), ("crosshair", "Crosshair", "crosshair", "crosshair"),
                     ("plus", "Plus", "plus", "plus")]
else:
    CURSOR_STYLES = [("default", "System default", "left_ptr", "default"), ("crosshair", "Crosshair", "crosshair", "crosshair"),
                     ("plus", "Plus", "plus", "plus"), ("target", "Target", "target", "target")]
CURSOR_SCOPES = [
    ("launcher", "Launcher only", "Changes the pointer inside Spectra's windows. Nothing else is touched."),
    ("minecraft", "Launcher + Minecraft", "Also adds the Cursors Extended mod to your instances so Minecraft gets "
                                          "custom pointers too. Pick its look in game."),
    ("system", "Entire system", "Windows only. Replaces your arrow pointer everywhere while Spectra is open and "
                                "puts it back when you close it."),
]


def win_cursor_api():
    import ctypes
    u = ctypes.windll.user32
    u.LoadImageW.restype = ctypes.c_void_p
    u.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u.SetSystemCursor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    u.SystemParametersInfoW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    return u


def win_set_system_cursor(path):
    try:
        u = win_cursor_api()
        h = u.LoadImageW(None, str(path), 2, 0, 0, 0x10)           # IMAGE_CURSOR, LR_LOADFROMFILE
        return bool(h) and bool(u.SetSystemCursor(h, 32512))       # OCR_NORMAL (the arrow)
    except Exception:  # noqa: BLE001
        return False


def win_restore_cursors():
    try:
        win_cursor_api().SystemParametersInfoW(0x0057, 0, None, 0)  # SPI_SETCURSORS: reload the user's own
    except Exception:  # noqa: BLE001
        pass


def cursor_file(style):
    d = ROOT / "cursors"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{style}.cur"
    p.write_bytes(make_cur(style))
    return p


def tk_cursor_for(style, probe):
    """The value to give Tk's `cursor` option for this style ('' = default)."""
    if style == "default":
        return ""
    if OS == "windows":
        p = cursor_file(style)
        cands = [p.as_posix()]
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(520)
            if ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, 520):
                cands.insert(0, buf.value.replace("\\", "/"))
        except Exception:  # noqa: BLE001
            pass
        for c in cands:
            for form in ("@" + c, "@{" + c + "}"):
                t = tk.Frame(probe)
                try:
                    t.config(cursor=form)
                    return form
                except tk.TclError:
                    continue
                finally:
                    t.destroy()
        return ""
    for sid, _label, name, _art in CURSOR_STYLES:
        if sid == style:
            return name
    return ""


def sync_cursor_mod(inst, wanted, log):
    """Install (or remove) the Cursors Extended mod in one instance."""
    mods_dir = game_dir_of(inst) / "mods"
    installed = inst.setdefault("mods", {})
    pid = inst.get("cursor_mod_pid")
    if wanted and loader_of(inst) != "fabric":
        return   # the cursor mod is a Fabric mod
    if wanted:
        if not pid:
            pid = get_json(f"{MODRINTH}/project/{CURSOR_MOD_SLUG}")["id"]
        before = installed.get(pid)
        install_project(inst["version"], pid, mods_dir, installed, log)
        if installed.get(pid):
            inst["cursor_mod_pid"] = pid
            if not before:
                log("Installed Cursors Extended. In game: Options > Controls > Mouse Settings > Cursor Settings.")
        else:
            log("The cursor mod is not available for this Minecraft version.")
    elif pid and installed.get(pid):
        fn = installed.pop(pid)
        for suffix in ("", ".disabled"):
            (mods_dir / (fn + suffix)).unlink(missing_ok=True)
        inst.pop("cursor_mod_pid", None)
        log("Removed the cursor mod (cursor scope is launcher only).")


class CursorPage(tk.Frame):
    PAD, GAP = 32, 14
    GW, GH = 128, 120

    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app = app
        app.header(self, "Cursor", "Choose how your pointer looks, and where it applies.")
        self.cv = tk.Canvas(self, bg=C["bg"], highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)
        self.hit, self.hover = [], None
        self.cv.bind("<Configure>", lambda _e: self.draw())
        self.cv.bind("<Motion>", self._motion)
        self.cv.bind("<Leave>", lambda _e: self._hover(None))
        self.cv.bind("<Button-1>", self._click)

    def scope_ok(self, sid):
        return sid != "system" or OS == "windows"

    def draw(self):
        cv, app = self.cv, self.app
        cv.delete("all")
        self.hit = []
        w = max(cv.winfo_width(), 600)
        P, G = self.PAD, self.GAP
        scope, style = app.cursor_scope(), app.cfg.get("cursor_style", "default")
        cv.create_text(P, 18, text="WHERE SHOULD IT APPLY?", anchor="w", fill=C["dim"], font=font(8, "bold"))
        cw = (w - 2 * P - 2 * G) // 3
        y = 36
        for i, (sid, title, desc) in enumerate(CURSOR_SCOPES):
            x = P + i * (cw + G)
            ok, sel = self.scope_ok(sid), sid == scope
            hov = ok and self.hover == ("scope", sid)
            rrect(cv, x, y, x + cw, y + 124, 16, fill=C["tile_sel"] if sel else (C["card2"] if hov else C["card"]),
                  outline=C["accent"] if sel else (C["line2"] if hov else C["line"]), width=2 if sel else 1)
            cv.create_oval(x + 18, y + 20, x + 38, y + 40, outline=C["accent"] if sel else C["line2"], width=2,
                           fill=C["accent"] if sel else "")
            if sel:
                cv.create_oval(x + 25, y + 27, x + 31, y + 33, fill=C["ink"], outline=C["ink"])
            cv.create_text(x + 50, y + 30, text=title, anchor="w", font=font(11, "bold"),
                           fill=C["text"] if ok else C["dim"])
            cv.create_text(x + 18, y + 58, text=desc, anchor="nw", width=cw - 36, font=font(9),
                           fill=C["muted"] if ok else C["dim"])
            if not ok:
                f = font(7, "bold")
                pw = text_width("WINDOWS ONLY", f) + 18
                rrect(cv, x + cw - pw - 14, y + 18, x + cw - 14, y + 38, 9, fill=C["warn_bg"], outline=C["warn_bd"])
                cv.create_text(x + cw - 14 - pw / 2, y + 28, text="WINDOWS ONLY", fill=C["warn"], font=f)
            else:
                self.hit.append((x, y, x + cw, y + 124, "scope", sid))
        y += 124 + 12
        if scope in ("minecraft", "system"):
            cv.create_text(P, y + 6, anchor="nw", width=w - 2 * P, font=font(9), fill=C["muted"],
                           text="Minecraft: Spectra adds the “Cursors Extended” mod (from Modrinth) to your instances the "
                                "next time you play. Choose its pointers in game under Options › Controls › "
                                "Mouse Settings › Cursor Settings.")
            y += 40
        y += 14
        cv.create_text(P, y, text="STYLE", anchor="w", fill=C["dim"], font=font(8, "bold"))
        y += 20
        cols = max(1, (w - 2 * P + G) // (self.GW + G))
        for n, (sid, label, _name, art) in enumerate(CURSOR_STYLES):
            r, c = divmod(n, cols)
            x, yy = P + c * (self.GW + G), y + r * (self.GH + G)
            sel, hov = sid == style, self.hover == ("style", sid)
            rrect(cv, x, yy, x + self.GW, yy + self.GH, 16, fill=C["tile_sel"] if sel else (C["card2"] if hov else C["card"]),
                  outline=C["accent"] if sel else (C["line2"] if hov else C["line"]), width=2 if sel else 1)
            grid, _hot = cursor_art(art)
            px, ox, oy = 4, x + self.GW / 2 - 32, yy + 18
            for gy, row in enumerate(grid):
                for gx, col in enumerate(row):
                    if col:
                        cv.create_rectangle(ox + gx * px, oy + gy * px, ox + (gx + 1) * px, oy + (gy + 1) * px,
                                            fill=col, outline=col)
            cv.create_text(x + self.GW / 2, yy + self.GH - 24, text=label, fill=C["text"] if sel else C["muted"],
                           font=font(10, "bold" if sel else "normal"))
            self.hit.append((x, yy, x + self.GW, yy + self.GH, "style", sid))
        rows = -(-len(CURSOR_STYLES) // cols)
        y += rows * (self.GH + G) + 4
        note = {"windows": "Pointers apply to the whole launcher right away. Move your mouse around to try it.",
                "osx": "On macOS the launcher can use your system's pointer shapes. Custom artwork pointers need "
                       "Windows (macOS doesn't let apps change the system pointer). In Minecraft, the mod above "
                       "gives you custom pointers on every system."}.get(
            OS, "Pointers apply to the whole launcher right away. Custom artwork pointers need Windows; "
                "the Minecraft mod works on every system.")
        cv.create_text(P, y + 6, text=note, anchor="nw", width=w - 2 * P, font=font(9), fill=C["dim"])

    def _at(self, e):
        for x1, y1, x2, y2, kind, ident in self.hit:
            if x1 <= e.x <= x2 and y1 <= e.y <= y2:
                return (kind, ident)
        return None

    def _motion(self, e):
        self._hover(self._at(e))

    def _hover(self, h):
        if h != self.hover:
            self.hover = h
            self.draw()

    def _click(self, e):
        h = self._at(e)
        if not h:
            return
        if h[0] == "scope":
            self.app.set_cursor(scope=h[1])
        else:
            self.app.set_cursor(style=h[1])
        self.draw()


# --------------------------------------------------------------------------
# Skins: PNG codec, skin model, 3D viewer
# --------------------------------------------------------------------------
import base64
import binascii
import struct
import zlib

TEMPLATE_B64 = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAC+ElEQVR4AexavYoUQRCu3UThLlLwFlZEUfEVLtfYQM0u8gnEn+gwMDDVdzBYzIwMFQzvAUwExR9c2BPTwzO5PWq4D5q6mqqZ673rnple+Kjuqa6vu76ug+6ZG5Pze//559LC/YfPlhYc+uRuVwBe4eaNy6SBjn7TjQlpOHJnbRoJkHUGkYsrAkQK2PnwUgGd38LIBBpVwM7X36QBc893F6QB/pzt+Pbi1dLC28VFsvDm5gWysP/tydJCanGqCtjcuEQasLirkzXSAP/atSukAf5z01ukAf6UthIg5QJSz91IgHtTIgYWy20G+l22jQTocoLe2hsJ8G5OxAAZtxnod9k2EqDLCXprrwTY2f1DGhD8Y7FHGuDf+/6LNMD/f/6FNMB/llbONf44eToK8fjvAwqxP3tBIWZ31kch1re3RyE+3d2iEB/+PaIQWy/HFEK+S5ALlH35bqJtvOSrKkA+xN0fz3HXR9+ziJcWceCTFn7PghfjwIN+G6sK0Iag62NVAXDuR3I456PvWcRLizjwSQu/Z8GLceBBv409dheQ5355zpfnenmPkPGyL/lmzw8oRFt+ySfjPTGqCsA9AINx7kcf53z0ca5Hvy4ePLAYX8cHXliMr+OHv44PfstWAlgD+u4rAvR9h738SgV4CvXdXyqg7zvs5VcqwFOo7/6qAvAuAMni7o8+7vro426Pfl08eGAxvo4PvLAYX8cPfx0f+z0cex8Q3vW5Hd71uX3++utRiPBdArc5xgJzhAi5tDZzhpDcIRe3JYcrgDeg7/7qT6DvSVr5FQEsdYbgKxUwhF22ciwVYKkzBF+pgCHsspVjqQBLnSH4SgUMYZetHHtXAVaymm/lAsR+v4+N15K0nq1cAJ4s9vt9bDyvoSlORYCmk+cw7lQEiP1+HxvfRthoAbz/D/C+38fGt0lWGxstAJPGfr+Pjec1nBQrEeCkk+cQVwTIYRdSrqFUQEr1c5i7VEAOu5ByDaUCUqqfw9wrqYDY7/cx8bEiHgIAAP//rCdZDQAAAAZJREFUAwCVozDeWe9Q4QAAAABJRU5ErkJggg=="
SKIN_API = "https://api.minecraftservices.com/minecraft/profile"


def png_decode(data):
    """Decode an 8-bit, non-interlaced PNG into (width, height, RGBA bytearray)."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("That file is not a PNG image.")
    pos, chunks, idat = 8, {}, []
    while pos + 8 <= len(data):
        ln, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IDAT":
            idat.append(body)
        else:
            chunks.setdefault(typ, body)
        if typ == b"IEND":
            break
    if b"IHDR" not in chunks:
        raise ValueError("Damaged PNG file.")
    w, h, depth, ctype, _comp, _flt, interlace = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    if depth != 8 or interlace:
        raise ValueError("Please re-save the PNG as a normal 8-bit, non-interlaced image.")
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if not ch:
        raise ValueError("Unsupported PNG type.")
    raw = zlib.decompress(b"".join(idat))
    stride = w * ch
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        ft = raw[p]
        line = bytearray(raw[p + 1:p + 1 + stride])
        p += 1 + stride
        if ft == 1:
            for i in range(ch, stride):
                line[i] = (line[i] + line[i - ch]) & 255
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                b = prev[i]
                c = prev[i - ch] if i >= ch else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        elif ft != 0:
            raise ValueError("Damaged PNG file.")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    rgba = bytearray(w * h * 4)
    pal = chunks.get(b"PLTE", b"")
    trns = chunks.get(b"tRNS", b"")
    for i in range(w * h):
        o = i * ch
        if ctype == 6:
            px = out[o:o + 4]
        elif ctype == 2:
            px = bytes((out[o], out[o + 1], out[o + 2], 255))
        elif ctype == 0:
            px = bytes((out[o], out[o], out[o], 255))
        elif ctype == 4:
            px = bytes((out[o], out[o], out[o], out[o + 1]))
        else:
            k = out[o]
            px = bytes((pal[3 * k], pal[3 * k + 1], pal[3 * k + 2], trns[k] if k < len(trns) else 255))
        rgba[i * 4:i * 4 + 4] = px
    return w, h, rgba


def png_encode(w, h, rgba):
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw += rgba[y * w * 4:(y + 1) * w * 4]

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", binascii.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def blank_skin():
    return bytearray(64 * 64 * 4)


def _copy_flip(px, src, dst, w, h):
    sx, sy = src
    dx, dy = dst
    for y in range(h):
        for x in range(w):
            s = ((sy + y) * 64 + sx + (w - 1 - x)) * 4
            d = ((dy + y) * 64 + dx + x) * 4
            px[d:d + 4] = px[s:s + 4]


def skin_from_png(data):
    """PNG bytes -> 64x64 RGBA bytearray. Old 64x32 skins are converted to the modern layout."""
    w, h, rgba = png_decode(data)
    if (w, h) == (64, 64):
        return rgba
    if (w, h) == (64, 32):
        px = blank_skin()
        px[:len(rgba)] = rgba
        for (ox, oy), (nx, ny) in (((0, 16), (16, 48)), ((40, 16), (32, 48))):   # right limb -> left limb
            _copy_flip(px, (ox + 4, oy), (nx + 4, ny), 4, 4)           # top
            _copy_flip(px, (ox + 8, oy), (nx + 8, ny), 4, 4)           # bottom
            _copy_flip(px, (ox + 8, oy + 4), (nx, ny + 4), 4, 12)      # left -> right
            _copy_flip(px, (ox, oy + 4), (nx + 8, ny + 4), 4, 12)      # right -> left
            _copy_flip(px, (ox + 4, oy + 4), (nx + 4, ny + 4), 4, 12)  # front
            _copy_flip(px, (ox + 12, oy + 4), (nx + 12, ny + 4), 4, 12)  # back
        return px
    raise ValueError(f"Skins must be 64×64 (or old 64×32) pixels. This image is {w}×{h}.")


def template_skin():
    return skin_from_png(base64.b64decode(TEMPLATE_B64))


# ---- model geometry --------------------------------------------------------
def box_faces(u0, v0, w, h, d, pos, e, overlay):
    """The six faces of a Minecraft skin box: (origin, U vec, V vec, tex rect, normal, overlay)."""
    x0, y0, z0 = pos[0] - e, pos[1] - e, pos[2] - e
    W, H, D = w + 2 * e, h + 2 * e, d + 2 * e
    x1, y1, z1 = x0 + W, y0 + H, z0 + D
    return [
        ((x0, y1, z1), (W, 0, 0), (0, -H, 0), (u0 + d, v0 + d, w, h), (0, 0, 1), overlay),        # front
        ((x1, y1, z0), (-W, 0, 0), (0, -H, 0), (u0 + 2 * d + w, v0 + d, w, h), (0, 0, -1), overlay),  # back
        ((x0, y1, z0), (0, 0, D), (0, -H, 0), (u0, v0 + d, d, h), (-1, 0, 0), overlay),           # right side
        ((x1, y1, z1), (0, 0, -D), (0, -H, 0), (u0 + d + w, v0 + d, d, h), (1, 0, 0), overlay),   # left side
        ((x0, y1, z0), (W, 0, 0), (0, 0, D), (u0 + d, v0, w, d), (0, 1, 0), overlay),             # top
        ((x0, y0, z1), (W, 0, 0), (0, 0, -D), (u0 + d + w, v0, w, d), (0, -1, 0), overlay),       # bottom
    ]


def skin_parts(slim):
    aw = 3 if slim else 4
    spec = [  # name, (u,v) base, (u,v) overlay, size, position
        ("Head", (0, 0), (32, 0), (8, 8, 8), (-4, 24, -4), 0.5),
        ("Body", (16, 16), (16, 32), (8, 12, 4), (-4, 12, -2), 0.25),
        ("Right arm", (40, 16), (40, 32), (aw, 12, 4), (-4 - aw, 12, -2), 0.25),
        ("Left arm", (32, 48), (48, 48), (aw, 12, 4), (4, 12, -2), 0.25),
        ("Right leg", (0, 16), (0, 32), (4, 12, 4), (-4, 0, -2), 0.25),
        ("Left leg", (16, 48), (0, 48), (4, 12, 4), (0, 0, -2), 0.25),
    ]
    parts = []
    for name, uv, ouv, (w, h, d), pos, e in spec:
        base = box_faces(uv[0], uv[1], w, h, d, pos, 0, False)
        over = box_faces(ouv[0], ouv[1], w, h, d, pos, e, True)
        center = (pos[0] + w / 2.0, pos[1] + h / 2.0, pos[2] + d / 2.0)
        parts.append({"name": name, "base": base, "over": over, "center": center})
    # cape: a 10x16x1 slab behind the body; texture is 64x32 and its outer side is the "front" slot (1,1)
    cf = box_faces(0, 0, 10, 16, 1, (-5, 8, -3), 0, 2)
    cf[0] = cf[0][:3] + ((12, 1, 10, 16),) + cf[0][4:]   # inner side (faces the body)
    cf[1] = cf[1][:3] + ((1, 1, 10, 16),) + cf[1][4:]    # outer side (what you see from behind)
    parts.append({"name": "Cape", "cape": True, "base": cf, "over": [], "center": (0, 16, -2.5)})
    return parts


def cape_from_png(data):
    """Cape PNG -> 64x32 RGBA bytearray (HD capes are scaled down)."""
    w, h, rgba = png_decode(data)
    if w % 64 or h * 2 != w:
        raise ValueError(f"Unexpected cape size {w}x{h}.")
    k = w // 64
    if k == 1:
        return bytearray(rgba)
    out = bytearray(64 * 32 * 4)
    for y in range(32):
        for x in range(64):
            s = ((y * k) * w + x * k) * 4
            out[(y * 64 + x) * 4:(y * 64 + x) * 4 + 4] = rgba[s:s + 4]
    return out


FACE_LABELS = ("front", "back", "right", "left", "top", "bottom")


def net_rects(slim):
    """Texture rectangles for guides: (part, layer, label, x, y, w, h)."""
    out = []
    for p in skin_parts(slim):
        if p.get("cape"):
            continue
        for layer, faces in (("base", p["base"]), ("overlay", p["over"])):
            for lab, f in zip(FACE_LABELS, faces):
                out.append((p["name"], layer, lab) + tuple(f[3]))
    return out


_SHADES = {}


def shade_hex(rgb, f):
    q = max(0, min(40, int(f * 32)))
    k = (rgb, q)
    c = _SHADES.get(k)
    if c is None:
        c = "#%02x%02x%02x" % tuple(min(255, rgb[i] * q // 32) for i in range(3))
        _SHADES[k] = c
    return c


class SkinView(tk.Canvas):
    """A rotatable 3D player model drawn with textured quads (software rendering)."""

    LIGHT = (-0.35, 0.75, 0.55)

    def __init__(self, master, width=360, height=520, bg=None, on_paint=None):
        super().__init__(master, width=width, height=height, bg=bg or C["card"], highlightthickness=0, bd=0,
                         cursor="fleur")
        self.px = template_skin()
        self.cape_px = None
        self.slim, self.show_overlay = False, True
        self.yaw, self.pitch, self.zoom = -0.55, 0.28, 1.0
        self.auto, self.on_paint, self.paint_mode, self.paint_layer = False, on_paint, False, "base"
        self.parts, self._runs, self._ver, self._job, self._drag = None, {}, 0, None, None
        self._drawn = []
        self.set_slim(False)
        self.bind("<Configure>", lambda _e: self.redraw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Double-Button-1>", lambda _e: self.reset())
        self.bind("<MouseWheel>", lambda e: self._zoom(1.08 if e.delta > 0 else 1 / 1.08))
        self.bind("<Button-4>", lambda _e: self._zoom(1.08))
        self.bind("<Button-5>", lambda _e: self._zoom(1 / 1.08))
        self._tick()

    # ---- data
    def set_slim(self, slim):
        self.slim = bool(slim)
        self.parts = skin_parts(self.slim)
        self._runs.clear()
        self.redraw()

    def set_pixels(self, px, slim=None):
        self.px = px
        if slim is not None and bool(slim) != self.slim:
            self.set_slim(slim)
            return
        self.invalidate()

    def set_cape(self, px):
        """px: 64x32 RGBA bytes, or None for no cape."""
        self.cape_px = px
        self.invalidate()

    def invalidate(self, *_):
        self._runs.clear()
        self.redraw()

    def reset(self):
        self.yaw, self.pitch, self.zoom = -0.55, 0.28, 1.0
        self.redraw()

    # ---- interaction
    def _zoom(self, k):
        self.zoom = max(0.5, min(3.0, self.zoom * k))
        self.redraw()

    def _press(self, e):
        self._drag = (e.x, e.y, self.yaw, self.pitch)
        if self.paint_mode:
            self._paint_at(e, True)

    def _move(self, e):
        if not self._drag:
            return
        if self.paint_mode:
            self._paint_at(e, False)
            return
        x0, y0, yaw0, pitch0 = self._drag
        self.yaw = yaw0 + (e.x - x0) * 0.012
        self.pitch = max(-1.45, min(1.45, pitch0 + (e.y - y0) * 0.012))
        self.redraw()

    def _release(self, _e):
        self._drag = None
        if self.paint_mode and self.on_paint:
            self.on_paint(None, None, "end")

    def _tick(self):
        if self.auto and not self._drag and self.winfo_ismapped():
            self.yaw += 0.018
            self.redraw()
        self.after(40, self._tick)

    # ---- texture runs (horizontal spans of equal colour) per face
    def _face_runs(self, face):
        key = id(face)
        r = self._runs.get(key)
        if r is not None:
            return r
        tx, ty, tw, th = face[3]
        px, runs = (self.cape_px if face[5] == 2 else self.px), []
        for j in range(th):
            i = 0
            while i < tw:
                o = ((ty + j) * 64 + tx + i) * 4
                if px[o + 3] < 128:
                    i += 1
                    continue
                rgb = (px[o], px[o + 1], px[o + 2])
                k = i + 1
                while k < tw:
                    o2 = ((ty + j) * 64 + tx + k) * 4
                    if px[o2 + 3] < 128 or (px[o2], px[o2 + 1], px[o2 + 2]) != rgb:
                        break
                    k += 1
                runs.append((i, k, j, rgb))
                i = k
        self._runs[key] = runs
        return runs

    # ---- rendering
    def redraw(self):
        if self._job is None:
            self._job = self.after_idle(self.render)

    def render(self):
        self._job = None
        cv = self
        cv.delete("all")
        w, h = max(cv.winfo_width(), 100), max(cv.winfo_height(), 100)
        cy_, sy_ = math.cos(self.yaw), math.sin(self.yaw)
        cp, sp = math.cos(self.pitch), math.sin(self.pitch)
        scale = min(h / 40.0, w / 22.0) * self.zoom
        cam = 95.0
        cx, cyc = w / 2.0, h / 2.0 + 1.5 * scale

        def rot(x, y, z):
            y -= 16.0
            x1, z1 = x * cy_ + z * sy_, -x * sy_ + z * cy_
            y2, z2 = y * cp - z1 * sp, y * sp + z1 * cp
            return x1, y2, z2

        def proj(x, y, z):
            x1, y2, z2 = rot(x, y, z)
            k = cam / (cam - z2)
            return cx + x1 * k * scale, cyc - y2 * k * scale

        # ground shadow
        sx0, sy0 = proj(-9, 0, 0)
        sx1, _ = proj(9, 0, 0)
        cv.create_oval(sx0 - 6, sy0 - 4 - 8 * self.zoom, sx1 + 6, sy0 + 10 * self.zoom, fill=mix(C["card"], "#000000", 0.35),
                       outline="")
        lx, ly, lz = self.LIGHT
        ln = math.sqrt(lx * lx + ly * ly + lz * lz)
        order = sorted(self.parts, key=lambda p: rot(*p["center"])[2])
        self._drawn = []
        for part in order:
            if part.get("cape") and self.cape_px is None:
                continue
            groups = [part["base"]] + ([part["over"]] if self.show_overlay else [])
            for faces in groups:
                for face in faces:
                    O, U, V, (tx, ty, tw, th), n, ov = face
                    nx, ny, nz = rot(n[0], n[1] + 16.0, n[2])
                    if nz <= 0.0:
                        continue
                    f = 0.60 + 0.40 * max(0.0, (nx * lx + ny * ly + nz * lz) / ln)
                    p00 = proj(*O)
                    p10 = proj(O[0] + U[0], O[1] + U[1], O[2] + U[2])
                    p01 = proj(O[0] + V[0], O[1] + V[1], O[2] + V[2])
                    p11 = proj(O[0] + U[0] + V[0], O[1] + U[1] + V[1], O[2] + U[2] + V[2])
                    self._drawn.append((p00, p10, p01, p11, face))
                    dxu, dyu = p10[0] - p00[0], p10[1] - p00[1]
                    dxv, dyv = p01[0] - p00[0], p01[1] - p00[1]
                    cxx, cyy = p11[0] - p10[0] - p01[0] + p00[0], p11[1] - p10[1] - p01[1] + p00[1]

                    def pt(s, t):
                        return (p00[0] + s * dxu + t * dxv + s * t * cxx, p00[1] + s * dyu + t * dyv + s * t * cyy)
                    for (i0, i1, j, rgb) in self._face_runs(face):
                        s0, s1, t0, t1 = i0 / tw, i1 / tw, j / th, (j + 1) / th
                        a, b, c, d = pt(s0, t0), pt(s1, t0), pt(s1, t1), pt(s0, t1)
                        col = shade_hex(rgb, f)
                        cv.create_polygon(a[0], a[1], b[0], b[1], c[0], c[1], d[0], d[1], fill=col, outline=col)

    # ---- painting on the model
    def texel_at(self, x, y):
        """Find (tx, ty) under a screen point on the visible face of the chosen layer."""
        for p00, p10, p01, p11, face in reversed(self._drawn):
            if face[5] == 2:
                continue
            if (face[5] and self.paint_layer != "overlay") or (not face[5] and self.paint_layer != "base"):
                continue
            ux, uy = p10[0] - p00[0], p10[1] - p00[1]
            vx, vy = p01[0] - p00[0], p01[1] - p00[1]
            det = ux * vy - uy * vx
            if abs(det) < 1e-6:
                continue
            qx, qy = x - p00[0], y - p00[1]
            s = (qx * vy - qy * vx) / det
            t = (ux * qy - uy * qx) / det
            if 0 <= s < 1 and 0 <= t < 1:
                tx, ty, tw, th = face[3]
                return tx + int(s * tw), ty + int(t * th)
        return None

    def _paint_at(self, e, first):
        if not self.on_paint:
            return
        t = self.texel_at(e.x, e.y)
        if t:
            self.on_paint(t[0], t[1], "start" if first else "move")


# --------------------------------------------------------------------------
# Skin library + Mojang skin API
# --------------------------------------------------------------------------
SKINS_DIR = ROOT / "skins"
OVERLAY_NAMES = {"Head": "Hat", "Body": "Jacket", "Right arm": "Right sleeve", "Left arm": "Left sleeve",
                 "Right leg": "Right pants", "Left leg": "Left pants"}


def lib_load():
    return load_json(SKINS_DIR / "library.json", {"skins": []}).get("skins", [])


def lib_save(items):
    SKINS_DIR.mkdir(parents=True, exist_ok=True)
    save_json(SKINS_DIR / "library.json", {"skins": items})


def lib_add(name, slim, px, entry=None):
    items = lib_load()
    if entry and any(i["id"] == entry["id"] for i in items):
        e = next(i for i in items if i["id"] == entry["id"])
        e.update(name=name, slim=bool(slim))
    else:
        base = re.sub(r"[^\w]+", "-", name).strip("-").lower() or "skin"
        sid, n = base, 2
        while (SKINS_DIR / f"{sid}.png").exists():
            sid, n = f"{base}-{n}", n + 1
        e = {"id": sid, "name": name, "slim": bool(slim)}
        items.append(e)
    SKINS_DIR.mkdir(parents=True, exist_ok=True)
    (SKINS_DIR / f"{e['id']}.png").write_bytes(png_encode(64, 64, px))
    lib_save(items)
    return e


def lib_px(entry):
    return skin_from_png((SKINS_DIR / f"{entry['id']}.png").read_bytes())


def lib_remove(entry):
    (SKINS_DIR / f"{entry['id']}.png").unlink(missing_ok=True)
    lib_save([i for i in lib_load() if i["id"] != entry["id"]])


def skin_upload(token, png, variant):
    """Change the skin of the signed-in Minecraft profile (multipart upload)."""
    b = "----SpectraBoundary" + os.urandom(8).hex()
    body = (f'--{b}\r\nContent-Disposition: form-data; name="variant"\r\n\r\n{variant}\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="skin.png"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode() + png + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(SKIN_API + "/skins", data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={b}",
        "User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        msg = {400: "Mojang rejected the image (it must be a valid 64x64 skin PNG).",
               401: "Your sign-in expired. Remove and re-add your account.",
               403: "Mojang refused the change for this account.",
               429: "Too many skin changes. Wait a minute and try again."}.get(e.code, f"Mojang returned {e.code}.")
        raise IOError(f"{msg} {raw[:120] if e.code not in (400, 401, 403, 429) else ''}".strip())


def account_skin(token):
    """Download the skin currently on the account: (png bytes, slim?)."""
    status, prof = http_json(SKIN_API, headers={"Authorization": f"Bearer {token}"})
    if status != 200:
        raise IOError("Could not read your profile from Mojang.")
    sk = next((s for s in prof.get("skins", []) if s.get("state") == "ACTIVE"), None)
    if not sk:
        raise IOError("This account has no skin set.")
    return http_get(sk["url"].replace("http://", "https://")), sk.get("variant", "CLASSIC").upper() == "SLIM"


def account_capes(token):
    """The capes this account owns: [{id, alias, active, px}] (textures downloaded)."""
    status, prof = http_json(SKIN_API, headers={"Authorization": f"Bearer {token}"})
    if status != 200:
        raise IOError("Could not read your profile from Mojang.")
    out = []
    for c in prof.get("capes", []):
        try:
            px = cape_from_png(http_get(c["url"].replace("http://", "https://")))
        except Exception:  # noqa: BLE001
            continue
        out.append({"id": c["id"], "alias": c.get("alias") or "Cape", "active": c.get("state") == "ACTIVE", "px": px})
    return out


def cape_set(token, cape_id):
    """Equip a cape, or hide the cape when cape_id is None."""
    hdr = {"Authorization": f"Bearer {token}", "User-Agent": UA, "Accept": "application/json"}
    body = None
    if cape_id:
        body = json.dumps({"capeId": cape_id}).encode()
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(SKIN_API + "/capes/active", data=body, method="PUT" if cape_id else "DELETE", headers=hdr)
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError as e:
        raise IOError({401: "Your sign-in expired. Remove and re-add your account.",
                       429: "Too many changes. Wait a minute and try again."}.get(e.code, f"Mojang returned {e.code}."))


# --------------------------------------------------------------------------
# Dialogs: skin info + skin maker
# --------------------------------------------------------------------------
class SkinInfoDialog(Dialog):
    def __init__(self, app, name, slim, done):
        super().__init__(app, "Add skin", 460, 360)
        self.done = done
        b = tk.Frame(self, bg=C["panel"])
        b.pack(fill="both", expand=True, padx=30, pady=26)
        lbl(b, "Add skin", 20, "bold").pack(anchor="w")
        hint(b, "Give it a name and choose the arm style it was made for.", 400).pack(anchor="w", pady=(4, 18))
        field_label(b, "Name").pack(anchor="w", pady=(0, 6))
        self.name = tk.StringVar(value=name)
        e = entry(b, self.name)
        e.pack(fill="x")
        e.entry.focus_set()
        field_label(b, "Arm style").pack(anchor="w", pady=(16, 6))
        self.slim = tk.BooleanVar(value=slim)
        row = tk.Frame(b, bg=C["panel"])
        row.pack(anchor="w")
        self.b1 = Btn(row, "Classic (4px arms)", lambda: self.pick(False), h=36)
        self.b2 = Btn(row, "Slim (3px arms)", lambda: self.pick(True), h=36)
        self.b1.pack(side="left")
        self.b2.pack(side="left", padx=8)
        self.pick(slim)
        btns = tk.Frame(b, bg=C["panel"])
        btns.pack(side="bottom", fill="x")
        Btn(btns, "Add & use", lambda: self.ok(True), "primary", h=42).pack(side="right")
        Btn(btns, "Just add", lambda: self.ok(False), "secondary", h=42).pack(side="right", padx=(0, 8))
        Btn(btns, "Cancel", self.destroy, "ghost", h=42).pack(side="left")

    def pick(self, slim):
        self.slim.set(slim)
        self.b1.style, self.b2.style = ("secondary", "primary") if slim else ("primary", "secondary")
        self.b1.draw()
        self.b2.draw()

    def ok(self, apply):
        self.done(self.name.get().strip() or "My skin", self.slim.get(), apply)
        self.destroy()


class SkinMaker(Dialog):
    Z = 8   # 2D zoom (pixels per texel)
    PALETTE = ["#000000", "#3a3a3a", "#7a7a7a", "#bdbdbd", "#ffffff", "#7b4a2a", "#c98b62", "#f1c7a4",
               "#ff5d73", "#ff8a3d", "#ffd23d", "#46e08a", "#2cc7b5", "#38a8ff", "#5b6cff", "#a66bff",
               "#e05cc0", "#8a1f2d", "#1f6b3a", "#1f3a8a"]

    def __init__(self, app, px=None, slim=False, name="My skin", entry=None):
        super().__init__(app, "Skin maker", 1300, 840)
        self.px = bytearray(px) if px else template_skin()
        self.slim, self.name, self.entry = bool(slim), tk.StringVar(value=name), entry
        self.tool, self.size, self.color = "pencil", 1, "#46e08a"
        self.undo, self.redo, self._last, self._stroke = [], [], None, False
        self.show_grid, self.show_guides = tk.BooleanVar(value=True), tk.BooleanVar(value=True)
        self.v_over, self.v_auto, self.v_paint3d = tk.BooleanVar(value=True), tk.BooleanVar(value=False), tk.BooleanVar(value=False)
        self.layer = "base"
        self.build()
        self.refresh_all()
        self.bind("<Escape>", lambda _e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        for seq, fn in (("<Control-z>", self.do_undo), ("<Command-z>", self.do_undo), ("<Control-y>", self.do_redo),
                        ("<Control-Shift-Z>", self.do_redo), ("<Command-Shift-Z>", self.do_redo)):
            self.bind(seq, lambda _e, f=fn: f())
        for key, tool in (("b", "pencil"), ("e", "eraser"), ("g", "fill"), ("i", "picker")):
            self.bind(key, lambda _e, t=tool: self.set_tool(t))

    def close(self):
        self.view.auto = False
        self.destroy()

    # ---- layout
    def build(self):
        root = tk.Frame(self, bg=C["panel"])
        root.pack(fill="both", expand=True, padx=24, pady=20)
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)

        # left: tools
        left = tk.Frame(root, bg=C["panel"], width=250)
        left.grid(row=0, column=0, sticky="ns", padx=(0, 22))
        left.pack_propagate(False)
        lbl(left, "Skin maker", 20, "bold").pack(anchor="w")
        hint(left, "Paint on the flat skin or directly on the 3D model.", 240).pack(anchor="w", pady=(2, 14))
        field_label(left, "Name").pack(anchor="w", pady=(0, 5))
        entry(left, self.name, width=18).pack(fill="x")
        field_label(left, "Tool").pack(anchor="w", pady=(16, 6))
        tools = tk.Frame(left, bg=C["panel"])
        tools.pack(anchor="w")
        self.tool_btns = {}
        for i, (t, label) in enumerate((("pencil", "Pencil"), ("eraser", "Eraser"), ("fill", "Fill"), ("picker", "Picker"))):
            b = Btn(tools, label, lambda t=t: self.set_tool(t), "secondary", w=56, h=34, size=8)
            b.grid(row=0, column=i, padx=(0, 4))
            self.tool_btns[t] = b
        field_label(left, "Brush size").pack(anchor="w", pady=(14, 6))
        sizes = tk.Frame(left, bg=C["panel"])
        sizes.pack(anchor="w")
        self.size_btns = {}
        for i, s in enumerate((1, 2, 3, 4)):
            b = Btn(sizes, f"{s}", lambda s=s: self.set_size(s), "secondary", w=42, h=32)
            b.grid(row=0, column=i, padx=(0, 4))
            self.size_btns[s] = b
        field_label(left, "Colour").pack(anchor="w", pady=(14, 6))
        cr = tk.Frame(left, bg=C["panel"])
        cr.pack(fill="x")
        self.swatch = tk.Canvas(cr, width=44, height=44, bg=C["panel"], highlightthickness=0, bd=0, cursor="hand2")
        self.swatch.pack(side="left")
        self.swatch.bind("<Button-1>", lambda _e: self.choose_color())
        self.hex = tk.StringVar(value=self.color)
        he = entry(cr, self.hex, width=9)
        he.pack(side="left", padx=8)
        he.entry.bind("<Return>", lambda _e: self.set_color(self.hex.get()))
        Btn(cr, "Pick…", self.choose_color, "secondary", h=36, w=58).pack(side="left")
        pal = tk.Canvas(left, width=240, height=70, bg=C["panel"], highlightthickness=0, bd=0)
        pal.pack(anchor="w", pady=(10, 0))
        for i, c in enumerate(self.PALETTE):
            x, y = (i % 10) * 24, (i // 10) * 28
            pal.create_rectangle(x + 1, y + 1, x + 22, y + 24, fill=c, outline=C["line2"], tags=("sw",))
        pal.bind("<Button-1>", lambda e: self._pal(e))
        field_label(left, "Edit").pack(anchor="w", pady=(14, 6))
        er = tk.Frame(left, bg=C["panel"])
        er.pack(anchor="w")
        Btn(er, "Undo", self.do_undo, h=34, w=70, size=9).pack(side="left")
        Btn(er, "Redo", self.do_redo, h=34, w=70, size=9).pack(side="left", padx=6)
        Btn(er, "Clear", self.do_clear, "danger", h=34, w=62, size=9).pack(side="left")
        field_label(left, "File").pack(anchor="w", pady=(14, 6))
        fr = tk.Frame(left, bg=C["panel"])
        fr.pack(anchor="w")
        Btn(fr, "Template", self.do_template, h=34, w=76, size=9).pack(side="left")
        Btn(fr, "Open…", self.do_open, h=34, w=68, size=9).pack(side="left", padx=6)
        Btn(fr, "Save…", self.do_save, h=34, w=68, size=9).pack(side="left")
        bottom = tk.Frame(left, bg=C["panel"])
        bottom.pack(side="bottom", fill="x")
        Btn(bottom, "Apply to my account", self.do_apply, "secondary", h=40, w=240).pack(pady=(0, 8))
        Btn(bottom, "Save to my skins", self.do_library, "primary", h=44, w=240).pack()
        self.set_tool("pencil")
        self.set_size(1)
        self.set_color(self.color)

        # middle: 2D editor
        mid = tk.Frame(root, bg=C["panel"])
        mid.grid(row=0, column=1, sticky="n")
        top = tk.Frame(mid, bg=C["panel"])
        top.pack(fill="x", pady=(0, 8))
        lbl(top, "SKIN TEXTURE  64 × 64", 8, "bold", C["dim"]).pack(side="left")
        for var, text in ((self.show_guides, "Guides"), (self.show_grid, "Grid")):
            r = tk.Frame(top, bg=C["panel"])
            r.pack(side="right", padx=(14, 0))
            lbl(r, text, 9, color=C["muted"]).pack(side="left", padx=(0, 6))
            Switch(r, var, command=self.draw_overlays).pack(side="left")
        n = 64 * self.Z
        frame = tk.Frame(mid, bg=C["line"], padx=1, pady=1)
        frame.pack()
        self.cv = tk.Canvas(frame, width=n, height=n, bg="#1a2420", highlightthickness=0, bd=0, cursor="crosshair")
        self.cv.pack()
        self.disp = tk.PhotoImage(master=self, width=64, height=64)
        self.zoomed = self.disp.zoom(self.Z)
        self.img_item = self.cv.create_image(0, 0, anchor="nw", image=self.zoomed)
        self.cv.bind("<ButtonPress-1>", self._down)
        self.cv.bind("<B1-Motion>", self._drag)
        self.cv.bind("<ButtonRelease-1>", self._up)
        self.cv.bind("<Motion>", self._hover)
        self.coord = lbl(mid, "Click or drag to paint. Pencil B · Eraser E · Fill G · Picker I · Undo Ctrl/Cmd+Z", 9,
                         color=C["dim"], wraplength=n)
        self.coord.pack(anchor="w", pady=(8, 0))

        # right: 3D
        right = tk.Frame(root, bg=C["panel"], width=440)
        right.grid(row=0, column=2, sticky="ns", padx=(22, 0))
        right.pack_propagate(False)
        head = tk.Frame(right, bg=C["panel"])
        head.pack(fill="x", pady=(0, 8))
        lbl(head, "3D PREVIEW  ·  drag to rotate", 8, "bold", C["dim"]).pack(side="left")
        Btn(head, "Reset view", lambda: self.view.reset(), "ghost", h=28, size=8, w=80).pack(side="right")
        self.view = SkinView(right, width=440, height=520, bg="#12181a", on_paint=self.model_paint)
        self.view.pack()
        self.view.set_pixels(self.px, self.slim)
        ctl = tk.Frame(right, bg=C["panel"])
        ctl.pack(fill="x", pady=(10, 0))
        row = tk.Frame(ctl, bg=C["panel"])
        row.pack(fill="x")
        self.b_classic = Btn(row, "Classic arms", lambda: self.set_slim(False), h=32, size=9)
        self.b_slim = Btn(row, "Slim arms", lambda: self.set_slim(True), h=32, size=9)
        self.b_classic.pack(side="left")
        self.b_slim.pack(side="left", padx=6)
        self.set_slim(self.slim)
        for var, text, cmd in ((self.v_over, "Show outer layer", self.sync_view), (self.v_auto, "Auto-rotate", self.sync_view),
                               (self.v_paint3d, "Paint on the model", self.sync_view)):
            r = tk.Frame(ctl, bg=C["panel"])
            r.pack(fill="x", pady=(8, 0))
            lbl(r, text, 10, color=C["text"]).pack(side="left")
            Switch(r, var, command=cmd).pack(side="right")
        lr = tk.Frame(ctl, bg=C["panel"])
        lr.pack(fill="x", pady=(8, 0))
        lbl(lr, "Model paints on layer", 9, color=C["muted"]).pack(side="left")
        self.l_over = Btn(lr, "Outer", lambda: self.set_layer("overlay"), h=28, w=60, size=8)
        self.l_base = Btn(lr, "Base", lambda: self.set_layer("base"), h=28, w=60, size=8)
        self.l_over.pack(side="right")
        self.l_base.pack(side="right", padx=6)
        self.set_layer("base")

    # ---- state helpers
    def set_tool(self, t):
        self.tool = t
        for k, b in self.tool_btns.items():
            b.style = "primary" if k == t else "secondary"
            b.draw()

    def set_size(self, s):
        self.size = s
        for k, b in self.size_btns.items():
            b.style = "primary" if k == s else "secondary"
            b.draw()

    def set_color(self, c):
        try:
            hex_rgb(c)
            if len(c) != 7:
                raise ValueError
        except Exception:  # noqa: BLE001
            self.hex.set(self.color)
            return
        self.color = c.lower()
        self.hex.set(self.color)
        sw = self.swatch
        sw.delete("all")
        rrect(sw, 2, 2, 42, 42, 10, fill=self.color, outline=C["line2"], width=2)

    def choose_color(self):
        from tkinter import colorchooser
        rgb, hx = colorchooser.askcolor(color=self.color, parent=self, title="Choose a colour")
        if hx:
            self.set_color(hx)

    def _pal(self, e):
        i = (e.y // 28) * 10 + e.x // 24
        if 0 <= i < len(self.PALETTE) and e.x % 24 < 23:
            self.set_color(self.PALETTE[i])

    def set_slim(self, slim):
        self.slim = bool(slim)
        self.b_classic.style, self.b_slim.style = ("secondary", "primary") if self.slim else ("primary", "secondary")
        self.b_classic.draw()
        self.b_slim.draw()
        if hasattr(self, "view"):
            self.view.set_slim(self.slim)
            self.draw_overlays()

    def set_layer(self, layer):
        self.layer = layer
        self.l_base.style, self.l_over.style = ("primary", "secondary") if layer == "base" else ("secondary", "primary")
        self.l_base.draw()
        self.l_over.draw()
        if hasattr(self, "view"):
            self.view.paint_layer = layer

    def sync_view(self):
        v = self.view
        v.show_overlay, v.auto, v.paint_mode = self.v_over.get(), self.v_auto.get(), self.v_paint3d.get()
        v.config(cursor="crosshair" if v.paint_mode else "fleur")
        v.redraw()

    # ---- drawing the 2D editor
    def texel_color(self, x, y):
        o = (y * 64 + x) * 4
        p = self.px
        if p[o + 3] >= 128:
            return "#%02x%02x%02x" % (p[o], p[o + 1], p[o + 2])
        return "#2f3a35" if (x + y) % 2 else "#27312d"

    def refresh_all(self):
        rows = ["{" + " ".join(self.texel_color(x, y) for x in range(64)) + "}" for y in range(64)]
        self.disp.put(" ".join(rows), to=(0, 0))
        self.zoomed = self.disp.zoom(self.Z)
        self.cv.itemconfigure(self.img_item, image=self.zoomed)
        self.draw_overlays()
        self.view.set_pixels(self.px, self.slim)

    def draw_overlays(self):
        cv, Z = self.cv, self.Z
        cv.delete("ov")
        if self.show_guides.get():
            for part, layer, lab, x, y, w, h in net_rects(self.slim):
                col = "#46e08a" if layer == "base" else "#ffa94d"
                cv.create_rectangle(x * Z, y * Z, (x + w) * Z, (y + h) * Z, outline=col, tags="ov")
            for part, layer, lab, x, y, w, h in net_rects(self.slim):
                if lab == "front":
                    nm = part if layer == "base" else OVERLAY_NAMES[part]
                    cv.create_text(x * Z + 3, y * Z + 2, text=nm, anchor="nw", tags="ov", font=font(7, "bold"),
                                   fill="#46e08a" if layer == "base" else "#ffa94d")
        if self.show_grid.get():
            for i in range(0, 65):
                col = "#3b4a43" if i % 8 == 0 else "#27342e"
                cv.create_line(i * Z, 0, i * Z, 64 * Z, fill=col, tags="ov")
                cv.create_line(0, i * Z, 64 * Z, i * Z, fill=col, tags="ov")

    # ---- painting
    def _tex(self, e):
        return max(0, min(63, e.x // self.Z)), max(0, min(63, e.y // self.Z))

    def _hover(self, e):
        x, y = self._tex(e)
        o = (y * 64 + x) * 4
        a = self.px[o + 3]
        self.coord.config(text=f"x {x}  y {y}   " + ("transparent" if a < 128 else "#%02x%02x%02x" % tuple(self.px[o:o + 3])))

    def snapshot(self):
        self.undo.append(bytes(self.px))
        if len(self.undo) > 80:
            self.undo.pop(0)
        self.redo.clear()

    def _down(self, e):
        self._stroke = True
        self.snapshot()
        x, y = self._tex(e)
        self.apply(x, y, first=True)

    def _drag(self, e):
        if self._stroke:
            x, y = self._tex(e)
            self.apply(x, y, first=False)

    def _up(self, _e):
        self._stroke, self._last = False, None
        self.view.set_pixels(self.px, self.slim)

    def model_paint(self, x, y, phase):
        if phase == "end":
            self._stroke, self._last = False, None
            return
        if phase == "start":
            self.snapshot()
            self._stroke = True
        self.apply(x, y, first=(phase == "start"))

    def apply(self, x, y, first):
        tool = self.tool
        if tool == "picker":
            o = (y * 64 + x) * 4
            if self.px[o + 3] >= 128:
                self.set_color("#%02x%02x%02x" % tuple(self.px[o:o + 3]))
                self.set_tool("pencil")
            return
        if tool == "fill":
            if first:
                self.flood(x, y)
            return
        pts = [(x, y)]
        if self._last and self._last != (x, y):
            pts = self._line(self._last, (x, y))
        self._last = (x, y)
        rgba = (0, 0, 0, 0) if tool == "eraser" else hex_rgb(self.color) + (255,)
        s = self.size
        for (px_, py_) in pts:
            for dy in range(s):
                for dx in range(s):
                    tx, ty = px_ + dx - (s - 1) // 2, py_ + dy - (s - 1) // 2
                    if 0 <= tx < 64 and 0 <= ty < 64:
                        o = (ty * 64 + tx) * 4
                        self.px[o:o + 4] = bytes(rgba)
                        self.disp.put(self.texel_color(tx, ty), to=(tx, ty))
        self.zoomed = self.disp.zoom(self.Z)
        self.cv.itemconfigure(self.img_item, image=self.zoomed)
        self.view.invalidate()

    @staticmethod
    def _line(a, b):
        (x0, y0), (x1, y1) = a, b
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, out = dx + dy, []
        while True:
            out.append((x0, y0))
            if (x0, y0) == (x1, y1):
                return out
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    def flood(self, x, y):
        rect = next(((rx, ry, rw, rh) for _p, _l, _lab, rx, ry, rw, rh in net_rects(self.slim)
                     if rx <= x < rx + rw and ry <= y < ry + rh), None)
        if not rect:
            return
        rx, ry, rw, rh = rect
        o = (y * 64 + x) * 4
        target = bytes(self.px[o:o + 4])
        new = hex_rgb(self.color) + (255,)
        if target == bytes(new):
            return
        stack = [(x, y)]
        while stack:
            cx, cy = stack.pop()
            if not (rx <= cx < rx + rw and ry <= cy < ry + rh):
                continue
            o = (cy * 64 + cx) * 4
            if bytes(self.px[o:o + 4]) != target:
                continue
            self.px[o:o + 4] = bytes(new)
            stack += [(cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)]
        self.refresh_all()

    # ---- edit / file actions
    def do_undo(self):
        if self.undo:
            self.redo.append(bytes(self.px))
            self.px[:] = self.undo.pop()
            self.refresh_all()

    def do_redo(self):
        if self.redo:
            self.undo.append(bytes(self.px))
            self.px[:] = self.redo.pop()
            self.refresh_all()

    def do_clear(self):
        if messagebox.askyesno("Clear skin", "Erase the whole skin?", parent=self):
            self.snapshot()
            self.px[:] = bytes(64 * 64 * 4)
            self.refresh_all()

    def do_template(self):
        self.snapshot()
        self.px[:] = template_skin()
        self.refresh_all()

    def do_open(self):
        p = filedialog.askopenfilename(parent=self, title="Open a skin PNG", filetypes=[("PNG image", "*.png")])
        if not p:
            return
        try:
            px = skin_from_png(Path(p).read_bytes())
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Open skin", str(e), parent=self)
            return
        self.snapshot()
        self.px[:] = px
        self.name.set(Path(p).stem)
        self.refresh_all()

    def do_save(self):
        p = filedialog.asksaveasfilename(parent=self, title="Save skin as PNG", defaultextension=".png",
                                         initialfile=f"{self.name.get() or 'skin'}.png", filetypes=[("PNG image", "*.png")])
        if p:
            Path(p).write_bytes(png_encode(64, 64, self.px))
            self.app.toast("Skin saved")

    def do_library(self):
        self.entry = lib_add(self.name.get().strip() or "My skin", self.slim, self.px, self.entry)
        self.app.pages["skins"].reload(select=self.entry["id"])
        self.app.toast("Saved to your skins")

    def do_apply(self):
        self.app.apply_skin(bytearray(self.px), self.slim)


# --------------------------------------------------------------------------
# Skins page
# --------------------------------------------------------------------------
class SkinsPage(tk.Frame):
    PAD, TW, TH, GAP = 32, 132, 150, 14

    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app = app
        self.items, self.sel, self.hover, self.hit = [], None, None, []
        self.capes, self.cape_sel, self.cape_hover, self.cape_hit, self.cape_user = [], None, None, [], None
        _, right, _ = app.header(self, "Skins", "Change your look. Upload a PNG or design one in the skin maker.")
        Btn(right, "Skin maker", self.new_maker, "primary", h=42).pack(side="right")
        Btn(right, "Upload PNG", self.upload, "secondary", h=42).pack(side="right", padx=(0, 10))
        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=32, pady=(6, 20))
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)
        card = Card(body, height=400)
        card.grid(row=0, column=0, sticky="ns", padx=(0, 20))
        card.config(width=330)
        card.grid_propagate(False)
        b = card.body
        self.view = SkinView(b, width=290, height=272, bg=C["card"])
        self.view.pack()
        self.view.auto = True
        self.name_lbl = lbl(b, "No skin selected", 13, "bold", bg=C["card"])
        self.name_lbl.pack(anchor="w", pady=(8, 0))
        self.meta_lbl = lbl(b, "Drag the model to rotate it.", 9, color=C["muted"], bg=C["card"])
        self.meta_lbl.pack(anchor="w")
        row = tk.Frame(b, bg=C["card"])
        row.pack(side="bottom", fill="x")
        self.b_apply = Btn(row, "Use this skin", self.apply, "primary", h=40, bg=C["card"], w=262)
        self.b_apply.pack(pady=(0, 6))
        r2 = tk.Frame(row, bg=C["card"])
        r2.pack(fill="x")
        self.b_edit = Btn(r2, "Edit", self.edit, "secondary", h=34, w=84, bg=C["card"])
        self.b_edit.pack(side="left")
        self.b_del = Btn(r2, "Delete", self.delete, "danger", h=34, w=84, bg=C["card"])
        self.b_del.pack(side="left", padx=6)
        self.b_imp = Btn(r2, "Import", self.import_account, "secondary", h=34, w=84, bg=C["card"])
        self.b_imp.pack(side="left")
        wrap = tk.Frame(body, bg=C["bg"])
        wrap.grid(row=0, column=1, sticky="nsew")
        lbl(wrap, "MY SKINS", 8, "bold", C["dim"], bg=C["bg"]).pack(anchor="w", pady=(0, 8))
        self.cv = tk.Canvas(wrap, bg=C["bg"], highlightthickness=0, bd=0)
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Configure>", lambda _e: self.draw())
        self.cv.bind("<Motion>", self._motion)
        self.cv.bind("<Leave>", lambda _e: self._set_hover(None))
        self.cv.bind("<Button-1>", self._click)
        self.cv.bind("<Double-Button-1>", lambda _e: self.apply())
        ch = tk.Frame(wrap, bg=C["bg"])
        ch.pack(fill="x", pady=(10, 8))
        lbl(ch, "MY CAPES", 8, "bold", C["dim"], bg=C["bg"]).pack(side="left")
        Btn(ch, "Refresh", lambda: self.load_capes(True), "ghost", h=26, w=70, size=8, bg=C["bg"]).pack(side="right")
        self.b_cape = Btn(ch, "Equip cape", self.equip_cape, "secondary", h=26, w=96, size=8, bg=C["bg"])
        self.b_cape.pack(side="right", padx=(0, 6))
        self.cv2 = tk.Canvas(wrap, bg=C["bg"], highlightthickness=0, bd=0, height=176)
        self.cv2.pack(fill="x")
        self.cv2.bind("<Configure>", lambda _e: self.draw_capes())
        self.cv2.bind("<Motion>", self._cape_motion)
        self.cv2.bind("<Leave>", lambda _e: self._cape_hover(None))
        self.cv2.bind("<Button-1>", self._cape_click)
        self.cv2.bind("<Double-Button-1>", lambda _e: self.equip_cape())
        self.cape_note = "Sign in with a Microsoft account to see your capes."
        self.reload()

    # ---- data
    def reload(self, select=None):
        self.items = lib_load()
        if select:
            self.sel = select
        if self.sel not in [i["id"] for i in self.items]:
            self.sel = self.items[0]["id"] if self.items else None
        self.show_selected()
        self.draw()

    def current(self):
        return next((i for i in self.items if i["id"] == self.sel), None)

    def show_selected(self):
        e = self.current()
        for b in (self.b_apply, self.b_edit, self.b_del):
            b.set_enabled(bool(e))
        if not e:
            self.name_lbl.config(text="No skin yet")
            self.meta_lbl.config(text="Upload a PNG or open the skin maker.")
            self.view.set_pixels(template_skin(), False)
            return
        try:
            self.view.set_pixels(lib_px(e), e["slim"])
        except Exception:  # noqa: BLE001
            self.view.set_pixels(template_skin(), False)
        self.name_lbl.config(text=e["name"])
        self.meta_lbl.config(text=("Slim" if e["slim"] else "Classic") + " arms  ·  drag to rotate")

    # ---- drawing the library grid
    def draw(self):
        cv = self.cv
        cv.delete("all")
        self.hit = []
        w = max(cv.winfo_width(), 300)
        TW, TH, G = self.TW, self.TH, self.GAP
        cols = max(1, (w + G) // (TW + G))
        if not self.items:
            cv.create_text(4, 10, anchor="nw", fill=C["muted"], font=font(10),
                           text="Your skins will appear here.\nClick “Upload PNG” or “Skin maker” to add one.")
            return
        for n, e in enumerate(self.items):
            x, y = (n % cols) * (TW + G), (n // cols) * (TH + G)
            sel, hov = e["id"] == self.sel, e["id"] == self.hover
            rrect(cv, x, y, x + TW, y + TH, 14, fill=C["card2"] if (sel or hov) else C["card"],
                  outline=C["accent"] if sel else (C["line2"] if hov else C["line"]), width=2 if sel else 1)
            try:
                px = lib_px(e)
                self.draw_head(cv, px, x + (TW - 64) // 2, y + 14, 8)
            except Exception:  # noqa: BLE001
                pass
            cv.create_text(x + TW // 2, y + TH - 30, text=fit_text(e["name"], font(10, "bold"), TW - 20),
                           fill=C["text"], font=font(10, "bold"))
            cv.create_text(x + TW // 2, y + TH - 14, text="Slim" if e["slim"] else "Classic", fill=C["dim"], font=font(8))
            self.hit.append((x, y, x + TW, y + TH, e["id"]))

    @staticmethod
    def draw_head(cv, px, x0, y0, z):
        for (u, v, k) in ((8, 8, 0), (40, 8, 1)):
            for j in range(8):
                for i in range(8):
                    o = ((v + j) * 64 + u + i) * 4
                    if px[o + 3] >= 128:
                        c = "#%02x%02x%02x" % (px[o], px[o + 1], px[o + 2])
                        cv.create_rectangle(x0 + i * z - k * 0, y0 + j * z, x0 + i * z + z, y0 + j * z + z,
                                            fill=c, outline=c)

    def _at(self, e):
        return next((h[4] for h in self.hit if h[0] <= e.x <= h[2] and h[1] <= e.y <= h[3]), None)

    def _motion(self, e):
        self._set_hover(self._at(e))

    def _set_hover(self, sid):
        if sid != self.hover:
            self.hover = sid
            self.cv.config(cursor="hand2" if sid else "")
            self.draw()

    def _click(self, e):
        sid = self._at(e)
        if sid:
            self.sel = sid
            self.show_selected()
            self.draw()

    # ---- actions
    def new_maker(self):
        SkinMaker(self.app)

    def edit(self):
        e = self.current()
        if e:
            SkinMaker(self.app, lib_px(e), e["slim"], e["name"], e)

    def delete(self):
        e = self.current()
        if e and messagebox.askyesno("Delete skin", f"Delete “{e['name']}” from your skins?", parent=self.app.root):
            lib_remove(e)
            self.reload()

    def apply(self):
        e = self.current()
        if e:
            self.app.apply_skin(bytearray(lib_px(e)), e["slim"])

    def upload(self):
        p = filedialog.askopenfilename(parent=self.app.root, title="Choose a skin PNG", filetypes=[("PNG image", "*.png")])
        if not p:
            return
        try:
            px = skin_from_png(Path(p).read_bytes())
        except Exception as ex:  # noqa: BLE001
            messagebox.showerror("Upload skin", str(ex), parent=self.app.root)
            return
        self.add_dialog(Path(p).stem, False, px)

    def add_dialog(self, name, slim, px):
        def done(n, s, apply):
            e = lib_add(n, s, px)
            self.reload(select=e["id"])
            if apply:
                self.app.apply_skin(bytearray(px), s)
        SkinInfoDialog(self.app, name, slim, done)

    def import_account(self):
        acct = self.app.current_account()
        if not acct or acct.get("type") != "msa":
            self.app.toast("Sign in with a Microsoft account first", "err")
            return

        def work():
            a = self.app.fresh_account(acct)
            png, slim = account_skin(a["access_token"])
            return skin_from_png(png), slim
        self.app.bg(work, ok=lambda r: self.add_dialog(acct["username"], r[1], r[0]),
                    fail=lambda e: self.app.toast(str(e), "err"))

    # ---- capes
    def load_capes(self, force=False):
        acct = self.app.current_account()
        if not acct or acct.get("type") != "msa":
            self.capes, self.cape_user = [], None
            self.cape_note = "Sign in with a Microsoft account to see your capes."
            self.draw_capes()
            return
        if not force and self.cape_user == acct.get("uuid"):
            return
        self.cape_user = acct.get("uuid")
        self.cape_note = "Loading your capes…"
        self.draw_capes()

        def work():
            return account_capes(self.app.fresh_account(acct)["access_token"])

        def ok(capes):
            self.capes = capes
            act = next((c for c in capes if c["active"]), None)
            self.cape_sel = act["id"] if act else None
            self.cape_note = "" if capes else "This account doesn't own any capes."
            self.show_cape()
            self.draw_capes()

        def fail(e):
            self.cape_user = None
            self.cape_note = str(e)
            self.draw_capes()
        self.app.bg(work, ok=ok, fail=fail)

    def show_cape(self):
        c = next((c for c in self.capes if c["id"] == self.cape_sel), None)
        self.view.set_cape(c["px"] if c else None)

    def draw_capes(self):
        cv = self.cv2
        cv.delete("all")
        self.cape_hit = []
        if not self.capes:
            cv.create_text(4, 6, anchor="nw", fill=C["muted"], font=font(10), text=self.cape_note)
            self.b_cape.set_enabled(False)
            return
        self.b_cape.set_enabled(True)
        TW, TH, G, Z = 104, 164, 12, 6
        for n, c in enumerate([None] + self.capes):
            cid = c["id"] if c else None
            x = n * (TW + G)
            sel, hov = cid == self.cape_sel, (cid if c else "none") == self.cape_hover
            rrect(cv, x, 0, x + TW, TH, 14, fill=C["card2"] if (sel or hov) else C["card"],
                  outline=C["accent"] if sel else (C["line2"] if hov else C["line"]), width=2 if sel else 1)
            if c:
                px = c["px"]
                for j in range(16):
                    for i in range(10):
                        o = ((1 + j) * 64 + 1 + i) * 4
                        if px[o + 3] >= 128:
                            col = "#%02x%02x%02x" % (px[o], px[o + 1], px[o + 2])
                            cv.create_rectangle(x + 22 + i * Z, 12 + j * Z * 0.82, x + 22 + i * Z + Z, 12 + (j + 1) * Z * 0.82,
                                                fill=col, outline=col)
            else:
                cv.create_text(x + TW // 2, 62, text="No cape", fill=C["muted"], font=font(10))
            name = "None" if not c else c["alias"]
            cv.create_text(x + TW // 2, TH - 26, text=fit_text(name, font(9, "bold"), TW - 14), fill=C["text"], font=font(9, "bold"))
            if c and c["active"]:
                cv.create_text(x + TW // 2, TH - 11, text="Equipped", fill=C["accent"], font=font(8, "bold"))
            self.cape_hit.append((x, 0, x + TW, TH, cid if c else "none"))

    def _cape_at(self, e):
        return next((h[4] for h in self.cape_hit if h[0] <= e.x <= h[2] and h[1] <= e.y <= h[3]), False)

    def _cape_motion(self, e):
        self._cape_hover(self._cape_at(e) or None)

    def _cape_hover(self, cid):
        if cid != self.cape_hover:
            self.cape_hover = cid
            self.cv2.config(cursor="hand2" if cid else "")
            self.draw_capes()

    def _cape_click(self, e):
        cid = self._cape_at(e)
        if cid is False:
            return
        self.cape_sel = None if cid == "none" else cid
        self.show_cape()
        self.draw_capes()

    def equip_cape(self):
        acct = self.app.current_account()
        if not acct or acct.get("type") != "msa":
            self.app.toast("Sign in with a Microsoft account first", "err")
            return
        cid = self.cape_sel

        def work():
            cape_set(self.app.fresh_account(acct)["access_token"], cid)

        def ok(_r):
            for c in self.capes:
                c["active"] = c["id"] == cid
            self.draw_capes()
            self.app.toast("Cape changed" if cid else "Cape removed")
        self.app.bg(work, ok=ok, fail=lambda e: self.app.toast(str(e), "err"))


# --------------------------------------------------------------------------
# Instance tabs: content (mods / resource packs / shaders / datapacks), worlds, screenshots
# --------------------------------------------------------------------------
CONTENT_TABS = {
    "mods": dict(label="Mods", noun="mod", folder="mods", exts=(".jar",), header="MOD FILE"),
    "resourcepack": dict(label="Resource packs", noun="resource pack", folder="resourcepacks", exts=(".zip",),
                         header="PACK FILE"),
    "shader": dict(label="Shaders", noun="shader pack", folder="shaderpacks", exts=(".zip",), header="SHADER FILE"),
    "datapack": dict(label="Datapacks", noun="datapack", folder=None, exts=(".zip",), header="DATAPACK FILE"),
}


def dir_size(p):
    total = 0
    for f in Path(p).rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


class ContentTab(tk.Frame):
    """Installed files on the left, Modrinth search on the right. One class for every kind of content."""

    def __init__(self, parent, dlg, kind):
        super().__init__(parent, bg=C["panel"])
        self.dlg, self.app, self.inst, self.kind = dlg, dlg.app, dlg.inst, kind
        self.cfg = CONTENT_TABS[kind]
        self.world = tk.StringVar()
        self.grid_columnconfigure(0, weight=1, uniform="c")
        self.grid_columnconfigure(1, weight=1, uniform="c")
        self.grid_rowconfigure(1, weight=1)

        lh = tk.Frame(self, bg=C["panel"])
        lh.grid(row=0, column=0, sticky="ew", padx=(0, 12), pady=(0, 8))
        field_label(lh, "Installed").pack(side="left")
        self.count_lbl = lbl(lh, "", 9, color=C["dim"])
        self.count_lbl.pack(side="right")
        if kind == "datapack":
            self.box = ttk.Combobox(lh, textvariable=self.world, state="readonly", font=font(9), width=22)
            self.box.pack(side="right", padx=(0, 10))
            self.box.bind("<<ComboboxSelected>>", lambda _e: self.reload())
            self.refresh_worlds()
        lb, self.tree = tree_box(self, ("file", "state"), (self.cfg["header"], "STATE"), (260, 70), "file")
        lb.grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        self.tree.tag_configure("off", foreground=C["dim"])
        bar = tk.Frame(self, bg=C["panel"])
        bar.grid(row=2, column=0, sticky="w", pady=(10, 0))
        Btn(bar, "Enable / disable", self.toggle, h=36).pack(side="left")
        Btn(bar, "Remove", self.remove, "danger", h=36).pack(side="left", padx=8)
        Btn(bar, "Folder", lambda: open_path(self.dest_dir()), "ghost", h=36).pack(side="left")

        rh = tk.Frame(self, bg=C["panel"])
        rh.grid(row=0, column=1, sticky="ew", padx=(12, 0), pady=(0, 8))
        self.source, self.src_btns = "modrinth", {}
        sb = tk.Frame(rh, bg=C["panel"])
        sb.pack(side="left")
        for key, name in (("modrinth", "Modrinth"), ("curseforge", "CurseForge")):
            b = Btn(sb, name, lambda k=key: self.set_source(k), "primary" if key == "modrinth" else "secondary",
                    h=30, size=9, bg=C["panel"])
            b.pack(side="left", padx=(0, 6))
            self.src_btns[key] = b
        rb, self.res = tree_box(self, ("title", "dl", "desc"), (self.cfg["noun"].upper(), "DOWNLOADS", "DESCRIPTION"),
                                (150, 90, 220), "desc")
        rb.grid(row=1, column=1, sticky="nsew", padx=(12, 0))
        sbar = tk.Frame(self, bg=C["panel"])
        sbar.grid(row=2, column=1, sticky="ew", padx=(12, 0), pady=(10, 0))
        self.q = tk.StringVar()
        Btn(sbar, "Search", self.search, "secondary", h=38).pack(side="right", padx=(8, 0))
        e = entry(sbar, self.q)
        e.pack(side="left", fill="x", expand=True)
        e.entry.bind("<Return>", lambda _e: self.search())
        foot = tk.Frame(self, bg=C["panel"])
        foot.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(14, 0))
        note = f"Search {self.cfg['noun']}s that support Minecraft {self.inst['version']}."
        if kind == "shader":
            note += " Shaders need Iris (Fabric/Quilt) or a Forge shader mod."
        self.msg = lbl(foot, note, 9, color=C["muted"])
        self.msg.pack(side="left")
        Btn(foot, "Install selected + dependencies" if kind == "mods" else "Install selected", self.install,
            "primary", h=42).pack(side="right")
        if kind == "mods":
            Btn(foot, "Add performance mods", self.perf, "secondary", h=42).pack(side="right", padx=(0, 8))
            if loader_of(self.inst) in PERF_MODS_MAX:
                Btn(foot, "Maximum boost", lambda: self.perf("max"), "secondary", h=42).pack(side="right", padx=(0, 8))
            Btn(foot, "Check for updates", self.check_updates, "secondary", h=42).pack(side="right", padx=(0, 8))
            Btn(foot, "Profiles", self.profiles_menu, "secondary", h=42).pack(side="right", padx=(0, 8))
        if kind == "resourcepack":
            Btn(foot, "Order and enable", lambda: PackOrderDialog(self.app, self._fresh()), "secondary", h=42).pack(side="right", padx=(0, 8))
        self.reload()

    # ---- locations
    def refresh_worlds(self):
        ws = list_worlds(self.inst)
        self.box.configure(values=ws)
        if ws and self.world.get() not in ws:
            self.world.set(ws[0])

    def dest_dir(self):
        gd = game_dir_of(self.inst)
        if self.kind == "datapack":
            return gd / "saves" / (self.world.get() or "_no_world_") / "datapacks"
        return gd / self.cfg["folder"]

    def tracked(self):
        if self.kind == "mods":
            return self.inst.setdefault("mods", {})
        key = self.kind if self.kind != "datapack" else f"datapack:{self.world.get()}"
        return self.inst.setdefault("content", {}).setdefault(key, {})

    # ---- installed list
    def reload(self):
        self.tree.delete(*self.tree.get_children())
        n = 0
        d = self.dest_dir()
        if d.is_dir():
            for p in sorted(d.iterdir()):
                nm = p.name
                if nm.endswith(".disabled"):
                    self.tree.insert("", "end", iid=nm, values=(nm[:-9], "Off"), tags=("off",))
                    n += 1
                elif p.is_dir() or nm.endswith(self.cfg["exts"]):
                    self.tree.insert("", "end", iid=nm, values=(nm, "On"))
                    n += 1
        self.count_lbl.config(text=f"{n} item{'s' if n != 1 else ''}")

    def toggle(self):
        d = self.dest_dir()
        for iid in self.tree.selection():
            p = d / iid
            p.rename(p.with_name(p.name[:-9] if iid.endswith(".disabled") else iid + ".disabled"))
        self.reload()

    def remove(self):
        sel = self.tree.selection()
        if sel and messagebox.askyesno("Remove", f"Delete {len(sel)} item(s)?", parent=self.dlg):
            d = self.dest_dir()
            for iid in sel:
                p = d / iid
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
            t = self.tracked()
            for k in [k for k, v in t.items() if not ((d / v).exists() or (d / (v + ".disabled")).exists())]:
                t.pop(k)
            save_instance(self.inst)
            self.reload()

    def _fresh(self):
        return load_json(INSTANCES / self.inst["id"] / "instance.json", None) or self.inst

    def profiles_menu(self):
        inst = self._fresh()
        m = tk.Menu(self, tearoff=0, bg=C["card2"], fg=C["text"], activebackground=C["accent2"],
                    activeforeground=C["ink"], bd=0, relief="flat", font=font(10))
        profs = profile_list(inst)
        if not profs:
            m.add_command(label="No profiles yet", state="disabled")
        for pr in profs:
            m.add_command(label=f"{pr['name']}  ({pr['on']} on, {pr['off']} off)",
                          command=lambda n=pr["name"]: self.apply_profile(n))
        m.add_separator()
        m.add_command(label="Save current mods as profile…", command=self.save_profile)
        if profs:
            dm = tk.Menu(m, tearoff=0, bg=C["card2"], fg=C["text"], activebackground=C["accent2"],
                         activeforeground=C["ink"], bd=0, font=font(10))
            for pr in profs:
                dm.add_command(label=pr["name"], command=lambda n=pr["name"]: self.delete_profile(n))
            m.add_cascade(label="Delete profile", menu=dm)
        m.tk_popup(self.winfo_pointerx(), self.winfo_pointery())

    def apply_profile(self, name):
        try:
            n = profile_apply(self._fresh(), name)
        except Exception as e:  # noqa: BLE001
            self.msg.config(text=str(e))
            return
        self.reload()
        self.msg.config(text=f"Applied “{name}” ({n} change(s)). Restart the game if it is running.")

    def save_profile(self):
        name = simpledialog.askstring("Save profile", "Name for this set of mods:", parent=self.dlg)
        if not name or not name.strip():
            return
        try:
            profile_save(self._fresh(), name)
            self.msg.config(text=f"Saved profile “{name.strip()}”.")
        except Exception as e:  # noqa: BLE001
            self.msg.config(text=str(e))

    def delete_profile(self, name):
        profile_delete(self._fresh(), name)
        self.msg.config(text=f"Deleted profile “{name}”.")

    def check_updates(self):
        self.msg.config(text="Checking for mod updates…")

        def done(r):
            if not self.winfo_exists():
                return
            updates, n = r
            if not updates:
                self.msg.config(text=("Everything Spectra installed is up to date." if n
                                      else "No Modrinth mods installed through Spectra to check."))
                return
            names = ", ".join(u["title"] for u in updates[:6]) + ("…" if len(updates) > 6 else "")
            self.msg.config(text=f"{len(updates)} update(s): {names}")
            notes = "\n\n".join(
                f"{u['title']} {u.get('version', '')}\n  " + " ".join((u.get("changelog") or "No notes.").split())[:170]
                for u in updates[:5])
            more = f"\n\n\u2026and {len(updates) - 5} more" if len(updates) > 5 else ""
            if messagebox.askyesno("Mod updates", f"Update {len(updates)} mod(s)?\n\n{notes}{more}", parent=self):
                self.msg.config(text="Updating mods…")

                def fin(_r):
                    if self.winfo_exists():
                        self.reload()
                        self.msg.config(text="Mods updated. Restart the game if it is running.")
                    self.app.refresh_instances()
                self.app.bg(lambda: apply_mod_updates(self.inst, [u["id"] for u in updates], self.app.log), fin,
                            lambda e: self.winfo_exists() and self.msg.config(text=f"Could not update: {e}"))
        self.app.bg(lambda: find_mod_updates(self.inst), done,
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Could not check: {e}"))

    def perf(self, level="balanced"):
        if level == "max" and not messagebox.askyesno(
                "Maximum boost", "Adds C2ME (chunk generation on more CPU cores), ScalableLux (faster lighting), Noisium "
                "(faster terrain noise) and MoreCulling on top of the normal performance mods.\n\nThese change how the game "
                "computes things, so if a world or another mod misbehaves, remove them from this tab. Continue?", parent=self):
            return
        self.msg.config(text="Installing performance mods…")

        def done(rep):
            if self.winfo_exists():
                self.reload()
                bad = ", ".join(m for m, _r in rep["failed"])
                self.msg.config(text="Performance mods installed. Restart the game if it is running."
                                + (f" Not available for this version: {bad}." if bad else ""))
            self.app.refresh_instances()
        self.app.bg(lambda: install_perf_mods(self.inst, self.app.log, level), done,
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Could not install: {e}"))

    # ---- search sources
    def set_source(self, key):
        self.source = key
        for k, b in self.src_btns.items():
            b.style = "primary" if k == key else "secondary"
            b.draw()
        self.res.delete(*self.res.get_children())
        self.msg.config(text=f"Searching {'CurseForge' if key == 'curseforge' else 'Modrinth'}…" if self.q.get().strip()
                        else f"Type a name and press Search to browse {'CurseForge' if key == 'curseforge' else 'Modrinth'}.")
        if self.q.get().strip():
            self.search()

    def search_cf(self):
        if not CF_KEY:
            self.msg.config(text="CurseForge needs an API key. Add yours in Settings (it's free).")
            return
        q, mc, loader, kind = self.q.get().strip(), self.inst["version"], loader_of(self.inst), self.kind
        self.msg.config(text="Searching CurseForge…")

        def done(hits):
            if not self.winfo_exists() or self.source != "curseforge":
                return
            self.res.delete(*self.res.get_children())
            for h in hits:
                title = h["title"] + ("  (manual)" if h["blocked"] else "")
                self.res.insert("", "end", iid=h["id"], values=(title, f"{h['downloads']:,}", h["description"]))
            self.msg.config(text=f"{len(hits)} result(s) for Minecraft {mc}.")
        self.app.bg(lambda: cf_search(kind, q, mc, loader), done,
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Search failed: {e}"))

    # ---- Modrinth
    def facets(self):
        v = [f"versions:{self.inst['version']}"]
        if self.kind == "mods":
            return [["project_type:mod"], [f"categories:{l}" for l in modrinth_loaders(loader_of(self.inst))], v]
        if self.kind == "datapack":
            return [["project_type:mod"], ["categories:datapack"], v]
        return [[f"project_type:{self.kind}"], v]

    def search(self):
        if self.source == "curseforge":
            return self.search_cf()
        query = self.q.get().strip()
        url = f"{MODRINTH}/search?" + urllib.parse.urlencode(
            {"query": query, "facets": json.dumps(self.facets()), "limit": 25})
        self.msg.config(text="Searching…")

        def done(data):
            if not self.winfo_exists() or self.source != "modrinth":
                return
            self.res.delete(*self.res.get_children())
            for h in data.get("hits", []):
                self.res.insert("", "end", iid=h["project_id"],
                                values=(h["title"], f"{h['downloads']:,}", h["description"]))
            self.msg.config(text=f"{len(data.get('hits', []))} result(s) for Minecraft {self.inst['version']}.")
        self.app.bg(lambda: get_json(url), done,
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Search failed: {e}"))

    def install(self):
        sel = self.res.selection()
        if not sel:
            self.msg.config(text=f"Select one or more {self.cfg['noun']}s from the results first.")
            return
        if self.kind == "datapack" and not self.world.get():
            self.msg.config(text="Create a world in this instance first, then pick it above.")
            return
        mc, dest, tracked, kind = self.inst["version"], self.dest_dir(), self.tracked(), self.kind
        loader, cf = loader_of(self.inst), self.source == "curseforge"
        if cf and not CF_KEY:
            self.msg.config(text="CurseForge needs an API key. Add yours in Settings (it's free).")
            return
        self.msg.config(text="Installing…")

        def work():
            seen, logs = set(), []
            for pid in sel:
                if kind == "mods" and cf:
                    cf_install_mod(mc, pid, dest, tracked, logs.append, seen, loader)
                elif kind == "mods":
                    install_project(mc, pid, dest, tracked, logs.append, seen, loader)
                else:
                    fn = (cf_install_content if cf else install_content)(mc, pid, dest, logs.append)
                    if fn:
                        tracked[f"cf:{pid}" if cf else pid] = fn
            return logs

        def done(logs):
            save_instance(self.inst)
            if self.winfo_exists():
                self.reload()
                self.msg.config(text=logs[-1] if logs else "Done.")
            for l in logs:
                self.app.log(l)
            self.app.refresh_instances()
        self.app.bg(work, done, lambda e: self.winfo_exists() and self.msg.config(text=f"Install failed: {e}"))


class WorldsTab(tk.Frame):
    def __init__(self, parent, dlg):
        super().__init__(parent, bg=C["panel"])
        self.dlg, self.app, self.inst = dlg, dlg.app, dlg.inst
        self.grid_columnconfigure(0, weight=1, uniform="c")
        self.grid_columnconfigure(1, weight=1, uniform="c")
        self.grid_rowconfigure(1, weight=1)
        field_label(self, "Worlds").grid(row=0, column=0, sticky="w", pady=(0, 8))
        field_label(self, "Backups").grid(row=0, column=1, sticky="w", padx=(12, 0), pady=(0, 8))
        wb, self.wt = tree_box(self, ("name", "size", "when"), ("WORLD", "SIZE", "LAST PLAYED"), (200, 80, 120), "name")
        wb.grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        bb, self.bt = tree_box(self, ("name", "size", "when"), ("BACKUP", "SIZE", "CREATED"), (200, 80, 120), "name")
        bb.grid(row=1, column=1, sticky="nsew", padx=(12, 0))
        wbar = tk.Frame(self, bg=C["panel"])
        wbar.grid(row=2, column=0, sticky="w", pady=(10, 0))
        Btn(wbar, "Back up", self.backup, "primary", h=36).pack(side="left")
        Btn(wbar, "Rename", self.rename_world, "secondary", h=36).pack(side="left", padx=8)
        Btn(wbar, "Delete", self.delete_world, "danger", h=36).pack(side="left")
        Btn(wbar, "Folder", lambda: open_path(game_dir_of(self.inst) / "saves"), "ghost", h=36).pack(side="left", padx=8)
        bbar = tk.Frame(self, bg=C["panel"])
        bbar.grid(row=2, column=1, sticky="w", padx=(12, 0), pady=(10, 0))
        Btn(bbar, "Restore", self.restore, "secondary", h=36).pack(side="left")
        Btn(bbar, "As copy", self.restore_copy, "secondary", h=36).pack(side="left", padx=8)
        Btn(bbar, "Delete", self.delete_backup, "danger", h=36).pack(side="left")
        Btn(bbar, "Folder", lambda: open_path(INSTANCES / self.inst["id"] / "backups"), "ghost", h=36).pack(side="left")
        self.msg = lbl(self, "Backups are zip files kept with the instance. Restoring never overwrites a world; "
                             "the old copy is renamed.", 9, color=C["muted"])
        self.msg.grid(row=3, column=0, columnspan=2, sticky="w", pady=(14, 0))
        self.wt.bind("<<TreeviewSelect>>", lambda _e: self.show_info())
        self.reload()

    def show_info(self):
        sel = self.wt.selection()
        if len(sel) != 1:
            return
        try:
            i = world_info(self.inst, sel[0])
        except Exception:  # noqa: BLE001
            return
        bits = [("Hardcore" if i["hardcore"] else i["gamemode"]), (i["difficulty"] if not i["hardcore"] else ""),
                i["version"], (f"Seed {i['seed']}" if i["seed"] is not None else "")]
        self.msg.config(text="  \u00b7  ".join(b for b in bits if b) or "No details available for this world.")
        self._seed = i["seed"]
        self.wt.bind("<Control-c>", lambda _e: (self.clipboard_clear(), self.clipboard_append(str(self._seed))) if self._seed is not None else None)

    def rename_world(self):
        sel = self.wt.selection()
        if len(sel) != 1:
            self.msg.config(text="Select one world to rename.")
            return
        new = simpledialog.askstring("Rename world", "New name (close Minecraft first):", initialvalue=sel[0], parent=self.dlg)
        if not new or new.strip() == sel[0]:
            return
        try:
            world_rename(self.inst, sel[0], new)
            self.reload()
            self.msg.config(text=f"Renamed to “{new.strip()}”.")
        except Exception as e:  # noqa: BLE001
            self.msg.config(text=str(e))

    def restore_copy(self):
        sel = self.bt.selection()
        if not sel:
            self.msg.config(text="Select a backup first.")
            return
        p = INSTANCES / self.inst["id"] / "backups" / sel[0]
        self.app.bg(lambda: restore_backup_copy(self.inst, p),
                    lambda r: self.winfo_exists() and (self.reload(), self.msg.config(text=f"Restored as {', '.join(r)}")),
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Restore failed: {e}"))

    @staticmethod
    def when(p):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(Path(p).stat().st_mtime))

    def reload(self):
        self.wt.delete(*self.wt.get_children())
        self.bt.delete(*self.bt.get_children())
        saves = game_dir_of(self.inst) / "saves"
        for w in list_worlds(self.inst):
            self.wt.insert("", "end", iid=w, values=(w, fmt_size(dir_size(saves / w)), self.when(saves / w / "level.dat")))
        for b in list_backups(self.inst):
            self.bt.insert("", "end", iid=b.name, values=(b.name, fmt_size(b.stat().st_size), self.when(b)))

    def backup(self):
        sel = self.wt.selection()
        if not sel:
            self.msg.config(text="Select a world to back up first.")
            return
        self.msg.config(text="Backing up…")
        self.app.bg(lambda: [backup_world(self.inst, w).name for w in sel],
                    lambda r: self.winfo_exists() and (self.reload(), self.msg.config(text=f"Saved {', '.join(r)}")),
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Backup failed: {e}"))

    def delete_world(self):
        sel = self.wt.selection()
        if sel and messagebox.askyesno("Delete world", f"Permanently delete {len(sel)} world(s)? "
                                       "Consider backing up first.", parent=self.dlg):
            for w in sel:
                shutil.rmtree(game_dir_of(self.inst) / "saves" / w, ignore_errors=True)
            self.reload()

    def restore(self):
        sel = self.bt.selection()
        if not sel:
            self.msg.config(text="Select a backup to restore first.")
            return
        p = INSTANCES / self.inst["id"] / "backups" / sel[0]
        self.app.bg(lambda: restore_backup(self.inst, p),
                    lambda r: self.winfo_exists() and (self.reload(), self.msg.config(text=f"Restored {', '.join(r)}")),
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Restore failed: {e}"))

    def delete_backup(self):
        sel = self.bt.selection()
        if sel and messagebox.askyesno("Delete backup", f"Delete {len(sel)} backup(s)?", parent=self.dlg):
            for b in sel:
                (INSTANCES / self.inst["id"] / "backups" / b).unlink(missing_ok=True)
            self.reload()


class ServersTab(tk.Frame):
    """Servers saved in the game's own multiplayer list, with one-click join."""

    def __init__(self, parent, dlg):
        super().__init__(parent, bg=C["panel"])
        self.dlg, self.app, self.inst = dlg, dlg.app, dlg.inst
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        field_label(self, "Servers").grid(row=0, column=0, sticky="w", pady=(0, 8))
        box, self.tree = tree_box(self, ("name", "ip"), ("NAME", "ADDRESS"), (260, 300), "ip")
        box.grid(row=1, column=0, sticky="nsew")
        bar = tk.Frame(self, bg=C["panel"])
        bar.grid(row=2, column=0, sticky="w", pady=(10, 0))
        Btn(bar, "Join", self.join, "primary", h=36).pack(side="left")
        Btn(bar, "Add", self.add, "secondary", h=36).pack(side="left", padx=8)
        Btn(bar, "Remove", self.remove, "danger", h=36).pack(side="left")
        self.msg = lbl(self, "These are the same servers the game's Multiplayer screen shows. Join starts the game "
                             "and connects straight away.", 9, color=C["muted"])
        self.msg.grid(row=3, column=0, sticky="w", pady=(14, 0))
        self.reload()

    def reload(self):
        self.tree.delete(*self.tree.get_children())
        try:
            for sv in list_servers(self.inst):
                self.tree.insert("", "end", iid=sv["ip"], values=(sv["name"], sv["ip"]))
        except Exception as e:  # noqa: BLE001
            self.msg.config(text=f"Couldn't read the server list: {e}")

    def join(self):
        sel = self.tree.selection()
        if not sel:
            self.msg.config(text="Select a server first.")
            return
        ip = sel[0]
        self.dlg.destroy()
        self.app.launch(self.inst["id"], server=ip)

    def add(self):
        name = simpledialog.askstring("Add server", "Name (optional):", parent=self.dlg)
        if name is None:
            return
        ip = simpledialog.askstring("Add server", "Address, like play.example.com:25565:", parent=self.dlg)
        if not ip:
            return
        try:
            add_server(self.inst, name, ip)
            self.reload()
            self.msg.config(text="Added.")
        except Exception as e:  # noqa: BLE001
            self.msg.config(text=str(e))

    def remove(self):
        sel = self.tree.selection()
        if not sel:
            self.msg.config(text="Select a server to remove.")
            return
        try:
            remove_server(self.inst, sel[0])
            self.reload()
        except Exception as e:  # noqa: BLE001
            self.msg.config(text=str(e))


def run_core_fix(args):
    """Apply one 'Fix it' action by running the same command the CLI would."""
    cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) + ["--cli"] + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, creationflags=NOWIN)
    for ln in r.stdout.splitlines():
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if ev.get("type") == "error":
            raise IOError(ev.get("message", "That didn't work."))


class LaunchCheckDialog(Dialog):
    """Problems found before launching, each with a one-click fix, then Play anyway."""

    def __init__(self, app, inst, checks, go):
        super().__init__(app, "Before you play", 560, min(640, 250 + 96 * len(checks)))
        self.inst, self.go_cb = inst, go
        lbl(self, f"Before you play {inst['name']}", 14, "bold").pack(anchor="w", padx=22, pady=(20, 2))
        hint(self, "Spectra noticed a few things that could cause trouble.", 500).pack(anchor="w", padx=22)
        self.box = tk.Frame(self, bg=C["panel"])
        self.box.pack(fill="both", expand=True, padx=22, pady=12)
        foot = tk.Frame(self, bg=C["panel"])
        foot.pack(fill="x", padx=22, pady=(0, 18))
        Btn(foot, "Play anyway", self.play, "primary", h=38).pack(side="right")
        Btn(foot, "Cancel", self.destroy, "secondary", h=38).pack(side="right", padx=(0, 8))
        self.show(checks)

    def show(self, checks):
        for ch in self.box.winfo_children():
            ch.destroy()
        for c in checks:
            card = tk.Frame(self.box, bg=C["card2"], padx=14, pady=10)
            card.pack(fill="x", pady=(0, 8))
            mark = "⚠ " if c["level"] == "warn" else "ℹ "
            hint(card, mark + c["message"], 470).pack(anchor="w")
            if c.get("fixes"):
                row = tk.Frame(card, bg=C["card2"])
                row.pack(anchor="w", pady=(8, 0))
                for f in c["fixes"]:
                    Btn(row, f["label"], lambda f=f: self.fix(f), "secondary", h=32, bg=C["card2"]).pack(side="left", padx=(0, 8))

    def fix(self, f):
        def done(_r):
            if not self.winfo_exists():
                return
            fresh = load_json(INSTANCES / self.inst["id"] / "instance.json", None) or self.inst
            self.inst = fresh
            left = [c for c in launch_checks(fresh) if c["level"] != "info"]
            if left:
                self.show(left)
            else:
                self.play()
        self.app.bg(lambda: run_core_fix(f["args"]), done, lambda e: self.app.toast(f"Couldn't fix that: {e}", "err"))

    def play(self):
        cb = self.go_cb
        self.destroy()
        cb()


def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class SnapshotsTab(tk.Frame):
    """Save and roll back an instance's mods, config, packs and options (never worlds)."""

    def __init__(self, parent, dlg):
        super().__init__(parent, bg=C["panel"])
        self.dlg, self.app, self.inst = dlg, dlg.app, dlg.inst
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)
        field_label(self, "Snapshots").grid(row=0, column=0, sticky="w", pady=(0, 8))
        box, self.tree = tree_box(self, ("label", "when", "size"), ("NAME", "WHEN", "SIZE"), (270, 150, 90), "label")
        box.grid(row=1, column=0, sticky="nsew")
        bar = tk.Frame(self, bg=C["panel"])
        bar.grid(row=2, column=0, sticky="w", pady=(10, 0))
        Btn(bar, "Take snapshot", self.take, "primary", h=36).pack(side="left")
        Btn(bar, "Roll back", self.restore, "secondary", h=36).pack(side="left", padx=8)
        Btn(bar, "Delete", self.delete, "danger", h=36).pack(side="left")
        self.msg = lbl(self, "Saves mods, settings, resource packs, shaders and options so you can roll back after "
                             "experimenting. Worlds are not included (use backups). Spectra also takes one before mod updates.",
                       9, color=C["muted"])
        self.msg.grid(row=3, column=0, sticky="w", pady=(14, 0))
        self.reload()

    def fresh(self):
        return load_json(INSTANCES / self.inst["id"] / "instance.json", None) or self.inst

    def reload(self):
        self.tree.delete(*self.tree.get_children())
        for sn in snapshot_list(self.fresh()):
            when = time.strftime("%b %d, %H:%M", time.localtime(sn["created"]))
            self.tree.insert("", "end", iid=sn["name"],
                             values=(sn["label"] + ("  (automatic)" if sn["auto"] else ""), when, human_size(sn["size"])))

    def take(self):
        name = simpledialog.askstring("Take snapshot", "Name (optional), like “before shaders”:", parent=self.dlg)
        if name is None:
            return
        self.msg.config(text="Saving snapshot…")
        self.app.bg(lambda: snapshot_create(self.fresh(), name),
                    lambda _r: self.winfo_exists() and (self.reload(), self.msg.config(text="Snapshot saved.")),
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Couldn't save it: {e}"))

    def restore(self):
        sel = self.tree.selection()
        if not sel:
            self.msg.config(text="Select a snapshot first.")
            return
        if not messagebox.askyesno("Roll back", "Replace this instance's current mods, settings, packs and options with "
                                   "this snapshot?\n\nSpectra saves an automatic snapshot first, so this can be undone. "
                                   "Worlds aren't touched.", parent=self.dlg):
            return
        self.msg.config(text="Restoring…")

        def done(_r):
            self.app.refresh_instances()
            if self.winfo_exists():
                self.reload()
                self.msg.config(text="Rolled back.")
        self.app.bg(lambda: snapshot_restore(self.fresh(), sel[0], self.app.log), done,
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Couldn't restore: {e}"))

    def delete(self):
        sel = self.tree.selection()
        if sel:
            snapshot_delete(self.fresh(), sel[0])
            self.reload()


class LaunchOptionsTab(tk.Frame):
    def __init__(self, parent, dlg):
        super().__init__(parent, bg=C["panel"])
        self.dlg, self.app, self.inst = dlg, dlg.app, dlg.inst
        self.grid_columnconfigure(0, weight=1)
        i = self.inst
        self.v_pre = tk.StringVar(value=i.get("pre_cmd", ""))
        self.v_post = tk.StringVar(value=i.get("post_cmd", ""))
        self.v_hide = tk.BooleanVar(value=bool(i.get("hide_launcher")))
        field_label(self, "Command before the game starts").grid(row=0, column=0, sticky="w", pady=(0, 6))
        entry(self, self.v_pre).grid(row=1, column=0, sticky="ew")
        hint(self, "A failure stops the launch. Runs in the instance folder.", 520).grid(row=2, column=0, sticky="w", pady=(4, 0))
        field_label(self, "Command after the game closes").grid(row=3, column=0, sticky="w", pady=(16, 6))
        entry(self, self.v_post).grid(row=4, column=0, sticky="ew")
        field_label(self, "Environment variables (one NAME=value per line)").grid(row=5, column=0, sticky="w", pady=(16, 6))
        self.env = tk.Text(self, height=4, bg=C["sunk"], fg=C["text"], insertbackground=C["text"], relief="flat",
                           highlightthickness=1, highlightbackground=C["line"], font=font(10, mono=True))
        self.env.grid(row=6, column=0, sticky="ew")
        self.env.insert("1.0", i.get("env", ""))
        switch_row(self, "Hide Spectra while the game is running", self.v_hide).grid(row=7, column=0, sticky="ew", pady=(16, 0))
        hint(self, "These commands run as you, with your permissions. Only add ones you trust.", 520).grid(
            row=8, column=0, sticky="w", pady=(10, 0))
        foot = tk.Frame(self, bg=C["panel"])
        foot.grid(row=9, column=0, sticky="w", pady=(14, 0))
        Btn(foot, "Save", self.save, "primary", h=38).pack(side="left")
        self.msg = lbl(foot, "", 9, color=C["muted"])
        self.msg.pack(side="left", padx=12)

    def save(self):
        self.inst.update(pre_cmd=self.v_pre.get().strip()[:500], post_cmd=self.v_post.get().strip()[:500],
                         env=self.env.get("1.0", "end").strip()[:2000], hide_launcher=bool(self.v_hide.get()))
        save_instance(self.inst)
        self.app.refresh_instances(select=self.inst["id"])
        self.msg.config(text="Saved.")


class PackOrderDialog(Dialog):
    def __init__(self, app, inst):
        super().__init__(app, "Resource pack order", 520, 480)
        self.inst = inst
        lbl(self, "Resource pack order", 14, "bold").pack(anchor="w", padx=22, pady=(20, 2))
        hint(self, "Packs higher in the list are applied on top. Select one and use Up/Down; double-click turns it on or off. "
                   "Change this while Minecraft is closed.", 470).pack(anchor="w", padx=22)
        self.items = pack_order(inst)
        self.lb = tk.Listbox(self, bg=C["sunk"], fg=C["text"], selectbackground=C["accent"], selectforeground=C["ink"],
                             relief="flat", highlightthickness=1, highlightbackground=C["line"], font=font(10), activestyle="none")
        self.lb.pack(fill="both", expand=True, padx=22, pady=12)
        self.lb.bind("<Double-Button-1>", lambda _e: self.toggle())
        bar = tk.Frame(self, bg=C["panel"])
        bar.pack(fill="x", padx=22, pady=(0, 18))
        Btn(bar, "Up", lambda: self.move(-1), "secondary", h=34).pack(side="left")
        Btn(bar, "Down", lambda: self.move(1), "secondary", h=34).pack(side="left", padx=8)
        Btn(bar, "On / off", self.toggle, "secondary", h=34).pack(side="left")
        Btn(bar, "Save", self.save, "primary", h=34).pack(side="right")
        Btn(bar, "Cancel", self.destroy, "secondary", h=34).pack(side="right", padx=(0, 8))
        self.draw()

    def draw(self, keep=None):
        self.lb.delete(0, "end")
        for it in self.items:
            self.lb.insert("end", ("[x]  " if it["enabled"] else "[   ]  ") + it["name"])
        if keep is not None and 0 <= keep < len(self.items):
            self.lb.selection_set(keep)

    def cur(self):
        sel = self.lb.curselection()
        return sel[0] if sel else None

    def move(self, d):
        i = self.cur()
        if i is None or not 0 <= i + d < len(self.items):
            return
        self.items[i], self.items[i + d] = self.items[i + d], self.items[i]
        self.draw(i + d)

    def toggle(self):
        i = self.cur()
        if i is not None:
            self.items[i]["enabled"] = not self.items[i]["enabled"]
            self.draw(i)

    def save(self):
        try:
            pack_set_order(self.inst, [it["id"] for it in self.items if it["enabled"]])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Resource packs", str(e), parent=self)
            return
        self.destroy()


class SearchDialog(Dialog):
    """Find an instance, mod, world or server across everything."""

    def __init__(self, app):
        super().__init__(app, "Search", 600, 480)
        self.v = tk.StringVar()
        self.hits = []
        e = entry(self, self.v)
        e.pack(fill="x", padx=22, pady=(22, 8))
        self.msg = lbl(self, "Type at least two letters. This looks through every instance you have.", 9, color=C["muted"])
        self.msg.pack(anchor="w", padx=22)
        self.lb = tk.Listbox(self, bg=C["sunk"], fg=C["text"], selectbackground=C["accent"], selectforeground=C["ink"],
                             relief="flat", highlightthickness=1, highlightbackground=C["line"], font=font(10), activestyle="none")
        self.lb.pack(fill="both", expand=True, padx=22, pady=12)
        self.lb.bind("<Double-Button-1>", lambda _e: self.go())
        self.lb.bind("<Return>", lambda _e: self.go())
        e.bind("<Return>", lambda _e: self.go(first=True))
        e.bind("<Down>", lambda _e: (self.lb.focus_set(), self.lb.selection_set(0)))
        self._job = None
        self.v.trace_add("write", lambda *_: self.later())
        self.after(120, lambda: e.focus_set())

    def later(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(200, self.run)

    def run(self):
        self.hits = search_all(self.v.get())
        self.lb.delete(0, "end")
        for h in self.hits:
            extra = f"  ·  {h['detail']}" if h["detail"] else ""
            self.lb.insert("end", f"{h['label']}    ({h['kind']} in {h['instance_name']}){extra}")
        if len(self.v.get().strip()) >= 2:
            self.msg.config(text="Nothing found." if not self.hits else f"{len(self.hits)} result(s). Enter or double-click to open.")

    def go(self, first=False):
        sel = self.lb.curselection()
        i = 0 if first and self.hits else (sel[0] if sel else None)
        if i is None or i >= len(self.hits):
            return
        h = self.hits[i]
        self.destroy()
        self.app.select(h["instance_id"])
        tab = {"mod": "mods", "resource pack": "resourcepack", "shader": "shader", "world": "worlds",
               "server": "servers"}.get(h["kind"])
        inst = load_json(INSTANCES / h["instance_id"] / "instance.json", None)
        if tab and inst:
            try:
                EditInstanceDialog(self.app, inst, tab)
            except Exception:  # noqa: BLE001  (e.g. a tab this instance type doesn't have)
                pass


class ScreenshotsTab(tk.Frame):
    TW, TH, GAP = 210, 140, 14

    def __init__(self, parent, dlg):
        super().__init__(parent, bg=C["panel"])
        self.dlg, self.inst = dlg, dlg.inst
        top = tk.Frame(self, bg=C["panel"])
        top.pack(fill="x", pady=(0, 8))
        field_label(top, "Screenshots").pack(side="left")
        Btn(top, "Open folder", lambda: open_path(game_dir_of(self.inst) / "screenshots"), "ghost", h=30, size=9).pack(side="right")
        Btn(top, "Refresh", self.load, "ghost", h=30, size=9).pack(side="right")
        wrap = tk.Frame(self, bg=C["panel"])
        wrap.pack(fill="both", expand=True)
        self.cv = tk.Canvas(wrap, bg=C["panel"], highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.cv.yview)
        self.cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.cv.pack(side="left", fill="both", expand=True)
        self.cv.bind("<Configure>", lambda _e: self.layout())
        SmoothScroll(self.cv).attach()
        self.imgs, self.files = [], []
        self.load()

    @staticmethod
    def png_size(p):
        with open(p, "rb") as f:
            h = f.read(24)
        return struct.unpack(">II", h[16:24]) if h[:8] == b"\x89PNG\r\n\x1a\n" else (0, 0)

    def load(self):
        self.files = list_screenshots(self.inst)
        self.imgs = []
        for p in self.files:
            try:
                w, _h = self.png_size(p)
                img = tk.PhotoImage(master=self, file=str(p))
                k = max(1, -(-w // self.TW)) if w else 1
                self.imgs.append(img.subsample(k, k) if k > 1 else img)
            except tk.TclError:
                self.imgs.append(None)
        self.layout()

    def menu(self, e, p):
        m = tk.Menu(self, tearoff=0, bg=C["card2"], fg=C["text"], activebackground=C["accent2"],
                    activeforeground=C["ink"], bd=0, relief="flat", font=font(10))
        m.add_command(label="Open", command=lambda: open_path(p))
        m.add_command(label="Show folder", command=lambda: open_path(p.parent))
        m.add_command(label="Copy file path", command=lambda: (self.clipboard_clear(), self.clipboard_append(str(p))))
        m.add_separator()

        def delete():
            if messagebox.askyesno("Delete screenshot", f"Permanently delete {p.name}?", parent=self.dlg):
                p.unlink(missing_ok=True)
                self.load()
        m.add_command(label="Delete…", command=delete)
        m.tk_popup(e.x_root, e.y_root)

    def layout(self):
        cv = self.cv
        cv.delete("all")
        if not self.files:
            cv.create_text(6, 10, anchor="nw", fill=C["muted"], font=font(10),
                           text="No screenshots yet. Press F2 in game to take one.")
            return
        w = max(cv.winfo_width(), 300)
        cols = max(1, (w + self.GAP) // (self.TW + self.GAP))
        for n, (p, img) in enumerate(zip(self.files, self.imgs)):
            x, y = (n % cols) * (self.TW + self.GAP), (n // cols) * (self.TH + 34 + self.GAP)
            rrect(cv, x, y, x + self.TW, y + self.TH, 10, fill=C["sunk"], outline=C["line"])
            if img:
                cv.create_image(x + self.TW // 2, y + self.TH // 2, image=img)
            cv.create_text(x + 2, y + self.TH + 12, anchor="w", fill=C["muted"], font=font(8),
                           text=fit_text(p.name, font(8), self.TW))
            cv.create_rectangle(x, y, x + self.TW, y + self.TH, fill="", outline="", tags=(f"s{n}",))
            cv.tag_bind(f"s{n}", "<Button-1>", lambda _e, p=p: open_path(p))
            for seq in ("<Button-3>", "<Button-2>", "<Control-Button-1>"):
                cv.tag_bind(f"s{n}", seq, lambda e, p=p: self.menu(e, p))
        rows = -(-len(self.files) // cols)
        cv.configure(scrollregion=(0, 0, w, rows * (self.TH + 34 + self.GAP)))


# --------------------------------------------------------------------------
# Modpacks page + Settings page
# --------------------------------------------------------------------------
class ManualDialog(Dialog):
    """Files from a CurseForge pack that their authors only allow downloading from curseforge.com."""

    def __init__(self, app, inst):
        super().__init__(app, "Files to download yourself", 760, 480)
        self.inst = inst
        self.items = inst.get("pending_manual", [])
        lbl(self, f"{len(self.items)} file(s) in '{inst['name']}' can't be downloaded by launchers.", 13, "bold").pack(
            anchor="w", padx=28, pady=(24, 4))
        hint(self, "Their authors turned off third-party downloads. Open each page, download the file, and put it in "
                   "the folder shown. The rest of the pack is already installed.", 700).pack(anchor="w", padx=28)
        box, self.tree = tree_box(self, ("name", "folder", "file"), ("PROJECT", "FOLDER", "FILE"), (260, 110, 280), "file")
        box.pack(fill="both", expand=True, padx=28, pady=14)
        for i, it in enumerate(self.items):
            self.tree.insert("", "end", iid=str(i), values=(it["name"], it["folder"], it.get("file", "")))
        bar = tk.Frame(self, bg=C["panel"])
        bar.pack(fill="x", padx=28, pady=(0, 22))
        Btn(bar, "Close", self.destroy, "secondary", h=38).pack(side="right")
        Btn(bar, "Open folder", self.open_folder, "secondary", h=38).pack(side="right", padx=8)
        Btn(bar, "Open page", self.open_page, "primary", h=38).pack(side="right")

    def _sel(self):
        s = self.tree.selection()
        return self.items[int(s[0])] if s else (self.items[0] if self.items else None)

    def open_page(self):
        it = self._sel()
        if it and it.get("url"):
            webbrowser.open(it["url"])

    def open_folder(self):
        it = self._sel()
        if it:
            d = game_dir_of(self.inst) / it["folder"]
            d.mkdir(parents=True, exist_ok=True)
            open_path(d)


class ImportLaunchersDialog(Dialog):
    """Lists instances found in Prism, PolyMC, MultiMC and the CurseForge app, and copies them into Spectra."""

    def __init__(self, app, done):
        super().__init__(app, "Import from other launchers", 760, 500)
        self.done, self.found = done, []
        lbl(self, "Import from other launchers", 16, "bold").pack(anchor="w", padx=28, pady=(24, 4))
        hint(self, "Spectra copies the instance, so your original is left untouched. Instances from launchers it "
                   "can't find here can be exported as a modpack file and imported with Import file.", 700).pack(
            anchor="w", padx=28)
        box, self.tree = tree_box(self, ("launcher", "name", "mc", "loader"),
                                  ("LAUNCHER", "INSTANCE", "MINECRAFT", "LOADER"), (140, 280, 100, 100), "name")
        box.pack(fill="both", expand=True, padx=28, pady=14)
        bar = tk.Frame(self, bg=C["panel"])
        bar.pack(fill="x", padx=28, pady=(0, 22))
        self.msg = lbl(bar, "Looking for installed launchers…", 9, color=C["muted"])
        self.msg.pack(side="left")
        self.btn = Btn(bar, "Import selected", self.go, "primary", h=40)
        self.btn.pack(side="right")
        Btn(bar, "Cancel", self.destroy, "secondary", h=40).pack(side="right", padx=8)
        app.bg(scan_other_launchers, self.filled, lambda e: self.msg.config(text=f"Scan failed: {e}"))

    def filled(self, found):
        if not self.winfo_exists():
            return
        self.found = found
        for i, f in enumerate(found):
            self.tree.insert("", "end", iid=str(i), values=(f["launcher"], f["name"], f["mc"], f["loader"]))
        self.msg.config(text=f"{len(found)} instance(s) found." if found else
                        "No Prism, PolyMC, MultiMC or CurseForge app instances were found on this computer.")

    def go(self):
        sel = [self.found[int(i)] for i in self.tree.selection()]
        if not sel:
            self.msg.config(text="Select one or more instances first.")
            return
        self.btn.set_enabled(False)
        self.msg.config(text="Copying… large instances can take a minute.")

        def work():
            return [import_launcher_instance(e, self.app.log) for e in sel]
        self.app.bg(work, self.finish, self.fail)

    def finish(self, insts):
        self.destroy()
        self.done(insts)

    def fail(self, e):
        if self.winfo_exists():
            self.btn.set_enabled(True)
            self.msg.config(text=f"Import failed: {e}")
        self.app.log(f"ERROR: {e}")


def fmt_count(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1_000:.1f}K".replace(".0K", "K")
    return str(n)


def wrap_lines(text, fnt, width, max_lines=2):
    """Greedy word wrap into at most max_lines lines, ending in an ellipsis when cut."""
    words, lines, cur = (text or "").split(), [], ""
    for i, wd in enumerate(words):
        t = (cur + " " + wd).strip()
        if text_width(t, fnt) <= width:
            cur = t
            continue
        lines.append(cur)
        cur = wd
        if len(lines) == max_lines:
            break
    else:
        if cur:
            lines.append(cur)
        return lines[:max_lines]
    last = lines[-1] if lines else ""
    return lines[:max_lines - 1] + [fit_text(last + "…", fnt, width)]


def picture_icon(master, data, size, radius):
    """A rounded square PhotoImage from raw PNG/GIF bytes, or None when Tk cannot read the format."""
    try:
        src = tk.PhotoImage(master=master, data=base64.b64encode(data))
        w, h = src.width(), src.height()
        s = min(w, h)
        x0, y0 = (w - s) // 2, (h - s) // 2
        sq = tk.PhotoImage(master=master, width=s, height=s)
        sq.tk.call(sq.name, "copy", src.name, "-from", x0, y0, x0 + s, y0 + s, "-to", 0, 0)
        k = max(1, s // size)
        if k > 1:
            sq = sq.subsample(k)
        d = s // k
        if d != size:
            q = 8
            sq = sq.zoom(max(1, min(q, round(q * size / d)))).subsample(q)
        out = tk.PhotoImage(master=master, width=size, height=size)
        out.tk.call(out.name, "copy", sq.name, "-from", 0, 0, min(sq.width(), size), min(sq.height(), size),
                    "-to", max(0, (size - sq.width()) // 2), max(0, (size - sq.height()) // 2))
        r = int(radius)
        for dy in range(r):
            for dx in range(r):
                if (r - dx - 0.5) ** 2 + (r - dy - 0.5) ** 2 > r * r:
                    for px, py in ((dx, dy), (size - 1 - dx, dy), (dx, size - 1 - dy), (size - 1 - dx, size - 1 - dy)):
                        out.transparency_set(px, py, True)
        return out
    except (tk.TclError, ValueError, OSError):
        return None


def fetch_images(app, urls, ready):
    """Download images on a background thread; ready((url, bytes_or_None)) runs on the UI thread for each."""
    urls = [u for u in dict.fromkeys(urls) if u]

    def run():
        for u in urls:
            try:
                data = http_get(u, 15)
                if len(data) > 4_000_000:
                    data = None
            except Exception:  # noqa: BLE001
                data = None
            app.q.put(("cb", ready, (u, data)))
    if urls:
        threading.Thread(target=run, daemon=True).start()


def plain_text(md, limit=3500):
    """Strip Markdown/HTML down to readable plain text."""
    t = re.sub(r"<!--.*?-->", "", md or "", flags=re.S)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"<br\s*/?>|</p>|</h\d>|</li>|</div>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"[`*_>#]+", "", t)
    t = html.unescape(t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t[:limit] + ("…" if len(t) > limit else "")


class CardGrid(tk.Canvas):
    """A scrolling canvas of cards laid out in sections. draw_card(grid, item, x, y, w, h, hov) draws one card and
    returns a list of (x1, y1, x2, y2, kind) hot spots; on_click(item, kind) handles clicks."""
    PAD, GAP = 32, 16

    def __init__(self, master, draw_card, on_click, cw=280, ch=160, on_menu=None, maxw=420):
        super().__init__(master, bg=C["bg"], highlightthickness=0, bd=0)
        self.draw_card, self.on_click, self.on_menu = draw_card, on_click, on_menu
        self.cw, self.ch, self.maxw = cw, ch, maxw
        self.sections, self.empty = [], "Nothing here yet."
        self.hit, self.hover, self._job = [], None, None
        self.smooth = SmoothScroll(self)
        self.sb = ttk.Scrollbar(self, orient="vertical", command=self.yview)
        self.configure(yscrollcommand=self._sb_set)
        self.bind("<Configure>", lambda _e: self.schedule())
        self.bind("<Motion>", lambda e: self._set_hover(self._at(e)))
        self.bind("<Leave>", lambda _e: self._set_hover(None), add="+")
        self.bind("<Button-1>", self._click)
        for seq in ("<Button-3>", "<Button-2>", "<Control-Button-1>"):
            self.bind(seq, self._menu)

    def _sb_set(self, lo, hi):
        self.sb.set(lo, hi)
        if float(lo) <= 0.0 and float(hi) >= 1.0:
            self.sb.place_forget()
        else:
            self.sb.place(relx=1.0, rely=0, relheight=1.0, anchor="ne", width=10)

    def set_sections(self, sections, empty=None, keep_scroll=False):
        self.sections = sections
        if empty is not None:
            self.empty = empty
        if not keep_scroll:
            self.yview_moveto(0)
        self.draw()

    def schedule(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(25, self.draw)

    def draw(self):
        self._job = None
        self.delete("all")
        self.hit = []
        w = max(self.winfo_width(), 420)
        total = sum(len(i) for _t, i in self.sections)
        if not total and not any(t for t, _i in self.sections):
            self.create_text(w / 2, 90, text=self.empty, fill=C["muted"], font=font(11), width=w - 120, justify="center")
            self.configure(scrollregion=(0, 0, w, self.winfo_height()))
            return
        cols = max(1, (w - 2 * self.PAD + self.GAP) // (self.cw + self.GAP))
        cardw = (w - 2 * self.PAD - (cols - 1) * self.GAP) // cols
        if cols > 1:
            cardw = min(cardw, self.maxw)
        y = 10
        for title, items in self.sections:
            if title:
                self.create_text(self.PAD, y + 16, text=title, anchor="w", fill=C["text"], font=font(13, "bold"))
                y += 42
            if not items:
                self.create_text(self.PAD, y + 8, text="Nothing to show.", anchor="w", fill=C["muted"], font=font(10))
                y += 40
                continue
            for n, item in enumerate(items):
                r, c = divmod(n, cols)
                x, yy = self.PAD + c * (cardw + self.GAP), y + r * (self.ch + self.GAP)
                hov = self.hover[0] if self.hover and self.hover[1] is item else None
                spots = self.draw_card(self, item, x, yy, cardw, self.ch, hov) or []
                for x1, y1, x2, y2, kind in spots:
                    self.hit.append((x1, y1, x2, y2, kind, item))
                self.hit.append((x, yy, x + cardw, yy + self.ch, "card", item))
            y += -(-len(items) // cols) * (self.ch + self.GAP) + 10
        self.configure(scrollregion=(0, 0, w, max(y + 20, self.winfo_height())))

    def _at(self, e):
        x, y = self.canvasx(e.x), self.canvasy(e.y)
        for x1, y1, x2, y2, kind, item in self.hit:
            if x1 <= x <= x2 and y1 <= y <= y2:
                return (kind, item)
        return None

    def _set_hover(self, h):
        old = self.hover
        if (h and h[0], h and id(h[1])) != (old and old[0], old and id(old[1])):
            self.hover = h
            self.config(cursor="hand2" if h else "")
            self.draw()

    def _click(self, e):
        h = self._at(e)
        if h:
            self.on_click(h[1], h[0])

    def _menu(self, e):
        h = self._at(e)
        if h and self.on_menu:
            self.on_menu(e, h[1])


# --------------------------------------------------------------------------
# Library: all instances as cover cards
# --------------------------------------------------------------------------
class LibraryPage(tk.Frame):
    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app = app
        self.view, self.sort = self.app.cfg.get("library_view", "grid"), self.app.cfg.get("library_sort", "recent")
        self.q = tk.StringVar()
        _, right, self.sub = app.header(self, "Library", "")
        Btn(right, "New instance", app.add_instance, "primary", h=42, icon="plus").pack()
        bar = tk.Frame(self, bg=C["bg"])
        bar.pack(fill="x", padx=32, pady=(0, 8))
        self.view_btn = Btn(bar, "List view", self.toggle_view, "secondary", w=104, h=36, size=9, bg=C["bg"])
        self.view_btn.pack(side="right")
        self.sort_btns = {}
        for key, text in (("recent", "Recent"), ("name", "Name"), ("played", "Most played")):
            b = Btn(bar, text, lambda k=key: self.set_sort(k), "primary" if key == self.sort else "secondary",
                    h=36, size=9, bg=C["bg"])
            b.pack(side="right", padx=(0, 6))
            self.sort_btns[key] = b
        e = entry(bar, self.q, bg=C["card2"])
        e.pack(side="left", fill="x", expand=True, padx=(0, 14))
        self.q.trace_add("write", lambda *_: self.reload())
        self.grid_view = CardGrid(self, self.draw_card, self.clicked, cw=250, ch=190, on_menu=self.menu)
        self.grid_view.pack(fill="both", expand=True)
        self.apply_view()

    def apply_view(self):
        g = self.grid_view
        if self.view == "list":
            g.cw, g.ch, g.maxw = 900, 76, 4000
            self.view_btn.configure_text("Grid view")
        else:
            g.cw, g.ch, g.maxw = 250, 190, 420
            self.view_btn.configure_text("List view")

    def toggle_view(self):
        self.view = "list" if self.view == "grid" else "grid"
        self.app.cfg["library_view"] = self.view
        self.app.save_cfg()
        self.apply_view()
        self.reload()

    def set_sort(self, key):
        self.sort = key
        self.app.cfg["library_sort"] = key
        self.app.save_cfg()
        for k, b in self.sort_btns.items():
            b.style = "primary" if k == key else "secondary"
            b.draw()
        self.reload()

    def reload(self):
        insts = list(self.app.instances)
        s = self.q.get().strip().lower()
        if s:
            insts = [i for i in insts if s in i["name"].lower() or s in i["version"] or s in loader_label(i).lower()]
        if self.sort == "name":
            insts.sort(key=lambda i: i["name"].lower())
        elif self.sort == "played":
            insts.sort(key=lambda i: -int(i.get("playtime_s", 0)))
        else:
            insts.sort(key=lambda i: (-int(i.get("last_played", 0)), i["name"].lower()))
        n = len(self.app.instances)
        self.sub.config(text=f"{n} modpack{'s' if n != 1 else ''} and instance{'s' if n != 1 else ''}")
        empty = "No matches." if s else "Your library is empty. Create an instance, or install a modpack from Discover."
        self.grid_view.set_sections([(None, insts)], empty=empty, keep_scroll=True)

    def draw_card(self, cv, inst, x, y, w, h, hov):
        iid = inst["id"]
        sel = iid == self.app.sel_id
        c1, c2 = inst_colors(iid, inst.get("hue"))
        custom = bool(inst.get("icon"))
        spots = []
        rrect(cv, x + 2, y + 5, x + w + 2, y + h + 5, 18, fill=C["shadow"], outline="")
        rrect(cv, x, y, x + w, y + h, 18, fill=C["card2"] if hov else C["card"],
              outline=C["accent"] if sel else (C["line2"] if hov else C["line"]), width=2 if sel else 1)
        spec(cv, x, y, x + w, y + h, 18, mix(C["card"], "#ffffff", 0.14), None, 0.75)
        meta = f"{inst['version']}  ·  {loader_label(inst)}  ·  {len(inst.get('mods', {}))} mods"
        played = f"Played {fmt_playtime(inst['playtime_s'])}" if inst.get("playtime_s") else "Not played yet"
        if self.view == "list":
            cv.create_image(x + 14, y + 12, anchor="nw", image=inst_icon(cv, inst, 52, 12))
            if not custom:
                cv.create_text(x + 40, y + 38, text=inst["version"].split("-")[0][:6], fill="#ffffff", font=font(8, "bold"))
            cv.create_text(x + 82, y + 28, text=fit_text(inst["name"], font(11, "bold"), w - 360), anchor="w",
                           fill=C["text"], font=font(11, "bold"))
            cv.create_text(x + 82, y + 50, text=fit_text(meta, font(9), w - 360), anchor="w", fill=C["muted"], font=font(9))
            cv.create_text(x + w - 120, y + h / 2, text=played, anchor="e", fill=C["muted"], font=font(9))
            px, py = x + w - 42, y + h / 2
            pc = C["dim"] if self.app.busy else (mix(C["accent"], "#ffffff", 0.2) if hov == "play" else C["accent"])
            cv.create_oval(px - 18, py - 18, px + 18, py + 18, fill=pc, outline="")
            draw_icon(cv, "play", px + 1, py, 18, C["ink"])
            spots.append((px - 18, py - 18, px + 18, py + 18, "play"))
            return spots
        bh = 104
        cv.create_image(x + 2, y + 2, anchor="nw", image=grad_image(cv, w - 4, bh, c1, c2, 16, corners="top", cache=True))
        if custom:
            cv.create_image(x + w / 2, y + bh / 2 + 2, image=inst_icon(cv, inst, 72, 16))
        else:
            cv.create_polygon(x + w - 150, y + bh + 1, x + w - 84, y + 14, x + w - 18, y + bh + 1,
                              fill=mix(c2, "#ffffff", 0.10), outline="")
            cv.create_text(x + 18, y + 26, text=inst["version"], anchor="w", fill="#ffffff", font=font(18, "bold"))
            tag = loader_label(inst).upper()
            fw = text_width(tag, font(7, "bold")) + 16
            rrect(cv, x + 18, y + 52, x + 18 + fw, y + 70, 8, fill=mix(c2, "#000000", 0.35), outline="")
            cv.create_text(x + 18 + fw / 2, y + 61, text=tag, fill="#e9fff3", font=font(7, "bold"))
        cv.create_text(x + 18, y + bh + 26, text=fit_text(inst["name"], font(12, "bold"), w - 36 - 44), anchor="w",
                       fill=C["text"], font=font(12, "bold"))
        cv.create_text(x + 18, y + bh + 50, text=fit_text(played, font(9), w - 36 - 44), anchor="w", fill=C["muted"], font=font(9))
        if hov or sel:
            px, py = x + w - 36, y + bh + 36
            pc = C["dim"] if self.app.busy else (mix(C["accent"], "#ffffff", 0.2) if hov == "play" else C["accent"])
            cv.create_oval(px - 18, py - 18, px + 18, py + 18, fill=pc, outline="")
            draw_icon(cv, "play", px + 1, py, 18, C["ink"])
            spots.insert(0, (px - 18, py - 18, px + 18, py + 18, "play"))
            mx, my = x + w - 24, y + 24
            cv.create_oval(mx - 14, my - 14, mx + 14, my + 14, fill=mix(c2, "#000000", 0.35 if hov != "menu" else 0.15), outline="")
            for dx in (-6, 0, 6):
                cv.create_oval(mx + dx - 1.8, my - 1.8, mx + dx + 1.8, my + 1.8, fill="#ffffff", outline="")
            spots.insert(0, (mx - 14, my - 14, mx + 14, my + 14, "menu"))
        return spots

    def clicked(self, inst, kind):
        iid = inst["id"]
        self.app.select(iid)
        if kind == "play":
            self.app.launch(iid)
        elif kind == "menu":
            e = type("E", (), {})()
            e.x_root, e.y_root = self.winfo_pointerx(), self.winfo_pointery()
            self.app.card_menu(e, iid)
        else:
            self.app.show_page("instances")

    def menu(self, e, inst):
        self.app.select(inst["id"])
        self.app.card_menu(e, inst["id"])


# --------------------------------------------------------------------------
# Discover: browse and install modpacks
# --------------------------------------------------------------------------
class ModpacksPage(tk.Frame):
    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app, self.loaded, self.source, self.installing = app, False, "modrinth", False
        self.icons, self.pending = {}, set()
        _, right, self.sub = app.header(self, "Discover", "Find a modpack on Modrinth or CurseForge and install it in one click.")
        Btn(right, "Import file…", self.import_file, "secondary", h=42).pack(side="right")
        Btn(right, "From other launchers…", self.import_launchers, "secondary", h=42).pack(side="right", padx=(0, 8))
        Btn(right, "Mod list code…", app.import_modlist, "secondary", h=42).pack(side="right", padx=(0, 8))
        Btn(right, "Search", app.open_search, "secondary", h=42).pack(side="right", padx=(0, 8))
        bar = tk.Frame(self, bg=C["bg"])
        bar.pack(fill="x", padx=32, pady=(0, 8))
        self.q = tk.StringVar()
        Btn(bar, "Search", self.search, "primary", h=38, bg=C["bg"]).pack(side="right", padx=(8, 0))
        self.src_btns = {}
        for key, name in (("modrinth", "Modrinth"), ("curseforge", "CurseForge")):
            b = Btn(bar, name, lambda k=key: self.set_source(k), "secondary" if key != "modrinth" else "primary",
                    h=38, size=9, bg=C["bg"])
            b.pack(side="left", padx=(0, 6))
            self.src_btns[key] = b
        e = entry(bar, self.q, bg=C["card2"])
        e.pack(side="left", fill="x", expand=True, padx=(8, 0))
        e.entry.bind("<Return>", lambda _e: self.search())
        self.msg = lbl(self, "", 9, color=C["muted"], bg=C["bg"], anchor="w")
        self.msg.pack(fill="x", padx=34, pady=(0, 2))
        self.grid_view = CardGrid(self, self.draw_card, self.clicked, cw=300, ch=172, maxw=400)
        self.grid_view.pack(fill="both", expand=True)

    def shown(self):
        if not self.loaded:
            self.loaded = True
            self.search()

    def set_source(self, key):
        self.source = key
        for k, b in self.src_btns.items():
            b.style = "primary" if k == key else "secondary"
            b.draw()
        self.search()

    # ---- searching
    def search(self):
        q = self.q.get().strip()
        self.tok = getattr(self, "tok", 0) + 1
        tok, src = self.tok, self.source
        self.msg.config(text="Searching…" if q else "Loading popular modpacks…")
        if src == "curseforge":
            if not CF_KEY:
                self.grid_view.set_sections([], empty="CurseForge needs an API key. Add yours in Settings; it is free.")
                self.msg.config(text="")
                return
            fn = lambda: [(("Results for “" + q + "”") if q else "Popular on CurseForge", cf_search("modpack", q, limit=40))]
        else:
            def mr(index, limit, query=q):
                data = get_json(f"{MODRINTH}/search?" + urllib.parse.urlencode(
                    {"query": query, "facets": json.dumps([["project_type:modpack"]]), "limit": limit, "index": index}))
                return [self.norm_mr(h) for h in data.get("hits", [])]
            if q:
                fn = lambda: [(f"Results for “{q}”", mr("relevance", 40))]
            else:
                fn = lambda: [("Popular modpacks", mr("downloads", 24)), ("Recently updated", mr("updated", 12))]

        def done(sections):
            if tok != self.tok:
                return
            self.msg.config(text="")
            self.grid_view.set_sections(sections, empty="No modpacks found.")
            self.load_icons([it for _t, items in sections for it in items])

        def fail(e):
            if tok == self.tok:
                self.msg.config(text=f"Search failed: {e}")
        self.app.bg(fn, done, fail)

    @staticmethod
    def norm_mr(h):
        vs = h.get("versions") or []
        return {"id": h["project_id"], "source": "modrinth", "title": h["title"], "author": h.get("author", ""),
                "description": h.get("description", ""), "downloads": h.get("downloads", 0),
                "follows": h.get("follows", 0), "mc": vs[-1] if vs else "", "icon": h.get("icon_url") or "",
                "cats": h.get("display_categories") or h.get("categories") or [], "slug": h.get("slug", h["project_id"]),
                "url": f"https://modrinth.com/modpack/{h.get('slug', h['project_id'])}", "blocked": False}

    def load_icons(self, items):
        for it in items:
            it.setdefault("source", self.source)
        urls = [it["icon"] for it in items if it.get("icon") and it["icon"] not in self.icons and it["icon"] not in self.pending]
        self.pending.update(urls)
        fetch_images(self.app, urls, self.icon_ready)

    def icon_ready(self, arg):
        url, data = arg
        self.pending.discard(url)
        self.icons[url] = picture_icon(self.grid_view, data, 64, 14) if data else None
        self.grid_view.schedule()

    # ---- cards
    def draw_card(self, cv, it, x, y, w, h, hov):
        rrect(cv, x + 2, y + 5, x + w + 2, y + h + 5, 18, fill=C["shadow"], outline="")
        rrect(cv, x, y, x + w, y + h, 18, fill=C["card2"] if hov else C["card"], outline=C["line2"] if hov else C["line"])
        spec(cv, x, y, x + w, y + h, 18, mix(C["card"], "#ffffff", 0.14), None, 0.75)
        img = self.icons.get(it.get("icon"))
        if img:
            cv.create_image(x + 16, y + 16, anchor="nw", image=img)
        else:
            c1, c2 = inst_colors(it["id"] + it["title"])
            cv.create_image(x + 16, y + 16, anchor="nw", image=grad_image(cv, 64, 64, c1, c2, 14))
            cv.create_text(x + 48, y + 48, text=(it["title"][:1] or "?").upper(), fill="#ffffff", font=font(20, "bold"))
        tx = x + 92
        cv.create_text(tx, y + 30, text=fit_text(it["title"], font(11, "bold"), w - 92 - 16), anchor="w",
                       fill=C["text"], font=font(11, "bold"))
        who = ("by " + it["author"]) if it.get("author") else it.get("source", "").title()
        cv.create_text(tx, y + 50, text=fit_text(who, font(9), w - 92 - 16), anchor="w", fill=C["muted"], font=font(9))
        cats = "  ·  ".join(c.title() for c in (it.get("cats") or [])[:2])
        cv.create_text(tx, y + 68, text=fit_text(cats, font(8), w - 92 - 16), anchor="w", fill=C["dim"], font=font(8))
        for n, line in enumerate(wrap_lines(it.get("description", ""), font(9), w - 32, 2)):
            cv.create_text(x + 16, y + 94 + n * 16, text=line, anchor="w", fill=C["muted"], font=font(9))
        by = y + h - 30
        stat = f"{fmt_count(it.get('downloads', 0))} downloads"
        if it.get("mc"):
            stat += f"  ·  {it['mc']}"
        cv.create_text(x + 16, by + 2, text=fit_text(stat, font(8, "bold"), w - 130), anchor="w", fill=C["dim"], font=font(8, "bold"))
        bw = 76
        bx1, by1 = x + w - 16 - bw, by - 12
        on = hov == "install"
        label = "Manual" if it.get("blocked") else "Install"
        rrect(cv, bx1, by1, bx1 + bw, by1 + 28, 12, fill=mix(C["accent"], "#ffffff", 0.18) if on else C["accent"], outline="")
        cv.create_text(bx1 + bw / 2, by1 + 14, text=label, fill=C["ink"], font=font(9, "bold"))
        return [(bx1, by1, bx1 + bw, by1 + 28, "install")]

    def clicked(self, it, kind):
        if kind == "install":
            self.install_id(it["id"], it.get("source", self.source))
        else:
            self.app.pages["detail"].open(it.get("source", self.source), it, self.icons.get(it.get("icon")))

    # ---- installing
    def finish(self, inst):
        self.installing = False
        self.app.q.put(("status", "Ready", 0))
        self.msg.config(text="")
        self.app.refresh_instances(select=inst["id"])
        self.app.show_page("instances")
        self.app.toast(f"Installed {inst['name']}")
        if inst.get("pending_manual"):
            ManualDialog(self.app, inst)

    def fail(self, e):
        self.installing = False
        self.app.q.put(("status", "Ready", 0))
        self.msg.config(text=f"Install failed: {e}")
        self.app.log(f"ERROR: {e}")
        self.app.toast("Install failed", "err")

    def install_id(self, pid, source):
        if self.installing:
            self.app.toast("An install is already running", "err")
            return
        self.installing = True
        self.msg.config(text="Installing… watch the bar at the bottom. Large packs can take a while.")
        self.app.toast("Installing modpack…")
        fn = install_cf_modpack if source == "curseforge" else install_modrinth_pack
        self.app.bg(lambda: fn(pid, self.app.log, self.app.progress), self.finish, self.fail)

    def import_file(self):
        p = filedialog.askopenfilename(parent=self.app.root, title="Import a modpack or instance",
                                       filetypes=[("Modpack or instance", "*.mrpack *.zip"), ("All files", "*.*")])
        if not p:
            return
        self.installing = True
        self.app.bg(lambda: import_any(p, self.app.log, self.app.progress), self.finish, self.fail)

    def import_launchers(self):
        ImportLaunchersDialog(self.app, self.imported)

    def imported(self, insts):
        self.app.refresh_instances(select=insts[-1]["id"])
        self.app.show_page("instances")
        self.app.toast(f"Imported {len(insts)} instance(s)")


# --------------------------------------------------------------------------
# Modpack detail page
# --------------------------------------------------------------------------
class PackDetailPage(tk.Frame):
    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app, self.tok, self.imgs, self.shot_box = app, 0, [], None
        self.sf = ScrollFrame(self)
        self.sf.pack(fill="both", expand=True)
        self.body = self.sf.body

    def card(self, title):
        box = tk.Frame(self.body, bg=C["line"], padx=1, pady=1)
        box.pack(fill="x", padx=32, pady=(0, 14))
        inner = tk.Frame(box, bg=C["card"], padx=22, pady=18)
        inner.pack(fill="x")
        lbl(inner, title, 12, "bold", bg=C["card"]).pack(anchor="w")
        return inner

    def open(self, source, it, icon):
        self.tok += 1
        tok = self.tok
        for ch in self.body.winfo_children():
            ch.destroy()
        self.imgs = [icon] if icon else []
        app = self.app
        top = tk.Frame(self.body, bg=C["bg"])
        top.pack(fill="x", padx=32, pady=(18, 10))
        Btn(top, "‹  Back to Discover", lambda: app.show_page("modpacks"), "secondary", h=34, size=9, bg=C["bg"]).pack(side="left")
        head = tk.Frame(self.body, bg=C["bg"])
        head.pack(fill="x", padx=32, pady=(4, 12))
        ic = tk.Canvas(head, width=100, height=100, bg=C["bg"], highlightthickness=0, bd=0)
        ic.pack(side="left", padx=(0, 20))
        big = None
        if it.get("icon"):
            pass
        if icon:
            ic.create_image(50, 50, image=icon)
            ic.create_rectangle(1, 1, 1, 1, outline="")
        else:
            c1, c2 = inst_colors(it["id"] + it["title"])
            ic.create_image(50, 50, image=grad_image(ic, 88, 88, c1, c2, 18))
            ic.create_text(50, 50, text=(it["title"][:1] or "?").upper(), fill="#ffffff", font=font(30, "bold"))
        info = tk.Frame(head, bg=C["bg"])
        info.pack(side="left", fill="x", expand=True)
        lbl(info, it["title"], 24, "bold", bg=C["bg"]).pack(anchor="w")
        who = ("by " + it["author"] + "   ·   ") if it.get("author") else ""
        lbl(info, f"{who}{source.title()}", 10, color=C["muted"], bg=C["bg"]).pack(anchor="w", pady=(2, 8))
        chips = tk.Frame(info, bg=C["bg"])
        chips.pack(anchor="w")
        bits = [f"{fmt_count(it.get('downloads', 0))} downloads"]
        if it.get("follows"):
            bits.append(f"{fmt_count(it['follows'])} followers")
        if it.get("mc"):
            bits.append(f"Minecraft {it['mc']}")
        bits += [c.title() for c in (it.get("cats") or [])[:3]]
        for b in bits:
            pill(chips, b, C["text"], C["card2"], C["line2"]).pack(side="left", padx=(0, 6))
        acts = tk.Frame(info, bg=C["bg"])
        acts.pack(anchor="w", pady=(14, 0))
        Btn(acts, "Install modpack", lambda: app.pages["modpacks"].install_id(it["id"], source), "primary", h=44, bg=C["bg"]).pack(side="left")
        if it.get("url"):
            Btn(acts, "View on website", lambda: webbrowser.open(it["url"]), "secondary", h=44, bg=C["bg"]).pack(side="left", padx=8)
        about = self.card("About")
        self.about = lbl(about, it.get("description", ""), 10, color=C["text"], bg=C["card"], wraplength=780, justify="left")
        self.about.pack(anchor="w", pady=(8, 0))
        shots = self.card("Gallery")
        self.shot_row = tk.Frame(shots, bg=C["card"])
        self.shot_row.pack(fill="x", pady=(10, 0))
        self.shot_note = lbl(self.shot_row, "Loading…", 10, color=C["muted"], bg=C["card"])
        self.shot_note.pack(anchor="w")
        vers = self.card("Recent versions")
        self.ver_box = tk.Frame(vers, bg=C["card"])
        self.ver_box.pack(fill="x", pady=(8, 0))
        lbl(self.ver_box, "Loading…", 10, color=C["muted"], bg=C["card"]).pack(anchor="w")
        lbl(self.body, "Not an official Minecraft product. Spectra installs modpacks as published by their authors.", 8,
            color=C["dim"], bg=C["bg"]).pack(anchor="w", padx=32, pady=(0, 20))
        app.show_page("detail")
        self.sf.cv.yview_moveto(0)

        if source == "curseforge":
            def work():
                d = cf_request(f"/mods/{it['id']}").get("data", {})
                try:
                    desc = cf_request(f"/mods/{it['id']}/description").get("data", "")
                except IOError:
                    desc = ""
                return {"text": plain_text(desc) or d.get("summary", ""),
                        "shots": [s.get("thumbnailUrl") or s.get("url") for s in d.get("screenshots", [])][:6],
                        "versions": [f"{f.get('displayName', f.get('fileName', ''))}   ·   "
                                     f"{', '.join(v for v in f.get('gameVersions', []) if v[:1].isdigit())[:60]}   ·   "
                                     f"{str(f.get('fileDate', ''))[:10]}" for f in d.get("latestFiles", [])[:8]],
                        "url": (d.get("links") or {}).get("websiteUrl", "")}
        else:
            def work():
                p = get_json(f"{MODRINTH}/project/{it['id']}")
                vs = get_json(f"{MODRINTH}/project/{it['id']}/version")
                return {"text": plain_text(p.get("body", "")) or p.get("description", ""),
                        "shots": [g.get("url") for g in p.get("gallery", [])][:6],
                        "versions": [f"{v.get('version_number', '')}   ·   {', '.join(v.get('game_versions', [])[-3:])}   ·   "
                                     f"{', '.join(v.get('loaders', []))}   ·   {str(v.get('date_published', ''))[:10]}"
                                     for v in vs[:8]]}

        def done(d):
            if tok != self.tok:
                return
            if d.get("text"):
                self.about.config(text=d["text"])
            for ch in self.ver_box.winfo_children():
                ch.destroy()
            if not d["versions"]:
                lbl(self.ver_box, "No version information.", 10, color=C["muted"], bg=C["card"]).pack(anchor="w")
            for v in d["versions"]:
                lbl(self.ver_box, v, 10, color=C["muted"], bg=C["card"], anchor="w").pack(anchor="w", pady=2)
            if not d["shots"]:
                self.shot_note.config(text="No screenshots.")
            else:
                self.shot_urls = list(d["shots"])
                self.shot_left = len(d["shots"])
                fetch_images(app, d["shots"], lambda a: self.shot_ready(tok, a))

        def fail(e):
            if tok == self.tok:
                self.shot_note.config(text="Could not load more details.")
                for ch in self.ver_box.winfo_children():
                    ch.destroy()
                lbl(self.ver_box, f"Could not load: {e}", 10, color=C["muted"], bg=C["card"]).pack(anchor="w")
        app.bg(work, done, fail)

    def shot_ready(self, tok, arg):
        if tok != self.tok:
            return
        url, data = arg
        self.shot_note.pack_forget()
        img = None
        if data:
            try:
                src = tk.PhotoImage(master=self, data=base64.b64encode(data))
                img = src.subsample(max(1, -(-src.width() // 230)))
            except tk.TclError:
                img = None
        if img:
            self.imgs.append(img)
            lb = tk.Label(self.shot_row, image=img, bd=0, bg=C["card"], cursor="hand2")
            lb.pack(side="left", padx=(0, 10))
            lb.bind("<Button-1>", lambda _e, u=url: webbrowser.open(u))
        elif not self.shot_row.winfo_children():
            self.shot_note.pack(anchor="w")
            self.shot_note.config(text="Screenshots are in a format this launcher cannot show. Open the website to see them.")


class ScrollFrame(tk.Frame):
    """A vertically scrolling container; put children in `.body`."""

    def __init__(self, master, bg=None):
        bg = bg or C["bg"]
        super().__init__(master, bg=bg)
        self.cv = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.sb = ttk.Scrollbar(self, orient="vertical", command=self.cv.yview)
        self.cv.configure(yscrollcommand=self._sb_set)
        self.cv.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.cv, bg=bg)
        self.win = self.cv.create_window(0, 0, anchor="nw", window=self.body)
        self.body.bind("<Configure>", lambda _e: self.cv.configure(scrollregion=(0, 0, self.body.winfo_reqwidth(),
                                                                                  self.body.winfo_reqheight())))
        self.cv.bind("<Configure>", lambda e: self.cv.itemconfigure(self.win, width=e.width))
        SmoothScroll(self.cv).attach()

    def _sb_set(self, lo, hi):
        self.sb.set(lo, hi)
        if float(lo) <= 0.0 and float(hi) >= 1.0:
            self.sb.pack_forget()
        elif not self.sb.winfo_ismapped():
            self.sb.pack(side="right", fill="y")


class NewServerDialog(Dialog):
    def __init__(self, app, on_done):
        super().__init__(app, "New server", 520, 560)
        self.on_done = on_done
        self.v_name, self.v_kind = tk.StringVar(), tk.StringVar(value="Vanilla")
        self.v_ver, self.v_ram, self.v_port = tk.StringVar(), tk.StringVar(value="2"), tk.StringVar(value="25565")
        self.v_eula = tk.BooleanVar(value=False)
        lbl(self, "Create a server", 15, "bold").pack(anchor="w", padx=24, pady=(22, 2))
        hint(self, "Spectra downloads the official server software and runs it on this computer.", 470).pack(anchor="w", padx=24)
        body = tk.Frame(self, bg=C["panel"])
        body.pack(fill="x", padx=24, pady=(14, 0))
        field_label(body, "Name").pack(anchor="w", pady=(0, 6))
        entry(body, self.v_name).pack(fill="x")
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(14, 0))
        a = tk.Frame(row, bg=C["panel"])
        a.pack(side="left", fill="x", expand=True, padx=(0, 8))
        field_label(a, "Type").pack(anchor="w", pady=(0, 6))
        self.kind = ttk.Combobox(a, textvariable=self.v_kind, state="readonly", font=font(10),
                                 values=[v for v in HOST_KINDS.values()])
        self.kind.pack(fill="x")
        self.kind.bind("<<ComboboxSelected>>", lambda _e: self.load_versions())
        b = tk.Frame(row, bg=C["panel"])
        b.pack(side="left", fill="x", expand=True)
        field_label(b, "Minecraft version").pack(anchor="w", pady=(0, 6))
        self.ver = ttk.Combobox(b, textvariable=self.v_ver, state="readonly", font=font(10))
        self.ver.pack(fill="x")
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(14, 0))
        a = tk.Frame(row, bg=C["panel"])
        a.pack(side="left", fill="x", expand=True, padx=(0, 8))
        field_label(a, "Memory (GB)").pack(anchor="w", pady=(0, 6))
        entry(a, self.v_ram, 6).pack(fill="x")
        b = tk.Frame(row, bg=C["panel"])
        b.pack(side="left", fill="x", expand=True)
        field_label(b, "Port").pack(anchor="w", pady=(0, 6))
        entry(b, self.v_port, 6).pack(fill="x")
        hint(body, "Vanilla is Mojang's own server. Fabric lets you add Fabric mods. Paper is faster and supports plugins.",
             470).pack(anchor="w", pady=(12, 0))
        eula = tk.Frame(body, bg=C["panel"])
        eula.pack(fill="x", pady=(14, 0))
        switch_row(eula, "I accept the Minecraft EULA", self.v_eula).pack(fill="x")
        link = lbl(body, "Read the EULA (aka.ms/MinecraftEULA)", 9, color=C["accent"], cursor="hand2")
        link.pack(anchor="w", pady=(4, 0))
        link.bind("<Button-1>", lambda _e: webbrowser.open("https://aka.ms/MinecraftEULA"))
        self.msg = lbl(self, "", 9, color=C["muted"], wraplength=470, justify="left")
        self.msg.pack(anchor="w", padx=24, pady=(12, 0))
        bar = tk.Frame(self, bg=C["panel"])
        bar.pack(side="bottom", fill="x", padx=24, pady=18)
        self.go = Btn(bar, "Create server", self.create, "primary", h=40)
        self.go.pack(side="right")
        Btn(bar, "Cancel", self.destroy, "secondary", h=40).pack(side="right", padx=(0, 8))
        self.load_versions()

    def kind_key(self):
        return next((k for k, v in HOST_KINDS.items() if v == self.v_kind.get()), "vanilla")

    def load_versions(self):
        self.ver.configure(values=[])
        self.v_ver.set("")
        self.msg.config(text="Loading versions…")
        kind = self.kind_key()
        self.app.bg(lambda: host_versions(kind), self.got_versions,
                    lambda e: self.winfo_exists() and self.msg.config(text=f"Couldn't load versions: {e}"))

    def got_versions(self, vs):
        if not self.winfo_exists():
            return
        self.ver.configure(values=vs)
        if vs:
            self.v_ver.set(vs[0])
        self.msg.config(text="")

    def create(self):
        try:
            ram, port = int(self.v_ram.get()), int(self.v_port.get())
        except ValueError:
            self.msg.config(text="Memory and port must be numbers.")
            return
        if not self.v_ver.get():
            self.msg.config(text="Pick a version first.")
            return
        if not self.v_eula.get():
            self.msg.config(text="You need to accept the Minecraft EULA to run a server.")
            return
        args = (self.v_name.get(), self.kind_key(), self.v_ver.get(), ram, port, True)
        self.msg.config(text="Downloading the server…")
        self.go.state_disabled = True
        self.app.bg(lambda: host_create(*args, log=self.app.log),
                    lambda s: (self.on_done(s["id"]), self.destroy()),
                    lambda e: self.winfo_exists() and self.msg.config(text=str(e)))


class HostSettingsDialog(Dialog):
    FIELDS = (("motd", "Message of the day", "text"), ("max-players", "Max players", "text"),
              ("difficulty", "Difficulty", ("peaceful", "easy", "normal", "hard")),
              ("gamemode", "Default game mode", ("survival", "creative", "adventure", "spectator")),
              ("view-distance", "View distance", "text"), ("level-seed", "World seed (new worlds only)", "text"))
    SWITCHES = (("online-mode", "Require real Minecraft accounts", True), ("pvp", "Players can fight each other", True),
                ("white-list", "Only whitelisted players can join", False), ("allow-flight", "Allow flying (needed by some mods)", False),
                ("enable-command-block", "Command blocks", False))

    def __init__(self, app, srv, on_saved):
        super().__init__(app, "Server settings", 520, 700)
        self.srv, self.on_saved = srv, on_saved
        pr = srv.get("props", {})
        self.vars = {}
        lbl(self, srv["name"], 15, "bold").pack(anchor="w", padx=24, pady=(20, 8))
        sf = ScrollFrame(self)
        sf.pack(fill="both", expand=True, padx=(24, 12))
        body = tk.Frame(sf.body, bg=C["panel"])
        body.pack(fill="x", padx=(0, 12))
        self.v_name, self.v_ram = tk.StringVar(value=srv["name"]), tk.StringVar(value=str(srv["ram_gb"]))
        self.vars["server-port"] = tk.StringVar(value=pr.get("server-port", str(srv["port"])))
        for text, var in (("Name", self.v_name), ("Memory (GB)", self.v_ram), ("Port", self.vars["server-port"])):
            field_label(body, text).pack(anchor="w", pady=(10, 6))
            entry(body, var).pack(fill="x")
        for key, text, kind in self.FIELDS:
            v = tk.StringVar(value=pr.get(key, ""))
            self.vars[key] = v
            field_label(body, text).pack(anchor="w", pady=(10, 6))
            if kind == "text":
                entry(body, v).pack(fill="x")
            else:
                if not v.get():
                    v.set("easy" if key == "difficulty" else "survival")
                ttk.Combobox(body, textvariable=v, values=kind, state="readonly", font=font(10)).pack(fill="x")
        for key, text, default in self.SWITCHES:
            v = tk.BooleanVar(value=(pr.get(key, "true" if default else "false") == "true"))
            self.vars[key] = v
            switch_row(body, text, v).pack(fill="x", pady=(10, 0))
        self.msg = lbl(self, "", 9, color=C["muted"], wraplength=470, justify="left")
        self.msg.pack(anchor="w", padx=24, pady=(8, 0))
        bar = tk.Frame(self, bg=C["panel"])
        bar.pack(fill="x", padx=24, pady=16)
        Btn(bar, "Save", self.save, "primary", h=40).pack(side="right")
        Btn(bar, "Cancel", self.destroy, "secondary", h=40).pack(side="right", padx=(0, 8))

    def save(self):
        props = {}
        for k, v in self.vars.items():
            val = v.get()
            if isinstance(val, bool):
                val = "true" if val else "false"
            if str(val).strip() != "" or k in ("motd", "level-seed"):
                props[k] = str(val).strip()
        try:
            host_update(self.srv["id"], self.v_name.get(), int(self.v_ram.get()))
            host_set_props(self.srv["id"], props)
        except (IOError, ValueError) as e:
            self.msg.config(text=str(e) if isinstance(e, IOError) else "Memory must be a number.")
            return
        self.on_saved()
        self.destroy()


class HostPage(tk.Frame):
    """Run your own Minecraft servers: download the server software, start and stop it, watch the console."""

    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app, self.servers, self.sel, self.offset, self.busy, self.active = app, [], None, 0, False, False
        _, right, _ = app.header(self, "Servers", "Host your own Minecraft server. Spectra downloads the official server for you.")
        Btn(right, "New server", self.new_server, "primary", h=42, icon="plus").pack(side="right")
        main = tk.Frame(self, bg=C["bg"])
        main.pack(fill="both", expand=True, padx=32, pady=(4, 24))
        main.grid_columnconfigure(1, weight=1)
        main.grid_rowconfigure(0, weight=1)
        left = tk.Frame(main, bg=C["line"], padx=1, pady=1)
        left.grid(row=0, column=0, sticky="ns", padx=(0, 16))
        self.lb = tk.Listbox(left, width=26, bg=C["card"], fg=C["text"], selectbackground=C["sel"], selectforeground=C["text"],
                             relief="flat", highlightthickness=0, bd=0, font=font(11), activestyle="none")
        self.lb.pack(fill="y", expand=True, ipady=4)
        self.lb.bind("<<ListboxSelect>>", lambda _e: self.pick())
        rt = tk.Frame(main, bg=C["bg"])
        rt.grid(row=0, column=1, sticky="nsew")
        self.title = lbl(rt, "No servers yet", 16, "bold", bg=C["bg"])
        self.title.pack(anchor="w")
        self.status = lbl(rt, "Create one to get started.", 10, color=C["muted"], bg=C["bg"], justify="left", wraplength=640)
        self.status.pack(anchor="w", pady=(2, 10))
        bar = tk.Frame(rt, bg=C["bg"])
        bar.pack(anchor="w")
        self.b_start = Btn(bar, "Start", self.start, "primary", h=38, bg=C["bg"])
        self.b_start.pack(side="left")
        self.b_stop = Btn(bar, "Stop", self.stop, "secondary", h=38, bg=C["bg"])
        self.b_stop.pack(side="left", padx=8)
        Btn(bar, "Settings", self.settings, "secondary", h=38, bg=C["bg"]).pack(side="left")
        Btn(bar, "Open folder", self.open_folder, "secondary", h=38, bg=C["bg"]).pack(side="left", padx=8)
        Btn(bar, "Delete", self.delete, "danger", h=38, bg=C["bg"]).pack(side="left")
        lbl(rt, "Commands run on the server, like “op yourname” or “say hello”. Don't type a leading slash.", 9,
            color=C["muted"], bg=C["bg"]).pack(side="bottom", anchor="w", pady=(6, 0))
        cmd = tk.Frame(rt, bg=C["bg"])
        cmd.pack(side="bottom", fill="x", pady=(8, 0))
        self.v_cmd = tk.StringVar()
        e = entry(cmd, self.v_cmd, bg=C["card2"])
        e.pack(side="left", fill="x", expand=True)
        e.entry.bind("<Return>", lambda _e: self.send())
        Btn(cmd, "Send", self.send, "secondary", h=38, bg=C["bg"]).pack(side="left", padx=(8, 0))
        box = tk.Frame(rt, bg=C["line"], padx=1, pady=1)
        box.pack(fill="both", expand=True, pady=(12, 0))
        inner = tk.Frame(box, bg=C["log_bg"])
        inner.pack(fill="both", expand=True)
        self.out = tk.Text(inner, bg=C["log_bg"], fg=C["log_fg"], relief="flat", bd=0, highlightthickness=0, wrap="word",
                           font=font(9, mono=True), padx=14, pady=10, state="disabled", spacing1=2)
        sb = ttk.Scrollbar(inner, command=self.out.yview)
        self.out.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.out.pack(side="left", fill="both", expand=True)

    # ---- lifecycle
    def shown(self):
        self.active = True
        self.refresh()
        self.after(1500, self.tick)

    def hidden(self):
        self.active = False

    def tick(self):
        if not self.winfo_exists() or not self.active or self.app.page != "hosting":
            self.active = False
            return
        self.refresh()
        self.after(1500, self.tick)

    def refresh(self, select=None):
        if self.busy:
            return
        self.busy = True
        if select:
            self.sel, self.offset = select, 0
        sel, off = self.sel, self.offset

        def work():
            lst = host_list()
            lines, new = [], off
            if sel and any(x["id"] == sel for x in lst):
                lines, new = host_console(sel, off)
            return lst, lines, new, sel

        self.app.bg(work, self.refreshed, lambda _e: setattr(self, "busy", False))

    def refreshed(self, res):
        self.busy = False
        if not self.winfo_exists():
            return
        lst, lines, new, sel = res
        self.servers = lst
        ids = [x["id"] for x in lst]
        if self.sel not in ids:
            self.sel, self.offset = (ids[0] if ids else None), 0
        cur = self.lb.curselection()
        self.lb.delete(0, "end")
        for x in lst:
            self.lb.insert("end", ("●  " if x["running"] else "○  ") + x["name"])
        if self.sel in ids:
            self.lb.selection_set(ids.index(self.sel))
        self.show_server()
        if sel == self.sel and lines:
            self.offset = new
            self.out.config(state="normal")
            for ln in lines:
                self.out.insert("end", ln + "\n")
            self.out.see("end")
            self.out.config(state="disabled")

    def current(self):
        return next((x for x in self.servers if x["id"] == self.sel), None)

    def show_server(self):
        x = self.current()
        if not x:
            self.title.config(text="No servers yet")
            self.status.config(text="Create one to get started.")
            return
        self.title.config(text=x["name"])
        addr = f"{x['lan_ip']}:{x['port']}" if x["lan_ip"] else f"port {x['port']}"
        if x["running"]:
            if x.get("starting"):
                st = "Starting up…"
            else:
                st = f"Online  ·  {x['players']}/{x['max_players']} players"
            st += f"\nPlayers on your network join with {addr}. On this computer use localhost:{x['port']}."
        else:
            st = f"Stopped  ·  {x['jar']}\nWhen running, players on your network join with {addr}."
            if not x["eula"]:
                st += "\nThe Minecraft EULA hasn't been accepted for this server."
            elif x.get("last_exit") not in (None, 0):
                st += f"\nThe last run ended with code {x['last_exit']}. Check the console below."
        self.status.config(text=st)

    def pick(self):
        sel = self.lb.curselection()
        if sel and sel[0] < len(self.servers):
            self.sel, self.offset = self.servers[sel[0]]["id"], 0
            self.out.config(state="normal")
            self.out.delete("1.0", "end")
            self.out.config(state="disabled")
            self.show_server()
            self.refresh()

    # ---- actions
    def new_server(self):
        NewServerDialog(self.app, lambda sid: self.refresh(select=sid))

    def run(self, fn, ok=None):
        self.app.bg(fn, lambda _r: (ok() if ok else None, self.refresh()),
                    lambda e: messagebox.showerror("Server", str(e), parent=self.app.root))

    def start(self):
        x = self.current()
        if x:
            self.status.config(text="Starting… (the first start downloads Java if it's needed)")
            self.offset = 0
            self.out.config(state="normal")
            self.out.delete("1.0", "end")
            self.out.config(state="disabled")
            self.run(lambda: host_start(x["id"], self.app.log))

    def stop(self):
        x = self.current()
        if x and x["running"]:
            self.run(lambda: host_stop(x["id"]))

    def send(self):
        x, text = self.current(), self.v_cmd.get().strip().lstrip("/")
        if x and text:
            self.v_cmd.set("")
            self.run(lambda: host_command(x["id"], text))

    def settings(self):
        x = self.current()
        if x:
            HostSettingsDialog(self.app, x, self.refresh)

    def open_folder(self):
        x = self.current()
        if x:
            open_path(HOSTED / x["id"])

    def delete(self):
        x = self.current()
        if x and messagebox.askyesno("Delete server", f"Delete “{x['name']}” and its world?\n\nThis can't be undone.",
                                     parent=self.app.root):
            self.run(lambda: host_delete(x["id"]))


# ---- a hidden arcade game (Konami code from the main window) ----------------------------------------------------------
KONAMI = ("Up", "Up", "Down", "Down", "Left", "Right", "Left", "Right", "b", "a")


class GhostCatch:
    """Catch gems, dodge red glitch blocks. Pure game logic (no UI), so it can be tested without a window.
    Coordinates are 0..1 across and down the play field."""
    PLAYER_Y, PLAYER_SPEED, PLAYER_HALF, HIT_BAND = 0.9, 0.95, 0.07, (0.84, 0.97)

    def __init__(self, rng=None):
        import random
        self.rng = rng or random.Random()
        self.reset()

    def reset(self):
        self.x, self.score, self.lives, self.time = 0.5, 0, 3, 0.0
        self.items, self.spawn_in, self.over, self.flash = [], 0.6, False, 0.0
        self.left = self.right = False

    def speed(self):
        return min(0.95, 0.34 + 0.015 * self.score)

    def interval(self):
        return max(0.26, 0.75 - 0.012 * self.score)

    def update(self, dt):
        if self.over:
            return
        dt = min(dt, 0.05)
        self.time += dt
        self.flash = max(0.0, self.flash - dt)
        self.x += (int(self.right) - int(self.left)) * self.PLAYER_SPEED * dt
        self.x = min(1 - self.PLAYER_HALF, max(self.PLAYER_HALF, self.x))
        self.spawn_in -= dt
        if self.spawn_in <= 0:
            self.spawn_in = self.interval()
            bad = self.rng.random() < min(0.45, 0.25 + 0.006 * self.score)
            self.items.append({"x": self.rng.uniform(0.06, 0.94), "y": -0.03, "bad": bad})
        keep = []
        for it in self.items:
            it["y"] += self.speed() * dt
            lo, hi = self.HIT_BAND
            if lo <= it["y"] <= hi and abs(it["x"] - self.x) < self.PLAYER_HALF + 0.03:
                if it["bad"]:
                    self.lives -= 1
                    self.flash = 0.35
                    if self.lives <= 0:
                        self.over = True
                else:
                    self.score += 1
                continue
            if it["y"] < 1.05:
                keep.append(it)
        self.items = keep


class SecretGameDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, "Ghost Catch", 440, 620)
        self.game = GhostCatch()
        self.best = int(app.cfg.get("secret_best", 0))
        self.canvas = tk.Canvas(self, bg=C["sunk"], highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        for key, val in (("Left", "left"), ("a", "left"), ("Right", "right"), ("d", "right")):
            self.bind(f"<KeyPress-{key}>", lambda _e, v=val: setattr(self.game, v, True))
            self.bind(f"<KeyRelease-{key}>", lambda _e, v=val: setattr(self.game, v, False))
        self.bind("<space>", lambda _e: self.game.over and self.new_round())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.last = time.time()
        self.after(100, self.tick)

    def new_round(self):
        self.game.reset()
        self.last = time.time()

    def tick(self):
        if not self.winfo_exists():
            return
        now = time.time()
        g = self.game
        was_over = g.over
        g.update(now - self.last)
        self.last = now
        if g.over and not was_over and g.score > self.best:
            self.best = g.score
            self.app.cfg["secret_best"] = self.best
            self.app.save_cfg()
        self.draw()
        self.after(16, self.tick)

    def draw(self):
        cv, g = self.canvas, self.game
        W, H = max(cv.winfo_width(), 50), max(cv.winfo_height(), 50)
        cv.delete("all")
        cv.configure(bg=C["sunk"] if g.flash <= 0 else "#3a1020")
        for i in range(40):                                  # slow drifting stars
            sx = (i * 97 % 100) / 100 * W
            sy = ((i * 53 % 100) / 100 * H + g.time * (6 + i % 5) * 4) % H
            cv.create_rectangle(sx, sy, sx + 2, sy + 2, fill=C["line2"], width=0)
        for it in g.items:
            x, y = it["x"] * W, it["y"] * H
            if it["bad"]:
                cv.create_rectangle(x - 13, y - 13, x + 13, y + 13, fill=C["danger"], outline="#7a1f2b", width=2)
                cv.create_line(x - 7, y - 7, x + 7, y + 7, fill="#7a1f2b", width=2)
                cv.create_line(x - 7, y + 7, x + 7, y - 7, fill="#7a1f2b", width=2)
            else:
                cv.create_polygon(x, y - 14, x + 11, y, x, y + 14, x - 11, y, fill=C["accent2"], outline=C["accent"], width=2)
        px, py = g.x * W, g.PLAYER_Y * H
        cv.create_oval(px - 22, py - 24, px + 22, py + 12, fill="#f3f0fb", outline="")        # ghost body
        cv.create_polygon(px - 22, py - 4, px + 22, py - 4, px + 22, py + 22, px + 11, py + 12, px, py + 22,
                          px - 11, py + 12, px - 22, py + 22, fill="#f3f0fb", outline="")
        cv.create_oval(px - 11, py - 12, px - 3, py - 2, fill="#101018", outline="")
        cv.create_oval(px + 3, py - 12, px + 11, py - 2, fill="#101018", outline="")
        cv.create_text(16, 14, anchor="nw", text=f"GEMS {g.score}", fill=C["text"], font=font(14, "bold"))
        cv.create_text(W - 16, 14, anchor="ne", text=f"BEST {self.best}", fill=C["muted"], font=font(11))
        cv.create_text(W - 16, 38, anchor="ne", text="♥ " * g.lives, fill=C["danger"], font=font(13))
        if g.time < 4 and not g.over:
            cv.create_text(W / 2, H * 0.45, text="← → or A D to move\nCatch gems, dodge red blocks",
                           fill=C["muted"], font=font(11), justify="center")
        if g.over:
            cv.create_text(W / 2, H * 0.4, text="GAME OVER", fill=C["text"], font=font(26, "bold"))
            cv.create_text(W / 2, H * 0.4 + 40, text=f"{g.score} gems" + ("  •  new best!" if g.score >= self.best and g.score else ""),
                           fill=C["accent"], font=font(13))
            cv.create_text(W / 2, H * 0.4 + 76, text="Space to play again  •  Esc to close", fill=C["muted"], font=font(10))


class SettingsPage(tk.Frame):
    def __init__(self, master, app):
        super().__init__(master, bg=C["bg"])
        self.app = app
        app.header(self, "Settings", "Look and feel, CurseForge, and where your data lives.")
        sf = ScrollFrame(self)
        sf.pack(fill="both", expand=True, padx=(32, 20))
        body = tk.Frame(sf.body, bg=C["bg"])
        body.pack(fill="x", padx=(0, 12), pady=(6, 20))
        card = Card(body, height=136)
        card.pack(fill="x", pady=(0, 14))
        b = card.body
        b.grid_columnconfigure(0, weight=1, uniform="a")
        b.grid_columnconfigure(1, weight=1, uniform="a")
        left = tk.Frame(b, bg=C["card"])
        left.grid(row=0, column=0, sticky="nw")
        field_label(left, "Theme").pack(anchor="w", pady=(2, 8))
        row = tk.Frame(left, bg=C["card"])
        row.pack(anchor="w")
        cur = app.cfg.get("theme", "dark")
        for key, name in (("dark", "Dark"), ("light", "Light")):
            Btn(row, name, lambda k=key: app.set_appearance(theme=k), "primary" if cur == key else "secondary",
                h=38, w=96, bg=C["card"]).pack(side="left", padx=(0, 8))
        right = tk.Frame(b, bg=C["card"])
        right.grid(row=0, column=1, sticky="nw")
        field_label(right, "Accent colour").pack(anchor="w", pady=(2, 8))
        ar = tk.Frame(right, bg=C["card"])
        ar.pack(anchor="w")
        cur_a = app.cfg.get("accent", "green")
        for key, (a1, a2) in ACCENTS.items():
            cv = tk.Canvas(ar, width=44, height=44, bg=C["card"], highlightthickness=0, bd=0, cursor="hand2")
            cv.pack(side="left", padx=(0, 10))
            cv.create_oval(4, 4, 40, 40, fill=a1, outline=C["text"] if key == cur_a else C["card"], width=3)
            cv.create_arc(4, 4, 40, 40, start=210, extent=180, fill=a2, outline="")
            cv.bind("<Button-1>", lambda _e, k=key: app.set_appearance(accent=k))

        cf = Card(body, height=214)
        cf.pack(fill="x", pady=(0, 14))
        c = cf.body
        field_label(c, "CurseForge API key").pack(anchor="w", pady=(2, 6))
        self.v_key = tk.StringVar(value=app.cfg.get("curseforge_key", ""))
        kr = tk.Frame(c, bg=C["card"])
        kr.pack(fill="x")
        Btn(kr, "Save", self.save_key, "primary", h=38, bg=C["card"]).pack(side="right", padx=(8, 0))
        self.key_entry = entry(kr, self.v_key, bg=C["card2"])
        self.key_entry.entry.configure(show="•")
        self.key_entry.pack(side="left", fill="x", expand=True)
        hint(c, "CurseForge only lets apps use its mods and modpacks with a key. Keys are free: sign in at "
                "console.curseforge.com, create an API key, and paste it here. It's stored only on this computer "
                "and sent only to CurseForge.", 580).pack(anchor="w", pady=(8, 0))
        Btn(c, "Get a free key", lambda: webbrowser.open("https://console.curseforge.com/"), "secondary", h=34,
            bg=C["card"]).pack(anchor="w", pady=(10, 0))

        st = Card(body, height=240)
        st.pack(fill="x", pady=(0, 14))
        self.v_splash = tk.BooleanVar(value=app.cfg.get("splash", True))
        switch_row(st.body, "Play the intro animation when Spectra opens", self.v_splash,
                   "Click or press any key to skip it.").pack(fill="x")
        self.v_outro = tk.BooleanVar(value=app.cfg.get("outro", True))
        switch_row(st.body, "Play an outro animation when Spectra closes", self.v_outro,
                   "Click or press any key to skip it, or close the window again.").pack(fill="x", pady=(14, 0))
        if GLASS.lib:
            self.v_glass = tk.BooleanVar(value=app.cfg.get("liquid_glass", True))
            switch_row(st.body, "Liquid glass", self.v_glass,
                       "Blurs and bends the sunset behind the menu and the buttons. Turn it off for a flat look."
                       ).pack(fill="x", pady=(14, 0))
            self.v_glass.trace_add("write", lambda *_: app.set_liquid_glass(bool(self.v_glass.get())))
        self.v_outro.trace_add("write", lambda *_: (app.cfg.__setitem__("outro", bool(self.v_outro.get())), app.save_cfg()))
        self.v_splash.trace_add("write", lambda *_: (app.cfg.__setitem__("splash", bool(self.v_splash.get())), app.save_cfg()))

        ex = Card(body, height=270)
        ex.pack(fill="x", pady=(0, 14))
        self.v_backup = tk.BooleanVar(value=app.cfg.get("auto_backup", True))
        switch_row(ex.body, "Back up worlds automatically before playing", self.v_backup,
                   "Keeps the newest few backups per instance, so a bad crash never costs a world.").pack(fill="x")
        self.v_backup.trace_add("write", lambda *_: (app.cfg.__setitem__("auto_backup", bool(self.v_backup.get())), app.save_cfg()))
        self.v_presence = tk.BooleanVar(value=app.cfg.get("presence", False))
        switch_row(ex.body, "Show what I'm playing on Discord", self.v_presence,
                   "Needs the Discord desktop app open. Only the instance name and Minecraft version are shown."
                   ).pack(fill="x", pady=(14, 0))
        self.v_presence.trace_add("write", lambda *_: (app.cfg.__setitem__("presence", bool(self.v_presence.get())), app.save_cfg()))
        field_label(ex.body, "Discord application ID").pack(anchor="w", pady=(14, 6))
        self.v_did = tk.StringVar(value=app.cfg.get("discord_client_id", ""))
        dr = tk.Frame(ex.body, bg=C["card"])
        dr.pack(fill="x")
        Btn(dr, "Save", self.save_did, "primary", h=38, bg=C["card"]).pack(side="right", padx=(8, 0))
        entry(dr, self.v_did, bg=C["card2"]).pack(side="left", fill="x", expand=True)

        lg = Card(body, height=120)
        lg.pack(fill="x", pady=(0, 14))
        self.v_large = tk.BooleanVar(value=float(app.cfg.get("ui_scale") or (1.3 if is_steam_deck() else 1.0)) > 1.0)
        switch_row(lg.body, "Large interface (Steam Deck, TVs, small text)", self.v_large,
                   "Bigger text and buttons. Restart Spectra to apply. Up/Down choose an instance and Enter plays it."
                   ).pack(fill="x")
        self.v_large.trace_add("write", lambda *_: (app.cfg.__setitem__("ui_scale", 1.3 if self.v_large.get() else 1.0),
                                                    app.save_cfg(), app.toast("Restart Spectra to apply the new size")))
        up = Card(body, height=190)
        up.pack(fill="x", pady=(0, 14))
        field_label(up.body, "Updates").pack(anchor="w", pady=(2, 6))
        lbl(up.body, f"Spectra {APP_VERSION}", 10, bg=C["card"]).pack(anchor="w")
        self.upd_lbl = lbl(up.body, "", 9, color=C["muted"], bg=C["card"])
        self.upd_lbl.pack(anchor="w", pady=(4, 0))
        ur = tk.Frame(up.body, bg=C["card"])
        ur.pack(anchor="w", pady=(10, 0))
        Btn(ur, "Check now", self.check_now, "secondary", h=34, bg=C["card"]).pack(side="left")
        self.v_upcheck = tk.BooleanVar(value=app.cfg.get("update_check", True))
        Btn(ur, "Open download page", lambda: webbrowser.open(DESKTOP_RELEASES_PAGE), "secondary", h=34,
            bg=C["card"]).pack(side="left", padx=8)
        switch_row(up.body, "Check for updates when Spectra opens", self.v_upcheck).pack(fill="x", pady=(10, 0))
        self.v_upcheck.trace_add("write", lambda *_: (app.cfg.__setitem__("update_check", bool(self.v_upcheck.get())), app.save_cfg()))
        self.show_update()

        card2 = Card(body, height=130)
        card2.pack(fill="x")
        b2 = card2.body
        field_label(b2, "Data folder").pack(anchor="w", pady=(2, 6))
        lbl(b2, str(ROOT), 10, color=C["muted"], bg=C["card"]).pack(anchor="w")
        Btn(b2, "Open folder", lambda: open_path(ROOT), "secondary", h=34, bg=C["card"]).pack(anchor="w", pady=(10, 0))

    def show_update(self, checked=False):
        info = getattr(self.app, "update_info", {}) or {}
        if info.get("available"):
            self.upd_lbl.config(text=f"Version {info['version']} is available.", fg=C["accent"])
        elif checked:
            self.upd_lbl.config(text="You're on the newest version.", fg=C["muted"])
        else:
            self.upd_lbl.config(text="", fg=C["muted"])

    def check_now(self):
        self.upd_lbl.config(text="Checking…", fg=C["muted"])
        self.app.check_for_update(quiet=False)

    def save_did(self):
        did = self.v_did.get().strip()
        if did and not did.isdigit():
            self.app.toast("The Discord application ID is a number", "err")
            return
        if did:
            self.app.cfg["discord_client_id"] = did
        else:
            self.app.cfg.pop("discord_client_id", None)
        self.app.save_cfg()
        self.app.toast("Discord ID saved" if did else "Discord ID removed")

    def save_key(self):
        key = self.v_key.get().strip()
        if key:
            self.app.cfg["curseforge_key"] = key
        else:
            self.app.cfg.pop("curseforge_key", None)
        self.app.save_cfg()
        set_cf_key(key or os.environ.get("SPECTRA_CURSEFORGE_KEY", ""))
        self.app.toast("CurseForge key saved" if key else "CurseForge key removed")


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------
WINDOW_TITLE = APP_NAME


KICKERS = {"Instances": "LIBRARY", "Accounts": "ACCOUNT", "Modpacks": "DISCOVER", "Skins": "WARDROBE",
           "Cursor": "APPEARANCE", "Console": "LOGS", "Settings": "PREFERENCES", "About": "ABOUT"}


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_json(CONFIG, {})
        if self.cfg.get("curseforge_key"):
            set_cf_key(self.cfg["curseforge_key"])
        apply_theme(self.cfg.get("theme", "dark"), self.cfg.get("accent", "green"))
        GLASS.enabled = bool(self.cfg.get("liquid_glass", True))
        GLASS.load()
        root.report_callback_exception = self.tk_error
        root.title(WINDOW_TITLE)
        root.configure(bg=C["bg"])
        w, h = 1260, 780
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = min(w, sw - 80), min(h, sh - 120)
        root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        root.minsize(int(1120 * UI_SCALE), int(680 * UI_SCALE))
        setup_style(root)
        self.q = queue.Queue()
        # Only Microsoft accounts are supported; ignore anything else left in an old file.
        self.accounts = [a for a in load_json(ACCOUNTS, {}).get("accounts", []) if a.get("type") == "msa"]
        self.game_versions, self.instances = [], []
        self.loader_versions = {}
        self.busy, self.phase = False, None
        self.sel_id = self.cfg.get("last_instance")
        self.page = "instances"
        self.cursor_tk = ""
        self.outro = self.splash = None
        self.build()
        self.log(f"{APP_NAME} {APP_VERSION}")
        self.log("Not an official Minecraft product; not affiliated with Mojang or Microsoft.")
        self.log(f"Data folder: {ROOT}")
        self.refresh_accounts()
        self.refresh_instances()
        self.apply_cursor()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if OS == "osx":      # Cmd+Q should play the outro too
            try:
                root.createcommand("tk::mac::Quit", self.on_close)
            except tk.TclError:
                pass
        self.bg(lambda: [(v["version"], v["stable"]) for v in get_json(f"{FABRIC_META}/versions/game")],
                self.set_versions, lambda e: self.log(f"Could not load version list: {e}"))
        for seq in ("<Control-k>", "<Command-k>"):
            root.bind(seq, lambda _e: self.open_search())
        self._konami = []
        root.bind_all("<Key>", self.konami_key, add="+")
        root.bind("<Up>", lambda _e: self.key_nav(-1))
        root.bind("<Down>", lambda _e: self.key_nav(1))
        root.bind("<Return>", lambda _e: self.key_nav(0))
        self.update_info = {"available": False}
        if self.cfg.get("update_check", True):
            self.check_for_update(quiet=True)
        root.after(100, self.poll)

    def konami_key(self, e):
        """The hidden game: up up down down left right left right b a, from the main window."""
        if self.root.grab_current():
            self._konami.clear()
            return
        self._konami = (self._konami + [e.keysym])[-len(KONAMI):]
        if tuple(self._konami) == KONAMI:
            self._konami.clear()
            SecretGameDialog(self)

    def open_search(self):
        if not self.root.grab_current():
            SearchDialog(self)

    def key_nav(self, d):
        """Up/Down pick an instance, Enter plays it (handy with a Steam Deck's d-pad). Ignored while typing or in a dialog."""
        if self.busy or self.root.grab_current():
            return
        f = self.root.focus_get()
        if isinstance(f, (tk.Entry, tk.Text, tk.Listbox, ttk.Entry, ttk.Combobox, ttk.Treeview)):
            return
        ids = [i["id"] for i in self.instances]
        if not ids:
            return
        if d == 0:
            if self.sel_id:
                self.launch(self.sel_id)
            return
        cur = ids.index(self.sel_id) if self.sel_id in ids else -1
        self.select(ids[max(0, min(len(ids) - 1, cur + d))])

    def check_for_update(self, quiet=False):
        def done(r):
            self.update_info = r
            page = self.pages.get("settings")
            if page is not None and hasattr(page, "show_update"):
                page.show_update(checked=True)
            if r.get("available") and quiet:
                self.toast(f"Spectra {r['version']} is out. See Settings > Updates.")
        self.bg(check_desktop_update, done, lambda _e: None)

    # ---- layout
    def header(self, parent, title, sub):
        f = tk.Frame(parent, bg=C["bg"])
        f.pack(fill="x", padx=32, pady=(20, 8))
        left = tk.Frame(f, bg=C["bg"])
        left.pack(side="left")
        lbl(left, KICKERS.get(title, "SPECTRA"), 8, "bold", C["accent"], mono=True, bg=C["bg"]).pack(anchor="w")
        lbl(left, title, 26, "bold", bg=C["bg"]).pack(anchor="w", pady=(2, 0))
        s = lbl(left, sub, 10, color=C["muted"], bg=C["bg"])
        s.pack(anchor="w", pady=(2, 0))
        right = tk.Frame(f, bg=C["bg"])
        right.pack(side="right")
        return f, right, s

    def build(self):
        root = self.root
        root.grid_columnconfigure(1, weight=1)
        root.grid_rowconfigure(0, weight=1)
        side = tk.Frame(root, bg=C["side"], width=236)
        side.grid(row=0, column=0, sticky="ns")
        side.pack_propagate(False)
        tk.Frame(root, bg=C["line"], width=1).grid(row=0, column=0, sticky="nse")
        right = tk.Frame(root, bg=C["bg"])
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)

        # sidebar: brand, instance list, footer
        brand = tk.Canvas(side, width=236, height=NAVH, bg=C["side"], highlightthickness=0, bd=0, cursor="hand2")
        brand.pack(fill="x")
        draw_logo(brand, 20, 15, 34)
        brand.create_text(64, NAVH / 2, text="Spectra", anchor="w", fill=C["text"], font=font(15, "bold"))
        brand.bind("<Button-1>", lambda _e: self.show_page("instances"))
        head = tk.Frame(side, bg=C["side"])
        head.pack(fill="x", padx=(20, 14), pady=(6, 6))
        lbl(head, "INSTANCES", 8, "bold", C["dim"], mono=True, bg=C["side"]).pack(side="left")
        plus = tk.Canvas(head, width=28, height=28, bg=C["side"], highlightthickness=0, bd=0, cursor="hand2")
        plus.pack(side="right")

        def draw_plus(hov=False):
            plus.delete("all")
            plus.create_oval(1, 1, 27, 27, fill=C["nav_on"] if hov else C["card"], outline=C["accent"] if hov else C["line2"])
            draw_icon(plus, "plus", 14, 14, 14, C["accent"] if hov else C["muted"])
        draw_plus()
        plus.bind("<Enter>", lambda _e: draw_plus(True))
        plus.bind("<Leave>", lambda _e: draw_plus(False))
        plus.bind("<Button-1>", lambda _e: self.add_instance())
        foot = tk.Frame(side, bg=C["side"])
        foot.pack(side="bottom", fill="x", padx=20, pady=(6, 14))
        tk.Frame(side, bg=C["line"], height=1).pack(side="bottom", fill="x")
        for text, fn in (("About", lambda: self.show_page("about")),
                         ("Discord", lambda: webbrowser.open("https://discord.gg/rWtmhRpa7s")),
                         ("Source code", lambda: webbrowser.open("https://github.com/mcpacks-site/Spectra-launcher"))):
            link = lbl(foot, text, 9, color=C["muted"], bg=C["side"], cursor="hand2")
            link.pack(anchor="w", pady=2)
            link.bind("<Button-1>", lambda _e, f=fn: f())
            link.bind("<Enter>", lambda _e, w=link: w.config(fg=C["text"]))
            link.bind("<Leave>", lambda _e, w=link: w.config(fg=C["muted"]))
        lbl(foot, f"{APP_NAME} {APP_VERSION}", 8, color=C["dim"], bg=C["side"]).pack(anchor="w", pady=(6, 0))
        self.sidebar = InstanceList(side, self)
        self.sidebar.pack(fill="both", expand=True)

        # right: sky bar, pages, status strip
        self.topbar = TopBar(right, self)
        self.topbar.grid(row=0, column=0, sticky="ew")
        holder = tk.Frame(right, bg=C["bg"])
        holder.grid(row=1, column=0, sticky="nsew")
        holder.grid_columnconfigure(0, weight=1)
        holder.grid_rowconfigure(0, weight=1)
        strip = tk.Frame(right, bg=C["side"], height=78)
        strip.grid(row=2, column=0, sticky="ew")
        strip.pack_propagate(False)
        tk.Frame(strip, bg=C["line"], height=1).pack(fill="x", side="top")
        inner = tk.Frame(strip, bg=C["side"])
        inner.pack(fill="both", expand=True, padx=24)
        self.btn_launch = Btn(inner, "PLAY", self.launch, "primary", w=160, h=46, size=11, r=15, bg=C["side"], icon="play")
        self.btn_launch.pack(side="right")
        self.bar_icon = tk.Canvas(inner, width=48, height=48, bg=C["side"], highlightthickness=0, bd=0)
        self.bar_icon.pack(side="left", pady=14)
        lt = tk.Frame(inner, bg=C["side"], width=230, height=60)
        lt.pack(side="left", padx=(12, 0), pady=9)
        lt.pack_propagate(False)
        self.bar_name = lbl(lt, "", 11, "bold", bg=C["side"], anchor="w")
        self.bar_name.pack(anchor="w", pady=(8, 0), fill="x")
        self.bar_meta = lbl(lt, "", 9, color=C["muted"], bg=C["side"], anchor="w")
        self.bar_meta.pack(anchor="w", fill="x")
        mid = tk.Frame(inner, bg=C["side"])
        mid.pack(side="left", fill="x", expand=True, padx=(20, 24))
        self.status = lbl(mid, "Ready", 9, color=C["muted"], bg=C["side"], anchor="w")
        self.status.pack(fill="x", pady=(20, 6))
        self.meter = Meter(mid, height=8, bg=C["side"])
        self.meter.pack(fill="x")

        self.pages = {}
        self.home = HomePage(holder, self)
        self.pages["instances"] = self.home
        self.pages["library"] = LibraryPage(holder, self)
        self.pages["accounts"] = AccountsPage(holder, self)
        self.pages["modpacks"] = ModpacksPage(holder, self)
        self.pages["detail"] = PackDetailPage(holder, self)
        self.pages["skins"] = SkinsPage(holder, self)
        self.pages["hosting"] = HostPage(holder, self)
        self.pages["cursor"] = CursorPage(holder, self)
        self.pages["console"] = self.build_console(holder)
        self.pages["settings"] = SettingsPage(holder, self)
        self.pages["about"] = self.build_about(holder)
        for p in self.pages.values():
            p.grid(row=0, column=0, sticky="nsew")
        self.show_page("instances")

    def build_console(self, parent):
        f = tk.Frame(parent, bg=C["bg"])
        _, right, _ = self.header(f, "Console", "Launcher activity and game output.")
        Btn(right, "Clear", self.clear_log, "secondary", h=38).pack(side="right")
        Btn(right, "Copy all", self.copy_log, "secondary", h=38).pack(side="right", padx=(0, 8))
        box = tk.Frame(f, bg=C["line"], padx=1, pady=1)
        box.pack(fill="both", expand=True, padx=32, pady=(4, 28))
        inner = tk.Frame(box, bg=C["log_bg"])
        inner.pack(fill="both", expand=True)
        self.logbox = tk.Text(inner, bg=C["log_bg"], fg=C["log_fg"], insertbackground=C["accent"], relief="flat", bd=0,
                              highlightthickness=0, wrap="word", font=font(9, mono=True), padx=16, pady=14,
                              state="disabled", selectbackground=C["sel"], spacing1=2)
        sb = ttk.Scrollbar(inner, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logbox.pack(side="left", fill="both", expand=True)
        self.logbox.tag_configure("err", foreground=C["danger"])
        self.logbox.tag_configure("warn", foreground=C["warn"])
        self.logbox.tag_configure("sys", foreground=C["accent"])
        return f

    def build_about(self, parent):
        f = tk.Frame(parent, bg=C["bg"])
        self.header(f, "About", "Free and open source.")
        card = Card(f, height=330, pad=28)
        card.pack(fill="x", padx=32, pady=(6, 0))
        b = card.body
        top = tk.Frame(b, bg=C["card"])
        top.grid(row=0, column=0, sticky="w")
        logo = tk.Canvas(top, width=78, height=78, bg=C["card"], highlightthickness=0, bd=0)
        logo.pack(side="left", padx=(0, 20))
        draw_logo(logo, 0, 0, 74)
        tt = tk.Frame(top, bg=C["card"])
        tt.pack(side="left")
        lbl(tt, APP_NAME, 20, "bold", bg=C["card"]).pack(anchor="w")
        lbl(tt, f"Version {APP_VERSION}", 10, color=C["muted"], bg=C["card"]).pack(anchor="w")
        lbl(b, "A launcher for Minecraft: Java Edition with Vanilla, Fabric, Quilt, Forge and NeoForge. Create instances, install mods "
               "and their dependencies, and play with your own Microsoft account. Spectra runs entirely on your "
               "computer and collects no data.", 10, color=C["text"], bg=C["card"], wraplength=640,
            justify="left").grid(row=2, column=0, sticky="w", pady=(20, 10))
        lbl(b, "Spectra Launcher is not an official Minecraft product. It is not approved by or associated with "
               "Mojang or Microsoft, and it is not affiliated with the Fabric, Quilt, Forge or NeoForge projects.", 9, color=C["muted"],
            bg=C["card"], wraplength=640, justify="left").grid(row=3, column=0, sticky="w")
        row = tk.Frame(b, bg=C["card"])
        row.grid(row=4, column=0, sticky="w", pady=(20, 0))
        Btn(row, "Source on GitHub", lambda: webbrowser.open("https://github.com/mcpacks-site/Spectra-launcher"),
            "secondary", h=38, bg=C["card"]).pack(side="left")
        Btn(row, "Join our Discord", lambda: webbrowser.open("https://discord.gg/rWtmhRpa7s"), "secondary", h=38,
            bg=C["card"]).pack(side="left", padx=8)
        Btn(row, "Open data folder", lambda: open_path(ROOT), "secondary", h=38, bg=C["card"]).pack(side="left")
        return f

    # ---- navigation
    def set_liquid_glass(self, on):
        self.cfg["liquid_glass"] = bool(on)
        self.save_cfg()
        GLASS.enabled = bool(on)
        self.topbar.draw()
        self.home.draw_hero()

    def show_page(self, name):
        if getattr(self, "page", None) == "hosting" and name != "hosting":
            self.pages["hosting"].hidden()
        self.page = name
        self.pages[name].tkraise()
        if name == "hosting":
            self.pages["hosting"].shown()
        self.topbar.set_active("modpacks" if name == "detail" else name)
        if name == "console":
            self.logbox.see("end")
        if name == "cursor":
            self.pages["cursor"].draw()
        if name == "skins":
            self.pages["skins"].load_capes()
        if name == "modpacks":
            self.pages["modpacks"].shown()
        if name == "library":
            self.pages["library"].reload()

    # ---- appearance
    def tk_error(self, exc, val, tb):
        if isinstance(val, tk.TclError):
            return  # a widget was destroyed under a pending callback (e.g. after a theme change)
        import traceback
        self.log("ERROR: " + "".join(traceback.format_exception(exc, val, tb)).strip())

    def set_appearance(self, theme=None, accent=None):
        if theme:
            self.cfg["theme"] = theme
        if accent:
            self.cfg["accent"] = accent
        self.save_cfg()
        text = self.logbox.get("1.0", "end-1c")
        page = self.page
        for w in self.root.winfo_children():
            w.destroy()
        apply_theme(self.cfg.get("theme", "dark"), self.cfg.get("accent", "green"))
        self.root.configure(bg=C["bg"])
        setup_style(self.root)
        self.build()
        self.logbox.configure(state="normal")
        self.logbox.insert("end", text + "\n")
        self.logbox.configure(state="disabled")
        self.refresh_accounts()
        self.refresh_instances()
        self.show_page(page if page in self.pages else "instances")
        self.update_bar()
        self.apply_cursor()

    # ---- skins
    def apply_skin(self, px, slim):
        acct = self.current_account()
        if not acct or acct.get("type") != "msa":
            self.toast("Sign in with a Microsoft account to change your skin", "err")
            return
        png = png_encode(64, 64, px)
        self.toast("Uploading skin…")

        def work():
            a = self.fresh_account(acct)
            skin_upload(a["access_token"], png, "slim" if slim else "classic")
        self.bg(work, ok=lambda _r: self.toast("Skin changed. It shows up next time you join a game."),
                fail=lambda e: self.toast(str(e), "err"))

    # ---- cursor
    def cursor_scope(self):
        s = self.cfg.get("cursor_scope", "launcher")
        return s if s in ("launcher", "minecraft") or (s == "system" and OS == "windows") else "launcher"

    def set_cursor(self, scope=None, style=None):
        if scope:
            self.cfg["cursor_scope"] = scope
        if style:
            self.cfg["cursor_style"] = style
        self.save_cfg()
        self.apply_cursor()
        if scope in ("minecraft", "system"):
            self.toast("The cursor mod is added to your instances next time you play")

    def apply_cursor(self):
        style = self.cfg.get("cursor_style", "default")
        if style not in {s[0] for s in CURSOR_STYLES}:
            style = "default"
        try:
            self.cursor_tk = tk_cursor_for(style, self.root)
        except Exception as e:  # noqa: BLE001
            self.cursor_tk = ""
            self.log(f"Could not load cursor: {e}")
        self.root.config(cursor=self.cursor_tk)
        for w in self.root.winfo_children():
            if isinstance(w, tk.Toplevel):
                w.config(cursor=self.cursor_tk)
        if OS == "windows":
            if self.cursor_scope() == "system" and style != "default":
                self.cfg["cursor_system"] = win_set_system_cursor(cursor_file(style))
                atexit.register(win_restore_cursors)
            elif self.cfg.get("cursor_system"):
                win_restore_cursors()
                self.cfg["cursor_system"] = False
            self.save_cfg()

    def on_close(self):
        out = getattr(self, "outro", None)
        if out is not None:            # closed again while the outro plays: skip it
            out.finish()
            return
        if OS == "windows" and self.cfg.get("cursor_system"):
            win_restore_cursors()
            self.cfg["cursor_system"] = False
            self.save_cfg()
        intro = getattr(self, "splash", None)
        if intro is not None and not intro.done:
            intro.finish()
        if self.cfg.get("outro", True):
            try:
                for w in self.root.winfo_children():
                    if isinstance(w, tk.Toplevel):
                        w.destroy()
                self.outro = Outro(self.root, self.quit_now)
                return
            except Exception:  # noqa: BLE001
                self.outro = None
        self.quit_now()

    def quit_now(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    # ---- small UI helpers
    def toast(self, text, kind="ok"):
        col = C["accent"] if kind == "ok" else C["danger"]
        t = tk.Frame(self.root, bg=col, padx=1, pady=1)
        inner = tk.Frame(t, bg=C["card2"])
        inner.pack()
        tk.Frame(inner, bg=col, width=4).pack(side="left", fill="y")
        lbl(inner, text, 10, "bold", bg=C["card2"]).pack(side="left", padx=16, pady=12)
        t.place(relx=1.0, rely=1.0, x=-28, y=-122, anchor="se")
        t.lift()
        self.root.after(2600, t.destroy)

    def draw_chip(self, hover=False):
        if getattr(self, "topbar", None):
            self.topbar.draw()

    def update_bar(self):
        inst = self.instance_by_id(self.sel_id)
        ok = bool(inst) and not self.busy
        self.btn_launch.set_enabled(ok)
        self.hero_play.set_enabled(ok)
        ic = self.bar_icon
        ic.delete("all")
        if inst:
            ic.create_image(0, 0, anchor="nw", image=inst_icon(ic, inst, 48, 12))
            if not inst.get("icon"):
                ic.create_text(24, 24, text=inst["version"].split("-")[0][:6], fill="#ffffff", font=font(8, "bold"))
            self.bar_name.config(text=fit_text(inst["name"], font(11, "bold"), 220))
            self.bar_meta.config(text=fit_text(f"{inst['version']}  ·  {loader_label(inst)}", font(9), 220))
        else:
            rrect(ic, 1, 1, 47, 47, 12, fill=C["sunk"], outline=C["line2"], dash=(3, 3))
            self.bar_name.config(text="No modpack selected")
            self.bar_meta.config(text="Create or pick one")
        self.home.draw_hero()

    def play_text(self, t):
        for b in (self.btn_launch, self.hero_play):
            b.configure_text(t)

    # ---- persistence
    def save_cfg(self):
        save_json(CONFIG, self.cfg, private=True)

    def save_accounts(self):
        save_json(ACCOUNTS, {"accounts": self.accounts}, private=True)

    # ---- thread-safe messaging
    def log(self, text):
        self.q.put(("log", text))

    def progress(self, done, total, label):
        self.q.put(("progress", done, total, label))

    def bg(self, fn, ok=None, fail=None):
        def run():
            try:
                res = fn()
            except Exception as e:  # noqa: BLE001
                self.q.put(("cb", fail, e))
            else:
                self.q.put(("cb", ok, res))
        threading.Thread(target=run, daemon=True).start()

    def append_log(self, text):
        lb = self.logbox
        low = text.lower()
        tag = "err" if ("error" in low or "exception" in low or "failed" in low) else (
            "warn" if "warn" in low else ("sys" if text.startswith(("Preparing", "Launching", "Using ", "Java:")) else ""))
        lb.configure(state="normal")
        lb.insert("end", text + "\n", tag)
        if int(lb.index("end-1c").split(".")[0]) > 4000:
            lb.delete("1.0", "500.0")
        lb.configure(state="disabled")
        lb.see("end")

    def clear_log(self):
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.configure(state="disabled")

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.logbox.get("1.0", "end"))
        self.toast("Console copied")

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.append_log(msg[1])
                    if self.phase == "prep":
                        self.status.config(text=fit_text(msg[1], font(9), 560))
                elif kind == "progress":
                    _, d, t, label = msg
                    self.meter.set(d / max(1, t))
                    self.status.config(text=f"{label}   {d} / {t}")
                elif kind == "busy":
                    self.busy = msg[1]
                    if msg[1]:
                        self.phase = "prep"
                        self.meter.indeterminate(True)
                        self.status.config(text="Preparing…")
                        self.play_text("LAUNCHING")
                    else:
                        self.phase = None
                        self.meter.set(0)
                        self.status.config(text="Ready")
                        self.play_text("PLAY")
                    self.update_bar()
                    self.sidebar.draw()
                elif kind == "status":
                    self.status.config(text=msg[1])
                    self.meter.set(msg[2])
                elif kind == "running":
                    self.phase = "run"
                    self.meter.set(1.0)
                    self.status.config(text=f"Playing {msg[1]}")
                    self.play_text("PLAYING")
                elif kind == "error":
                    self.toast("Launch failed", "err")
                    messagebox.showerror("Error", msg[1])
                elif kind == "crash":
                    self.show_crash(msg[1], msg[2], msg[3])
                elif kind == "cb":
                    if msg[1]:
                        msg[1](msg[2])
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    # ---- versions
    def set_versions(self, versions):
        self.game_versions = versions

    # ---- accounts
    def current_account(self):
        key = self.cfg.get("account")
        for a in self.accounts:
            if acct_key(a) == key:
                return a
        return self.accounts[0] if self.accounts else None

    def refresh_accounts(self):
        self.draw_chip()
        if "accounts" in getattr(self, "pages", {}):
            self.pages["accounts"].reload()

    def add_account(self, acct):
        self.accounts = [a for a in self.accounts if acct_key(a) != acct_key(acct)] + [acct]
        self.cfg["account"] = acct_key(acct)
        self.save_cfg()
        self.save_accounts()
        self.refresh_accounts()

    def fresh_account(self, acct):
        """Refresh an expiring Microsoft token (runs on a worker thread)."""
        if acct.get("type") != "msa" or time.time() < acct.get("expires_at", 0) - 300:
            return acct
        new, renewed = refresh_account_or_keep(acct, self.log)
        if renewed:
            self.accounts = [new if acct_key(a) == acct_key(acct) else a for a in self.accounts]
            self.save_accounts()
        return new

    # ---- instances
    def instance_by_id(self, iid):
        return next((i for i in self.instances if i["id"] == iid), None)

    def refresh_instances(self, select=None):
        self.instances = sorted(list_instances(), key=lambda i: not i.get("favorite"))
        if select:
            self.sel_id = select
        if not self.instance_by_id(self.sel_id):
            self.sel_id = self.instances[0]["id"] if self.instances else None
        self.update_bar()
        self.sidebar.draw()
        self.home.build_body()
        if "library" in self.pages:
            self.pages["library"].reload()

    def select(self, iid):
        if iid != self.sel_id:
            self.sel_id = iid
            self.cfg["last_instance"] = iid
            self.save_cfg()
            self.update_bar()
            self.sidebar.draw()
            self.home.build_body()
            if "library" in self.pages:
                self.pages["library"].reload()

    def selected_instance(self, iid=None):
        iid = iid or self.sel_id
        inst = load_json(INSTANCES / iid / "instance.json", None) if iid else None
        if not inst:
            self.toast("Select an instance first", "err")
        return inst

    def card_menu(self, event, iid):
        m = tk.Menu(self.root, tearoff=0, bg=C["card2"], fg=C["text"], activebackground=C["accent2"],
                    activeforeground=C["ink"], bd=0, relief="flat", font=font(10))
        m.add_command(label="Play", command=lambda: self.launch(iid))
        m.add_command(label="Settings…", command=lambda: self.edit_instance(iid))
        m.add_command(label="Mods…", command=lambda: self.edit_instance(iid, tab="mods"))
        m.add_command(label="Worlds and backups…", command=lambda: self.edit_instance(iid, tab="worlds"))
        m.add_command(label="Screenshots…", command=lambda: self.edit_instance(iid, tab="screenshots"))
        m.add_command(label="Open folder", command=lambda: self.open_instance(iid))
        fav = bool((load_json(INSTANCES / iid / "instance.json", {}) or {}).get("favorite"))
        m.add_command(label="Remove from favorites" if fav else "Add to favorites",
                      command=lambda: self.set_favorite(iid, not fav))
        m.add_separator()
        m.add_command(label="Copy mod list code", command=lambda: self.copy_modlist(iid))
        m.add_command(label="Save support file…", command=lambda: self.support_file(iid))
        m.add_separator()
        m.add_command(label="Duplicate…", command=lambda: self.duplicate(iid))
        m.add_command(label="Export…", command=lambda: self.export(iid))
        m.add_separator()
        m.add_command(label="Delete…", command=lambda: self.delete_instance(iid))
        m.tk_popup(event.x_root, event.y_root)

    def add_instance(self):
        if not self.game_versions:
            self.toast("Still loading the version list…", "err")
            return
        AddInstanceDialog(self)

    def edit_instance(self, iid=None, tab=0):
        inst = self.selected_instance(iid)
        if inst:
            EditInstanceDialog(self, inst, tab)

    def duplicate(self, iid=None):
        inst = self.selected_instance(iid)
        if not inst:
            return
        name = simpledialog.askstring("Duplicate", "Name for the copy:", initialvalue=f"{inst['name']} copy",
                                      parent=self.root)
        if name and name.strip():
            self.toast("Copying…")
            self.bg(lambda: duplicate_instance(inst, name.strip()),
                    lambda n: (self.refresh_instances(select=n["id"]), self.toast(f"Created {n['name']}")),
                    lambda e: self.toast(f"Copy failed: {e}", "err"))

    def show_crash(self, inst, code, tail):
        try:
            found = analyze_crash(inst)
        except Exception:  # noqa: BLE001
            found = {"issues": [], "suspects": [], "report": None}
        d = Dialog(self, "Minecraft closed unexpectedly", 560, 520)
        lbl(d, f"{inst['name']} closed unexpectedly", 14, "bold").pack(anchor="w", padx=22, pady=(20, 2))
        lbl(d, f"Exit code {code}.", 9, color=C["muted"]).pack(anchor="w", padx=22)
        if found["issues"] or found["suspects"]:
            box = tk.Frame(d, bg=C["card2"], padx=14, pady=10)
            box.pack(fill="x", padx=22, pady=(12, 0))
            lbl(box, "WHAT SPECTRA FOUND", 8, "bold", C["dim"]).pack(anchor="w")
            for msg in found["issues"]:
                hint(box, "\u2022 " + msg["message"], 480).pack(anchor="w", pady=(4, 0))
                for fx in msg.get("fixes", []):
                    def retry(fx=fx, d=d):
                        try:
                            ram = int(fx["args"][-1])
                        except (ValueError, IndexError, KeyError):
                            return
                        cur = load_json(INSTANCES / inst["id"] / "instance.json", None) or inst
                        cur["ram_gb"] = ram
                        save_instance(cur)
                        d.destroy()
                        self.refresh_instances()
                        self.launch(inst["id"])
                    Btn(box, fx["label"], retry, "primary", h=32, bg=C["card2"]).pack(anchor="w", pady=(6, 0))
            for s in found["suspects"]:
                row = tk.Frame(box, bg=C["card2"])
                row.pack(fill="x", pady=(8, 0))
                col = tk.Frame(row, bg=C["card2"])
                col.pack(side="left", fill="x", expand=True)
                lbl(col, s["name"], 10, "bold").pack(anchor="w")
                hint(col, s["reason"], 340).pack(anchor="w")

                def turn_off(s=s, row=row):
                    p = game_dir_of(inst) / "mods" / s["file"]
                    if p.exists():
                        p.rename(p.with_name(p.name + ".disabled"))
                    row.destroy()
                    self.toast(f"Turned off {s['name']}")
                Btn(row, "Turn off", turn_off, "secondary", h=32).pack(side="right")
            hint(box, "Best guesses from the crash report, not certainties.", 480).pack(anchor="w", pady=(8, 0))
        txt = tk.Text(d, height=12, bg=C["card"], fg=C["text"], relief="flat", font=font(8), wrap="none")
        txt.insert("1.0", "\n".join(tail))
        txt.config(state="disabled")
        txt.pack(fill="both", expand=True, padx=22, pady=12)
        foot = tk.Frame(d, bg=C["panel"])
        foot.pack(fill="x", padx=22, pady=(0, 18))
        Btn(foot, "Close", d.destroy, "primary", h=38).pack(side="right")

        def copy():
            d.clipboard_clear()
            d.clipboard_append("\n".join(tail))
            self.toast("Log copied")
        Btn(foot, "Copy log", copy, "secondary", h=38).pack(side="right", padx=(0, 8))
        Btn(foot, "Crash reports", lambda: open_path(game_dir_of(inst) / "crash-reports"), "secondary",
            h=38).pack(side="right", padx=(0, 8))
        Btn(foot, "Support file", lambda: self.support_file(inst["id"]), "secondary", h=38).pack(side="right", padx=(0, 8))

    def export(self, iid=None):
        inst = self.selected_instance(iid)
        if not inst:
            return
        safe = re.sub(r"[^\w.-]+", "_", inst["name"])
        dest = filedialog.asksaveasfilename(parent=self.root, title="Export instance", defaultextension=".zip",
                                            initialfile=f"{safe}.zip", filetypes=[("Spectra instance", "*.zip")])
        if dest:
            self.toast("Exporting…")
            self.bg(lambda: export_instance(inst, dest), lambda _r: self.toast("Exported"),
                    lambda e: self.toast(f"Export failed: {e}", "err"))

    def update_pack(self, iid, info):
        inst = load_json(INSTANCES / iid / "instance.json", None)
        if not inst:
            return
        text = (f"Update “{inst['name']}” to {info['latest']}?\n\nYour worlds, screenshots and options stay as they are, and "
                "worlds are backed up first. Mods and settings from the pack are replaced; a copy of what it replaces is "
                "kept in the instance folder.")
        if info.get("mc_changed"):
            text += f"\n\nThis also moves Minecraft to {info.get('mc')}. Worlds can't always go back to an older version."
        if not messagebox.askyesno("Update pack", text):
            return
        self.toast("Updating the pack…")
        self.bg(lambda: update_modpack(inst, self.log, self.progress),
                lambda r: (self.refresh_instances(select=r["id"]), self.toast(f"Updated to {info['latest']}")),
                lambda e: self.toast(f"Update failed: {e}", "err"))

    def set_favorite(self, iid, on):
        inst = load_json(INSTANCES / iid / "instance.json", None)
        if inst:
            inst["favorite"] = bool(on)
            save_instance(inst)
            self.refresh_instances()
            self.toast("Added to favorites" if on else "Removed from favorites")

    def support_file(self, iid=None):
        inst = self.selected_instance(iid)
        if not inst:
            return
        safe = re.sub(r"[^\w.-]+", "_", inst["name"])
        dest = filedialog.asksaveasfilename(parent=self.root, title="Save support file", defaultextension=".zip",
                                            initialfile=f"Spectra-support-{safe}.zip", filetypes=[("Zip file", "*.zip")])
        if dest:
            self.toast("Collecting support info…")
            self.bg(lambda: make_support_bundle(inst, dest),
                    lambda _r: (self.toast("Saved. It never contains your account or sign-in."), open_path(Path(dest).parent)),
                    lambda e: self.toast(f"Couldn't save it: {e}", "err"))

    def copy_modlist(self, iid=None):
        inst = self.selected_instance(iid)
        if not inst:
            return
        try:
            code = modlist_code(inst)
        except Exception as e:  # noqa: BLE001
            self.toast(f"Couldn't build a mod list code: {e}", "err")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(code)
        self.toast("Mod list code copied. A friend can paste it with Import mod list.")

    def import_modlist(self):
        code = simpledialog.askstring("Import mod list", "Paste a mod list code (SPMOD1:…):", parent=self.root)
        if not code or not code.strip():
            return
        self.toast("Importing mod list…")
        self.bg(lambda: import_modlist(code.strip(), "", self.log),
                lambda inst: (self.refresh_instances(select=inst["id"]), self.toast(f"Imported {inst['name']}")),
                lambda e: self.toast(f"Couldn't import: {e}", "err"))

    def open_instance(self, iid=None):
        inst = self.selected_instance(iid)
        if inst:
            open_path(game_dir_of(inst))

    def delete_instance(self, iid=None):
        inst = self.selected_instance(iid)
        if inst and messagebox.askyesno("Delete", f"Delete '{inst['name']}' and all its worlds and mods?"):
            shutil.rmtree(INSTANCES / inst["id"], ignore_errors=True)
            self.refresh_instances()
            self.toast(f"Deleted {inst['name']}")

    # ---- launching
    def launch(self, iid=None, server=None):
        if self.busy:
            return
        inst = self.selected_instance(iid)
        if not inst:
            return
        acct = self.current_account()
        if not acct:
            self.show_page("accounts")
            self.toast("Sign in with your Microsoft account first", "err")
            return

        def go():
            self.q.put(("busy", True))
            threading.Thread(target=self.worker, args=(inst, acct, server), daemon=True).start()

        def checked(found):
            found = [c for c in found if c["level"] != "info"]
            if found:
                LaunchCheckDialog(self, inst, found, go)
            else:
                go()
        self.bg(lambda: launch_checks(inst), checked, lambda _e: go())

    def worker(self, inst, acct, server=None):
        try:
            acct = self.fresh_account(acct)
            cfg_now = load_json(CONFIG, {})
            if cfg_now.get("auto_backup", True):
                try:
                    auto_backup_worlds(inst, self.log, keep=int(cfg_now.get("backups_keep", 3)))
                    save_instance(inst)
                except Exception as e:  # noqa: BLE001  (a failed backup must never stop you playing)
                    self.log(f"WARNING: automatic backup skipped: {e}")
            cmd, game_dir = Core(self.log, self.progress).prepare(inst, acct)
            if server:
                cmd = list(cmd) + quick_play_args(inst["version"], server)
                self.log(f"Joining {server} on launch...")
            try:
                sync_cursor_mod(inst, self.cursor_scope() in ("minecraft", "system"), self.log)
            except Exception as e:  # noqa: BLE001
                self.log(f"WARNING: could not update the cursor mod: {e}")
            save_instance(inst)
            remove_legacy_title_pack(inst, self.log)
            run_hook(inst, "pre_cmd", self.log)
            self.log(f"Launching as {acct['username']}...")
            proc = subprocess.Popen(cmd, cwd=str(game_dir), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace",
                                    creationflags=NOWIN, env=launch_env(inst))
            self.q.put(("running", f"{inst['name']}"))
            if inst.get("hide_launcher"):
                self.root.after(0, self.root.withdraw)
            t0 = time.time()
            tail = []
            rpc = None
            if cfg_now.get("presence") and cfg_now.get("discord_client_id"):
                try:
                    rpc = DiscordPresence(cfg_now["discord_client_id"])
                    if rpc.connect():
                        rpc.set(f"Playing {inst['name']}", f"Minecraft {inst['version']} \u00b7 {loader_label(inst)}", t0)
                    else:
                        rpc = None
                except Exception:  # noqa: BLE001
                    rpc = None
            for line in proc.stdout:
                self.log(line.rstrip())
                tail.append(line.rstrip())
                del tail[:-80]
            code = proc.wait()
            if rpc:
                rpc.close()
            if inst.get("hide_launcher"):
                self.root.after(0, self.root.deiconify)
            run_hook(inst, "post_cmd", self.log)
            fresh = load_json(INSTANCES / inst["id"] / "instance.json", None) or inst
            fresh["playtime_s"] = int(fresh.get("playtime_s", 0)) + int(time.time() - t0)
            fresh["last_played"] = int(time.time())
            save_instance(fresh)
            inst.update(playtime_s=fresh["playtime_s"], last_played=fresh["last_played"])
            self.log(f"Minecraft exited with code {code}.")
            if code != 0:
                self.q.put(("crash", dict(inst), code, tail))
        except Exception as e:  # noqa: BLE001
            self.log(f"ERROR: {e}")
            self.q.put(("error", str(e)))
        finally:
            self.q.put(("busy", False))


class Splash:
    """Intro: the wordmark fades in letter by letter, a pixel-art sunset rises behind it, then the window is revealed."""
    WORD = "SPECTRA"
    T = {"dark": 0.25, "letters": 1.0, "hold": 1.7, "scene": 2.6, "out": 3.1, "reveal": 3.6}   # seconds

    def __init__(self, root, on_done=None):
        self.root, self.on_done, self.done = root, on_done, False
        self.clock = time.monotonic
        self.bgc = "#100a1f"
        root.update_idletasks()
        self.cv = tk.Canvas(root, bg=self.bgc, highlightthickness=0, bd=0)
        self.cv.place(x=0, y=0, relwidth=1, relheight=1)
        tk.Misc.lift(self.cv)
        self.cv.focus_set()
        self.cv.bind("<Button-1>", self.finish)
        self.cv.bind("<Key>", self.finish)
        self.size, self.letters, self.scene, self.sun = None, [], [], []
        self.t0 = self.clock()
        self.job = self.cv.after(16, self.tick)

    # ---- helpers
    @staticmethod
    def clamp(x):
        return 0.0 if x < 0 else 1.0 if x > 1 else x

    @classmethod
    def ease(cls, x):
        x = cls.clamp(x)
        return x * x * (3 - 2 * x)

    def prog(self, t, a, b):
        return self.clamp((t - a) / (b - a))

    # ---- scene
    def build(self, W, H):
        import random
        rnd = random.Random(7)
        cv = self.cv
        cv.delete("all")
        self.size, self.letters, self.scene, self.sun = (W, H), [], [], []
        B = max(6, int(round(W / 150)))
        hy = int(H * 0.72) // B * B

        def add(x0, y0, x1, y1, col, sun=False):
            i = cv.create_rectangle(x0, y0, x1, y1, fill=self.bgc, outline="")
            (self.sun if sun else self.scene).append([i, col, (x0, y0, x1, y1)])

        stops = [(0.0, "#0e0820"), (0.35, "#241049"), (0.62, "#6b2b86"), (0.83, "#d04f7e"), (1.0, "#ff9b5c")]

        def sky(p):
            for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
                if p <= p1:
                    return mix(c0, c1, (p - p0) / (p1 - p0))
            return stops[-1][1]
        n = 28
        for i in range(n):
            add(0, i * hy // n, W, (i + 1) * hy // n + 1, sky((i + 0.5) / n))
        for _ in range(46):
            x, y = rnd.randrange(W), rnd.randrange(int(hy * 0.5))
            add(x, y, x + 2, y + 2, mix("#0e0820", "#cdbdff", rnd.uniform(0.4, 1)))
        R = int(H * 0.15)
        cx, cy = int(W * 0.76) // B * B, hy - int(R * 0.2)
        for y in range(cy - R, hy, B):
            dy = y + B / 2 - cy
            if abs(dy) > R or (dy > R * 0.15 and (y // B) % 3 == 0):
                continue
            half = int(math.sqrt(R * R - dy * dy)) // B * B
            if half:
                add(cx - half, y, cx + half, y + B, mix("#fff1a6", "#ff8a4a", (y - (cy - R)) / (2.0 * R)), sun=True)
        for k in range(6):
            y = int(hy * (0.36 + k * 0.075)) // B * B
            x = rnd.randrange(0, W - 24 * B) // B * B
            add(x, y, x + rnd.randint(8, 22) * B, y + B // 2 + 2, mix(sky(y / hy), "#ffb0d0", 0.38))
        for base, col, amp in ((0.05, "#2a1048", 3), (0.02, "#150a2a", 2)):
            h = int(H * base) // B
            for x in range(0, W, 4 * B):
                h = max(1, min(int(H * 0.14) // B, h + rnd.randint(-amp, amp)))
                add(x, hy - h * B + int(H * 0.04), x + 4 * B, H, col)
        add(0, hy + int(H * 0.04), W, H, "#12081f")
        for _ in range(9):
            x = rnd.randrange(0, W) // B * B
            h = rnd.randint(3, 6)
            add(x, hy + int(H * 0.04) - h * B, x + B, hy + int(H * 0.04) + 1, "#0b0614")
            add(x - B, hy + int(H * 0.04) - h * B + B, x + 2 * B, hy + int(H * 0.04) - B, "#0b0614")
        # wordmark on top
        f = font(54, "bold")
        gap = 14
        widths = [text_width(c, f) for c in self.WORD]
        x = (W - (sum(widths) + gap * (len(widths) - 1))) / 2
        y = int(H * 0.40)
        for c, w in zip(self.WORD, widths):
            self.letters.append(cv.create_text(x + w / 2, y, text=c, font=f, fill=self.bgc))
            x += w + gap

    # ---- animation
    def tick(self):
        if self.done:
            return
        try:
            self.frame(self.clock() - self.t0)
        except tk.TclError:
            return
        if self.done:
            return
        self.job = self.cv.after(16, self.tick)

    def frame(self, t):
        T, cv = self.T, self.cv
        W, H = cv.winfo_width(), cv.winfo_height()
        if W < 50 or H < 50:
            return
        if (W, H) != self.size:
            self.build(W, H)
        s_in = self.ease(self.prog(t, T["hold"], T["scene"]))
        s_out = self.ease(self.prog(t, T["scene"], T["out"]))
        word = 1.0 - 0.55 * s_in - 0.45 * s_out
        for i, item in enumerate(self.letters):
            a = self.ease(self.prog(t, T["dark"] + i * 0.07, T["dark"] + i * 0.07 + 0.32))
            cv.itemconfigure(item, fill=mix(self.bgc, "#ffffff", a * word))
        if s_in > 0 or getattr(self, "_scene_on", False):
            self._scene_on = True
            rise = int((1 - s_in) * H * 0.10)
            for i, col, (x0, y0, x1, y1) in self.scene:
                cv.itemconfigure(i, fill=mix(self.bgc, col, s_in))
            for i, col, (x0, y0, x1, y1) in self.sun:
                cv.coords(i, x0, y0 + rise, x1, y1 + rise)
                cv.itemconfigure(i, fill=mix(self.bgc, col, s_in))
            for item in self.letters:
                cv.tag_raise(item)
        r = self.ease(self.prog(t, T["out"], T["reveal"]))
        if r > 0:
            cv.place_configure(y=-int(H * r))
        if t >= T["reveal"]:
            self.finish()

    def finish(self, _e=None):
        if self.done:
            return
        self.done = True
        try:
            self.cv.destroy()
        except tk.TclError:
            pass
        if self.on_done:
            self.on_done()


class Outro(Splash):
    """Played when the window is closed: the sunset slides down over the app, the sun sets, and the wordmark says goodbye."""
    T = {"slide": 0.55, "set": 1.55, "word": 0.85, "tag": 1.35, "fade": 2.35, "end": 2.85}   # seconds

    def __init__(self, root, on_done=None):
        super().__init__(root, on_done)
        self.tag = None
        try:
            self.cv.place_configure(y=-max(root.winfo_height(), 200))
        except tk.TclError:
            pass

    def build(self, W, H):
        super().build(W, H)
        f = font(15, "bold")
        self.tag = self.cv.create_text(W / 2, int(H * 0.40) + 62, text="See you next time", font=f, fill=self.bgc)
        self._scene_on = True

    def frame(self, t):
        T, cv = self.T, self.cv
        W, H = cv.winfo_width(), cv.winfo_height()
        if W < 50 or H < 50:
            return
        if (W, H) != self.size:
            self.build(W, H)
        slide = self.ease(self.prog(t, 0.0, T["slide"]))
        cv.place_configure(y=-int(H * (1.0 - slide)))
        sett = self.ease(self.prog(t, T["slide"], T["set"]))
        fade = self.ease(self.prog(t, T["fade"], T["end"]))
        k = (1.0 - 0.55 * sett) * (1.0 - fade)
        for i, col, _box in self.scene:
            cv.itemconfigure(i, fill=mix(self.bgc, col, k))
        sink = int(sett * H * 0.22)
        for i, col, (x0, y0, x1, y1) in self.sun:
            cv.coords(i, x0, y0 + sink, x1, y1 + sink)
            cv.itemconfigure(i, fill=mix(self.bgc, col, (1.0 - 0.5 * sett) * (1.0 - fade)))
        wa = self.ease(self.prog(t, T["word"], T["word"] + 0.5)) * (1.0 - fade)
        for item in self.letters:
            cv.itemconfigure(item, fill=mix(self.bgc, "#ffffff", wa))
        ta = self.ease(self.prog(t, T["tag"], T["tag"] + 0.5)) * (1.0 - fade)
        cv.itemconfigure(self.tag, fill=mix(self.bgc, "#ffd9a8", ta))
        for item in self.letters:
            cv.tag_raise(item)
        cv.tag_raise(self.tag)
        if t >= T["end"]:
            self.finish()


# --------------------------------------------------------------------------
# Command-line mode: `fabric_launcher.py --cli <command>` prints one JSON object per line.
# The native macOS app uses this to do the real work (sign-in, installs, launching).
# --------------------------------------------------------------------------
_CLI_LOCK = threading.Lock()


def cli_emit(**kw):
    with _CLI_LOCK:
        sys.stdout.write(json.dumps(kw) + "\n")
        sys.stdout.flush()


def cli_log(text):
    cli_emit(type="log", text=str(text))


def cli_progress(done, total, label):
    cli_emit(type="progress", done=int(done), total=int(total), label=str(label))


def cli_instance_dict(i):
    icon = custom_icon_path(i)
    return {"id": i["id"], "name": i["name"], "version": i["version"], "loader": loader_of(i),
            "loader_label": loader_label(i), "ram_gb": i.get("ram_gb", 4), "mods": len(i.get("mods", {})),
            "playtime_s": int(i.get("playtime_s", 0)), "last_played": int(i.get("last_played", 0)),
            "icon_path": str(icon) if icon else None, "perf": bool(i.get("perf_flags")), "hue": i.get("hue"),
            "java": i.get("java", ""), "jvm_args": i.get("jvm_args", ""),
            "favorite": bool(i.get("favorite")), "group": i.get("group", ""),
            "pack_tracked": bool((i.get("modpack") or {}).get("project")),
            "perf_level": i.get("perf_level", "balanced" if i.get("perf_flags") else ""),
            "max_available": loader_of(i) in PERF_MODS_MAX,
            "pre_cmd": i.get("pre_cmd", ""), "post_cmd": i.get("post_cmd", ""), "env": i.get("env", ""),
            "hide_launcher": bool(i.get("hide_launcher")),
            "profiles": len(i.get("profiles") or {})}


def cli_accounts():
    return [a for a in load_json(ACCOUNTS, {}).get("accounts", []) if a.get("type") == "msa"]


def cli_public_account(a):
    return {"key": acct_key(a), "username": a["username"], "uuid": a.get("uuid", "")}


def cli_state():
    cfg = load_json(CONFIG, {})
    accts = cli_accounts()
    cli_emit(type="state", app=APP_NAME, version=APP_VERSION, root=str(ROOT),
             instances=[cli_instance_dict(i) for i in list_instances()],
             accounts=[cli_public_account(a) for a in accts], account=cfg.get("account"),
             curseforge_key=bool(cfg.get("curseforge_key")), accent=cfg.get("accent", "green"),
             theme=cfg.get("theme", "dark"), splash=bool(cfg.get("splash", True)), outro=bool(cfg.get("outro", True)), glass=bool(cfg.get("liquid_glass", True)),
             auto_backup=bool(cfg.get("auto_backup", True)), backups_keep=int(cfg.get("backups_keep", 3)),
             presence=bool(cfg.get("presence")), discord_id=bool(cfg.get("discord_client_id")))


def cli_save_account(acct, make_current=True):
    accts = [a for a in cli_accounts() if acct_key(a) != acct_key(acct)] + [acct]
    save_json(ACCOUNTS, {"accounts": accts}, private=True)
    if make_current:
        cfg = load_json(CONFIG, {})
        cfg["account"] = acct_key(acct)
        save_json(CONFIG, cfg, private=True)


def cli_login():
    auth = MSAuth()
    dc = auth.start_device()
    cli_emit(type="device", user_code=dc.get("user_code", ""), uri=dc.get("verification_uri", ""),
             message=dc.get("message", ""), expires_in=int(dc.get("expires_in", 900)))
    cancel = threading.Event()

    def watch():          # the app closes our stdin (or sends "cancel") to abort
        try:
            while True:
                line = sys.stdin.readline()
                if not line or line.strip() == "cancel":
                    cancel.set()
                    return
        except Exception:  # noqa: BLE001
            cancel.set()
    threading.Thread(target=watch, daemon=True).start()
    acct = auth.minecraft_account(auth.poll_device(dc, cancel))
    cli_save_account(acct)
    cli_emit(type="account", account=cli_public_account(acct))


def cli_pick_account(key=None):
    accts = cli_accounts()
    key = key or load_json(CONFIG, {}).get("account")
    for a in accts:
        if acct_key(a) == key:
            return a
    if accts:
        return accts[0]
    raise IOError("Sign in with your Microsoft account first.")


# --------------------------------------------------------------------------
# Servers (servers.dat), automatic world backups, crash analysis, Discord presence
# --------------------------------------------------------------------------
class _NBT:
    """Tiny NBT reader/writer (uncompressed, big endian) - enough for servers.dat."""
    END, BYTE, SHORT, INT, LONG, FLOAT, DOUBLE, BYTE_ARRAY, STRING, LIST, COMPOUND, INT_ARRAY, LONG_ARRAY = range(13)

    @classmethod
    def loads(cls, data):
        pos = [0]

        def take(n):
            if pos[0] + n > len(data):
                raise ValueError("truncated NBT")
            b = data[pos[0]:pos[0] + n]
            pos[0] += n
            return b

        def string():
            return take(struct.unpack(">H", take(2))[0]).decode("utf-8", "replace")

        def payload(t):
            if t == cls.BYTE:
                return struct.unpack(">b", take(1))[0]
            if t == cls.SHORT:
                return struct.unpack(">h", take(2))[0]
            if t == cls.INT:
                return struct.unpack(">i", take(4))[0]
            if t == cls.LONG:
                return struct.unpack(">q", take(8))[0]
            if t == cls.FLOAT:
                return ("f", struct.unpack(">f", take(4))[0])
            if t == cls.DOUBLE:
                return ("d", struct.unpack(">d", take(8))[0])
            if t == cls.BYTE_ARRAY:
                return ("ba", take(struct.unpack(">i", take(4))[0]))
            if t == cls.STRING:
                return string()
            if t == cls.LIST:
                et = struct.unpack(">b", take(1))[0]
                n = struct.unpack(">i", take(4))[0]
                return ("list", et, [payload(et) for _ in range(max(0, n))])
            if t == cls.COMPOUND:
                out = {}
                while True:
                    ct = struct.unpack(">b", take(1))[0]
                    if ct == cls.END:
                        return ("compound", out)
                    name = string()
                    out[name] = (ct, payload(ct))
            if t == cls.INT_ARRAY:
                n = struct.unpack(">i", take(4))[0]
                return ("ia", [struct.unpack(">i", take(4))[0] for _ in range(n)])
            if t == cls.LONG_ARRAY:
                n = struct.unpack(">i", take(4))[0]
                return ("la", [struct.unpack(">q", take(8))[0] for _ in range(n)])
            raise ValueError("bad NBT tag")

        t = struct.unpack(">b", take(1))[0]
        if t != cls.COMPOUND:
            raise ValueError("not a compound")
        string()
        return payload(t)

    @classmethod
    def dumps(cls, root):
        out = bytearray()

        def s(v):
            b = v.encode("utf-8")
            out.extend(struct.pack(">H", len(b)) + b)

        def payload(t, v):
            if t == cls.BYTE:
                out.extend(struct.pack(">b", v))
            elif t == cls.SHORT:
                out.extend(struct.pack(">h", v))
            elif t == cls.INT:
                out.extend(struct.pack(">i", v))
            elif t == cls.LONG:
                out.extend(struct.pack(">q", v))
            elif t == cls.FLOAT:
                out.extend(struct.pack(">f", v[1]))
            elif t == cls.DOUBLE:
                out.extend(struct.pack(">d", v[1]))
            elif t == cls.BYTE_ARRAY:
                out.extend(struct.pack(">i", len(v[1])) + v[1])
            elif t == cls.STRING:
                s(v)
            elif t == cls.LIST:
                _, et, items = v
                out.extend(struct.pack(">b", et) + struct.pack(">i", len(items)))
                for it in items:
                    payload(et, it)
            elif t == cls.COMPOUND:
                for name, (ct, cv) in v[1].items():
                    out.extend(struct.pack(">b", ct))
                    s(name)
                    payload(ct, cv)
                out.extend(b"\x00")
            elif t == cls.INT_ARRAY:
                out.extend(struct.pack(">i", len(v[1])) + b"".join(struct.pack(">i", x) for x in v[1]))
            elif t == cls.LONG_ARRAY:
                out.extend(struct.pack(">i", len(v[1])) + b"".join(struct.pack(">q", x) for x in v[1]))

        out.extend(b"\x0a\x00\x00")
        payload(cls.COMPOUND, root)
        return bytes(out)


def _servers_path(inst):
    return game_dir_of(inst) / "servers.dat"


def read_servers(inst):
    """-> (root compound, list of server compounds). Missing/bad file = empty list."""
    p = _servers_path(inst)
    try:
        root = _NBT.loads(p.read_bytes())
        entry = root[1].get("servers")
        if entry and entry[0] == _NBT.LIST:
            return root, entry[1][2]
    except (OSError, ValueError, struct.error):
        pass
    return ("compound", {}), []


def _server_view(c):
    g = lambda k: (c[1].get(k) or (0, ""))[1]  # noqa: E731
    return {"name": g("name") if isinstance(g("name"), str) else "", "ip": g("ip") if isinstance(g("ip"), str) else ""}


def list_servers(inst):
    return [_server_view(c) for c in read_servers(inst)[1] if c[0] == "compound"]


def _write_servers(inst, root, items):
    root[1]["servers"] = (_NBT.LIST, ("list", _NBT.COMPOUND, items))
    p = _servers_path(inst)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".dat.tmp")
    tmp.write_bytes(_NBT.dumps(root))
    if p.exists():
        shutil.copyfile(p, p.with_suffix(".dat_old"))
    os.replace(tmp, p)


def add_server(inst, name, ip):
    name, ip = name.strip(), ip.strip()
    if not ip or len(ip) > 255 or any(ch.isspace() for ch in ip):
        raise IOError("Enter a server address like play.example.com")
    root, items = read_servers(inst)
    if any(_server_view(c)["ip"].lower() == ip.lower() for c in items):
        raise IOError("That server is already in the list.")
    items.append(("compound", {"name": (_NBT.STRING, name or ip), "ip": (_NBT.STRING, ip)}))
    _write_servers(inst, root, items)


def remove_server(inst, ip):
    root, items = read_servers(inst)
    keep = [c for c in items if _server_view(c)["ip"].lower() != ip.strip().lower()]
    if len(keep) == len(items):
        raise IOError("That server isn't in the list.")
    _write_servers(inst, root, keep)


def quick_play_args(version, ip):
    """Game arguments that join a server straight away."""
    ip = ip.strip()
    host, port = ip, "25565"
    if ip.startswith("["):                       # [::1]:25565
        h, _, rest = ip[1:].partition("]")
        host, port = h, (rest.lstrip(":") or "25565")
    elif ip.count(":") == 1:
        host, _, port = ip.partition(":")
    m = re.match(r"^1\.(\d+)", str(version))
    if m and int(m.group(1)) < 20:               # before quick play existed
        return ["--server", host, "--port", port if port.isdigit() else "25565"]
    return ["--quickPlayMultiplayer", ip]


_AUTO_STAMP = re.compile(r"-\d{8}-\d{6}\.zip$")


def auto_backup_worlds(inst, log, keep=3, max_bytes=1_500_000_000):
    """Back up worlds that changed since their newest backup; keep only the last `keep` automatic ones."""
    made = []
    bdir = INSTANCES / inst["id"] / "backups"
    for w in list_worlds(inst):
        wdir = game_dir_of(inst) / "saves" / w
        try:
            changed = (wdir / "level.dat").stat().st_mtime
            size = sum(p.stat().st_size for p in wdir.rglob("*") if p.is_file())
        except OSError:
            continue
        mine = [p for p in (bdir.glob("*.zip") if bdir.is_dir() else []) if p.name.startswith(w + "-") and _AUTO_STAMP.search(p.name)
                and p.name[len(w) + 1:-4].replace("-", "").isdigit()]
        newest = max((p.stat().st_mtime for p in mine), default=0)
        if changed <= newest:
            continue
        if size > max_bytes:
            log(f"Skipping the automatic backup of '{w}' (over {max_bytes // 1_000_000_000:.1f} GB).")
            continue
        log(f"Backing up world '{w}'…")
        made.append(backup_world(inst, w))
    tracked = [n for n in inst.get("auto_backups", []) if (bdir / n).exists()] + [p.name for p in made]
    # prune per world so one busy world can't push out another world's backups
    by_world = {}
    for n in tracked:
        by_world.setdefault(_AUTO_STAMP.sub("", n), []).append(n)
    final = []
    for w, names in by_world.items():
        names = sorted(set(names))
        for old in names[:-max(1, keep)]:
            (bdir / old).unlink(missing_ok=True)
        final += names[-max(1, keep):]
    inst["auto_backups"] = final
    return made


def _mod_index(inst):
    """Installed mods -> [{file, name, ids}] by reading each jar's metadata."""
    out = []
    mods = game_dir_of(inst) / "mods"
    if not mods.is_dir():
        return out
    for jar in sorted(mods.glob("*.jar")):
        ids, name, deps, mc = set(), jar.stem, set(), None
        try:
            with zipfile.ZipFile(jar) as z:
                names = set(z.namelist())
                if "fabric.mod.json" in names:
                    meta = json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"))
                    ids.add(str(meta.get("id", "")))
                    name = meta.get("name") or name
                    dep = meta.get("depends") or {}
                    if isinstance(dep, dict):
                        deps = set(dep)
                        mc = dep.get("minecraft")
                elif "quilt.mod.json" in names:
                    meta = json.loads(z.read("quilt.mod.json").decode("utf-8", "replace"))
                    ql = meta.get("quilt_loader", {})
                    ids.add(str(ql.get("id", "")))
                    name = (ql.get("metadata") or {}).get("name") or name
                for toml in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml"):
                    if toml in names:
                        text = z.read(toml).decode("utf-8", "replace")
                        ids.update(re.findall(r'modId\s*=\s*"([^"]+)"', text))
                        m = re.search(r'displayName\s*=\s*"([^"]+)"', text)
                        if m:
                            name = m.group(1)
        except (OSError, zipfile.BadZipFile, ValueError, KeyError):
            pass
        ids.discard("")
        out.append({"file": jar.name, "name": str(name), "ids": ids, "deps": deps, "mc": mc})
    return out


def analyze_crash(inst, text=None):
    """Read the newest crash report (or latest.log) and say what probably went wrong."""
    gd = game_dir_of(inst)
    report = None
    if text is None:
        reports = sorted((gd / "crash-reports").glob("crash-*.txt"), key=lambda p: p.stat().st_mtime, reverse=True) \
            if (gd / "crash-reports").is_dir() else []
        latest = gd / "logs" / "latest.log"
        if reports and time.time() - reports[0].stat().st_mtime < 6 * 3600:
            report = reports[0]
        elif latest.exists():
            report = latest
        if report is not None:
            text = report.read_text("utf-8", "replace")[-400_000:]
    text = text or ""
    low = text.lower()
    mods = _mod_index(inst)
    by_id = {i: m for m in mods for i in m["ids"]}
    issues, suspects = [], {}

    def suspect(mid, reason, weight):
        m = by_id.get(mid)
        if not m:
            return
        s = suspects.setdefault(m["file"], {"file": m["file"], "name": m["name"], "id": mid, "reasons": [], "score": 0})
        if reason not in s["reasons"]:
            s["reasons"].append(reason)
        s["score"] += weight

    if "outofmemoryerror" in low:
        mem = {"kind": "memory", "message": "Minecraft ran out of memory. Give this instance more RAM in its settings."}
        more = suggest_ram(inst)
        if more:
            mem["fixes"] = [{"label": f"Use {more} GB and retry", "args": ["update", inst["id"], "--ram", str(more)]}]
        issues.append(mem)
    if "unsupportedclassversionerror" in low or "class file version" in low:
        issues.append({"kind": "java", "message": "The Java version doesn't match. Leave Java on Automatic in the instance settings."})
    if "exception in thread \"main\"" in low and "noclassdeffounderror" in low and not suspects:
        issues.append({"kind": "mods", "message": "A mod is missing a library it needs."})

    for m in re.finditer(r"Mod '([^']+)' \(([^)]+)\)[^\n]*?requires[^\n]*?of mod ([\w\-.]+)([^\n]*)", text):
        why = "is missing" if "missing" in m.group(4) else "is the wrong version"
        issues.append({"kind": "dependency", "message": f"{m.group(1)} needs the mod '{m.group(3)}', which {why}."})
        suspect(m.group(2), f"needs '{m.group(3)}'", 6)
    for m in re.finditer(r"Mod ID: '([^']+)', Requested by: '([^']+)'[^\n]*?Actual version: '([^']*)'", text):
        issues.append({"kind": "dependency", "message": f"{m.group(2)} needs the mod '{m.group(1)}' (found: {m.group(3)})."})
        suspect(m.group(2), f"needs '{m.group(1)}'", 6)
    for m in re.finditer(r"Suspected Mods?:\s*\n?((?:[^\n]+\n?)+?)(?:\n|\Z)", text):
        for mid in re.findall(r"\(([\w\-.]+)\)", m.group(1)):
            suspect(mid, "named as a suspect in the crash report", 8)
    for m in re.finditer(r"Mixin apply for mod ([\w\-.]+) failed|\[([\w\-.]+?)\.mixins?\.json", text):
        mid = m.group(1) or m.group(2)
        for cand in {mid, mid.replace("_", "-"), mid.replace("-", "_")}:
            suspect(cand, "a mixin from this mod failed", 5)

    trace = [ln for ln in text.splitlines() if ln.lstrip().startswith(("at ", "Caused by", "java.lang", "Description:"))][:250]
    blob = "\n".join(trace).lower()
    for mid in by_id:
        if len(mid) >= 4 and mid not in ("minecraft", "java", "fabric", "forge", "neoforge", "fabricloader"):
            hits = len(re.findall(r"(?<![\w])" + re.escape(mid.lower().replace("-", "_")) + r"(?![\w])", blob.replace("-", "_")))
            if hits:
                suspect(mid, "appears in the error trace", min(4, hits))

    ranked = sorted(suspects.values(), key=lambda s: -s["score"])[:5]
    for s in ranked:
        s.pop("score", None)
        s["reason"] = "; ".join(s.pop("reasons"))
    if not ranked and not issues:
        issues.append({"kind": "unknown", "message": "Couldn't pin this on a specific mod. Try turning off recently added mods."})
    return {"report": str(report) if report else None, "issues": issues[:6], "suspects": ranked}


class DiscordPresence:
    """Minimal Discord Rich Presence over Discord's local IPC. Never raises; shows only the instance and version."""

    def __init__(self, client_id):
        self.client_id = str(client_id).strip()
        self.sock = None
        self.pipe = None

    def _paths(self):
        if os.name == "nt":
            return [r"\\?\pipe\discord-ipc-%d" % i for i in range(10)]
        bases = [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")] + ["/tmp"]
        out = []
        for b in [b for b in bases if b]:
            for sub in ("", "app/com.discordapp.Discord/", "snap.discord/"):
                out += [f"{b.rstrip('/')}/{sub}discord-ipc-{i}" for i in range(10)]
        return out

    def _send(self, op, payload):
        data = json.dumps(payload).encode()
        msg = struct.pack("<II", op, len(data)) + data
        if self.sock:
            self.sock.sendall(msg)
        else:
            self.pipe.write(msg)
            self.pipe.flush()

    def _recv(self):
        def read(n):
            if self.sock:
                buf = b""
                while len(buf) < n:
                    chunk = self.sock.recv(n - len(buf))
                    if not chunk:
                        raise IOError("closed")
                    buf += chunk
                return buf
            return self.pipe.read(n)
        op, n = struct.unpack("<II", read(8))
        return op, json.loads(read(n).decode() or "{}")

    def connect(self):
        import socket
        for path in self._paths():
            try:
                if os.name == "nt":
                    self.pipe = open(path, "r+b", buffering=0)
                else:
                    if not os.path.exists(path):
                        continue
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(3)
                    s.connect(path)
                    self.sock = s
                self._send(0, {"v": 1, "client_id": self.client_id})
                self._recv()
                return True
            except (OSError, ValueError, struct.error):
                self.close()
        return False

    def set(self, details, state, start):
        try:
            self._send(1, {"cmd": "SET_ACTIVITY", "nonce": str(uuid.uuid4()),
                           "args": {"pid": os.getpid(), "activity": {
                               "details": details[:120], "state": state[:120], "timestamps": {"start": int(start)}}}})
            self._recv()
        except (OSError, ValueError, struct.error, AttributeError):
            pass

    def close(self):
        for h in (self.sock, self.pipe):
            try:
                if h:
                    h.close()
            except OSError:
                pass
        self.sock = self.pipe = None


# --------------------------------------------------------------------------
# Launch checks, support bundle, mod list share codes
# --------------------------------------------------------------------------
def physical_ram_gb():
    try:
        if OS == "osx":
            return int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout) / 2 ** 30
        if OS == "linux":
            for ln in Path("/proc/meminfo").read_text().splitlines():
                if ln.startswith("MemTotal:"):
                    return int(ln.split()[1]) / 2 ** 20
        if OS == "windows":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = _MS()
            st.dwLength = ctypes.sizeof(_MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullTotalPhys / 2 ** 30
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _vt(text):
    nums = [int(x) for x in re.findall(r"\d+", str(text).split("-")[0])][:3]
    if not nums:
        raise ValueError("no version")
    return tuple(nums + [0] * (3 - len(nums)))


def mc_satisfies(expr, version):
    """Does Minecraft `version` match a Fabric-style `depends.minecraft` expression? Unknown forms count as yes."""
    try:
        v = _vt(version)
        if isinstance(expr, list):
            return any(mc_satisfies(e, version) for e in expr)
        expr = str(expr).strip()
        if expr in ("", "*"):
            return True
        for alt in expr.split("||"):
            ok = True
            for clause in alt.split():
                m = re.match(r"^(>=|<=|>|<|=|~|\^)?(.+)$", clause)
                op, val = m.group(1) or "=", m.group(2)
                if "x" in val.lower() or "*" in val:
                    pre = [int(p) for p in re.split(r"\.", val) if p.isdigit()]
                    ok = ok and tuple(v[:len(pre)]) == tuple(pre)
                    continue
                t = _vt(val)
                if op == ">=":
                    ok = ok and v >= t
                elif op == ">":
                    ok = ok and v > t
                elif op == "<=":
                    ok = ok and v <= t
                elif op == "<":
                    ok = ok and v < t
                elif op == "~":
                    ok = ok and v >= t and v[:2] == t[:2]
                elif op == "^":
                    ok = ok and v >= t and v[0] == t[0]
                else:
                    ok = ok and v == t
            if ok:
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


def required_java_major(version):
    try:
        v = _vt(version)
    except ValueError:
        return 8
    if v[0] >= 26:
        return 25
    if v >= (1, 20, 5):
        return 21
    if v >= (1, 18, 0):
        return 17
    if v >= (1, 17, 0):
        return 16
    return 8


def launch_checks(inst):
    """Problems worth knowing about before playing: [{id, level, message, fixes:[{label, args}]}]."""
    out = []
    iid = inst["id"]
    try:
        jp = (inst.get("java") or "").strip()
        need = required_java_major(inst["version"])
        if jp:
            m = java_major(jp)
            if not m:
                out.append({"id": "java", "level": "warn", "message": "The Java you chose for this instance doesn't work.",
                            "fixes": [{"label": "Use automatic Java", "args": ["update", iid, "--java="]}]})
            elif (m != 8) if need <= 8 else (m < need):
                out.append({"id": "java", "level": "warn",
                            "message": f"This instance uses Java {m}, but Minecraft {inst['version']} needs Java {need} or newer.",
                            "fixes": [{"label": "Use automatic Java", "args": ["update", iid, "--java="]}]})
        total = physical_ram_gb()
        ram = int(inst.get("ram_gb", 4))
        if total and ram > total * 0.75:
            half = max(2, int(total // 2))
            out.append({"id": "ram", "level": "warn",
                        "message": f"{ram} GB is most of this computer's {total:.0f} GB of memory. The game and your system may slow down.",
                        "fixes": [{"label": f"Use {half} GB", "args": ["update", iid, "--ram", str(half)]}]})
        mods = _mod_index(inst)
        if len(mods) > 30 and ram < 4 and (not total or total >= 8):
            out.append({"id": "ram-low", "level": "info",
                        "message": f"{len(mods)} mods usually want at least 4 GB of memory (this instance has {ram} GB).",
                        "fixes": [{"label": "Use 4 GB", "args": ["update", iid, "--ram", "4"]}]})
        # two jars for the same mod
        owners = {}
        for m in mods:
            for mid in m["ids"]:
                owners.setdefault(mid, []).append(m)
        for mid, ms in owners.items():
            files = sorted({m["file"] for m in ms})
            if len(files) > 1 and mid not in ("minecraft", "java"):
                out.append({"id": "dupe:" + mid, "level": "warn",
                            "message": f"{ms[0]['name']} is installed twice ({', '.join(files)}). Two copies usually crash the game.",
                            "fixes": [{"label": f"Turn off {files[-1]}",
                                       "args": ["content-toggle", iid, "--kind", "mods", "--file", files[-1]]}]})
        # Fabric API missing
        if loader_of(inst) in ("fabric", "quilt") and "fabric-api" not in owners and "quilted_fabric_api" not in owners:
            needers = [m["name"] for m in mods if m.get("deps", set()) & {"fabric-api", "fabric"}]
            if needers:
                out.append({"id": "fabric-api", "level": "warn",
                            "message": f"{len(needers)} mod(s) need Fabric API, which isn't installed ({', '.join(needers[:3])}).",
                            "fixes": [{"label": "Install Fabric API",
                                       "args": ["content-install", iid, "--kind", "mods", "--project", "P7dR8mSH", "--source", "modrinth"]}]})
        # mods built for other Minecraft versions
        if re.match(r"^\d+\.\d+(\.\d+)?$", str(inst["version"])):
            wrong = [m for m in mods if m.get("mc") is not None and not mc_satisfies(m["mc"], inst["version"])]
            if wrong:
                out.append({"id": "mc-mismatch", "level": "warn",
                            "message": f"{len(wrong)} mod(s) say they don't support Minecraft {inst['version']}: "
                                       + ", ".join(m["name"] for m in wrong[:4]) + ("…" if len(wrong) > 4 else "") + ".",
                            "fixes": [{"label": f"Turn off {m['name']}",
                                       "args": ["content-toggle", iid, "--kind", "mods", "--file", m["file"]]} for m in wrong[:3]]})
        try:
            free = shutil.disk_usage(ROOT).free / 2 ** 30
            if free < 2:
                out.append({"id": "disk", "level": "warn", "message": f"Only {free:.1f} GB of disk space is free. The game may fail to start.",
                            "fixes": []})
        except OSError:
            pass
    except Exception as e:  # noqa: BLE001  (a broken check must never stop you playing)
        out.append({"id": "check-error", "level": "info", "message": f"Couldn't finish the checks: {e}", "fixes": []})
    return out


_SECRET_PATTERNS = [
    (re.compile(r"(--accessToken\s+)\S+", re.I), r"\1<redacted>"),
    (re.compile(r"(access_?token[\"'=: ]+)[A-Za-z0-9._\-]{12,}", re.I), r"\1<redacted>"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"), "<token>"),
    (re.compile(r"(Setting user:\s*)\S+"), r"\1<name>"),
    (re.compile(r"(--username\s+)\S+"), r"\1<name>"),
    (re.compile(r"(--uuid\s+)\S+"), r"\1<uuid>"),
]


def redact(text):
    try:
        home = str(Path.home())
        if home and len(home) > 3:
            text = text.replace(home, "~")
    except RuntimeError:
        pass
    for pat, rep in _SECRET_PATTERNS:
        text = pat.sub(rep, text)
    return text


def make_support_bundle(inst, dest):
    """A zip with logs, settings and mod list for asking for help. Never includes accounts or tokens."""
    gd = game_dir_of(inst)
    info = [f"Spectra {APP_VERSION}", f"OS: {platform.platform()}  ({platform.machine()})",
            f"Python: {platform.python_version()}", f"Memory: {physical_ram_gb():.1f} GB",
            f"Instance: {inst['name']}  ·  Minecraft {inst['version']}  ·  {loader_label(inst)}",
            f"RAM setting: {inst.get('ram_gb', 4)} GB", f"Java setting: {inst.get('java') or 'automatic'}",
            f"JVM args: {inst.get('jvm_args') or '(none)'}", ""]
    jp = (inst.get("java") or "").strip()
    if jp:
        info.append(f"Chosen Java reports major version: {java_major(jp)}")
    managed = RUNTIME / str(required_java_major(inst["version"]))
    if managed.exists():
        j = find_java_in(managed)
        info.append(f"Spectra's own Java {required_java_major(inst['version'])}: {j} (major {java_major(j) if j else '?'})")
    info.append("")
    info.append("Launch checks:")
    for c in launch_checks(inst):
        info.append(f" - [{c['level']}] {c['message']}")
    mods = []
    mdir = gd / "mods"
    if mdir.is_dir():
        for p in sorted(mdir.iterdir()):
            if p.suffix == ".jar" or p.name.endswith(".jar.disabled"):
                mods.append(p.name)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("info.txt", redact("\n".join(info)))
        z.writestr("mods.txt", "\n".join(mods) or "(no mods)")
        keep = {k: inst.get(k) for k in ("name", "version", "loader", "loader_version", "ram_gb", "java", "jvm_args", "perf_flags")}
        z.writestr("instance.json", redact(json.dumps(keep, indent=2)))
        latest = gd / "logs" / "latest.log"
        if latest.exists():
            lines = latest.read_text("utf-8", "replace").splitlines()[-2500:]
            z.writestr("latest.log", redact("\n".join(lines)))
        reports = sorted((gd / "crash-reports").glob("crash-*.txt"), key=lambda p: p.stat().st_mtime, reverse=True) \
            if (gd / "crash-reports").is_dir() else []
        if reports:
            z.writestr(reports[0].name, redact(reports[0].read_text("utf-8", "replace")[-300_000:]))
    return dest


def modlist_code(inst):
    items = []
    for pid in inst.get("mods", {}):
        pid = str(pid)
        items.append({"s": "cf", "p": pid[3:]} if pid.startswith("cf:") else {"s": "mr", "p": pid})
    data = {"v": 1, "n": inst["name"], "mc": inst["version"], "l": loader_of(inst), "m": items}
    raw = zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 9)
    return "SPMOD1:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def modlist_parse(text):
    text = text.strip()
    if os.path.isfile(text):
        text = Path(text).read_text("utf-8", "replace").strip()
    if not text.startswith("SPMOD1:"):
        raise IOError("That isn't a Spectra mod list code.")
    body = text[7:].strip()
    try:
        d = zlib.decompressobj()
        raw = d.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)), 1_000_000)
        data = json.loads(raw.decode())
    except Exception as e:  # noqa: BLE001
        raise IOError("That mod list code is damaged.") from e
    if data.get("v") != 1 or data.get("l") not in LOADERS or not re.match(r"^[\w.\-]{1,32}$", str(data.get("mc", ""))):
        raise IOError("That mod list isn't something this version of Spectra understands.")
    if not isinstance(data.get("m"), list) or len(data["m"]) > 400:
        raise IOError("That mod list is too large.")
    return data


def import_modlist(text, name, log):
    data = modlist_parse(text)
    name = (name or data.get("n") or "Imported mods").strip()[:60] or "Imported mods"
    inst = {"id": new_instance_id(name), "name": name, "version": data["mc"], "loader": data["l"], "ram_gb": 4,
            "java": "", "jvm_args": "", "auto_fabric_api": data["l"] == "fabric", "mods": {}}
    save_instance(inst)
    mods_dir = game_dir_of(inst) / "mods"
    mods_dir.mkdir(parents=True, exist_ok=True)
    seen, skipped = set(), 0
    for it in data["m"]:
        pid = str(it.get("p", "")) if isinstance(it, dict) else ""
        if it.get("s") == "mr" and re.match(r"^[A-Za-z0-9]{8}$", pid):
            try:
                install_project(inst["version"], pid, mods_dir, inst["mods"], log, seen, loader_of(inst))
            except Exception as e:  # noqa: BLE001
                log(f"WARNING: couldn't install {pid}: {e}")
                skipped += 1
        else:
            skipped += 1
    if skipped:
        log(f"{skipped} mod(s) couldn't be installed (CurseForge mods and unavailable ones are skipped).")
    save_instance(inst)
    return inst


# --------------------------------------------------------------------------
# Hosting your own servers, live server status, folder sync
# --------------------------------------------------------------------------
HOSTED = ROOT / "hosted_servers"
HOST_KINDS = {"vanilla": "Vanilla", "fabric": "Fabric", "paper": "Paper"}
HOST_PROPS = {  # editable server.properties keys -> validator
    "server-port": r"\d{2,5}", "motd": r"[^\r\n]{0,120}", "max-players": r"\d{1,4}",
    "difficulty": r"peaceful|easy|normal|hard", "gamemode": r"survival|creative|adventure|spectator",
    "online-mode": r"true|false", "pvp": r"true|false", "white-list": r"true|false",
    "view-distance": r"\d{1,2}", "level-seed": r"[^\r\n]{0,64}", "hardcore": r"true|false",
    "enable-command-block": r"true|false", "allow-flight": r"true|false", "spawn-protection": r"\d{1,3}",
}
PAPER_API = "https://api.papermc.io/v2/projects/paper"


def _host_dir(sid):
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", str(sid)):
        raise IOError("Unknown server.")
    d = HOSTED / sid
    if not (d / "server.json").is_file():
        raise IOError("That server doesn't exist.")
    return d


def host_load(sid):
    d = _host_dir(sid)
    return load_json(d / "server.json", {})


def host_save(sid, data):
    d = HOSTED / sid
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "server.json.tmp"
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, d / "server.json")


def host_versions(kind):
    """Minecraft versions you can host for this server type, newest first."""
    if kind == "vanilla":
        vs = [v["id"] for v in get_json(MANIFEST_URL)["versions"] if v["type"] == "release"]
    elif kind == "fabric":
        vs = [v["version"] for v in get_json(f"{FABRIC_META}/versions/game") if v.get("stable")]
    elif kind == "paper":
        vs = list(reversed(get_json(PAPER_API)["versions"]))
        vs = [v for v in vs if re.fullmatch(r"\d+\.\d+(\.\d+)?", v)]
    else:
        raise IOError("Unknown server type.")
    return vs[:60]


def host_jar_source(kind, mc):
    """-> (url, sha1 or None, sha256 or None, description)."""
    if kind == "vanilla":
        entry = next((v for v in get_json(MANIFEST_URL)["versions"] if v["id"] == mc), None)
        if not entry:
            raise IOError(f"Minecraft {mc} wasn't found.")
        srv = get_json(entry["url"]).get("downloads", {}).get("server")
        if not srv:
            raise IOError(f"Minecraft {mc} has no server download.")
        return srv["url"], srv.get("sha1"), None, f"Vanilla {mc}"
    if kind == "fabric":
        loaders = get_json(f"{FABRIC_META}/versions/loader/{mc}")
        if not loaders:
            raise IOError(f"Fabric doesn't support Minecraft {mc} yet.")
        pick = next((l for l in loaders if l["loader"].get("stable")), loaders[0])["loader"]["version"]
        installers = get_json(f"{FABRIC_META}/versions/installer")
        inst_v = next((i for i in installers if i.get("stable")), installers[0])["version"]
        return f"{FABRIC_META}/versions/loader/{mc}/{pick}/{inst_v}/server/jar", None, None, f"Fabric {pick} for {mc}"
    if kind == "paper":
        builds = get_json(f"{PAPER_API}/versions/{mc}/builds").get("builds", [])
        stable = [b for b in builds if b.get("channel") == "default"] or builds
        if not stable:
            raise IOError(f"Paper has no build for Minecraft {mc}.")
        b = stable[-1]
        app = b["downloads"]["application"]
        return (f"{PAPER_API}/versions/{mc}/builds/{b['build']}/downloads/{app['name']}", None, app.get("sha256"),
                f"Paper build {b['build']} for {mc}")
    raise IOError("Unknown server type.")


def host_create(name, kind, mc, ram_gb=2, port=25565, accept_eula=False, log=lambda *_: None):
    if kind not in HOST_KINDS:
        raise IOError("Unknown server type.")
    if not re.fullmatch(r"[\w.\-]{1,32}", str(mc)):
        raise IOError("Invalid Minecraft version.")
    port = int(port)
    if not 1024 <= port <= 65535:
        raise IOError("Choose a port between 1024 and 65535.")
    name = (name or "").strip()[:50] or f"{HOST_KINDS[kind]} {mc}"
    sid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "server"
    base, n = sid, 1
    while (HOSTED / sid).exists():
        n += 1
        sid = f"{base}-{n}"
    url, sha1, sha256, desc = host_jar_source(kind, mc)
    d = HOSTED / sid
    d.mkdir(parents=True)
    try:
        log(f"Downloading {desc}...")
        jar = d / "server.jar"
        download(url, jar, sha1)
        if sha256 and hashlib.sha256(jar.read_bytes()).hexdigest() != sha256:
            raise IOError("The downloaded server file didn't match its checksum, so it was discarded.")
        (d / "server.properties").write_text(f"server-port={port}\nmotd={name}\n")
        (d / "eula.txt").write_text("eula=true\n" if accept_eula else "eula=false\n")
        host_save(sid, {"id": sid, "name": name, "kind": kind, "version": mc, "ram_gb": max(1, min(64, int(ram_gb))),
                        "port": port, "created": int(time.time()), "jar": desc})
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return host_load(sid)


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def host_running(sid):
    run = load_json(_host_dir(sid) / "run.json", {})
    if run.get("pid") and pid_alive(run["pid"]):
        return True
    (HOSTED / sid / "run.json").unlink(missing_ok=True)
    return False


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


def host_eula_ok(sid):
    try:
        return "eula=true" in (_host_dir(sid) / "eula.txt").read_text().lower().replace(" ", "")
    except OSError:
        return False


def host_view(sid, ping=True):
    s = host_load(sid)
    run = host_running(sid)
    out = {**s, "running": run, "eula": host_eula_ok(sid), "lan_ip": lan_ip(), "players": None, "max_players": None,
           "props": host_props(sid)}
    if run and ping:
        try:
            st = server_status("127.0.0.1", int(s["port"]), 0.6)
            out["players"], out["max_players"] = st["online"], st["max"]
        except Exception:  # noqa: BLE001  (still starting up)
            out["starting"] = True
    return out


def host_list():
    out = []
    for p in sorted(HOSTED.glob("*/server.json")) if HOSTED.is_dir() else []:
        try:
            out.append(host_view(p.parent.name))
        except Exception:  # noqa: BLE001
            pass
    return out


def host_props(sid):
    path = _host_dir(sid) / "server.properties"
    vals = {}
    if path.is_file():
        for ln in path.read_text("utf-8", errors="replace").splitlines():
            if "=" in ln and not ln.startswith("#"):
                k, v = ln.split("=", 1)
                if k in HOST_PROPS:
                    vals[k] = v
    return vals


def host_set_props(sid, changes):
    if host_running(sid):
        raise IOError("Stop the server before changing its settings.")
    path = _host_dir(sid) / "server.properties"
    for k, v in changes.items():
        if k not in HOST_PROPS or not re.fullmatch(HOST_PROPS[k], str(v)):
            raise IOError(f"'{v}' isn't a valid value for {k}.")
    lines = path.read_text("utf-8", errors="replace").splitlines() if path.is_file() else []
    left = {k: str(v) for k, v in changes.items()}
    for i, ln in enumerate(lines):
        k = ln.split("=", 1)[0]
        if k in left and "=" in ln:
            lines[i] = f"{k}={left.pop(k)}"
    lines += [f"{k}={v}" for k, v in left.items()]
    path.write_text("\n".join(lines) + "\n", "utf-8")
    if "server-port" in changes:
        s = host_load(sid)
        s["port"] = int(changes["server-port"])
        host_save(sid, s)


def host_update(sid, name=None, ram_gb=None, accept_eula=None):
    s = host_load(sid)
    if name is not None:
        s["name"] = str(name).strip()[:50] or s["name"]
    if ram_gb is not None:
        s["ram_gb"] = max(1, min(64, int(ram_gb)))
    host_save(sid, s)
    if accept_eula is not None:
        (HOSTED / sid / "eula.txt").write_text("eula=true\n" if accept_eula else "eula=false\n")


def _port_free(port):
    s = socket.socket()
    try:
        s.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _self_cmd(*args):
    return [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) + ["--cli"] + list(args)


def host_start(sid, log=lambda *_: None):
    s = host_load(sid)
    d = HOSTED / sid
    if host_running(sid):
        raise IOError("This server is already running.")
    if not host_eula_ok(sid):
        raise IOError("You need to accept the Minecraft EULA before the server can start.")
    if not _port_free(s["port"]):
        raise IOError(f"Port {s['port']} is already in use. Pick another port in the server's settings.")
    core = Core(log, lambda *_: None)
    java = core.ensure_java(required_java_major(s["version"]), "")      # downloads the right Java if needed
    (d / "console.log").write_bytes(b"")
    (d / "console-in.txt").write_bytes(b"")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | NOWIN      # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen(_self_cmd("host-run", sid, "--java=" + java), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(d), **kw)
    (d / "run.json").write_text(json.dumps({"pid": p.pid, "started": int(time.time())}))
    log(f"Starting {s['name']}...")


def host_run(sid, java):
    """Supervisor process: keeps the server alive, feeds it console commands, and cleans up when it exits."""
    s = host_load(sid)
    d = HOSTED / sid
    out = open(d / "console.log", "ab", buffering=0)
    cmd = [java, f"-Xmx{int(s['ram_gb'])}G", "-Xms512M", "-jar", "server.jar", "nogui"]
    proc = subprocess.Popen(cmd, cwd=str(d), stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, creationflags=NOWIN)
    (d / "run.json").write_text(json.dumps({"pid": os.getpid(), "child": proc.pid, "started": int(time.time())}))
    offset, stopping = 0, None
    while proc.poll() is None:
        try:
            with open(d / "console-in.txt", "rb") as f:
                f.seek(offset)
                data = f.read()
                offset += len(data)
        except OSError:
            data = b""
        for line in data.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.lower() in ("stop", "/stop"):
                stopping = stopping or time.time()
            try:
                proc.stdin.write((line + "\n").encode())
                proc.stdin.flush()
            except OSError:
                pass
        if stopping and time.time() - stopping > 60:
            proc.terminate()
        time.sleep(0.3)
    s = host_load(sid)
    s["last_exit"] = proc.returncode
    s["last_run"] = int(time.time())
    host_save(sid, s)
    (d / "run.json").unlink(missing_ok=True)
    return proc.returncode


def host_command(sid, text):
    if not host_running(sid):
        raise IOError("The server isn't running.")
    text = " ".join(str(text).split())[:300]
    if text:
        with open(_host_dir(sid) / "console-in.txt", "ab") as f:
            f.write((text + "\n").encode())


def host_stop(sid):
    host_command(sid, "stop")


def host_console(sid, since=0):
    path = _host_dir(sid) / "console.log"
    if not path.is_file():
        return [], 0
    size = path.stat().st_size
    since = int(since)
    if since < 0 or since > size:
        since = 0
    if size - since > 200_000:
        since = size - 200_000
    with open(path, "rb") as f:
        f.seek(since)
        data = f.read()
    return data.decode("utf-8", "replace").splitlines(), since + len(data)


def host_delete(sid):
    if host_running(sid):
        raise IOError("Stop the server before deleting it.")
    shutil.rmtree(_host_dir(sid))


# ---- live status of any server (Server List Ping) -----------------------------------------------------
def _varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _read_varint(sock):
    n = 0
    for i in range(5):
        b = sock.recv(1)
        if not b:
            raise IOError("Connection closed.")
        n |= (b[0] & 0x7F) << (7 * i)
        if not b[0] & 0x80:
            return n
    raise IOError("Bad reply.")


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise IOError("Connection closed.")
        buf += chunk
    return buf


def _flatten_motd(d):
    if isinstance(d, str):
        return d
    if isinstance(d, list):
        return "".join(_flatten_motd(x) for x in d)
    if isinstance(d, dict):
        return str(d.get("text", "")) + "".join(_flatten_motd(x) for x in d.get("extra", []))
    return ""


def server_status(address, port=None, timeout=3.0):
    host = str(address).strip()
    if port is None:
        if host.count(":") == 1:
            host, p = host.split(":")
            port = int(p)
        else:
            port = 25565
    t0 = time.time()
    with socket.create_connection((host, int(port)), timeout) as s:
        s.settimeout(timeout)
        hb = host.encode()
        body = b"\x00" + _varint(767) + _varint(len(hb)) + hb + int(port).to_bytes(2, "big") + _varint(1)
        s.sendall(_varint(len(body)) + body + b"\x01\x00")
        _read_varint(s)
        if _read_varint(s) != 0:
            raise IOError("Unexpected reply.")
        ln = _read_varint(s)
        if ln > 1_000_000:
            raise IOError("Reply too large.")
        data = json.loads(_recv_exact(s, ln).decode("utf-8", "replace"))
        ping = None
        try:
            t1 = time.time()
            s.sendall(b"\x09\x01" + int(t1 * 1000).to_bytes(8, "big"))
            _read_varint(s)
            _read_varint(s)
            _recv_exact(s, 8)
            ping = int((time.time() - t1) * 1000)
        except Exception:  # noqa: BLE001
            ping = int((time.time() - t0) * 1000)
    pl = data.get("players") or {}
    return {"online": int(pl.get("online", 0)), "max": int(pl.get("max", 0)), "ping": ping,
            "version": str((data.get("version") or {}).get("name", "")), "motd": _flatten_motd(data.get("description", ""))[:200]}


# ---- sync instance lists through a folder (Dropbox, iCloud Drive, a USB stick...) -------------------
def sync_push(folder, log=lambda *_: None):
    dest = Path(folder).expanduser() / "Spectra-sync"
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for inst in list_instances():
        try:
            code = modlist_code(inst)
        except Exception:  # noqa: BLE001
            continue
        (dest / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', inst['id'])}.json").write_text(
            json.dumps({"name": inst["name"], "mc": inst["version"], "loader": inst["loader"], "code": code,
                        "updated": int(time.time())}))
        n += 1
    log(f"Saved {n} instance list(s) to {dest}.")
    return n


def sync_pull(folder, log=lambda *_: None):
    src = Path(folder).expanduser() / "Spectra-sync"
    if not src.is_dir():
        raise IOError("No Spectra sync data was found in that folder.")
    have = {i["name"].lower() for i in list_instances()}
    made = 0
    for p in sorted(src.glob("*.json")):
        try:
            d = json.loads(p.read_text())
            if str(d["name"]).lower() in have:
                continue
            log(f"Recreating {d['name']}...")
            import_modlist(d["code"], d["name"], log)
            made += 1
        except Exception as e:  # noqa: BLE001
            log(f"WARNING: skipped {p.name}: {e}")
    return made


# ---- mod compatibility check ----------------------------------------------------------------------------
def mod_compat(mc, loader, project_id):
    """Will this Modrinth project work on this Minecraft version and loader, and what must be installed with it?"""
    if not re.fullmatch(r"[A-Za-z0-9]{8}", str(project_id)):
        raise IOError("Invalid project.")
    vers = http_json(f"https://api.modrinth.com/v2/project/{project_id}/version?game_versions="
                     + urllib.parse.quote(json.dumps([mc])) + "&loaders=" + urllib.parse.quote(json.dumps([loader])))
    if not vers:
        return {"ok": False, "reason": f"No version of this mod supports Minecraft {mc} on {LOADERS.get(loader, loader)}.",
                "required": []}
    v = vers[0]
    req = [d["project_id"] for d in v.get("dependencies", []) if d.get("dependency_type") == "required" and d.get("project_id")]
    inc = [d["project_id"] for d in v.get("dependencies", []) if d.get("dependency_type") == "incompatible" and d.get("project_id")]
    return {"ok": True, "version": v.get("version_number", ""), "required": req, "incompatible": inc}


def cli_hosts():
    cli_emit(type="hosted_servers", servers=host_list())


def cli_launch_check(iid):
    cli_emit(type="checks", checks=launch_checks(cli_inst(iid)))


# --------------------------------------------------------------------------
# Modpack updates, mod profiles, world tools, desktop update check
# --------------------------------------------------------------------------
def modrinth_lookup_by_file(path):
    """Which Modrinth project/version is this .mrpack? None when it isn't a Modrinth-hosted file."""
    try:
        h = hashlib.sha1(Path(path).read_bytes()).hexdigest()
        v = get_json(f"{MODRINTH}/version_file/{h}?algorithm=sha1")
        return {"project": v["project_id"], "version_id": v["id"], "version_number": v.get("version_number", "")}
    except Exception:  # noqa: BLE001
        return None


def check_pack_update(inst):
    """Is there a newer release of the Modrinth pack this instance came from?"""
    mp = inst.get("modpack") or {}
    if mp.get("source") != "modrinth" or not mp.get("project") or not mp.get("version_id"):
        return {"supported": False, "available": False}
    versions = get_json(f"{MODRINTH}/project/{mp['project']}/version")
    if not versions:
        return {"supported": True, "available": False, "current": mp.get("version_number", "")}
    latest = pick_version(versions)
    cur = next((v for v in versions if v["id"] == mp["version_id"]), None)
    same = latest["id"] == mp["version_id"]
    newer = not cur or (latest.get("date_published", "") > cur.get("date_published", ""))
    if same or not newer:
        return {"supported": True, "available": False, "current": mp.get("version_number", "")}
    games = latest.get("game_versions") or []
    return {"supported": True, "available": True, "current": mp.get("version_number", ""),
            "latest": latest.get("version_number", ""), "latest_id": latest["id"],
            "notes": (latest.get("changelog") or "")[:2000],
            "mc_changed": bool(games) and inst["version"] not in games, "mc": games[-1] if games else ""}


def _fetch_pack_files(gdir, files, progress=None):
    jobs = [(f["downloads"], _safe_dest(gdir, f["path"]), f.get("hashes", {}).get("sha1"), f.get("fileSize")) for f in files]

    def fetch(job):
        urls, dest, sha1, size = job
        last = None
        for u in urls:
            try:
                download(u, dest, sha1, size)
                return
            except Exception as e:  # noqa: BLE001
                last = e
        raise IOError(f"Could not download {dest.name}: {last}")
    done = 0
    with ThreadPoolExecutor(8) as ex:
        for fut in as_completed([ex.submit(fetch, j) for j in jobs]):
            fut.result()
            done += 1
            if progress and (done % 3 == 0 or done == len(jobs)):
                progress(done, len(jobs), "Modpack files")


def update_modpack(inst, log, progress=None):
    """Move an installed Modrinth pack to its newest release. Worlds, screenshots, options and mods you
    added yourself are left alone; everything it replaces is saved to pack-backups first."""
    info = check_pack_update(inst)
    if not info.get("available"):
        raise IOError("This pack is already up to date.")
    ver = get_json(f"{MODRINTH}/version/{info['latest_id']}")
    f = next((x for x in ver["files"] if x["filename"].endswith(".mrpack")), None)
    if not f:
        raise IOError("The newest version isn't in the Modrinth (.mrpack) format.")
    dest = ROOT / "packs" / f["filename"]
    download(f["url"], dest, f["hashes"].get("sha1"), f.get("size"))
    gdir = game_dir_of(inst)
    mp = inst.setdefault("modpack", {})
    cfg = load_json(CONFIG, {})
    try:
        auto_backup_worlds(inst, log, keep=int(cfg.get("backups_keep", 3)))
    except Exception as e:  # noqa: BLE001
        log(f"WARNING: world backup skipped: {e}")
    bdir = INSTANCES / inst["id"] / "pack-backups"
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    snap = bdir / f"before-{re.sub(r'[^A-Za-z0-9._-]+', '_', mp.get('version_number') or 'old')}-{stamp}.zip"
    with zipfile.ZipFile(snap, "w", zipfile.ZIP_DEFLATED) as z:
        for sub in ("mods", "config", "resourcepacks", "shaderpacks"):
            for p in (gdir / sub).rglob("*") if (gdir / sub).is_dir() else []:
                if p.is_file():
                    z.write(p, str(p.relative_to(gdir)).replace("\\", "/"))
    with zipfile.ZipFile(dest) as z:
        idx = json.loads(z.read("modrinth.index.json"))
        deps = idx.get("dependencies", {})
        files = [x for x in idx.get("files", []) if (x.get("env") or {}).get("client") != "unsupported"]
        new_paths = {x["path"] for x in files}
        log(f"Updating '{inst['name']}' to {info['latest']}...")
        disabled = set()
        for old in mp.get("files", []):
            p = _safe_dest(gdir, old)
            if old not in new_paths:
                p.unlink(missing_ok=True)
                p.with_name(p.name + ".disabled").unlink(missing_ok=True)
            elif p.with_name(p.name + ".disabled").exists():
                p.with_name(p.name + ".disabled").unlink(missing_ok=True)
                disabled.add(old)
        _fetch_pack_files(gdir, files, progress)
        for old in disabled:            # you had turned this one off; keep it off
            p = _safe_dest(gdir, old)
            if p.exists():
                p.rename(p.with_name(p.name + ".disabled"))
        keep = {"options.txt", "servers.dat"}
        for prefix in ("overrides/", "client-overrides/"):
            for entry in z.infolist():
                if entry.filename.startswith(prefix) and not entry.is_dir():
                    rel = entry.filename[len(prefix):]
                    out = _safe_dest(gdir, rel)
                    if rel in keep and out.exists():
                        continue
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(entry) as src, open(out, "wb") as dst:
                        shutil.copyfileobj(src, dst)
    if deps.get("minecraft"):
        inst["version"] = deps["minecraft"]
    for key, name in (("fabric-loader", "fabric"), ("quilt-loader", "quilt"), ("forge", "forge"), ("neoforge", "neoforge")):
        if key in deps:
            inst["loader"], inst["loader_version"] = name, deps[key]
    mp.update(version=idx.get("versionId", ""), version_id=info["latest_id"], version_number=info["latest"],
              files=[x["path"] for x in files])
    save_instance(inst)
    log(f"'{inst['name']}' is now on {info['latest']}.")
    return inst


# ---- mod profiles ------------------------------------------------------------------------------
def _profile_scan(inst):
    d = game_dir_of(inst) / "mods"
    on, off = [], []
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.name.endswith(".jar"):
                on.append(p.name)
            elif p.name.endswith(".jar.disabled"):
                off.append(p.name[:-len(".disabled")])
    return on, off


def profile_list(inst):
    return [{"name": n, "on": len(p.get("on", [])), "off": len(p.get("off", []))}
            for n, p in sorted((inst.get("profiles") or {}).items())]


def profile_save(inst, name):
    name = (name or "").strip()[:40]
    if not name:
        raise IOError("Give the profile a name.")
    profiles = inst.setdefault("profiles", {})
    if name not in profiles and len(profiles) >= 30:
        raise IOError("That's the maximum of 30 profiles. Delete one first.")
    on, off = _profile_scan(inst)
    profiles[name] = {"on": on, "off": off}
    save_instance(inst)


def profile_apply(inst, name):
    prof = (inst.get("profiles") or {}).get(name)
    if not prof:
        raise IOError("That profile no longer exists.")
    d = game_dir_of(inst) / "mods"
    changed = 0
    for fn in prof.get("on", []):
        off = d / (fn + ".disabled")
        if off.exists() and not (d / fn).exists():
            off.rename(d / fn)
            changed += 1
    for fn in prof.get("off", []):
        on = d / fn
        if on.exists() and not (d / (fn + ".disabled")).exists():
            on.rename(d / (fn + ".disabled"))
            changed += 1
    return changed


def profile_delete(inst, name):
    if name in (inst.get("profiles") or {}):
        del inst["profiles"][name]
        save_instance(inst)


# ---- world tools ---------------------------------------------------------------------------------
def _read_level(path):
    import gzip
    return _NBT.loads(gzip.decompress(Path(path).read_bytes()))


def _nbt_get(comp, *names):
    cur = comp
    for n in names:
        if not isinstance(cur, tuple) or cur[0] != "compound" or n not in cur[1]:
            return None
        cur = cur[1][n][1]
    return cur


def world_info(inst, world):
    wdir = game_dir_of(inst) / "saves" / Path(world).name
    lvl = wdir / "level.dat"
    if not lvl.is_file():
        raise IOError("That world no longer exists.")
    out = {"folder": wdir.name, "name": wdir.name, "seed": None, "gamemode": "", "hardcore": False,
           "difficulty": "", "version": "", "last_played": int(lvl.stat().st_mtime), "size": dir_size(wdir)}
    try:
        data = _read_level(lvl)[1]["Data"][1]
        d = lambda *k: _nbt_get(data, *k)  # noqa: E731
        out["name"] = d("LevelName") or out["name"]
        seed = d("RandomSeed")
        if seed is None:
            seed = d("WorldGenSettings", "seed")
        out["seed"] = seed
        gt = d("GameType")
        out["gamemode"] = {0: "Survival", 1: "Creative", 2: "Adventure", 3: "Spectator"}.get(gt, "")
        out["hardcore"] = bool(d("hardcore"))
        out["difficulty"] = {0: "Peaceful", 1: "Easy", 2: "Normal", 3: "Hard"}.get(d("Difficulty"), "")
        out["version"] = d("Version", "Name") or ""
        lp = d("LastPlayed")
        if isinstance(lp, int) and lp > 0:
            out["last_played"] = lp // 1000
    except Exception:  # noqa: BLE001  (a world we can't read still lists, just with less detail)
        pass
    return out


def _set_level_name(wdir, name):
    import gzip
    p = Path(wdir) / "level.dat"
    root = _read_level(p)
    data = root[1]["Data"][1]
    data[1]["LevelName"] = (_NBT.STRING, name)
    tmp = p.with_name("level.dat.tmp")
    tmp.write_bytes(gzip.compress(_NBT.dumps(root)))
    shutil.copyfile(p, p.with_name("level.dat_spectra_old"))
    os.replace(tmp, p)


def world_rename(inst, world, new):
    new = (new or "").strip()
    if not new or len(new) > 64 or any(c in new for c in '/\\:*?"<>|') or new in (".", ".."):
        raise IOError("Use a name without slashes or special characters.")
    saves = game_dir_of(inst) / "saves"
    src = saves / Path(world).name
    if not (src / "level.dat").is_file():
        raise IOError("That world no longer exists.")
    dst = saves / new
    if dst.exists():
        raise IOError("A world with that name already exists.")
    src.rename(dst)
    try:
        _set_level_name(dst, new)
    except Exception:  # noqa: BLE001  (the folder is renamed; the in-game title stays as it was)
        pass
    return new


def restore_backup_copy(inst, zip_path, world=None):
    """Unpack one world from a backup next to the current one, so the two can be compared."""
    saves = game_dir_of(inst) / "saves"
    saves.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        tops = sorted({n.split("/")[0] for n in z.namelist() if n.strip("/")})
        if world:
            tops = [w for w in tops if w == world]
        if not tops:
            raise IOError("That world isn't in this backup.")
        made = []
        for w in tops:
            new = f"{w} (restored {time.strftime('%Y-%m-%d %H%M%S')})"
            for info in z.infolist():
                if info.is_dir() or info.filename.split("/")[0] != w:
                    continue
                dest = _safe_dest(saves / new, info.filename[len(w) + 1:])
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
            try:
                _set_level_name(saves / new, new)
            except Exception:  # noqa: BLE001
                pass
            made.append(new)
    return made


# ---- crash -> more memory --------------------------------------------------------------------------
def suggest_ram(inst):
    cur = int(inst.get("ram_gb", 4))
    total = physical_ram_gb()
    cap = min(16, int(total * 0.6)) if total else 16
    new = min(max(cur + 2, int(cur * 1.5)), cap)
    return new if new > cur else None


# ---- the Windows/Linux launcher's own update check -----------------------------------------------
DESKTOP_MANIFEST = "https://github.com/mcpacks-site/Spectra-launcher/releases/latest/download/desktop-latest.json"
DESKTOP_RELEASES_PAGE = "https://github.com/mcpacks-site/Spectra-launcher/releases/latest"


def _ver_tuple(text):
    return tuple(int(x) for x in re.findall(r"\d+", str(text))[:4])


def check_desktop_update(current=None):
    """Is a newer Windows/Linux launcher out? Only ever points at our own releases page."""
    try:
        data = json.loads(http_get(DESKTOP_MANIFEST, 15))
        latest = str(data.get("version", "")).strip()
        if latest and _ver_tuple(latest) > _ver_tuple(current or APP_VERSION):
            return {"available": True, "version": latest, "notes": str(data.get("notes", ""))[:1500],
                    "page": DESKTOP_RELEASES_PAGE}
    except Exception:  # noqa: BLE001  (no internet or no manifest yet: stay quiet)
        pass
    return {"available": False}


def cli_pack_check(iid):
    cli_emit(type="pack_update", **check_pack_update(cli_inst(iid)))


def cli_pack_update(iid):
    inst = update_modpack(cli_inst(iid), cli_log, cli_progress)
    cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / inst["id"] / "instance.json", inst)))


def cli_profiles(iid):
    cli_emit(type="profiles", profiles=profile_list(cli_inst(iid)))


def cli_world_info(iid):
    inst = cli_inst(iid)
    cli_emit(type="world_info", worlds=[world_info(inst, w) for w in list_worlds(inst)])


# --------------------------------------------------------------------------
# Snapshots, search across instances, launch hooks, resource pack order, no-connection helpers
# --------------------------------------------------------------------------
SNAP_DIRS = ("mods", "config", "resourcepacks", "shaderpacks")
SNAP_FILES = ("options.txt", "servers.dat")
SNAP_FIELDS = ("version", "loader", "loader_version", "mods", "modpack")


def _snap_dir(inst):
    return INSTANCES / inst["id"] / "snapshots"


def snapshot_create(inst, name="", auto=False):
    """Save mods, config, packs, options and the instance's version info (never worlds) to one zip."""
    gdir = game_dir_of(inst)
    sdir = _snap_dir(inst)
    sdir.mkdir(parents=True, exist_ok=True)
    label = (name or "").strip()[:60] or ("Automatic" if auto else "Snapshot")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:40]
    path = sdir / f"{time.strftime('%Y%m%d-%H%M%S')}{'-auto' if auto else ''}-{slug}.zip"
    n = 1
    while path.exists():
        n += 1
        path = path.with_name(f"{path.stem}-{n}.zip")
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for sub in SNAP_DIRS:
            base = gdir / sub
            if base.is_dir():
                for p in base.rglob("*"):
                    if p.is_file():
                        z.write(p, str(p.relative_to(gdir)).replace("\\", "/"))
        for fn in SNAP_FILES:
            if (gdir / fn).is_file():
                z.write(gdir / fn, fn)
        z.writestr("spectra-instance.json", json.dumps({k: inst.get(k) for k in SNAP_FIELDS if k in inst}))
        z.comment = json.dumps({"label": label, "auto": bool(auto), "created": int(time.time())}).encode()
    os.replace(tmp, path)
    if auto:                                    # keep only the newest five automatic ones
        autos = sorted(p for p in sdir.glob("*-auto-*.zip"))
        for old in autos[:-5]:
            old.unlink(missing_ok=True)
    return path


def snapshot_list(inst):
    out = []
    sdir = _snap_dir(inst)
    for p in sorted(sdir.glob("*.zip"), reverse=True) if sdir.is_dir() else []:
        meta = {}
        try:
            with zipfile.ZipFile(p) as z:
                meta = json.loads(z.comment.decode() or "{}")
        except Exception:  # noqa: BLE001
            pass
        out.append({"name": p.name, "label": meta.get("label", p.stem), "auto": bool(meta.get("auto")),
                    "created": int(meta.get("created") or p.stat().st_mtime), "size": p.stat().st_size})
    return out


def snapshot_restore(inst, fname, log=lambda *_: None):
    z_path = _snap_dir(inst) / Path(fname).name
    if not z_path.is_file():
        raise IOError("That snapshot no longer exists.")
    snapshot_create(inst, "Before restoring", auto=True)      # so a restore can itself be undone
    gdir = game_dir_of(inst)
    with zipfile.ZipFile(z_path) as z:
        names = [i for i in z.infolist() if not i.is_dir()]
        for sub in SNAP_DIRS:
            if (gdir / sub).is_dir():
                shutil.rmtree(gdir / sub)
        for info in names:
            if info.filename == "spectra-instance.json":
                continue
            dest = _safe_dest(gdir, info.filename)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        try:
            meta = json.loads(z.read("spectra-instance.json"))
        except KeyError:
            meta = {}
    for k in SNAP_FIELDS:
        if k in meta:
            inst[k] = meta[k]
    save_instance(inst)
    log(f"Restored snapshot '{z_path.stem}'.")


def snapshot_delete(inst, fname):
    (_snap_dir(inst) / Path(fname).name).unlink(missing_ok=True)


# ---- search across everything --------------------------------------------------------------------
def search_all(query, limit=60):
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    out = []
    for inst in list_instances():
        base = {"instance_id": inst["id"], "instance_name": inst["name"]}
        if q in inst["name"].lower():
            out.append({**base, "kind": "instance", "label": inst["name"], "detail": f"Minecraft {inst['version']}"})
        gdir = game_dir_of(inst)
        for sub, kind in (("mods", "mod"), ("resourcepacks", "resource pack"), ("shaderpacks", "shader")):
            d = gdir / sub
            if d.is_dir():
                for p in sorted(d.iterdir()):
                    nm = re.sub(r"\.(jar|zip)(\.disabled)?$", "", p.name)
                    if q in nm.lower():
                        out.append({**base, "kind": kind, "label": nm,
                                    "detail": "turned off" if p.name.endswith(".disabled") else ""})
        d = gdir / "saves"
        if d.is_dir():
            for p in sorted(d.iterdir()):
                if p.is_dir() and q in p.name.lower():
                    out.append({**base, "kind": "world", "label": p.name, "detail": ""})
        try:
            for sv in list_servers(inst):
                if q in sv["name"].lower() or q in sv["ip"].lower():
                    out.append({**base, "kind": "server", "label": sv["name"] or sv["ip"], "detail": sv["ip"]})
        except Exception:  # noqa: BLE001
            pass
        if len(out) >= limit:
            break
    return out[:limit]


# ---- launch options: commands before/after, environment, hide the launcher ----------------------
def launch_env(inst):
    env = dict(os.environ)
    for line in str(inst.get("env") or "").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            k = k.strip()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                env[k] = v.strip()
    return env


def run_hook(inst, which, log):
    """Run the instance's pre-launch ('pre_cmd') or post-exit ('post_cmd') command. A failed pre command stops the launch."""
    cmd = str(inst.get(which) or "").strip()
    if not cmd:
        return
    label = "before launch" if which == "pre_cmd" else "after the game"
    log(f"Running your command {label}...")
    try:
        r = subprocess.run(cmd, shell=True, cwd=str(game_dir_of(inst)), env=launch_env(inst), capture_output=True,
                           text=True, errors="replace", timeout=120, creationflags=NOWIN)
    except Exception as e:  # noqa: BLE001
        if which == "pre_cmd":
            raise IOError(f"Your pre-launch command couldn't run: {e}")
        log(f"WARNING: post-exit command failed: {e}")
        return
    for ln in (r.stdout + r.stderr).splitlines()[-20:]:
        log(ln)
    if r.returncode != 0:
        if which == "pre_cmd":
            raise IOError(f"Your pre-launch command failed (exit {r.returncode}), so the game wasn't started.")
        log(f"WARNING: post-exit command exited with {r.returncode}")


def refresh_account_or_keep(acct, log):
    """Renew the sign-in. If there's no connection but we still hold a saved session, carry on with it:
    single-player works, and multiplayer will say the session is stale."""
    auth = MSAuth()
    try:
        return auth.minecraft_account(auth.refresh(acct["refresh_token"])), True
    except (IOError, OSError) as e:
        if acct.get("access_token") and isinstance(e, (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError)):
            log("Couldn't reach Microsoft, so Spectra is using your saved sign-in. Single-player works; online play may not.")
            return acct, False
        raise


# ---- resource pack order -----------------------------------------------------------------------------
def _read_option_list(opts_path, key):
    try:
        for line in opts_path.read_text("utf-8", errors="replace").splitlines():
            if line.startswith(key + ":"):
                val = json.loads(line[len(key) + 1:])
                if isinstance(val, list):
                    return [str(x) for x in val]
    except (OSError, ValueError):
        pass
    return []


def pack_order(inst):
    gdir = game_dir_of(inst)
    rp = gdir / "resourcepacks"
    files = sorted(p.name for p in rp.iterdir() if p.is_dir() or p.suffix.lower() == ".zip") if rp.is_dir() else []
    enabled = _read_option_list(gdir / "options.txt", "resourcePacks")
    out, seen = [], set()
    for e in enabled:
        if e.startswith("file/"):
            if e[5:] not in files:
                continue
            out.append({"id": e, "name": e[5:], "enabled": True, "builtin": False})
        else:
            out.append({"id": e, "name": e, "enabled": True, "builtin": True})
        seen.add(e)
    for fn in files:
        if "file/" + fn not in seen:
            out.append({"id": "file/" + fn, "name": fn, "enabled": False, "builtin": False})
    return out


def pack_set_order(inst, ids):
    gdir = game_dir_of(inst)
    rp = gdir / "resourcepacks"
    files = {p.name for p in rp.iterdir()} if rp.is_dir() else set()
    clean = []
    for e in ids:
        e = str(e)
        if e.startswith("file/"):
            if e[5:] in files and e not in clean:
                clean.append(e)
        elif re.fullmatch(r"[a-z0-9_:.-]{1,64}", e) and ".." not in e and e not in clean:
            clean.append(e)
    if "vanilla" in _read_option_list(gdir / "options.txt", "resourcePacks") and "vanilla" not in clean:
        clean.insert(0, "vanilla")
    line = "resourcePacks:" + json.dumps(clean, separators=(",", ":"))
    path = gdir / "options.txt"
    lines = path.read_text("utf-8", errors="replace").splitlines() if path.is_file() else []
    for i, ln in enumerate(lines):
        if ln.startswith("resourcePacks:"):
            lines[i] = line
            break
    else:
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", "utf-8")


LEGACY_TITLE_PACK = "Spectra Rust Edition.zip"


def remove_legacy_title_pack(inst, log=lambda *_: None):
    """Removes the title-screen pack that an earlier build added, if this instance still has it. Never blocks a launch."""
    try:
        gdir = game_dir_of(inst)
        entry = "file/" + LEGACY_TITLE_PACK
        current = _read_option_list(gdir / "options.txt", "resourcePacks")
        if entry in current:
            pack_set_order(inst, [e for e in current if e != entry and e != "vanilla"])
        (gdir / "resourcepacks" / LEGACY_TITLE_PACK).unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        log(f"WARNING: could not tidy up a leftover pack: {e}")


def cli_snapshots(iid):
    cli_emit(type="snapshots", snapshots=snapshot_list(cli_inst(iid)))


def cli_search_all(query):
    cli_emit(type="search_results", results=search_all(query))


def cli_pack_order(iid):
    cli_emit(type="pack_order", packs=pack_order(cli_inst(iid)))


def cli_servers(iid):
    cli_emit(type="servers", servers=list_servers(cli_inst(iid)))


def cli_crash_analyze(iid):
    inst = cli_inst(iid)
    cli_emit(type="crash_analysis", **analyze_crash(inst))


def cli_launch(iid, account_key=None, server=None):
    inst = load_json(INSTANCES / iid / "instance.json", None)
    if not inst:
        raise IOError("That instance no longer exists.")
    acct = cli_pick_account(account_key)
    if time.time() >= acct.get("expires_at", 0) - 300:
        acct, renewed = refresh_account_or_keep(acct, cli_log)
        if renewed:
            cli_save_account(acct, make_current=False)
    cli_emit(type="phase", phase="preparing")
    cfg_now = load_json(CONFIG, {})
    if cfg_now.get("auto_backup", True):
        try:
            auto_backup_worlds(inst, cli_log, keep=int(cfg_now.get("backups_keep", 3)))
            save_instance(inst)
        except Exception as e:  # noqa: BLE001  (a failed backup must never stop you playing)
            cli_log(f"WARNING: automatic backup skipped: {e}")
    cmd, game_dir = Core(cli_log, cli_progress).prepare(inst, acct)
    if server:
        cmd = list(cmd) + quick_play_args(inst["version"], server)
        cli_log(f"Joining {server} on launch…")
    try:
        sync_cursor_mod(inst, load_json(CONFIG, {}).get("cursor_scope") == "minecraft", cli_log)
    except Exception as e:  # noqa: BLE001
        cli_log(f"WARNING: could not update the cursor mod: {e}")
    save_instance(inst)
    remove_legacy_title_pack(inst, cli_log)
    run_hook(inst, "pre_cmd", cli_log)
    cli_log(f"Launching as {acct['username']}...")
    proc = subprocess.Popen(cmd, cwd=str(game_dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", creationflags=NOWIN, env=launch_env(inst))
    cli_emit(type="running", name=inst["name"])
    try:
        import signal
        signal.signal(signal.SIGTERM, lambda *_: proc.terminate())   # the app's Stop button
    except (ValueError, OSError, AttributeError):
        pass
    t0 = time.time()
    rpc = None
    if cfg_now.get("presence") and cfg_now.get("discord_client_id"):
        try:
            rpc = DiscordPresence(cfg_now["discord_client_id"])
            if rpc.connect():
                rpc.set(f"Playing {inst['name']}", f"Minecraft {inst['version']} · {loader_label(inst)}", t0)
            else:
                rpc = None
        except Exception:  # noqa: BLE001
            rpc = None
    for line in proc.stdout:
        cli_emit(type="game", line=line.rstrip())
    code = proc.wait()
    if rpc:
        rpc.close()
    run_hook(inst, "post_cmd", cli_log)
    fresh = load_json(INSTANCES / iid / "instance.json", None) or inst
    fresh["playtime_s"] = int(fresh.get("playtime_s", 0)) + int(time.time() - t0)
    fresh["last_played"] = int(time.time())
    save_instance(fresh)
    cli_emit(type="exit", code=code)


def cli_create(name, version, loader, boost):
    if loader not in LOADERS:
        raise IOError(f"Unknown loader: {loader}")
    inst = {"id": new_instance_id(name), "name": name, "version": version, "loader": loader, "ram_gb": 4,
            "java": "", "jvm_args": "", "auto_fabric_api": loader == "fabric", "mods": {}}
    boost = boost and loader in PERF_MODS
    if boost:
        inst["perf_flags"] = True
    save_instance(inst)
    game_dir_of(inst).mkdir(parents=True, exist_ok=True)
    if boost:
        cli_log("Adding performance mods…")
        install_perf_mods(inst, cli_log)
    cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / inst["id"] / "instance.json", inst)))


def cli_search(source, query, limit, mc="", loader="", sort=""):
    if source == "curseforge":
        key = load_json(CONFIG, {}).get("curseforge_key") or os.environ.get("SPECTRA_CURSEFORGE_KEY", "")
        if not key:
            raise IOError("CurseForge needs an API key. Run: set-key <key>")
        set_cf_key(key)
        hits = cf_search("modpack", query, limit=limit)
        for h in hits:
            h["source"] = "curseforge"
    else:
        facets = [["project_type:modpack"]]
        if re.fullmatch(r"[0-9][0-9A-Za-z.\-]{0,20}", mc or ""):
            facets.append([f"versions:{mc}"])
        if loader in ("fabric", "quilt", "forge", "neoforge"):
            facets.append([f"categories:{loader}"])
        index = sort if sort in ("relevance", "downloads", "follows", "newest", "updated") else ("relevance" if query else "downloads")
        data = get_json(f"{MODRINTH}/search?" + urllib.parse.urlencode(
            {"query": query, "facets": json.dumps(facets), "limit": limit, "index": index}))
        hits = [ModpacksPage.norm_mr(h) for h in data.get("hits", [])]
    cli_emit(type="packs", source=source, packs=hits)



def cli_inst(iid):
    inst = load_json(INSTANCES / iid / "instance.json", None)
    if not inst:
        raise IOError("That instance no longer exists.")
    return inst


def cli_fresh_account(key=None):
    acct = cli_pick_account(key)
    if time.time() >= acct.get("expires_at", 0) - 300:
        auth = MSAuth()
        acct = auth.minecraft_account(auth.refresh(acct["refresh_token"]))
        cli_save_account(acct, make_current=False)
    return acct


def cli_content_dir(inst, kind, world=None):
    if kind == "datapack":
        if not world:
            raise IOError("Pick a world first.")
        return game_dir_of(inst) / "saves" / Path(world).name / "datapacks"
    if kind not in ("mods", "resourcepack", "shader"):
        raise IOError("Unknown content type.")
    return game_dir_of(inst) / CONTENT_TABS[kind]["folder"]


def cli_tracked(inst, kind, world=None):
    if kind == "mods":
        return inst.setdefault("mods", {})
    key = kind if kind != "datapack" else f"datapack:{world}"
    return inst.setdefault("content", {}).setdefault(key, {})


def cli_content_list(iid, kind, world=None):
    inst = cli_inst(iid)
    d = cli_content_dir(inst, kind, world)
    items = []
    if d.is_dir():
        for p in sorted(d.iterdir()):
            nm = p.name
            if nm.endswith(".disabled"):
                items.append({"file": nm, "name": nm[:-9], "enabled": False})
            elif p.is_dir() or nm.endswith(CONTENT_TABS[kind]["exts"]):
                items.append({"file": nm, "name": nm, "enabled": True})
    cli_emit(type="content", kind=kind, items=items)


def cli_content_toggle(iid, kind, fname, world=None):
    d = cli_content_dir(cli_inst(iid), kind, world)
    p = d / Path(fname).name
    if not p.exists():
        raise IOError("That file is gone.")
    p.rename(p.with_name(p.name[:-9] if p.name.endswith(".disabled") else p.name + ".disabled"))


def cli_content_remove(iid, kind, fname, world=None):
    inst = cli_inst(iid)
    d = cli_content_dir(inst, kind, world)
    p = d / Path(fname).name
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)
    tracked = cli_tracked(inst, kind, world)
    for k in [k for k, v in tracked.items() if not ((d / v).exists() or (d / (v + ".disabled")).exists())]:
        tracked.pop(k)
    save_instance(inst)


def cli_content_search(iid, kind, query, source):
    inst = cli_inst(iid)
    if source == "curseforge":
        key = load_json(CONFIG, {}).get("curseforge_key", "")
        if not key:
            raise IOError("CurseForge needs an API key. Add it in Settings.")
        set_cf_key(key)
        hits = cf_search(kind, query, inst["version"], loader_of(inst))
        for h in hits:
            h["source"] = "curseforge"
    else:
        v = [f"versions:{inst['version']}"]
        if kind == "mods":
            facets = [["project_type:mod"], [f"categories:{l}" for l in modrinth_loaders(loader_of(inst))], v]
        elif kind == "datapack":
            facets = [["project_type:mod"], ["categories:datapack"], v]
        else:
            facets = [[f"project_type:{kind}"], v]
        data = get_json(f"{MODRINTH}/search?" + urllib.parse.urlencode(
            {"query": query, "facets": json.dumps(facets), "limit": 30}))
        hits = [{"id": h["project_id"], "source": "modrinth", "title": h["title"], "author": h.get("author", ""),
                 "description": h.get("description", ""), "downloads": h.get("downloads", 0),
                 "icon": h.get("icon_url") or "", "blocked": False,
                 "url": f"https://modrinth.com/{kind if kind != 'mods' else 'mod'}/{h.get('slug', h['project_id'])}"}
                for h in data.get("hits", [])]
    cli_emit(type="packs", source=source, packs=hits)


def cli_content_install(iid, kind, project, source, world=None):
    inst = cli_inst(iid)
    dest = cli_content_dir(inst, kind, world)
    dest.mkdir(parents=True, exist_ok=True)
    mc, loader, cf = inst["version"], loader_of(inst), source == "curseforge"
    if cf:
        set_cf_key(load_json(CONFIG, {}).get("curseforge_key", ""))
    tracked = cli_tracked(inst, kind, world)
    if kind == "mods" and cf:
        cf_install_mod(mc, project, dest, tracked, cli_log, set(), loader)
    elif kind == "mods":
        install_project(mc, project, dest, tracked, cli_log, set(), loader)
    else:
        fn = (cf_install_content if cf else install_content)(mc, project, dest, cli_log)
        if fn:
            tracked[f"cf:{project}" if cf else project] = fn
    save_instance(inst)
    cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / iid / "instance.json", inst)))


def cli_file_size(p):
    try:
        if p.is_dir():
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        return p.stat().st_size
    except OSError:
        return 0


def cli_worlds(iid):
    inst = cli_inst(iid)
    saves = game_dir_of(inst) / "saves"
    worlds = []
    for name in list_worlds(inst):
        p = saves / name
        worlds.append({"name": name, "size": cli_file_size(p), "played": int((p / "level.dat").stat().st_mtime)})
    backups = [{"name": b.name, "size": b.stat().st_size, "created": int(b.stat().st_mtime)} for b in list_backups(inst)]
    cli_emit(type="worlds", worlds=worlds, backups=backups)


def cli_skin_cache():
    d = ROOT / "cache" / "skins"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cli_skin(key):
    acct = cli_fresh_account(key)
    png, slim = account_skin(acct["access_token"])
    path = cli_skin_cache() / f"{acct['uuid']}-skin.png"
    path.write_bytes(png)
    status, prof = http_json(SKIN_API, headers={"Authorization": f"Bearer {acct['access_token']}"})
    capes = []
    for c in (prof.get("capes", []) if status == 200 else []):
        try:
            cp = cli_skin_cache() / f"{c['id']}.png"
            cp.write_bytes(http_get(c["url"].replace("http://", "https://")))
            capes.append({"id": c["id"], "alias": c.get("alias") or "Cape", "active": c.get("state") == "ACTIVE",
                          "path": str(cp)})
        except Exception:  # noqa: BLE001
            continue
    cli_emit(type="skin", username=acct["username"], path=str(path), slim=bool(slim), capes=capes)


def cli_skin_lib():
    return [{"id": e["id"], "name": e.get("name", e["id"]), "slim": bool(e.get("slim")),
             "path": str(SKINS_DIR / f"{e['id']}.png")} for e in lib_load() if (SKINS_DIR / f"{e['id']}.png").exists()]


def cli_skin_save(name, slim, png_path, sid):
    px = skin_from_png(Path(png_path).read_bytes())
    entry = next((e for e in lib_load() if e["id"] == sid), None) if sid else None
    lib_add(name.strip() or "My skin", slim, px, entry)
    cli_emit(type="library", skins=cli_skin_lib())


def find_mod_updates(inst):
    """-> (list of {id,title,current,latest}, number of tracked Modrinth mods)."""
    mc, loader = inst["version"], loader_of(inst)
    tracked = {p: f for p, f in inst.get("mods", {}).items() if not str(p).startswith("cf:")}
    out = []
    ids = list(tracked)
    titles = {}
    if ids:
        try:
            for pr in get_json(f"{MODRINTH}/projects?ids={urllib.parse.quote(json.dumps(ids))}"):
                titles[pr["id"]] = pr.get("title", pr["id"])
        except Exception:  # noqa: BLE001
            pass
    q = urllib.parse.urlencode({"game_versions": json.dumps([mc]), "loaders": json.dumps(modrinth_loaders(loader))})
    for pid, cur in tracked.items():
        try:
            versions = get_json(f"{MODRINTH}/project/{pid}/version?{q}")
        except Exception:  # noqa: BLE001
            continue
        if not versions:
            continue
        pick = pick_version(versions)
        f = next((x for x in pick["files"] if x.get("primary")), pick["files"][0])
        if f["filename"] != cur:
            out.append({"id": pid, "title": titles.get(pid, pid), "current": cur, "latest": f["filename"],
                        "version": pick.get("version_number", ""), "changelog": (pick.get("changelog") or "").strip()[:700]})
    return out, len(tracked)


def apply_mod_updates(inst, only, log):
    mods_dir = game_dir_of(inst) / "mods"
    tracked = inst.setdefault("mods", {})
    seen = set()
    try:
        snapshot_create(inst, "Before mod update", auto=True)
    except Exception as e:  # noqa: BLE001
        log(f"WARNING: snapshot skipped: {e}")
    for pid in (only or [p for p in list(tracked) if not str(p).startswith("cf:")]):
        install_project(inst["version"], pid, mods_dir, tracked, log, seen, loader_of(inst))
    save_instance(inst)


def cli_mod_updates(iid):
    out, n = find_mod_updates(cli_inst(iid))
    cli_emit(type="mod_updates", updates=out, checked=n)


def cli_mod_update(iid, only):
    inst = cli_inst(iid)
    apply_mod_updates(inst, only, cli_log)
    cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / iid / "instance.json", inst)))


def cli_cursors():
    cfg = load_json(CONFIG, {})
    styles = []
    for sid, label in (("default", "System default"), ("spectra", "Spectra"), ("classic", "Classic"),
                       ("crosshair", "Crosshair"), ("plus", "Plus"), ("ring", "Ring"), ("target", "Target")):
        grid, hot = cursor_art(sid)
        styles.append({"id": sid, "label": label, "hotspot": list(hot), "grid": grid})
    scope = cfg.get("cursor_scope", "launcher")
    cli_emit(type="cursors", styles=styles, style=cfg.get("cursor_style", "default"),
             scope=scope if scope in ("launcher", "minecraft") else "launcher")


def cli_main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="fabric_launcher.py --cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("state")
    sub.add_parser("login")
    p = sub.add_parser("launch")
    p.add_argument("id")
    p.add_argument("--account")
    p.add_argument("--server")
    p = sub.add_parser("servers")
    p.add_argument("id")
    p = sub.add_parser("server-add")
    p.add_argument("id")
    p.add_argument("--name", default="")
    p.add_argument("--ip", required=True)
    p = sub.add_parser("server-remove")
    p.add_argument("id")
    p.add_argument("--ip", required=True)
    p = sub.add_parser("crash-analyze")
    p.add_argument("id")
    p = sub.add_parser("launch-check")
    p.add_argument("id")
    p = sub.add_parser("support-bundle")
    p.add_argument("id")
    p.add_argument("--out", required=True)
    for name in ("pack-check", "pack-update", "profiles", "world-info"):
        p = sub.add_parser(name)
        p.add_argument("id")
    for name in ("profile-save", "profile-apply", "profile-delete"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--name", required=True)
    p = sub.add_parser("world-rename")
    p.add_argument("id")
    p.add_argument("--world", required=True)
    p.add_argument("--to", required=True)
    p = sub.add_parser("world-restore-copy")
    p.add_argument("id")
    p.add_argument("--backup", required=True)
    p.add_argument("--world")
    sub.add_parser("desktop-update-check")
    for name in ("snapshots", "packs-order"):
        p = sub.add_parser(name)
        p.add_argument("id")
    p = sub.add_parser("snapshot-create")
    p.add_argument("id")
    p.add_argument("--name", default="")
    for name in ("snapshot-restore", "snapshot-delete"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--snap", required=True)
    p = sub.add_parser("packs-set-order")
    p.add_argument("id")
    p.add_argument("--order", required=True)
    p = sub.add_parser("host-versions")
    p.add_argument("kind")
    sub.add_parser("hosts")
    p = sub.add_parser("host-create")
    p.add_argument("--name", default="")
    p.add_argument("--kind", required=True)
    p.add_argument("--mc", required=True)
    p.add_argument("--ram", type=int, default=2)
    p.add_argument("--port", type=int, default=25565)
    p.add_argument("--eula", choices=["yes", "no"], default="no")
    for name in ("host-start", "host-stop", "host-delete", "host-props", "host-console"):
        p = sub.add_parser(name)
        p.add_argument("id")
        if name == "host-console":
            p.add_argument("--since", type=int, default=0)
    p = sub.add_parser("host-run")
    p.add_argument("id")
    p.add_argument("--java", required=True)
    p = sub.add_parser("host-command")
    p.add_argument("id")
    p.add_argument("--text", required=True)
    p = sub.add_parser("host-update")
    p.add_argument("id")
    p.add_argument("--name")
    p.add_argument("--ram", type=int)
    p.add_argument("--eula", choices=["yes", "no"])
    p.add_argument("--props")
    p = sub.add_parser("server-status")
    p.add_argument("--address", required=True)
    p = sub.add_parser("sync-push")
    p.add_argument("--folder", required=True)
    p = sub.add_parser("sync-pull")
    p.add_argument("--folder", required=True)
    p = sub.add_parser("mod-compat")
    p.add_argument("--mc", required=True)
    p.add_argument("--loader", required=True)
    p.add_argument("--project", required=True)
    p = sub.add_parser("search-all")
    p.add_argument("query")
    p = sub.add_parser("modlist-export")
    p.add_argument("id")
    p.add_argument("--out")
    p = sub.add_parser("modlist-import")
    p.add_argument("code")
    p.add_argument("--name", default="")
    p = sub.add_parser("create")
    p.add_argument("--name", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--loader", default="fabric")
    p.add_argument("--boost", action="store_true")
    p = sub.add_parser("delete")
    p.add_argument("id")
    p = sub.add_parser("boost")
    p.add_argument("id")
    p.add_argument("--level", choices=("balanced", "max"), default="balanced")
    p = sub.add_parser("versions")
    p.add_argument("--loader", default="fabric")
    p = sub.add_parser("search")
    p.add_argument("--source", default="modrinth", choices=("modrinth", "curseforge"))
    p.add_argument("--query", default="")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--mc", default="")
    p.add_argument("--loader", default="")
    p.add_argument("--sort", default="")
    p = sub.add_parser("install-pack")
    p.add_argument("--source", default="modrinth", choices=("modrinth", "curseforge"))
    p.add_argument("id")
    p = sub.add_parser("signout")
    p.add_argument("key")
    p = sub.add_parser("update")
    p.add_argument("id")
    p.add_argument("--name")
    p.add_argument("--ram", type=int)
    p.add_argument("--icon")
    p.add_argument("--java")
    p.add_argument("--jvm")
    p.add_argument("--favorite", choices=("on", "off"))
    p.add_argument("--group")
    p.add_argument("--pre")
    p.add_argument("--post")
    p.add_argument("--env")
    p.add_argument("--hide", choices=("on", "off"))
    p = sub.add_parser("mods-check")
    p.add_argument("id")
    p = sub.add_parser("mods-update")
    p.add_argument("id")
    p.add_argument("--project", action="append")
    p = sub.add_parser("duplicate")
    p.add_argument("id")
    p.add_argument("--name", required=True)
    p = sub.add_parser("import")
    p.add_argument("path")
    p = sub.add_parser("export")
    p.add_argument("id")
    p.add_argument("--out", required=True)
    for name in ("content-list", "content-toggle", "content-remove", "content-search", "content-install"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--world")
        p.add_argument("--kind", default="mods", choices=("mods", "resourcepack", "shader", "datapack"))
        p.add_argument("--file")
        p.add_argument("--query", default="")
        p.add_argument("--project")
        p.add_argument("--source", default="modrinth", choices=("modrinth", "curseforge"))
    for name in ("worlds", "world-backup", "world-restore", "world-delete"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--world")
        p.add_argument("--backup")
    p = sub.add_parser("skin")
    p.add_argument("--account")
    p = sub.add_parser("skin-upload")
    p.add_argument("png")
    p.add_argument("--variant", default="classic", choices=("classic", "slim"))
    p.add_argument("--account")
    sub.add_parser("skin-library")
    sub.add_parser("skin-template")
    p = sub.add_parser("skin-save")
    p.add_argument("png")
    p.add_argument("--name", default="My skin")
    p.add_argument("--slim", action="store_true")
    p.add_argument("--id")
    p = sub.add_parser("skin-delete")
    p.add_argument("id")
    p = sub.add_parser("skin-import")
    p.add_argument("--account")
    p = sub.add_parser("cape-set")
    p.add_argument("--cape", default="none")
    p.add_argument("--account")
    sub.add_parser("cursors")
    p = sub.add_parser("cursor-set")
    p.add_argument("--style")
    p.add_argument("--scope", choices=("launcher", "minecraft"))
    p = sub.add_parser("pref-set")
    p.add_argument("--accent", choices=sorted(ACCENTS))
    p.add_argument("--theme", choices=("dark", "light"))
    p.add_argument("--splash", choices=("on", "off"))
    p.add_argument("--outro", choices=("on", "off"))
    p.add_argument("--glass", choices=("on", "off"))
    p.add_argument("--auto-backup", dest="auto_backup", choices=("on", "off"))
    p.add_argument("--backups-keep", dest="backups_keep", type=int)
    p.add_argument("--presence", choices=("on", "off"))
    p.add_argument("--discord-id", dest="discord_id")
    p = sub.add_parser("set-key")
    p.add_argument("key")
    a = ap.parse_args(argv)
    ROOT.mkdir(parents=True, exist_ok=True)
    INSTANCES.mkdir(parents=True, exist_ok=True)
    try:
        if a.cmd == "state":
            cli_state()
        elif a.cmd == "login":
            cli_login()
        elif a.cmd == "launch":
            cli_launch(a.id, a.account, a.server)
        elif a.cmd == "servers":
            cli_servers(a.id)
        elif a.cmd == "server-add":
            add_server(cli_inst(a.id), a.name, a.ip)
            cli_servers(a.id)
        elif a.cmd == "server-remove":
            remove_server(cli_inst(a.id), a.ip)
            cli_servers(a.id)
        elif a.cmd == "crash-analyze":
            cli_crash_analyze(a.id)
        elif a.cmd == "launch-check":
            cli_launch_check(a.id)
        elif a.cmd == "support-bundle":
            make_support_bundle(cli_inst(a.id), a.out)
            cli_emit(type="exported", path=a.out)
        elif a.cmd == "modlist-export":
            code = modlist_code(cli_inst(a.id))
            if a.out:
                Path(a.out).write_text(code + "\n")
            cli_emit(type="exported", path=a.out or "", code=code)
        elif a.cmd == "modlist-import":
            inst = import_modlist(a.code, a.name, cli_log)
            cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / inst["id"] / "instance.json", inst)))
        elif a.cmd == "create":
            cli_create(a.name.strip(), a.version, a.loader, a.boost)
        elif a.cmd == "delete":
            if not (INSTANCES / a.id / "instance.json").exists():
                raise IOError("That instance no longer exists.")
            shutil.rmtree(INSTANCES / a.id, ignore_errors=True)
            cli_emit(type="deleted", id=a.id)
        elif a.cmd == "boost":
            inst = load_json(INSTANCES / a.id / "instance.json", None)
            if not inst:
                raise IOError("That instance no longer exists.")
            rep_ = install_perf_mods(inst, cli_log, a.level)
            cli_emit(type="boost_report", installed=rep_["installed"], failed=[{"mod": m, "reason": r} for m, r in rep_["failed"]])
            cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / a.id / "instance.json", inst)))
        elif a.cmd == "versions":
            cli_emit(type="versions", loader=a.loader,
                     versions=[{"version": v, "stable": bool(s)} for v, s in list_game_versions(a.loader)])
        elif a.cmd == "search":
            cli_search(a.source, a.query.strip(), a.limit, a.mc, a.loader, a.sort)
        elif a.cmd == "install-pack":
            if a.source == "curseforge":
                key = load_json(CONFIG, {}).get("curseforge_key", "")
                if not key:
                    raise IOError("CurseForge needs an API key. Run: set-key <key>")
                set_cf_key(key)
                inst = install_cf_modpack(a.id, cli_log, cli_progress)
            else:
                inst = install_modrinth_pack(a.id, cli_log, cli_progress)
            cli_emit(type="instance", instance=cli_instance_dict(inst))
        elif a.cmd == "signout":
            accts = [x for x in cli_accounts() if acct_key(x) != a.key]
            save_json(ACCOUNTS, {"accounts": accts}, private=True)
            cfg = load_json(CONFIG, {})
            if cfg.get("account") == a.key:
                cfg["account"] = acct_key(accts[0]) if accts else None
                save_json(CONFIG, cfg, private=True)
        elif a.cmd == "update":
            inst = load_json(INSTANCES / a.id / "instance.json", None)
            if not inst:
                raise IOError("That instance no longer exists.")
            if a.name and a.name.strip():
                inst["name"] = a.name.strip()
            if a.ram:
                inst["ram_gb"] = max(1, min(64, a.ram))
            if a.java is not None:
                inst["java"] = a.java.strip()
            if a.jvm is not None:
                inst["jvm_args"] = a.jvm.strip()
            if a.favorite:
                inst["favorite"] = a.favorite == "on"
            if a.group is not None:
                inst["group"] = a.group.strip()[:40]
            if a.pre is not None:
                inst["pre_cmd"] = a.pre.strip()[:500]
            if a.post is not None:
                inst["post_cmd"] = a.post.strip()[:500]
            if a.env is not None:
                inst["env"] = a.env.strip()[:2000]
            if a.hide:
                inst["hide_launcher"] = a.hide == "on"
            if a.icon:
                src = Path(a.icon)
                if src.suffix.lower() not in (".png", ".gif") or not src.is_file():
                    raise IOError("Pick a PNG or GIF image.")
                new_name = f"icon-{int(time.time())}{src.suffix.lower()}"
                shutil.copyfile(src, INSTANCES / a.id / new_name)
                old_icon = inst.get("icon")
                inst["icon"] = new_name
                if old_icon and old_icon != new_name:
                    (INSTANCES / a.id / old_icon).unlink(missing_ok=True)
            save_instance(inst)
            cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / a.id / "instance.json", inst)))
        elif a.cmd == "content-list":
            cli_content_list(a.id, a.kind, a.world)
        elif a.cmd == "content-toggle":
            cli_content_toggle(a.id, a.kind, a.file or "", a.world)
        elif a.cmd == "content-remove":
            cli_content_remove(a.id, a.kind, a.file or "", a.world)
        elif a.cmd == "content-search":
            cli_content_search(a.id, a.kind, a.query.strip(), a.source)
        elif a.cmd == "content-install":
            cli_content_install(a.id, a.kind, a.project or "", a.source, a.world)
        elif a.cmd == "worlds":
            cli_worlds(a.id)
        elif a.cmd == "world-backup":
            inst = cli_inst(a.id)
            if a.world not in list_worlds(inst):
                raise IOError("That world no longer exists.")
            backup_world(inst, a.world)
            cli_worlds(a.id)
        elif a.cmd == "world-restore":
            inst = cli_inst(a.id)
            z = INSTANCES / a.id / "backups" / Path(a.backup or "").name
            if not z.is_file():
                raise IOError("That backup is gone.")
            restore_backup(inst, z)
            cli_worlds(a.id)
        elif a.cmd == "world-delete":
            inst = cli_inst(a.id)
            if a.world not in list_worlds(inst):
                raise IOError("That world no longer exists.")
            shutil.rmtree(game_dir_of(inst) / "saves" / a.world, ignore_errors=True)
            cli_worlds(a.id)
        elif a.cmd == "pack-check":
            cli_pack_check(a.id)
        elif a.cmd == "pack-update":
            cli_pack_update(a.id)
        elif a.cmd == "profiles":
            cli_profiles(a.id)
        elif a.cmd == "profile-save":
            profile_save(cli_inst(a.id), a.name)
            cli_profiles(a.id)
        elif a.cmd == "profile-apply":
            n = profile_apply(cli_inst(a.id), a.name)
            cli_emit(type="profile_applied", changed=n)
        elif a.cmd == "profile-delete":
            profile_delete(cli_inst(a.id), a.name)
            cli_profiles(a.id)
        elif a.cmd == "world-info":
            cli_world_info(a.id)
        elif a.cmd == "world-rename":
            world_rename(cli_inst(a.id), a.world, a.to)
            cli_worlds(a.id)
        elif a.cmd == "world-restore-copy":
            inst = cli_inst(a.id)
            z = INSTANCES / a.id / "backups" / Path(a.backup).name
            if not z.is_file():
                raise IOError("That backup no longer exists.")
            restore_backup_copy(inst, z, a.world)
            cli_worlds(a.id)
        elif a.cmd == "snapshots":
            cli_snapshots(a.id)
        elif a.cmd == "snapshot-create":
            snapshot_create(cli_inst(a.id), a.name)
            cli_snapshots(a.id)
        elif a.cmd == "snapshot-restore":
            snapshot_restore(cli_inst(a.id), a.snap, cli_log)
            cli_snapshots(a.id)
        elif a.cmd == "snapshot-delete":
            snapshot_delete(cli_inst(a.id), a.snap)
            cli_snapshots(a.id)
        elif a.cmd == "packs-order":
            cli_pack_order(a.id)
        elif a.cmd == "packs-set-order":
            pack_set_order(cli_inst(a.id), json.loads(a.order))
            cli_pack_order(a.id)
        elif a.cmd == "host-versions":
            cli_emit(type="host_versions", versions=host_versions(a.kind))
        elif a.cmd == "hosts":
            cli_hosts()
        elif a.cmd == "host-create":
            cli_emit(type="host_created", server=host_create(a.name, a.kind, a.mc, a.ram, a.port, a.eula == "yes", cli_log))
        elif a.cmd == "host-start":
            host_start(a.id, cli_log)
            cli_hosts()
        elif a.cmd == "host-stop":
            host_stop(a.id)
            cli_hosts()
        elif a.cmd == "host-delete":
            host_delete(a.id)
            cli_hosts()
        elif a.cmd == "host-props":
            cli_emit(type="host_props", props=host_props(a.id))
        elif a.cmd == "host-console":
            lines, off = host_console(a.id, a.since)
            cli_emit(type="host_console", lines=lines, offset=off, running=host_running(a.id))
        elif a.cmd == "host-run":
            return host_run(a.id, a.java) or 0
        elif a.cmd == "host-command":
            host_command(a.id, a.text)
            cli_emit(type="done")
        elif a.cmd == "host-update":
            host_update(a.id, a.name, a.ram, None if a.eula is None else a.eula == "yes")
            if a.props:
                host_set_props(a.id, json.loads(a.props))
            cli_hosts()
        elif a.cmd == "server-status":
            try:
                cli_emit(type="server_status", ok=True, **server_status(a.address))
            except Exception as e:  # noqa: BLE001
                cli_emit(type="server_status", ok=False, error=str(e))
        elif a.cmd == "sync-push":
            cli_emit(type="synced", count=sync_push(a.folder, cli_log))
        elif a.cmd == "sync-pull":
            cli_emit(type="synced", count=sync_pull(a.folder, cli_log))
        elif a.cmd == "mod-compat":
            cli_emit(type="mod_compat", **mod_compat(a.mc, a.loader, a.project))
        elif a.cmd == "search-all":
            cli_search_all(a.query)
        elif a.cmd == "desktop-update-check":
            cli_emit(type="desktop_update", **check_desktop_update())
        elif a.cmd == "skin":
            cli_skin(a.account)
        elif a.cmd == "skin-upload":
            data = Path(a.png).read_bytes()
            skin_upload(cli_fresh_account(a.account)["access_token"], data, a.variant)
            cli_skin(a.account)
        elif a.cmd == "skin-library":
            cli_emit(type="library", skins=cli_skin_lib())
        elif a.cmd == "skin-template":
            out = cli_skin_cache() / "template.png"
            out.write_bytes(png_encode(64, 64, template_skin()))
            cli_emit(type="template", path=str(out))
        elif a.cmd == "skin-save":
            cli_skin_save(a.name, a.slim, a.png, a.id)
        elif a.cmd == "skin-delete":
            entry = next((e for e in lib_load() if e["id"] == a.id), None)
            if entry:
                lib_remove(entry)
            cli_emit(type="library", skins=cli_skin_lib())
        elif a.cmd == "skin-import":
            acct = cli_fresh_account(a.account)
            png, slim = account_skin(acct["access_token"])
            lib_add(acct["username"], slim, skin_from_png(png),
                    next((e for e in lib_load() if e.get("name") == acct["username"]), None))
            cli_emit(type="library", skins=cli_skin_lib())
        elif a.cmd == "cape-set":
            cape_set(cli_fresh_account(a.account)["access_token"], None if a.cape == "none" else a.cape)
            cli_skin(a.account)
        elif a.cmd == "cursors":
            cli_cursors()
        elif a.cmd == "cursor-set":
            cfg = load_json(CONFIG, {})
            if a.style:
                cfg["cursor_style"] = a.style
            if a.scope:
                cfg["cursor_scope"] = a.scope
            save_json(CONFIG, cfg, private=True)
            cli_cursors()
        elif a.cmd == "pref-set":
            cfg = load_json(CONFIG, {})
            if a.accent:
                cfg["accent"] = a.accent
            if a.theme:
                cfg["theme"] = a.theme
            if a.splash:
                cfg["splash"] = a.splash == "on"
            if a.outro:
                cfg["outro"] = a.outro == "on"
            if a.glass:
                cfg["liquid_glass"] = a.glass == "on"
            if a.auto_backup:
                cfg["auto_backup"] = a.auto_backup == "on"
            if a.backups_keep:
                cfg["backups_keep"] = max(1, min(20, a.backups_keep))
            if a.presence:
                cfg["presence"] = a.presence == "on"
            if a.discord_id is not None:
                did = a.discord_id.strip()
                if did and not did.isdigit():
                    raise IOError("A Discord application ID is a number.")
                cfg["discord_client_id"] = did
            save_json(CONFIG, cfg, private=True)
        elif a.cmd == "mods-check":
            cli_mod_updates(a.id)
        elif a.cmd == "mods-update":
            cli_mod_update(a.id, a.project)
        elif a.cmd == "duplicate":
            new = duplicate_instance(cli_inst(a.id), a.name.strip() or "Copy")
            cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / new["id"] / "instance.json", new)))
        elif a.cmd == "import":
            inst = import_any(a.path, cli_log, cli_progress)
            cli_emit(type="instance", instance=cli_instance_dict(load_json(INSTANCES / inst["id"] / "instance.json", inst)))
        elif a.cmd == "export":
            export_instance(cli_inst(a.id), a.out)
            cli_emit(type="exported", path=a.out)
        elif a.cmd == "set-key":
            cfg = load_json(CONFIG, {})
            cfg["curseforge_key"] = a.key.strip()
            save_json(CONFIG, cfg, private=True)
        cli_emit(type="done")
        return 0
    except Exception as e:  # noqa: BLE001
        cli_emit(type="error", message=str(e) or e.__class__.__name__)
        return 1


def main():
    if "--cli" in sys.argv:
        sys.exit(cli_main(sys.argv[sys.argv.index("--cli") + 1:]))
    ROOT.mkdir(parents=True, exist_ok=True)
    INSTANCES.mkdir(parents=True, exist_ok=True)
    global UI_SCALE
    cfg0 = load_json(CONFIG, {})
    deck = is_steam_deck()
    UI_SCALE = float(cfg0.get("ui_scale") or (1.3 if deck else 1.0))
    root = tk.Tk()
    app = App(root)
    if deck and "ui_scale" not in cfg0 and OS == "linux":
        try:
            root.attributes("-zoomed", True)
        except tk.TclError:
            pass
    if app.cfg.get("splash", True):
        app.splash = Splash(root)
    root.mainloop()


if __name__ == "__main__":
    main()
