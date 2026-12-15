#!/usr/bin/env python3
"""create by https://t.me/marcofakelag"""
import os, sys, json, time, uuid, hashlib, secrets, threading, subprocess, pty, select, shutil, signal, mimetypes, urllib.parse, zipfile, fcntl, termios, struct
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from collections import deque

HOST = "127.0.0.1"  # Keep local-only: this panel exposes a real shell.
PORT = int(os.environ.get("PORT", "8080"))
TERMUX_HOME = Path.home().resolve()
# Private project filesystem stored beside app.py; shown in the UI as /home/container.
ROOT_DIR = Path(__file__).resolve().parent / "home" / "container"
ROOT_DIR.mkdir(parents=True, exist_ok=True)
PACKAGES_DIR = ROOT_DIR / ".packages"
PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
HOME = ROOT_DIR.resolve()
VIRTUAL_HOME = "/home/container"
SESSIONS = {}
LOCK = threading.RLock()
ACTIVITY = deque(maxlen=150)
# Panel-wide login password. Only a salted hash is used for verification at runtime.
PANEL_PASSWORD_SALT = b"termux-local-panel-auth-v1"
PANEL_PASSWORD_HASH = bytes.fromhex("949d331798b4fcbc36b4b1cff6477fc2bcfd9ac30f74743310b7eadacff11603240e4531670fae2e4f9d722a546c938bcd619d544be4b06f3604a113ed9efbe5")
AUTH_TOKENS = {}  # token -> expiry timestamp
AUTH_LOCK = threading.RLock()
AUTH_COOKIE = "termux_panel_auth"
AUTH_TTL = 12 * 60 * 60


def log(event):
    with LOCK:
        ACTIVITY.appendleft({"event": event, "time": time.strftime("%Y-%m-%d %H:%M:%S")})

def safe_path(raw):
    raw = str(raw or VIRTUAL_HOME)
    if raw == VIRTUAL_HOME:
        p = HOME
    elif raw.startswith(VIRTUAL_HOME + "/"):
        p = HOME / raw[len(VIRTUAL_HOME) + 1:]
    else:
        candidate = Path(raw).expanduser()
        p = candidate if candidate.is_absolute() else HOME / candidate
    p = p.resolve()
    try:
        p.relative_to(HOME)
    except ValueError:
        raise PermissionError("Access outside /home/container is blocked")
    return p

def virtual_path(path):
    rel = Path(path).resolve().relative_to(HOME)
    return VIRTUAL_HOME if str(rel) == "." else VIRTUAL_HOME + "/" + rel.as_posix()

def clean_terminal_text(data):
    # Strip ANSI/VT sequences but preserve line endings so output stays line-by-line.
    import re
    text = data.decode("utf-8", "replace")
    text = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"\x1b[@-_]", "", text)
    text = "".join(ch for ch in text if ch in "\n\r\t" or ord(ch) >= 32)
    return text

def session_reader(sid, fd):
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                data = os.read(fd, 8192)
                if not data: break
                with LOCK:
                    s = SESSIONS.get(sid)
                    if s: s["output"].append(clean_terminal_text(data))
        except (OSError, ValueError):
            break

def start_shell(sid):
    master, slave = pty.openpty()
    shell = os.environ.get("SHELL") or shutil.which("bash") or shutil.which("sh") or "/system/bin/sh"
    env = os.environ.copy()
    env["TERM"] = "dumb"
    env["PIP_TARGET"] = str(PACKAGES_DIR)
    env["PYTHONPATH"] = str(PACKAGES_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    # Give the PTY a sensible size and use a clean interactive shell.
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
    except Exception:
        pass
    if Path(shell).name == "bash":
        import shlex
        root_q = shlex.quote(str(HOME))
        rcfile = ROOT_DIR / ".panel_bashrc"
        rcfile.write_text(
            "export TERM=dumb\n"
            "export PIP_TARGET=" + shlex.quote(str(PACKAGES_DIR)) + "\n"
            "export PYTHONPATH=" + shlex.quote(str(PACKAGES_DIR)) + ":${PYTHONPATH}\n"
            "function cd() {\n"
            "  local t=\"${1:-/home/container}\"\n"
            "  if [[ \"$t\" == /home/container ]]; then t=" + root_q + ";\n"
            "  elif [[ \"$t\" == /home/container/* ]]; then t=" + root_q + "${t#/home/container};\n"
            "  elif [[ \"$t\" == /* ]]; then echo 'Path outside /home/container is blocked'; return 1;\n"
            "  else t=\"$PWD/$t\"; fi\n"
            "  t=\"$(realpath -m \"$t\")\"\n"
            "  case \"$t\" in " + root_q + "|" + root_q + "/*) builtin cd \"$t\";; *) echo 'Path outside /home/container is blocked'; return 1;; esac\n"
            "}\n"
            "function pwd() { local r=\"${PWD#" + str(HOME) + "}\"; echo /home/container${r}; }\n"
            "alias ls='ls -1 --color=never'\n"
            "alias ll='ls -la -1 --color=never'\n"
            "alias la='ls -A -1 --color=never'\n"
            "PROMPT_COMMAND='__r=\"${PWD#" + str(HOME) + "}\"; PS1=\"\\u@termux:/home/container${__r}\\$ \"'\n"
            "bind 'set enable-bracketed-paste off' 2>/dev/null\n",
            encoding="utf-8"
        )
        command = [shell, "--noprofile", "--rcfile", str(rcfile), "-i"]
    else:
        command = [shell, "-i"]
    proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave,
                            cwd=str(HOME), env=env, close_fds=True, preexec_fn=os.setsid)
    os.close(slave)
    with LOCK:
        SESSIONS[sid]["proc"] = proc
        SESSIONS[sid]["fd"] = master
        SESSIONS[sid]["cwd"] = str(HOME)
    threading.Thread(target=session_reader, args=(sid, master), daemon=True).start()

class Handler(BaseHTTPRequestHandler):
    server_version = "LocalPanel/1.0"
    def log_message(self, *args): pass
    def send_json(self, data, code=200):
        b = json.dumps(data).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(b))); self.send_header("Cache-Control","no-store")
        self.send_header("Access-Control-Allow-Origin","http://127.0.0.1:8080")
        self.end_headers(); self.wfile.write(b)
    def body(self):
        n = int(self.headers.get("Content-Length","0"))
        return self.rfile.read(min(n, 20_000_000))
    def auth_token(self):
        raw = self.headers.get("Cookie", "")
        for item in raw.split(";"):
            key, sep, value = item.strip().partition("=")
            if sep and key == AUTH_COOKIE:
                return value
        return ""
    def is_authenticated(self):
        token = self.auth_token()
        if not token:
            return False
        now = time.time()
        with AUTH_LOCK:
            expiry = AUTH_TOKENS.get(token, 0)
            if expiry < now:
                AUTH_TOKENS.pop(token, None)
                return False
            AUTH_TOKENS[token] = now + AUTH_TTL
            return True
    def require_auth(self):
        if self.is_authenticated():
            return True
        self.send_json({"error":"Login required"}, 401)
        return False
    def do_OPTIONS(self):
        self.send_response(204); self.send_header("Access-Control-Allow-Headers","Content-Type")
        self.send_header("Access-Control-Allow-Methods","GET,POST,DELETE,OPTIONS"); self.end_headers()
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
        if u.path in ("/","/index.html"):
            data = (Path(__file__).with_name("index.html")).read_bytes()
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data); return
        if u.path.startswith("/api/") and not self.require_auth(): return
        if u.path == "/api/auth/check":
            self.send_json({"authenticated":True}); return
        if u.path == "/api/status":
            try:
                import resource
                mem = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            except Exception: mem = 0
            self.send_json({"name":"Terminal Local","host":HOST,"port":PORT,"home":VIRTUAL_HOME,
                            "python":sys.version.split()[0],"platform":sys.platform,
                            "sessions":len(SESSIONS),"uptime":"Running","memory_kb":mem}); return
        if u.path == "/api/sessions":
            with LOCK:
                self.send_json([{"id":k,"name":v["name"],"unlocked":False,
                                 "running":bool(v.get("proc") and v["proc"].poll() is None)}
                                for k,v in SESSIONS.items()]); return
        if u.path == "/api/session/output":
            sid=q.get("id",[""])[0]; token=q.get("token",[""])[0]
            with LOCK:
                s=SESSIONS.get(sid)
                if not s or not secrets.compare_digest(s["token"],token): self.send_json({"error":"Locked"},403); return
                out="".join(s["output"]); s["output"].clear()
                self.send_json({"output":out,"running":bool(s["proc"] and s["proc"].poll() is None)}); return
        if u.path == "/api/files":
            p=safe_path(q.get("path",[VIRTUAL_HOME])[0])
            if not p.exists() or not p.is_dir(): self.send_json({"error":"Folder not found"},404); return
            rows=[]
            try:
                for x in sorted(p.iterdir(), key=lambda z:(not z.is_dir(),z.name.lower())):
                    try:
                        st=x.stat(); rows.append({"name":x.name,"path":virtual_path(x),"dir":x.is_dir(),
                            "size":st.st_size,"modified":time.strftime("%Y-%m-%d %H:%M",time.localtime(st.st_mtime))})
                    except OSError: pass
            except PermissionError: self.send_json({"error":"Permission denied"},403); return
            self.send_json({"path":virtual_path(p),"parent":virtual_path(p.parent) if p != HOME else VIRTUAL_HOME,"items":rows}); return
        if u.path == "/api/files/read":
            p=safe_path(q.get("path",[""])[0])
            if not p.is_file(): self.send_json({"error":"File not found"},404); return
            if p.stat().st_size > 2_000_000: self.send_json({"error":"File is too large to edit in browser (2 MB limit)"},413); return
            try: content=p.read_text(encoding="utf-8")
            except UnicodeDecodeError: self.send_json({"error":"This looks like a binary file and cannot be edited as text"},415); return
            self.send_json({"path":virtual_path(p),"name":p.name,"content":content}); return
        if u.path == "/api/download":
            p=safe_path(q.get("path",[""])[0])
            if not p.is_file(): self.send_json({"error":"File not found"},404); return
            data=p.read_bytes(); self.send_response(200)
            self.send_header("Content-Type","application/octet-stream")
            self.send_header("Content-Disposition",f'attachment; filename="{p.name}"')
            self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data); return
        if u.path == "/api/activity":
            with LOCK: self.send_json(list(ACTIVITY)); return
        if u.path == "/api/health":
            self.send_json({"ok":True}); return
        self.send_json({"error":"Not found"},404)
    def do_POST(self):
        u=urllib.parse.urlparse(self.path); q=urllib.parse.parse_qs(u.query)
        if u.path == "/api/login":
            try: d=json.loads(self.body() or b"{}")
            except Exception: self.send_json({"error":"Invalid request"},400); return
            supplied=str(d.get("password",""))
            candidate=hashlib.scrypt(supplied.encode(),salt=PANEL_PASSWORD_SALT,n=2**14,r=8,p=1)
            if not secrets.compare_digest(candidate,PANEL_PASSWORD_HASH):
                self.send_json({"error":"Incorrect password"},403); return
            token=secrets.token_urlsafe(32)
            with AUTH_LOCK: AUTH_TOKENS[token]=time.time()+AUTH_TTL
            payload=json.dumps({"ok":True}).encode()
            self.send_response(200); self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(payload))); self.send_header("Cache-Control","no-store")
            self.send_header("Set-Cookie",f"{AUTH_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={AUTH_TTL}")
            self.end_headers(); self.wfile.write(payload); return
        if u.path == "/api/logout":
            token=self.auth_token()
            with AUTH_LOCK: AUTH_TOKENS.pop(token,None)
            payload=json.dumps({"ok":True}).encode()
            self.send_response(200); self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(payload))); self.send_header("Cache-Control","no-store")
            self.send_header("Set-Cookie",f"{AUTH_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
            self.end_headers(); self.wfile.write(payload); return
        if u.path.startswith("/api/") and not self.require_auth(): return
        if u.path == "/api/session/create":
            d=json.loads(self.body() or b"{}"); name=str(d.get("name","Terminal"))[:40].strip()
            pw=str(d.get("password",""))
            if len(pw)<4: self.send_json({"error":"Password must be at least 4 characters"},400); return
            sid=uuid.uuid4().hex[:10]; token=secrets.token_urlsafe(24)
            with LOCK: SESSIONS[sid]={"name":name or "Terminal","hash":hashlib.sha256(pw.encode()).hexdigest(),
                "token":token,"output":deque(maxlen=1000),"proc":None,"fd":None,"created":time.time()}
            try: start_shell(sid)
            except Exception as e:
                with LOCK: SESSIONS.pop(sid,None)
                self.send_json({"error":str(e)},500); return
            log("terminal session created: "+name); self.send_json({"id":sid,"token":token,"name":name}); return
        if u.path == "/api/session/unlock":
            d=json.loads(self.body() or b"{}"); sid=d.get("id",""); pw=str(d.get("password",""))
            with LOCK:
                s=SESSIONS.get(sid)
                if not s or not secrets.compare_digest(s["hash"],hashlib.sha256(pw.encode()).hexdigest()):
                    self.send_json({"error":"Wrong password"},403); return
                self.send_json({"id":sid,"token":s["token"],"name":s["name"]}); return
        if u.path == "/api/session/command":
            d=json.loads(self.body() or b"{}"); sid=d.get("id",""); token=d.get("token",""); cmd=str(d.get("command",""))
            with LOCK:
                s=SESSIONS.get(sid)
                if not s or not secrets.compare_digest(s["token"],token): self.send_json({"error":"Locked"},403); return
                if not s["proc"] or s["proc"].poll() is not None: self.send_json({"error":"Shell stopped"},409); return
                try: os.write(s["fd"],cmd.encode()+b"\n")
                except OSError as e: self.send_json({"error":str(e)},500); return
            log("command in "+s["name"]+": "+cmd[:80]); self.send_json({"ok":True}); return
        if u.path == "/api/session/interrupt":
            d=json.loads(self.body() or b"{}"); sid=d.get("id",""); token=d.get("token","")
            with LOCK:
                s=SESSIONS.get(sid)
                if not s or not secrets.compare_digest(s["token"],token): self.send_json({"error":"Locked"},403); return
                if not s.get("proc") or s["proc"].poll() is not None: self.send_json({"error":"No running process in this session"},409); return
                try:
                    # Send the terminal's Ctrl+C character to the selected PTY.
                    os.write(s["fd"], b"\x03")
                except OSError as e: self.send_json({"error":str(e)},500); return
            log("CTRL+C sent to terminal session: "+s["name"]); self.send_json({"ok":True,"message":"CTRL+C sent to selected session"}); return
        if u.path == "/api/files/mkdir":
            d=json.loads(self.body() or b"{}"); p=safe_path(d.get("path",VIRTUAL_HOME)); name=Path(str(d.get("name",""))).name
            (p/name).mkdir(parents=False,exist_ok=False); log("folder created: "+name); self.send_json({"ok":True}); return
        if u.path == "/api/files/rename":
            d=json.loads(self.body() or b"{}"); p=safe_path(d.get("path",VIRTUAL_HOME)); name=Path(str(d.get("name",""))).name
            p.rename(p.with_name(name)); log("renamed: "+name); self.send_json({"ok":True}); return
        if u.path == "/api/files/delete":
            d=json.loads(self.body() or b"{}"); p=safe_path(d.get("path",VIRTUAL_HOME))
            if p.is_dir(): shutil.rmtree(p)
            elif p.exists(): p.unlink()
            log("deleted: "+str(p.name)); self.send_json({"ok":True}); return
        if u.path == "/api/files/upload":
            # multipart is intentionally avoided; upload JSON base64.
            import base64
            d=json.loads(self.body() or b"{}"); folder=safe_path(d.get("path",VIRTUAL_HOME))
            name=Path(str(d.get("name","upload.bin"))).name
            (folder/name).write_bytes(base64.b64decode(d.get("data",""))); log("uploaded: "+name)
            self.send_json({"ok":True}); return
        if u.path == "/api/files/create":
            d=json.loads(self.body() or b"{}"); folder=safe_path(d.get("path",VIRTUAL_HOME))
            name=str(d.get("name","")).strip()
            if not name or name in (".","..") or Path(name).name != name: self.send_json({"error":"Invalid file name"},400); return
            target=(folder/name).resolve()
            try: target.relative_to(HOME)
            except ValueError: self.send_json({"error":"Path outside /home/container is blocked"},403); return
            if target.exists(): self.send_json({"error":"A file or folder with that name already exists"},409); return
            target.write_text("",encoding="utf-8"); log("file created: "+name); self.send_json({"ok":True,"path":virtual_path(target)}); return
        if u.path == "/api/files/save":
            d=json.loads(self.body() or b"{}"); p=safe_path(d.get("path",""))
            if not p.is_file(): self.send_json({"error":"File not found"},404); return
            content=d.get("content","")
            if not isinstance(content,str) or len(content.encode("utf-8")) > 2_000_000: self.send_json({"error":"Text must be under 2 MB"},413); return
            p.write_text(content,encoding="utf-8"); log("file edited: "+p.name); self.send_json({"ok":True}); return
        if u.path == "/api/files/zip":
            d=json.loads(self.body() or b"{}"); items=d.get("paths",[])
            folder=safe_path(d.get("folder",VIRTUAL_HOME)); name=str(d.get("name","archive.zip")).strip()
            if not name: self.send_json({"error":"ZIP name is required"},400); return
            if not name.lower().endswith(".zip"): name += ".zip"
            if Path(name).name != name: self.send_json({"error":"Invalid ZIP name"},400); return
            target=(folder/name).resolve()
            try: target.relative_to(HOME)
            except ValueError: self.send_json({"error":"Invalid destination"},403); return
            if target.exists(): self.send_json({"error":"ZIP file already exists"},409); return
            if not items: self.send_json({"error":"Select at least one file or folder"},400); return
            with zipfile.ZipFile(target,"w",zipfile.ZIP_DEFLATED) as zf:
                for raw in items:
                    src=safe_path(raw)
                    if not src.exists(): continue
                    if src == target: continue
                    if src.is_file(): zf.write(src,src.name)
                    elif src.is_dir():
                        for child in src.rglob("*"):
                            resolved=child.resolve()
                            try: resolved.relative_to(HOME)
                            except ValueError: continue
                            if child.is_file(): zf.write(child, str(Path(src.name)/child.relative_to(src)))
                            elif child.is_dir(): zf.write(child, str(Path(src.name)/child.relative_to(src))+"/")
            log("ZIP created: "+name); self.send_json({"ok":True,"name":name}); return
        if u.path == "/api/files/unzip":
            d=json.loads(self.body() or b"{}"); archive=safe_path(d.get("path",""))
            if not archive.is_file() or archive.suffix.lower() != ".zip": self.send_json({"error":"Choose a ZIP archive"},400); return
            dest=safe_path(d.get("destination",virtual_path(archive.parent)))
            try:
                with zipfile.ZipFile(archive,"r") as zf:
                    for info in zf.infolist():
                        member=Path(info.filename)
                        if member.is_absolute() or ".." in member.parts: self.send_json({"error":"Unsafe path in ZIP archive"},400); return
                        out=(dest/member).resolve()
                        try: out.relative_to(HOME)
                        except ValueError: self.send_json({"error":"ZIP contains a path outside /home/container"},400); return
                        # Refuse symlink entries.
                        mode=(info.external_attr >> 16) & 0o170000
                        if mode == 0o120000: self.send_json({"error":"ZIP symlinks are not allowed"},400); return
                    zf.extractall(dest)
            except zipfile.BadZipFile: self.send_json({"error":"Invalid or damaged ZIP file"},400); return
            log("ZIP extracted: "+archive.name); self.send_json({"ok":True}); return
        if u.path == "/api/server/action":
            d=json.loads(self.body() or b"{}"); action=d.get("action")
            # These buttons control only this local web app process.
            if action=="restart": self.send_json({"ok":True,"message":"Restart the Python process from Terminal to restart this panel."}); return
            if action=="stop": self.send_json({"ok":True,"message":"Use CTRL+C in the Terminal process to stop the panel."}); return
            if action=="start": self.send_json({"ok":True,"message":"Panel is already running."}); return
        self.send_json({"error":"Not found"},404)
    def do_DELETE(self):
        if not self.require_auth(): return
        u=urllib.parse.urlparse(self.path); sid=urllib.parse.parse_qs(u.query).get("id",[""])[0]
        with LOCK:
            s=SESSIONS.pop(sid,None)
        if s:
            try: s["proc"].terminate(); os.close(s["fd"])
            except Exception: pass
            log("terminal session removed: "+s["name"])
        self.send_json({"ok":True})

if __name__=="__main__":
    print(f"\n  Local panel: http://127.0.0.1:{PORT}\n  Home folder: {VIRTUAL_HOME} (physical storage: {HOME})\n  Owner https://t.me/marcofakelag\n")
    log("panel started")
    ThreadingHTTPServer((HOST,PORT),Handler).serve_forever()
