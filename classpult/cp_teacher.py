"""Класс-Пульт — панель учителя: список ПК, экраны, файлы, процессы, питание."""
import io, json, math, os, queue, socket, sys, threading, time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from mss import mss
from PIL import Image, ImageTk

import cp_core as core

BG, PANEL, FG, ACCENT = "#161b26", "#212a3a", "#e8eef8", "#4a9eff"
QUALITY = {"Быстро": (960, 45), "Средне": (1366, 65), "Чётко": (1920, 82)}
TILE_Q = (520, 42)
POLICY_OFF = "🛡 Надзор: выкл"
FREEZE_OFF = "❄ Заморозить"
SHOW_OFF = "🖥 Мой экран"


class Pool:
    """Постоянное шифрованное соединение на каждый ПК + переподключение."""

    def __init__(self, key):
        self.key, self.chans, self.locks = key, {}, {}
        self.guard = threading.Lock()

    def _get(self, ip):
        with self.guard:
            if ip not in self.chans:
                self.chans[ip] = core.connect(ip, self.key)
                self.locks[ip] = threading.Lock()
            return self.chans[ip], self.locks[ip]

    def drop(self, ip):
        with self.guard:
            ch = self.chans.pop(ip, None)
            self.locks.pop(ip, None)
        if ch:
            ch.close()

    def call(self, ip, op, args=None, blob=None, timeout=25):
        last = None
        for _ in range(2):
            try:
                ch, lock = self._get(ip)
                with lock:
                    ch.sock.settimeout(timeout)
                    return core.call(ch, op, args, blob)
            except Exception as ex:
                last = ex
                self.drop(ip)
        raise last


class Panel(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Класс-Пульт {core.VERSION} — учитель")
        self.geometry("1150x680")
        self.configure(bg=BG)
        self.alive = True
        self.cfg = core.load_cfg()
        t = self.cfg.get("teacher")
        if not t:
            room = simpledialog.askstring("Класс-Пульт", "Номер кабинета:", parent=self)
            pw = simpledialog.askstring("Класс-Пульт", "Пароль кабинета:", parent=self, show="*")
            if not room or not pw:
                sys.exit()
            t = {"room": room.strip()}
            core.set_password(t, pw.strip())
            self.cfg["teacher"] = t
            core.save_cfg(self.cfg)
        self.room = t["room"]
        try:
            password = core.get_password(t)
        except OSError as ex:
            messagebox.showerror("Класс-Пульт", f"{ex}\n\nУдалите файл {core.CFG_PATH} "
                                 "и введите пароль кабинета снова.", parent=self)
            sys.exit(1)
        self.key = core.room_key(self.room, password)
        self.pool = Pool(self.key)
        self.pcs = {ip: dict(d, seen=0) for ip, d in self.cfg.get("known", {}).items()}
        self.frozen = False
        self.freeze_sent_at = 0.0      # время последней команды заморозки
        self.show_sent_at = 0.0        # время последней команды показа экрана
        self.broadcasting = False
        self.bcast_stop = threading.Event()
        self._build()
        self.scan_loop()
        self.bg(self.inbox_loop)

    # ---------- каркас окна ----------
    def _build(self):
        head = tk.Frame(self, bg=BG)
        head.pack(fill="x", padx=16, pady=10)
        tk.Label(head, text="КЛАСС-ПУЛЬТ", bg=BG, fg=FG, font=("Segoe UI", 17, "bold")).pack(side="left")
        tk.Label(head, text=f"кабинет {self.room}", bg=PANEL, fg=FG, padx=10, pady=4).pack(side="left", padx=12)
        self.online_lbl = tk.Label(head, text="", bg=BG, fg="#8fa3bd")
        self.online_lbl.pack(side="left")

        cols = ("pc", "host", "ip", "state", "app", "ver")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", selectmode="extended")
        for c, title, w in (("pc", "ПК", 60), ("host", "Имя", 150), ("ip", "IP", 120),
                            ("state", "Состояние", 120), ("app", "Активное окно", 480), ("ver", "Версия", 70)):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=16)

        rows = [
            [("📤 Файл…", self.send_files), ("💬 Сообщение", self.send_msg),
             ("👁 Экран", lambda: self.open_screen(False)), ("🖱 Управление", lambda: self.open_screen(True)),
             ("🖼 Мозаика", self.mosaic)],
            [("📋 Процессы", self.procs_window), ("🚫 Запреты…", self.edit_ban),
             (POLICY_OFF, self.toggle_policy), ("🔒 Заблокировать", lambda: self.power("lock")),
             ("⏻ Выключить", lambda: self.power("shutdown")), ("🔄 Перезагрузить", lambda: self.power("restart")),
             ("⚡ Включить (WOL)", self.wake)],
            [(FREEZE_OFF, self.toggle_freeze), (SHOW_OFF, self.toggle_broadcast),
             ("🩺 Проверка связи", self.check_link), ("📥 Работы", self.open_works)],
        ]
        for row in rows:
            bar = tk.Frame(self, bg=BG)
            bar.pack(fill="x", padx=16, pady=(6, 0))
            for text, cmd in row:
                b = tk.Button(bar, text=text, command=cmd, bg=PANEL, fg=FG, relief="flat",
                              padx=10, pady=5, activebackground=ACCENT)
                b.pack(side="left", padx=(0, 6))
                if text == POLICY_OFF:
                    self.policy_btn = b
                elif text == FREEZE_OFF:
                    self.freeze_btn = b
                elif text == SHOW_OFF:
                    self.show_btn = b
        self.status = tk.Label(self, text="Выберите ПК в списке. Ничего не выбрано — действие на все включённые.",
                               bg=BG, fg="#8fa3bd", anchor="w")
        self.status.pack(fill="x", padx=16, pady=8)
        self.protocol("WM_DELETE_WINDOW", self.close)

    def say(self, text):
        if self.alive:
            self.status.config(text=text)

    def call_soon(self, fn, *a):
        """Вызов из рабочего потока безопасно, через очередь событий Tk."""
        try:
            self.after(0, fn, *a)
        except (RuntimeError, tk.TclError):
            pass

    def bg(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def close(self):
        self.alive = False
        self.broadcasting = False
        self.bcast_stop.set()
        self.destroy()

    # ---------- поиск ----------
    def scan_loop(self):
        def work():
            try:
                found = core.probe(self.key, self.room)
            except Exception:
                found = []
            self.call_soon(self.refresh, found)
        self.bg(work)
        if self.alive:
            try:
                self.after(5000, self.scan_loop)
            except (RuntimeError, tk.TclError):
                pass

    def refresh(self, found):
        now, fresh = time.time(), []
        for info in found:
            ip = info.get("ip")
            if not ip:
                continue
            if ip not in self.pcs:
                fresh.append(ip)
            self.pcs[ip] = dict(info, seen=now)
        online = {ip for ip in self.pcs if self.online(ip)}
        if self.cfg.get("policy_on") and fresh:
            self.push_policy([ip for ip in fresh if ip in online])
        known = {ip: {"pc": d.get("pc", 0), "host": d.get("host", ""), "mac": d.get("mac", "")}
                 for ip, d in self.pcs.items()}
        if self.cfg.get("known") != known:
            self.cfg["known"] = known
            core.save_cfg(self.cfg)
        self.sync_freeze()
        self.sync_show()
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        for ip, d in sorted(self.pcs.items(), key=lambda kv: kv[1].get("pc", 0)):
            on = self.online(ip)
            if not on:
                state = "○ выключен"
            elif d.get("freeze"):
                state = "❄ заморожен"
            elif d.get("policy"):
                state = "🛡 надзор"
            else:
                state = "● на связи"
            ver = d.get("ver", "")
            if ver and ver != core.VERSION:
                ver += " ⚠"
            self.tree.insert("", "end", iid=ip, values=(f"{d.get('pc', 0):02d}", d.get("host", ""), ip,
                                                        state, d.get("app", "") if on else "", ver))
        for ip in selected & set(self.tree.get_children()):
            self.tree.selection_add(ip)
        self.online_lbl.config(text=f"на связи: {len(online)} / {len(self.pcs)}")

    def online(self, ip):
        return time.time() - self.pcs.get(ip, {}).get("seen", 0) < 16

    def targets(self, online_only=True):
        ips = list(self.tree.selection()) or list(self.pcs)
        return [ip for ip in ips if self.online(ip)] if online_only else ips

    def one(self):
        sel = self.tree.selection()
        if len(sel) != 1:
            self.say("Для этого действия выберите ровно один ПК.")
            return None
        return sel[0]

    def fanout(self, ips, op, args=None, blob=None, done=None):
        def work():
            ok, err = 0, 0
            for ip in ips:
                try:
                    self.pool.call(ip, op, args, blob)
                    ok += 1
                except Exception:
                    err += 1
                    self.pool.drop(ip)

            def finish():
                if done:
                    done()
                else:
                    self.say(f"{op}: успешно {ok}, ошибок {err}")
            self.call_soon(finish)
        self.bg(work)

    # ---------- файлы и сообщения ----------
    def send_files(self):
        ips = self.targets()
        if not ips:
            return self.say("Нет включённых ПК.")
        paths = filedialog.askopenfilenames(title="Что отправить")
        if not paths:
            return
        self.say(f"Отправка {len(paths)} файл(ов) на {len(ips)} ПК…")

        def work():
            ok = err = big = 0
            for path in paths:
                try:
                    if os.path.getsize(path) > core.MAX_FILE:
                        big += 1
                        continue
                    with open(path, "rb") as f:
                        data = f.read()
                except OSError:
                    err += 1
                    continue
                for ip in ips:
                    try:
                        self.pool.call(ip, "put", {"name": os.path.basename(path)}, data, timeout=90)
                        ok += 1
                    except Exception:
                        err += 1

            def finish():
                text = f"Файлы: доставлено {ok}, ошибок {err}"
                if big:
                    text += f", больше {core.MAX_FILE >> 20} МБ: {big}"
                self.say(text)
            self.call_soon(finish)
        self.bg(work)

    def send_msg(self):
        ips = self.targets()
        if not ips:
            return self.say("Нет включённых ПК.")
        text = simpledialog.askstring("Сообщение", f"Текст для {len(ips)} ПК:", parent=self)
        if text and text.strip():
            self.fanout(ips, "msg", {"text": text.strip()[:800]})

    # ---------- питание ----------
    def power(self, mode):
        ips = self.targets()
        words = {"lock": "заблокировать", "shutdown": "выключить", "restart": "перезагрузить"}
        if not ips:
            return self.say("Нет включённых ПК.")
        if messagebox.askyesno("Подтверждение", f"{words[mode]} {len(ips)} ПК?"):
            self.fanout(ips, "power", {"mode": mode})

    def wake(self):
        ips = [ip for ip in (self.tree.selection() or self.pcs) if not self.online(ip)]
        sent = nomac = 0
        for ip in ips:
            mac = self.pcs[ip].get("mac")
            if not mac:
                nomac += 1
                continue
            try:
                core.wake_on_lan(mac)
                sent += 1
            except Exception:
                nomac += 1
        text = f"Wake-on-LAN отправлен: {sent} ПК (нужна поддержка в BIOS/сетевой карте)."
        if nomac:
            text += f" Без MAC-адреса: {nomac}."
        self.say(text)

    # ---------- процессы и запреты ----------
    def procs_window(self):
        ip = self.one()
        if not ip:
            return
        win = tk.Toplevel(self)
        win.title(f"ПК-{self.pcs[ip]['pc']:02d} — процессы")
        win.geometry("760x460")
        bar = tk.Frame(win)
        bar.pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        info = tk.Label(win, text="Загрузка…", anchor="w")
        info.pack(side="bottom", fill="x", padx=8)
        tree = ttk.Treeview(win, columns=("name", "title", "pid"), show="headings")
        for c, t, w in (("name", "Программа", 170), ("title", "Окно", 480), ("pid", "PID", 70)):
            tree.heading(c, text=t)
            tree.column(c, width=w)
        tree.pack(fill="both", expand=True, padx=8, pady=8)

        def load():
            def work():
                try:
                    resp, _ = self.pool.call(ip, "procs")
                    items = resp["items"]
                except Exception:
                    items = None

                def fill():
                    if not win.winfo_exists():
                        return
                    tree.delete(*tree.get_children())
                    for d in items or []:
                        tree.insert("", "end", values=(d["name"], d["title"], d["pid"]))
                    info.config(text=f"Окон: {len(items)}" if items is not None else "Нет связи")
                self.call_soon(fill)
            self.bg(work)

        def close_sel():
            try:
                pids = [int(tree.set(r, "pid")) for r in tree.selection()]
            except ValueError:
                return
            if pids and messagebox.askyesno("Подтверждение", f"Закрыть {len(pids)} программ? "
                                            "Несохранённое будет потеряно.", parent=win):
                def work():
                    try:
                        self.pool.call(ip, "kill", {"pids": pids})
                    except Exception:
                        pass
                    time.sleep(0.8)
                    self.call_soon(load)
                self.bg(work)

        def ban_sel():
            names = {tree.set(r, "name") for r in tree.selection()}
            if not names:
                return
            bl = self.cfg.setdefault("ban", [])
            low = [x.lower() for x in bl]
            for n in names:
                if n.lower() not in low:
                    bl.append(n)
                    low.append(n.lower())
            core.save_cfg(self.cfg)
            info.config(text="Добавлено в запреты: " + ", ".join(sorted(names)))

        for text, cmd in (("🔄 Обновить", load), ("❌ Закрыть", close_sel), ("🚫 В запреты", ban_sel)):
            tk.Button(bar, text=text, command=cmd).pack(side="left", padx=4)
        load()

    def edit_ban(self):
        cur = ", ".join(self.cfg.get("ban", []))
        val = simpledialog.askstring("Запрещённые программы",
                                     "Имена через запятую (например: steam.exe, discord.exe, telegram.exe)",
                                     initialvalue=cur, parent=self)
        if val is not None:
            names = []
            for x in val.split(","):
                x = os.path.basename(x.strip())
                if x and x.lower() not in [n.lower() for n in names]:
                    names.append(x)
            self.cfg["ban"] = names
            core.save_cfg(self.cfg)
            self.say(f"В списке запретов: {len(names)}")
            if self.cfg.get("policy_on"):
                self.push_policy(self.targets())

    def push_policy(self, ips):
        if not ips:
            return
        self.fanout(ips, "policy", {"on": bool(self.cfg.get("policy_on")), "names": self.cfg.get("ban", [])},
                    done=lambda: self.say("Правила разосланы."))

    def toggle_policy(self):
        if not self.cfg.get("policy_on") and not self.cfg.get("ban"):
            self.edit_ban()
            if not self.cfg.get("ban"):
                return
        self.cfg["policy_on"] = not self.cfg.get("policy_on")
        core.save_cfg(self.cfg)
        on = self.cfg["policy_on"]
        self.policy_btn.config(text="🛡 Надзор: ВКЛ" if on else POLICY_OFF,
                               bg="#2f855a" if on else PANEL)
        self.push_policy(self.targets())

    # ---------- заморозка ----------
    def set_freeze_button(self):
        self.freeze_btn.config(text="▶ Разморозить" if self.frozen else FREEZE_OFF,
                               bg="#b7791f" if self.frozen else PANEL)

    def fresh_beacons(self, since):
        """Маяки, услышанные через секунду после команды: ранние о ней ещё не знают."""
        return [d for ip, d in self.pcs.items()
                if self.online(ip) and d.get("got", 0) > since + 1]

    def sync_freeze(self):
        """Кнопка заморозки показывает реальное состояние класса из маяков.

        Агент может снять заморозку сам — страховка 15 минут.
        """
        fresh = self.fresh_beacons(self.freeze_sent_at)
        if not fresh:
            return
        live = any(d.get("freeze") for d in fresh)
        if live != self.frozen:
            self.frozen = live
            self.set_freeze_button()

    def toggle_freeze(self):
        ips = self.targets()
        if not ips:
            return self.say("Нет включённых ПК.")
        on = not self.frozen
        self.frozen = on
        self.freeze_sent_at = time.time()
        self.set_freeze_button()
        self.fanout(ips, "freeze", {"on": on, "text": "Идёт объяснение. Смотрите на доску."},
                    done=lambda: self.say("Класс заморожен." if on
                                          else "Класс разморожен, ввод работает."))

    # ---------- показ своего экрана ----------
    def set_show_button(self):
        self.show_btn.config(text="⏹ Стоп показа" if self.broadcasting else SHOW_OFF,
                             bg="#2f855a" if self.broadcasting else PANEL)

    def sync_show(self):
        """Кнопка «Мой экран» показывает реальное состояние класса из маяков.

        Если панель перезапустилась во время показа, кнопка станет «Стоп показа»,
        и кадры можно убрать. Агент сам гасит кадры через 20 секунд.
        """
        fresh = self.fresh_beacons(self.show_sent_at)
        if not fresh:
            return
        live = any(d.get("show") for d in fresh)
        if live != self.broadcasting:
            self.broadcasting = live
            if not live:
                self.bcast_stop.set()      # поток показа больше не нужен
            self.set_show_button()

    def toggle_broadcast(self):
        if self.broadcasting:
            self.stop_broadcast()
            return
        ips = self.targets()
        if not ips:
            return self.say("Нет включённых ПК.")
        if not messagebox.askyesno("Показ экрана", f"Показать свой экран на {len(ips)} ПК?"):
            return
        self.broadcasting = True
        self.show_sent_at = time.time()
        self.bcast_stop = threading.Event()
        self.set_show_button()
        self.say("Показ экрана: идёт передача.")
        self.bg(lambda: self.broadcast_loop(ips, self.bcast_stop))

    def stop_broadcast(self):
        self.broadcasting = False
        self.show_sent_at = time.time()
        self.bcast_stop.set()
        self.set_show_button()
        self.fanout(self.targets(), "show", {"off": True}, done=self.after_broadcast)

    def after_broadcast(self):
        text = "Показ экрана остановлен."
        if self.frozen:
            text += " Класс остаётся заморожен — нажмите «▶ Разморозить»."
        self.say(text)

    def broadcast_loop(self, ips, stop):
        """Кадры своего экрана двум кадрам в секунду на каждый ПК."""
        with mss() as sct:
            while not stop.is_set():
                t0 = time.time()
                try:
                    raw = sct.grab(sct.monitors[0])
                    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                    if img.width > 1280:
                        img = img.resize((1280, max(1, round(img.height * 1280 / img.width))),
                                         Image.LANCZOS)
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=50, optimize=True)
                    frame = buf.getvalue()
                except Exception:
                    time.sleep(0.5)
                    continue
                for ip in ips:
                    if stop.is_set():
                        break
                    try:
                        self.pool.call(ip, "show", {}, frame, timeout=10)
                    except Exception:
                        pass
                time.sleep(max(0.05, 0.5 - (time.time() - t0)))

    # ---------- работы учеников ----------
    def inbox_loop(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("", core.TCP_IN_PORT))
            s.listen(8)
        except OSError as ex:
            self.call_soon(self.say, f"Приём работ не работает: {ex}")
            return
        while self.alive:
            try:
                conn, _ = s.accept()
            except OSError:
                return
            threading.Thread(target=self.receive_work, args=(conn,), daemon=True).start()

    def receive_work(self, conn):
        ch = None
        try:
            conn.settimeout(120)
            ch = core.accept(conn, self.key)
            req = json.loads(ch.recv().decode())
            if req.get("op") != "upload":
                raise ValueError("неизвестная команда")
            blob = ch.recv()
            if not blob or len(blob) > core.MAX_FILE:
                raise ValueError("пустой или слишком большой файл")
            a = req.get("a", {})
            pc = int(a.get("pc", 0))
            name = os.path.basename(str(a.get("name", "file.bin"))) or "file.bin"
            folder = core.desk_dir("Работы", f"ПК-{pc:02d}")
            os.makedirs(folder, exist_ok=True)
            path = core.unique_path(folder, name)
            with open(path, "wb") as f:
                f.write(blob)
            ch.send(json.dumps({"ok": True, "out": False}).encode())
            self.call_soon(self.say, f"ПК-{pc:02d} ({a.get('host', '')}) сдал: {name}")
        except Exception:
            if ch is not None:
                try:
                    ch.send(json.dumps({"ok": False, "out": False, "err": "приём не удался"}).encode())
                except Exception:
                    pass
        finally:
            conn.close()

    def open_works(self):
        folder = core.desk_dir("Работы")
        os.makedirs(folder, exist_ok=True)
        try:
            os.startfile(folder)
        except Exception:
            self.say(f"Папка работ: {folder}")

    # ---------- проверка связи ----------
    def check_link(self):
        win = tk.Toplevel(self)
        win.title("Проверка связи")
        win.geometry("760x440")
        win.configure(bg=BG)
        txt = tk.Text(win, bg=PANEL, fg=FG, relief="flat", wrap="word", padx=10, pady=10)
        txt.pack(fill="both", expand=True, padx=10, pady=(10, 0))
        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=10, pady=10)

        def log(text):
            if not win.winfo_exists():
                return
            txt.insert("end", text + "\n")
            txt.see("end")

        def check_deep(found):
            if not found:
                log("Никто не ответил на поиск.")
                log("Проверьте: агент запущен, кабинет и пароль совпадают,")
                log("UDP-порт открыт на ученике (кнопка «Открыть порты»).")
                return
            for info in found[:8]:
                log(f"  ПК-{info.get('pc', 0):02d} · {info.get('host', '')} · {info['ip']} · "
                    f"версия {info.get('ver', '?')}")
            ip = found[0]["ip"]
            log(f"Проверяю команды на {ip}…")

            def work():
                try:
                    resp, _ = self.pool.call(ip, "info", timeout=8)
                except Exception as ex:
                    self.call_soon(log, f"Соединение не удалось: {ex}")
                    self.call_soon(log, "Проверьте TCP-порт команд на ученике и правила брандмауэра.")
                    return
                self.call_soon(log, f"Ответил ПК-{resp.get('pc', 0):02d}, версия {resp.get('ver')}.")
                if resp.get("ver") != core.VERSION:
                    self.call_soon(log, f"ВНИМАНИЕ: версия агента {resp.get('ver')} отличается "
                                        f"от версии панели {core.VERSION}.")
                self.call_soon(log, f"Связь работает. Для работ учеников нужен TCP-порт "
                                    f"{core.TCP_IN_PORT} на этой машине.")
            self.bg(work)

        def run_check():
            txt.delete("1.0", "end")
            log(f"Кабинет {self.room} · панель {core.VERSION}")
            log(f"Свой адрес: {core.local_ip()}")
            log(f"Порты: UDP {core.UDP_PORT} (поиск), TCP {core.TCP_PORT} (команды), "
                f"TCP {core.TCP_IN_PORT} (работы)")
            log("Ищу ПК в сети…")

            def work():
                try:
                    found = core.probe(self.key, self.room)
                except Exception as ex:
                    self.call_soon(log, f"Поиск не удался: {ex}")
                    found = []
                self.call_soon(log, f"Ответили: {len(found)} ПК")
                self.call_soon(check_deep, found)
            self.bg(work)

        def open_ports():
            log("Открываю порты в брандмауэре. Нужны права администратора.")

            def work():
                rules = core.add_firewall_rules()
                if not rules:
                    self.call_soon(log, "Правила не добавлены: нужна Windows.")
                    return
                for name, ok, _ in rules:
                    self.call_soon(log, f"{name}: {'открыт' if ok else 'ошибка'}")
                self.call_soon(log, "Если везде «ошибка», запустите панель от имени администратора.")
            self.bg(work)

        tk.Button(bar, text="Проверить", command=run_check).pack(side="left")
        tk.Button(bar, text="Открыть порты", command=open_ports).pack(side="left", padx=8)
        tk.Button(bar, text="Закрыть", command=win.destroy).pack(side="right")
        run_check()

    # ---------- экран одного ПК + управление ----------
    def open_screen(self, control):
        ip = self.one()
        if not ip or not self.online(ip):
            return self.say("Выберите один включённый ПК.")
        ScreenWin(self, ip, control)

    def open_tile(self, ip):
        if not self.online(ip):
            return self.say("ПК не на связи.")
        if self.tree.exists(ip):
            self.tree.selection_set(ip)
        ScreenWin(self, ip, True)

    # ---------- мозаика ----------
    def mosaic(self):
        ips = sorted(self.targets(), key=lambda i: self.pcs[i].get("pc", 0))
        if not ips:
            return self.say("Нет включённых ПК.")
        win = tk.Toplevel(self)
        win.title(f"Мозаика — {len(ips)} ПК (двойной клик = управление)")
        win.geometry("1200x760")
        win.configure(bg="#000")
        alive = {"on": True, "fps": 2.0, "geom": {ip: (320, 180) for ip in ips}}
        top = tk.Frame(win, bg="#111")
        top.pack(fill="x")
        tk.Label(top, text="Кадров/с:", bg="#111", fg="#ccc").pack(side="left", padx=6)
        speed = ttk.Combobox(top, values=["1", "2", "4", "6"], width=4, state="readonly")
        speed.set("2")
        speed.pack(side="left")
        speed.bind("<<ComboboxSelected>>", lambda e: alive.update(fps=max(0.5, float(speed.get() or 2))))
        grid = tk.Frame(win, bg="#000")
        grid.pack(fill="both", expand=True)
        cols = max(1, math.ceil(math.sqrt(len(ips))))
        rows = max(1, math.ceil(len(ips) / cols))
        tiles = {}
        for i, ip in enumerate(ips):
            r, c = divmod(i, cols)
            box = tk.Frame(grid, bg="#111", highlightthickness=1, highlightbackground="#333")
            box.grid(row=r, column=c, sticky="nsew", padx=3, pady=3)
            tk.Label(box, text=f"ПК-{self.pcs[ip]['pc']:02d}", bg="#111", fg="#cfd6ea",
                     anchor="w").pack(fill="x")
            pic = tk.Label(box, bg="#000", fg="#667", text="…")
            pic.pack(fill="both", expand=True)
            pic.bind("<Double-Button-1>", lambda e, i=ip: self.open_tile(i))
            tiles[ip] = pic
        for c in range(cols):
            grid.columnconfigure(c, weight=1)
        for r in range(rows):
            grid.rowconfigure(r, weight=1)

        def measure():
            if not win.winfo_exists():
                return
            for ip, pic in tiles.items():
                w, h = pic.winfo_width(), pic.winfo_height()
                if w > 40 and h > 40:
                    alive["geom"][ip] = (w, h)
            win.after(1000, measure)
        win.after(400, measure)

        def pull(ip):
            pic = tiles[ip]
            while alive["on"]:
                t0 = time.time()
                tw, th = alive["geom"][ip]
                try:
                    _, data = self.pool.call(ip, "shot", {"w": min(1000, max(tw, 320)), "q": TILE_Q[1]}, timeout=8)
                    img = Image.open(io.BytesIO(data))
                    img.thumbnail((max(tw, 160), max(th, 90)), Image.LANCZOS)
                except Exception:
                    img = None

                def show(im=img):
                    if not alive["on"] or not win.winfo_exists():
                        return
                    if im is None:
                        pic.config(image="", text="нет кадра")
                        return
                    ph = ImageTk.PhotoImage(im)
                    pic.config(image=ph, text="")
                    pic.image = ph
                self.call_soon(show)
                time.sleep(max(0.05, 1 / alive["fps"] - (time.time() - t0)))
        for ip in ips:
            self.bg(lambda i=ip: pull(i))

        def close_all():
            alive["on"] = False
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close_all)


class ScreenWin(tk.Toplevel):
    """Просмотр экрана; флажок «управление» включает передачу мыши и клавиатуры."""

    def __init__(self, panel, ip, control):
        super().__init__(panel)
        self.panel, self.ip = panel, ip
        self.title(f"ПК-{panel.pcs[ip]['pc']:02d} — экран")
        self.geometry("1100x720")
        self.configure(bg="#000")
        self.alive = True
        self.events = queue.Queue()
        self.pressed = set()
        self.size = (1, 1)
        self.last_move = 0.0
        self.control_on = bool(control)
        self.quality = "Средне"

        bar = tk.Frame(self, bg="#111")
        bar.pack(fill="x")
        self.ctl = tk.BooleanVar(value=bool(control))
        tk.Checkbutton(bar, text="🖱 управление", variable=self.ctl, command=self.sync_control,
                       bg="#111", fg="#ffd479", selectcolor="#111",
                       activebackground="#111").pack(side="left", padx=8)
        tk.Label(bar, text="Качество:", bg="#111", fg="#ccc").pack(side="left")
        self.q = ttk.Combobox(bar, values=list(QUALITY), width=10, state="readonly")
        self.q.set(self.quality)
        self.q.pack(side="left", padx=4)
        self.q.bind("<<ComboboxSelected>>", lambda e: self.sync_quality())
        self.info = tk.Label(bar, text="", bg="#111", fg="#8fa3bd")
        self.info.pack(side="left", padx=10)
        self.pic = tk.Label(self, bg="#000", fg="#fff", text="Загрузка…", takefocus=True)
        self.pic.pack(fill="both", expand=True)

        self.pic.bind("<Motion>", self.on_move)
        for n, name in ((1, "l"), (2, "m"), (3, "r")):
            self.pic.bind(f"<ButtonPress-{n}>", lambda e, b=name: self.on_button(e, b, True))
            self.pic.bind(f"<ButtonRelease-{n}>", lambda e, b=name: self.on_button(e, b, False))
        self.pic.bind("<MouseWheel>", lambda e: self.put({"t": "wheel", "d": e.delta}))
        self.bind("<KeyPress>", lambda e: self.on_key(e, True))
        self.bind("<KeyRelease>", lambda e: self.on_key(e, False))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.pic.focus_set()
        threading.Thread(target=self.frames, daemon=True).start()
        threading.Thread(target=self.sender, daemon=True).start()

    def sync_control(self):
        self.control_on = bool(self.ctl.get())

    def sync_quality(self):
        self.quality = self.q.get() or "Средне"

    def put(self, ev):
        if self.control_on:
            self.events.put(ev)

    def norm(self, e):
        return (min(max(e.x / max(self.size[0], 1), 0), 1), min(max(e.y / max(self.size[1], 1), 0), 1))

    def on_move(self, e):
        if time.time() - self.last_move > 0.04:
            self.last_move = time.time()
            x, y = self.norm(e)
            self.put({"t": "move", "x": x, "y": y})

    def on_button(self, e, b, down):
        x, y = self.norm(e)
        self.put({"t": "btn", "b": b, "down": down, "x": x, "y": y})
        self.pic.focus_set()

    def on_key(self, e, down):
        if not self.control_on:
            return
        if down and e.char and e.char.isprintable() and not (e.state & 0x4):
            self.put({"t": "text", "s": e.char})
            return "break"
        if not e.keycode:
            return "break"
        if down:
            self.pressed.add(e.keycode)
        else:
            self.pressed.discard(e.keycode)
        self.put({"t": "key", "vk": e.keycode, "down": down})
        return "break"

    def sender(self):
        while self.alive:
            try:
                batch = [self.events.get(timeout=0.3)]
            except queue.Empty:
                continue
            while len(batch) < 80:
                try:
                    batch.append(self.events.get_nowait())
                except queue.Empty:
                    break
            merged = []
            for ev in batch:
                if merged and ev["t"] == "move" and merged[-1]["t"] == "move":
                    merged[-1] = ev
                else:
                    merged.append(ev)
            try:
                self.panel.pool.call(self.ip, "input", {"events": merged}, timeout=8)
            except Exception:
                pass

    def frames(self):
        while self.alive:
            w, q = QUALITY.get(self.quality, QUALITY["Средне"])
            t0 = time.time()
            try:
                _, data = self.panel.pool.call(self.ip, "shot", {"w": w, "q": q}, timeout=10)
            except Exception:
                data = None
            try:
                self.after(0, self.show, data, time.time() - t0)
            except (RuntimeError, tk.TclError):
                return
            time.sleep(0.12 if self.control_on else 0.6)

    def show(self, data, dt):
        if not self.alive or not self.winfo_exists():
            return
        if not data:
            self.pic.config(image="", text="Кадр не получен")
            return
        try:
            img = Image.open(io.BytesIO(data))
        except Exception:
            return
        aw, ah = max(self.pic.winfo_width(), 320), max(self.pic.winfo_height(), 240)
        scale = min(aw / img.width, ah / img.height, 1.0)
        if scale < 1.0:
            img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))), Image.LANCZOS)
        self.size = img.size
        ph = ImageTk.PhotoImage(img)
        self.pic.config(image=ph, text="")
        self.pic.image = ph
        self.info.config(text=f"{len(data) // 1024} КБ · {dt * 1000:.0f} мс")

    def close(self):
        self.alive = False
        for vk in list(self.pressed):
            try:
                self.panel.pool.call(self.ip, "input", {"events": [{"t": "key", "vk": vk, "down": False}]},
                                     timeout=4)
            except Exception:
                pass
        self.pressed.clear()
        self.destroy()


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    Panel().mainloop()
