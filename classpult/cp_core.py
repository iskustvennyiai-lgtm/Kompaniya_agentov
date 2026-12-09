"""Класс-Пульт — общее ядро: конфигурация, ключи, шифрованный транспорт, поиск в сети."""
import base64, ctypes, json, os, socket, struct, subprocess, threading, time, uuid
from ctypes import wintypes

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VERSION = "0.2.0"
UDP_PORT, TCP_PORT, TCP_IN_PORT = 47800, 47801, 47802   # поиск, команды, работы
MAX_FRAME = 96 << 20
MAX_FILE = 64 << 20          # предел одного файла при отправке
MAX_SHOT_W = 3840            # предел ширины снимка экрана
MAGIC = b"CPUL\x01"
CFG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ClassPult")
CFG_PATH = os.path.join(CFG_DIR, "config.json")


def kdf(base, info, salt=b"ClassPult-v1"):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(base)


def room_key(room, password):
    """Ключ кабинета: пароль + номер кабинета. Разные кабинеты друг друга не видят."""
    return kdf(password.encode("utf-8"), b"room:" + str(room).strip().lower().encode())


# ---------- конфигурация; пароль храним через DPAPI, а не открытым текстом ----------
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


if os.name == "nt":
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def dpapi(data, protect=True):
    if os.name != "nt":
        raise OSError("DPAPI доступен только в Windows")
    src = _BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
    dst = _BLOB()
    fn = _crypt32.CryptProtectData if protect else _crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
        raise OSError("DPAPI не смог обработать пароль")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        _kernel32.LocalFree(dst.pbData)


def set_password(d, password):
    d["pw"] = base64.b64encode(dpapi(password.encode("utf-8"))).decode()


def get_password(d):
    """Пароль из конфига. Пустая строка, если записи нет или DPAPI недоступен."""
    raw = d.get("pw")
    if not raw:
        return ""
    try:
        return dpapi(base64.b64decode(raw), protect=False).decode("utf-8")
    except Exception as ex:
        raise OSError(f"пароль кабинета не читается: {ex}") from ex


def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(cfg):
    os.makedirs(CFG_DIR, exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG_PATH)


def desk_dir(*parts):
    """Папка на рабочем столе. Учитывает переименованный или перенесённый рабочий стол."""
    home = os.path.expanduser("~")
    base = next((p for p in (os.path.join(home, "Desktop"), os.path.join(home, "Рабочий стол"))
                 if os.path.isdir(p)), home)
    return os.path.join(base, "Класс-Пульт", *parts)


def unique_path(folder, name):
    """Свободный путь в папке: file.txt, file (1).txt, …"""
    stem, ext = os.path.splitext(os.path.basename(name) or "file.bin")
    path, i = os.path.join(folder, stem + ext), 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{stem} ({i}){ext}")
        i += 1
    return path


def add_firewall_rules():
    """Открывает входящие порты программы в брандмауэре Windows. Нужны права администратора."""
    if os.name != "nt":
        return []
    out = []
    for name, proto, port in (("ClassPult-команды", "TCP", TCP_PORT),
                              ("ClassPult-работы", "TCP", TCP_IN_PORT),
                              ("ClassPult-поиск", "UDP", UDP_PORT)):
        cmd = ["netsh", "advfirewall", "firewall", "add", "rule", f"name={name}",
               "dir=in", "action=allow", f"protocol={proto}", f"localport={port}"]
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=0x08000000)
        out.append((name, r.returncode == 0, (r.stdout or r.stderr).strip()[:200]))
    return out


# ---------- шифрованный канал ----------
def readn(sock, n):
    buf = bytearray()
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise ConnectionError("соединение закрыто")
        buf += part
    return bytes(buf)


class Channel:
    """AES-GCM поверх TCP. Ключи свои у каждой сессии, счётчик кадров против повтора."""

    def __init__(self, sock, k_send, k_recv):
        self.sock = sock
        self._out, self._in = AESGCM(k_send), AESGCM(k_recv)
        self._seq_out, self._seq_in = 0, -1
        self.rpc = threading.Lock()      # один запрос за раз, иначе ответы перепутаются
        self.closed = False

    def send(self, payload):
        if self.closed:
            raise ConnectionError("канал закрыт")
        seq, self._seq_out = self._seq_out, self._seq_out + 1
        body = struct.pack(">Q", seq) + self._out.encrypt(seq.to_bytes(12, "big"), payload, b"frame")
        self.sock.sendall(struct.pack(">I", len(body)) + body)

    def recv(self):
        size = struct.unpack(">I", readn(self.sock, 4))[0]
        if not 8 < size <= MAX_FRAME:
            raise ValueError("недопустимый размер кадра")
        body = readn(self.sock, size)
        seq = int.from_bytes(body[:8], "big")
        if seq != self._seq_in + 1:
            raise ValueError("нарушен порядок кадров")
        payload = self._in.decrypt(seq.to_bytes(12, "big"), body[8:], b"frame")
        self._seq_in = seq
        return payload

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except Exception:
            pass


def _pair(key, cn, sn):
    return kdf(key, b"client->agent", cn + sn), kdf(key, b"agent->client", cn + sn)


def connect(ip, key, timeout=6, port=TCP_PORT):
    s = socket.create_connection((ip, port), timeout)
    try:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(30)
        cn = os.urandom(16)
        s.sendall(MAGIC + cn)
        kc, ka = _pair(key, cn, readn(s, 16))
    except Exception:
        s.close()
        raise
    return Channel(s, kc, ka)


def accept(sock, key):
    if readn(sock, 5) != MAGIC:
        raise ValueError("чужой протокол")
    cn = readn(sock, 16)
    sn = os.urandom(16)
    sock.sendall(sn)
    kc, ka = _pair(key, cn, sn)
    return Channel(sock, ka, kc)


def call(ch, op, args=None, blob=None):
    """Запрос -> ответ (+ необязательный бинарный блок в любую сторону)."""
    with ch.rpc:
        if blob is not None and len(blob) > MAX_FRAME:
            raise ValueError("слишком большой блок")
        ch.send(json.dumps({"op": op, "a": args or {}, "in": blob is not None}, ensure_ascii=False).encode())
        if blob is not None:
            ch.send(blob)
        resp = json.loads(ch.recv().decode())
        data = ch.recv() if resp.get("out") else None
    if not resp.get("ok"):
        raise RuntimeError(resp.get("err", "ошибка агента"))
    return resp, data


# ---------- поиск: и запрос, и ответ зашифрованы ----------
def seal(key, purpose, obj):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, json.dumps(obj).encode(), purpose)


def unseal(key, purpose, data, max_age=30):
    if len(data) < 13:
        raise ValueError("короткий пакет")
    obj = json.loads(AESGCM(key).decrypt(data[:12], data[12:], purpose).decode())
    if abs(time.time() - obj.get("t", 0)) > max_age:
        raise ValueError("устаревший пакет")
    return obj


_ip_cache = {"ip": "127.0.0.1", "t": 0.0}


def local_ip(refresh=False):
    """Свой адрес в локальной сети. Кэш на минуту, чтобы не открывать сокет каждый раз."""
    if not refresh and time.time() - _ip_cache["t"] < 60:
        return _ip_cache["ip"]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    _ip_cache.update(ip=ip, t=time.time())
    return ip


def broadcast_targets():
    out = ["255.255.255.255"]
    ip = local_ip()
    if ip != "127.0.0.1":
        sub = ip.rsplit(".", 1)[0] + ".255"
        if sub not in out:
            out.append(sub)
    return out


def mac_address():
    """MAC для Wake-on-LAN. Пустая строка, если Windows отдала случайный номер."""
    n = uuid.getnode()
    if (n >> 40) & 0x01:      # выставлен мультикаст-бит: это не настоящий MAC
        return ""
    return ":".join(f"{(n >> shift) & 0xFF:02x}" for shift in range(40, -1, -8))


def foreground_title():
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        n = u.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value.strip()[:90]
    except Exception:
        return ""


def probe(key, room, wait=1.2):
    kp, kb = kdf(key, b"probe"), kdf(key, b"beacon")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.25)
    pkt = seal(kp, b"probe", {"t": time.time(), "room": room})
    for dst in broadcast_targets():
        try:
            s.sendto(pkt, (dst, UDP_PORT))
        except Exception:
            pass
    found, seen, end = [], set(), time.time() + wait
    try:
        while time.time() < end:
            try:
                data, addr = s.recvfrom(8192)
                info = unseal(kb, b"beacon", data)
            except Exception:
                continue
            if addr[0] in seen:
                continue
            seen.add(addr[0])
            info["ip"] = addr[0]
            info["got"] = time.time()      # когда панель услышала маяк
            found.append(info)
    finally:
        s.close()
    return found


def responder(key, state_cb, peer_cb=None):
    """Агент: отвечает на зашифрованный поиск. peer_cb получает адрес учителя."""
    kp, kb = kdf(key, b"probe"), kdf(key, b"beacon")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", UDP_PORT))
    while True:
        try:
            data, addr = s.recvfrom(8192)
            unseal(kp, b"probe", data)
            if peer_cb:
                peer_cb(addr[0])
            s.sendto(seal(kb, b"beacon", dict(state_cb(), t=time.time())), addr)
        except Exception:
            pass


def wake_on_lan(mac):
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError("неверный MAC")
    pkt = b"\xff" * 6 + raw * 16
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        for dst in broadcast_targets():
            for port in (9, 7):
                try:
                    s.sendto(pkt, (dst, port))
                except Exception:
                    pass
    finally:
        s.close()
