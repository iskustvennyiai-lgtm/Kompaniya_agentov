"""Класс-Пульт — агент: виден в трее, показывает баннер при просмотре/управлении."""
import ctypes, io, json, os, queue, socket, subprocess, sys, threading, time
from ctypes import wintypes
import tkinter as tk
from tkinter import filedialog, messagebox

import psutil, pystray
from mss import mss
from PIL import Image, ImageDraw, ImageTk

import cp_core as core

NO_WINDOW = 0x08000000
CRITICAL = {"system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
            "services.exe", "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe",
            "fontdrvhost.exe", "sihost.exe", "ctfmon.exe", "taskhostw.exe", "runtimebroker.exe"}
STATE = {"pc": 0, "key": b"", "teacher_ip": "", "policy": {"on": False, "names": []},
         "view": 0.0, "control": 0.0, "freeze": 0.0, "freeze_text": "", "show": 0.0,
         "quit": False}
BUS = queue.Queue()


# ---------- экран ----------
def screenshot(width=1280, quality=60):
    width = max(160, min(int(width), core.MAX_SHOT_W))
    quality = max(20, min(int(quality), 95))
    with mss() as s:
        raw = s.grab(s.monitors[0])        # [0] = весь виртуальный рабочий стол
    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    if img.width > width:
        img = img.resize((width, max(1, round(img.height * width / img.width))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


# ---------- ввод (SendInput, координаты по всему виртуальному экрану) ----------
ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _MI(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ULONG_PTR)]


class _KI(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ULONG_PTR)]


class _U(ctypes.Union):
    _fields_ = [("mi", _MI), ("ki", _KI)]


class _IN(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


_u32 = ctypes.windll.user32
_u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_IN), ctypes.c_int]
_u32.SendInput.restype = wintypes.UINT
_BTN = {"l": (0x0002, 0x0004), "r": (0x0008, 0x0010), "m": (0x0020, 0x0040)}
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x6F, 0x90}


def _push(item):
    _u32.SendInput(1, ctypes.byref(item), ctypes.sizeof(_IN))


def _mouse(flags, dx=0, dy=0, data=0):
    i = _IN(type=0)
    i.u.mi = _MI(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    _push(i)


def _abs(x, y):
    vx, vy = _u32.GetSystemMetrics(76), _u32.GetSystemMetrics(77)
    vw, vh = _u32.GetSystemMetrics(78), _u32.GetSystemMetrics(79)
    px = vx + min(max(float(x), 0.0), 1.0) * max(vw - 1, 1)
    py = vy + min(max(float(y), 0.0), 1.0) * max(vh - 1, 1)
    return int((px - vx) * 65535 / max(vw - 1, 1)), int((py - vy) * 65535 / max(vh - 1, 1))


def apply_events(events):
    if STATE["freeze"] or not isinstance(events, list):
        return 0
    n = 0
    for e in events[:120]:
        if not isinstance(e, dict):
            continue
        t = e.get("t")
        try:
            if t == "move":
                dx, dy = _abs(e.get("x", 0), e.get("y", 0))
                _mouse(0x0001 | 0x8000, dx, dy)
            elif t == "btn":
                dx, dy = _abs(e.get("x", 0), e.get("y", 0))
                _mouse(0x0001 | 0x8000, dx, dy)
                _mouse(_BTN.get(e.get("b", "l"), _BTN["l"])[0 if e.get("down") else 1])
            elif t == "wheel":
                _mouse(0x0800, data=int(e.get("d", 0)))
            elif t == "key":
                vk = int(e.get("vk", 0)) & 0xFFFF
                if not vk:
                    continue
                flags = (0 if e.get("down") else 0x0002) | (0x0001 if vk in _EXTENDED else 0)
                i = _IN(type=1)
                i.u.ki = _KI(vk, 0, flags, 0, 0)
                _push(i)
            elif t == "text":
                for ch in str(e.get("s", ""))[:64]:
                    code = ord(ch)
                    if code > 0xFFFF:
                        continue
                    for flags in (0x0004, 0x0004 | 0x0002):   # KEYEVENTF_UNICODE / KEYUP
                        i = _IN(type=1)
                        i.u.ki = _KI(0, code, flags, 0, 0)
                        _push(i)
            else:
                continue
        except Exception:
            continue
        n += 1
    if n:
        STATE["control"] = time.time()
    return n


# ---------- процессы ----------
def window_titles():
    titles = {}
    proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _):
        if _u32.IsWindowVisible(hwnd):
            n = _u32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                _u32.GetWindowTextW(hwnd, buf, n + 1)
                pid = wintypes.DWORD()
                _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                titles.setdefault(pid.value, []).append(buf.value)
        return True

    _u32.EnumWindows(proc_t(cb), 0)
    return titles


def list_procs():
    titles, out = window_titles(), []
    for p in psutil.process_iter(["pid", "name"]):
        t = titles.get(p.info["pid"])
        if t and (p.info["name"] or "").lower() not in CRITICAL:
            out.append({"pid": p.info["pid"], "name": p.info["name"], "title": " | ".join(t)[:160]})
    return sorted(out, key=lambda d: (d["name"] or "").lower())


def base_name(name):
    b = os.path.basename(str(name)).strip().lower()
    return b if b.endswith(".exe") else b + ".exe"


def kill(pids=(), names=()):
    want = {base_name(n) for n in names} - CRITICAL
    pids = {int(p) for p in pids}
    me, done = os.getpid(), 0
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if p.info["pid"] <= 4 or p.info["pid"] == me or (p.info["name"] or "").lower() in CRITICAL:
                continue
            if p.info["pid"] in pids or (p.info["name"] or "").lower() in want:
                p.kill()
                done += 1
        except Exception:
            pass
    return done


def policy_loop():
    while True:
        time.sleep(5)
        pol = STATE["policy"]
        if not pol["on"] or not pol["names"]:
            continue
        try:
            closed = kill(names=pol["names"])
            if closed:
                BUS.put(("policy", closed))
        except Exception:
            pass


# ---------- обработчик команд ----------
def handle(ch, cfg):
    try:
        req = json.loads(ch.recv().decode())
        op, a = req.get("op"), req.get("a", {})
        if not isinstance(a, dict):
            a = {}
        blob = ch.recv() if req.get("in") else None
        resp, out = {"ok": True}, None

        if op == "info":
            resp.update(pc=STATE["pc"], ver=core.VERSION, app=core.foreground_title(),
                        policy=bool(STATE["policy"]["on"]))
        elif op == "shot":
            STATE["view"] = time.time()
            out = screenshot(int(a.get("w", 1280)), int(a.get("q", 60)))
        elif op == "input":
            resp["n"] = apply_events(a.get("events", []))
        elif op == "put":
            if blob is None or len(blob) > core.MAX_FILE:
                raise ValueError("пустой или слишком большой файл")
            folder = core.desk_dir()
            os.makedirs(folder, exist_ok=True)
            path = core.unique_path(folder, a.get("name", "file.bin"))
            with open(path, "wb") as f:
                f.write(blob)
            BUS.put(("file", path))
        elif op == "procs":
            resp["items"] = list_procs()
        elif op == "kill":
            resp["n"] = kill([int(x) for x in a.get("pids", [])], a.get("names", []))
        elif op == "freeze":
            BUS.put(("freeze", (bool(a.get("on")), str(a.get("text", ""))[:120])))
        elif op == "show":
            if a.get("off"):
                BUS.put(("show", None))
            elif blob is None:
                raise ValueError("нет кадра")
            else:
                BUS.put(("show", blob))
        elif op == "policy":
            STATE["policy"] = {"on": bool(a.get("on")),
                               "names": sorted({base_name(n) for n in a.get("names", [])} - CRITICAL)}
            cfg.setdefault("agent", {})["policy"] = STATE["policy"]
            core.save_cfg(cfg)
            BUS.put(("policy_set", STATE["policy"]["on"]))
        elif op == "msg":
            BUS.put(("msg", str(a.get("text", ""))[:800]))
        elif op == "power":
            mode = a.get("mode")
            acts = {"shutdown": ["shutdown", "/s", "/t", "5"],
                    "restart": ["shutdown", "/r", "/t", "5"],
                    "logoff": ["shutdown", "/l"],
                    "lock": None}
            if mode not in acts:
                raise ValueError("неизвестный режим")

            def act():
                try:
                    if mode == "lock":
                        _u32.LockWorkStation()
                    else:
                        subprocess.Popen(acts[mode], creationflags=NO_WINDOW)
                except Exception:
                    pass

            timer = threading.Timer(1.0, act)
            timer.daemon = True
            timer.start()
        else:
            raise ValueError("неизвестная команда")

        resp["out"] = out is not None
        ch.send(json.dumps(resp, ensure_ascii=False).encode())
        if out is not None:
            ch.send(out)
    except Exception as ex:
        try:
            ch.send(json.dumps({"ok": False, "err": str(ex)[:200]}, ensure_ascii=False).encode())
        except Exception:
            pass
    finally:
        ch.close()


def server_loop(key, cfg):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", core.TCP_PORT))
    s.listen(16)
    while True:
        conn, _ = s.accept()
        try:
            conn.settimeout(30)
            ch = core.accept(conn, key)
            threading.Thread(target=handle, args=(ch, cfg), daemon=True).start()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass


# ---------- автозапуск (только с согласия) ----------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" agent'
    exe = sys.executable
    if os.path.basename(exe).lower() == "python.exe":
        quiet = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(quiet):
            exe = quiet
    return f'"{exe}" "{os.path.abspath(sys.argv[0])}" agent'


def autostart_set(enabled):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, "ClassPult", 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, "ClassPult")
            except FileNotFoundError:
                pass


def autostart_on():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "ClassPult")
            return True
    except Exception:
        return False


# ---------- интерфейс агента ----------
def setup_dialog(prev=None):
    win = tk.Tk()
    win.title("Класс-Пульт — настройка ученического ПК")
    win.configure(bg="#1e2430")
    win.resizable(False, False)
    tk.Label(win, text="Настройка ученического компьютера", bg="#1e2430", fg="#fff",
             font=("Segoe UI", 13, "bold")).grid(row=0, column=0, columnspan=2, padx=18, pady=(16, 4))
    tk.Label(win, text="Учитель этого кабинета сможет видеть экран, отправлять файлы,\n"
                       "закрывать программы и управлять мышью. Во время просмотра\n"
                       "сверху экрана показывается заметная плашка.",
             bg="#1e2430", fg="#9fb0c8", justify="left").grid(row=1, column=0, columnspan=2, padx=18, pady=(0, 10))
    fields = {}
    for i, (key, label, secret) in enumerate([("room", "Кабинет:", False), ("pc", "Номер ПК:", False),
                                              ("password", "Пароль кабинета:", True)], start=2):
        tk.Label(win, text=label, bg="#1e2430", fg="#dfe6f2").grid(row=i, column=0, sticky="e", padx=14, pady=4)
        e = tk.Entry(win, width=26, show="*" if secret else "")
        e.grid(row=i, column=1, padx=14, pady=4)
        if prev and key in prev:
            e.insert(0, str(prev[key]))
        fields[key] = e
    auto = tk.BooleanVar(value=True)
    agree = tk.BooleanVar(value=False)
    tk.Checkbutton(win, text="Запускать при входе в Windows", variable=auto, bg="#1e2430", fg="#dfe6f2",
                   selectcolor="#1e2430", activebackground="#1e2430").grid(row=5, column=0, columnspan=2, pady=(8, 0))
    tk.Checkbutton(win, text="Я уведомлён о наблюдении и согласен", variable=agree, bg="#1e2430", fg="#7fd18a",
                   selectcolor="#1e2430", activebackground="#1e2430").grid(row=6, column=0, columnspan=2)
    result = {}

    def ok():
        room, pc, pw = (fields[k].get().strip() for k in ("room", "pc", "password"))
        if not room or not pc.isdigit() or not pw:
            messagebox.showwarning("Проверьте поля", "Кабинет и пароль — любые, номер ПК — число.", parent=win)
            return
        if not pw.isascii():
            messagebox.showwarning("Проверьте пароль", "Пароль — латиница, цифры и знаки.", parent=win)
            return
        if not agree.get():
            messagebox.showwarning("Согласие", "Отметьте согласие — это школьный компьютер.", parent=win)
            return
        result.update(room=room, pc=int(pc), password=pw, autostart=auto.get())
        win.destroy()

    tk.Button(win, text="Установить", command=ok, bg="#2f855a", fg="#fff", width=16,
              relief="flat", pady=6).grid(row=7, column=1, sticky="e", padx=14, pady=14)
    win.mainloop()
    return result or None


# ---------- заморозка и показ экрана учителя ----------
def _screen_box():
    return (_u32.GetSystemMetrics(76), _u32.GetSystemMetrics(77),
            _u32.GetSystemMetrics(78), _u32.GetSystemMetrics(79))


class Curtain:
    """Полноэкранная плашка на время объяснения. Знает только главный поток Tk."""

    def __init__(self, root):
        self.root, self.win, self.label = root, None, None

    def show(self, text):
        vx, vy, vw, vh = _screen_box()
        if self.win is None or not self.win.winfo_exists():
            self.win = tk.Toplevel(self.root)
            self.win.overrideredirect(True)
            self.win.configure(bg="#14203a")
            self.win.geometry(f"{vw}x{vh}+{vx}+{vy}")
            self.win.attributes("-topmost", True)
            self.win.protocol("WM_DELETE_WINDOW", lambda: None)
            self.label = tk.Label(self.win, bg="#14203a", fg="#e8eef8", justify="center",
                                  font=("Segoe UI", 24, "bold"), wraplength=max(vw - 200, 400))
            self.label.pack(expand=True, fill="both")
            for seq in ("<Key>", "<Button>", "<MouseWheel>"):
                self.win.bind(seq, lambda e: "break")
            self.win.focus_force()
        self.label.config(text="⏸  " + (text or "Идёт объяснение"))
        self.win.lift()

    def hide(self):
        if self.win is not None and self.win.winfo_exists():
            self.win.destroy()
        self.win = None


class Board:
    """Полноэкранное окно с кадрами экрана учителя."""

    def __init__(self, root):
        self.root, self.win, self.pic = root, None, None

    def visible(self):
        return self.win is not None and self.win.winfo_exists()

    def show(self, data):
        try:
            img = Image.open(io.BytesIO(data))
        except Exception:
            return
        vx, vy, vw, vh = _screen_box()
        scale = min(vw / img.width, vh / img.height)
        if scale < 1.0:
            img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))),
                             Image.LANCZOS)
        ph = ImageTk.PhotoImage(img)
        if not self.visible():
            self.win = tk.Toplevel(self.root)
            self.win.overrideredirect(True)
            self.win.configure(bg="#000")
            self.win.geometry(f"{vw}x{vh}+{vx}+{vy}")
            self.win.attributes("-topmost", True)
            self.win.protocol("WM_DELETE_WINDOW", lambda: None)
            self.pic = tk.Label(self.win, bg="#000")
            self.pic.pack(fill="both", expand=True)
        self.pic.config(image=ph)
        self.pic.image = ph
        self.win.lift()

    def hide(self):
        if self.visible():
            self.win.destroy()
        self.win = None


def send_work(paths):
    """Отправка файлов учителю. Адрес учителя берём из последнего поиска."""
    teacher = STATE["teacher_ip"]
    if not teacher:
        BUS.put(("note", "Учитель ещё не искал компьютеры в сети.\nПопробуйте ещё раз через минуту."))
        return
    sent = err = 0
    for path in paths:
        try:
            if os.path.getsize(path) > core.MAX_FILE:
                err += 1
                continue
            with open(path, "rb") as f:
                data = f.read()
            ch = core.connect(teacher, STATE["key"], port=core.TCP_IN_PORT)
            try:
                core.call(ch, "upload", {"name": os.path.basename(path), "pc": STATE["pc"],
                                         "host": socket.gethostname()}, data)
            finally:
                ch.close()
            sent += 1
        except Exception:
            err += 1
    BUS.put(("note", f"Учителю отправлено: {sent}. Ошибок: {err}."))


class Status:
    """Плашка, заморозка, показ экрана и сообщения. Всё в главном потоке Tk."""

    def __init__(self, root):
        self.root, self.bar = root, None
        self.curtain, self.board = Curtain(root), Board(root)

    def show(self, text):
        if self.bar is None or not self.bar.winfo_exists():
            self.bar = tk.Toplevel(self.root)
            self.bar.overrideredirect(True)
            self.bar.attributes("-topmost", True)
            self.lbl = tk.Label(self.bar, bg="#c0392b", fg="#fff", font=("Segoe UI", 11, "bold"),
                                padx=16, pady=5)
            self.lbl.pack()
        self.lbl.config(text=text)
        self.bar.update_idletasks()
        self.bar.geometry(f"+{max(0, (self.bar.winfo_screenwidth() - self.bar.winfo_width()) // 2)}+0")

    def hide(self):
        if self.bar is not None and self.bar.winfo_exists():
            self.bar.destroy()
        self.bar = None

    def tick(self):
        if STATE["quit"]:
            self.root.destroy()
            return
        frame = None
        try:
            while True:
                kind, val = BUS.get_nowait()
                if kind == "msg":
                    messagebox.showinfo("Класс-Пульт · сообщение от учителя", val, parent=self.root)
                elif kind == "note":
                    messagebox.showinfo("Класс-Пульт", val, parent=self.root)
                elif kind == "file":
                    messagebox.showinfo("Класс-Пульт", f"Учитель прислал файл:\n{os.path.basename(val)}",
                                        parent=self.root)
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(val)])
                elif kind == "freeze":
                    on, text = val
                    STATE["freeze"] = time.time() if on else 0.0
                    if text:
                        STATE["freeze_text"] = text
                elif kind == "show":
                    if val is None:
                        self.board.hide()
                        STATE["show"] = 0.0
                    else:
                        frame = val          # рисуем только последний кадр из очереди
                elif kind == "pick":
                    self.pick_and_send()
                elif kind in ("policy", "policy_set"):
                    pass  # тихо: ученику не мешаем
        except queue.Empty:
            pass
        if frame is not None:
            self.board.show(frame)
            STATE["show"] = time.time()      # время последнего кадра учителя

        now = time.time()
        if STATE["freeze"] and now - STATE["freeze"] > 900:   # страховка: 15 минут
            STATE["freeze"] = 0.0
        if STATE["show"] and now - STATE["show"] > 20:        # кадры перестали приходить
            STATE["show"] = 0.0
            self.board.hide()
        board_on = self.board.visible()
        if STATE["freeze"] and not board_on:
            self.curtain.show(STATE["freeze_text"])
        else:
            self.curtain.hide()

        if board_on:
            self.hide()                       # кадр учителя перекрывает плашку
        elif now - STATE["control"] < 3:
            self.show("🖱  Учитель управляет этим компьютером")
        elif now - STATE["view"] < 3:
            self.show("👁  Учитель просматривает экран")
        else:
            self.hide()
        self.root.after(700, self.tick)

    def pick_and_send(self):
        paths = filedialog.askopenfilenames(parent=self.root, title="Что сдать учителю")
        if paths:
            threading.Thread(target=send_work, args=(paths,), daemon=True).start()


def main():
    if os.name != "nt":
        raise SystemExit("Агент Класс-Пульт работает только в Windows.")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    cfg = core.load_cfg()
    agent = cfg.get("agent")
    if agent is None or "--setup" in sys.argv:
        fresh = setup_dialog(agent)
        if not fresh:
            return
        agent = {"room": fresh["room"], "pc": fresh["pc"]}
        core.set_password(agent, fresh["password"])
        cfg["agent"] = agent
        core.save_cfg(cfg)
        autostart_set(fresh["autostart"])
    STATE["pc"] = agent["pc"]
    STATE["policy"] = agent.get("policy") or {"on": False, "names": []}
    try:
        password = core.get_password(agent)
    except OSError as ex:
        messagebox.showerror("Класс-Пульт", f"{ex}\n\nЗапустите агент с ключом --setup.")
        return
    key = core.room_key(agent["room"], password)

    def beacon():
        return {"pc": STATE["pc"], "host": socket.gethostname(), "mac": core.mac_address(),
                "ver": core.VERSION, "app": core.foreground_title(),
                "policy": bool(STATE["policy"]["on"]), "freeze": bool(STATE["freeze"]),
                "show": bool(STATE["show"])}

    STATE["key"] = key

    def remember_teacher(ip):
        STATE["teacher_ip"] = ip

    for target, args in ((core.responder, (key, beacon, remember_teacher)), (server_loop, (key, cfg)),
                         (policy_loop, ())):
        threading.Thread(target=target, args=args, daemon=True).start()

    root = tk.Tk()
    root.withdraw()
    status = Status(root)
    status.tick()

    img = Image.new("RGB", (64, 64), "#2b6cb0")
    ImageDraw.Draw(img).rectangle((10, 14, 54, 44), outline="#ffffff", width=4)
    ImageDraw.Draw(img).rectangle((26, 46, 38, 52), fill="#ffffff")

    def quit_agent(icon, item):
        STATE["quit"] = True      # Tk закрывает главный цикл из своего потока
        icon.stop()

    icon = pystray.Icon("classpult", img, f"Класс-Пульт · ПК-{STATE['pc']:02d}",
                        pystray.Menu(pystray.MenuItem("Сдать работу учителю",
                                                      lambda i, it: BUS.put(("pick", None))),
                                     pystray.MenuItem("Автозапуск", lambda i, it: autostart_set(not autostart_on()),
                                                      checked=lambda it: autostart_on()),
                                     pystray.MenuItem("Выход", quit_agent)))
    threading.Thread(target=icon.run, daemon=True).start()
    root.mainloop()
