import sys, json, re, threading, asyncio, base64, time
import urllib.request, urllib.parse
from pathlib import Path
from dataclasses import dataclass

from PyQt6.QtCore import (Qt, QTimer, QRectF, QRect, QPointF, pyqtSignal, QThread)
from PyQt6.QtGui import (QPainter, QColor, QPixmap, QFont, QPainterPath,
                         QPen, QBrush, QImage, QRadialGradient, QConicalGradient)
from PyQt6.QtWidgets import (QApplication, QWidget, QMenu, QSystemTrayIcon,
                             QStyle, QFileDialog, QInputDialog)

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager
    )
    from winrt.windows.storage.streams import DataReader, Buffer, InputStreamOptions
    HAS_WINRT = True
except Exception:
    HAS_WINRT = False

try:
    from pycaw.pycaw import AudioUtilities
    HAS_PYCAW = True
except Exception:
    HAS_PYCAW = False

CONFIG_PATH = Path(__file__).parent / "config.json"
LYRICS_DIR = Path(__file__).parent / "lyrics"
LYRICS_DIR.mkdir(exist_ok=True)

DEFAULT_CONFIG = {
    "x": 40, "y": 40,
    "width": 500, "height": 100,
    "accent": "#0A84FF",
    "lyric_color": "#B8B8C2",
    "lyrics_font_size": 13,
    "lyrics_offset_ms": 0,
    "disk_speed": 12.0,
    "show_lyrics": True,
    "online_lyrics": True,
    "show_controls": True,
    "volume": 60,
    "target_process": "chrome.exe",
}

@dataclass
class Track:
    title: str = ""
    artist: str = ""
    album: str = ""
    art_url: str = ""
    position: float = 0.0
    duration: float = 0.0
    playing: bool = False

def http_get(url: str, params: dict | None = None, timeout: int = 8) -> bytes:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "MuzikBar/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()

def http_get_json(url: str, params: dict | None = None, timeout: int = 8):
    return json.loads(http_get(url, params, timeout).decode("utf-8"))

def set_process_volume(process_name: str, value_0_100: int):
    if not HAS_PYCAW:
        return
    try:
        for s in AudioUtilities.GetAllSessions():
            if s.Process and s.Process.name().lower() == process_name.lower():
                s.SimpleAudioVolume.SetMasterVolume(max(0.0, min(1.0, value_0_100 / 100.0)), None)
    except Exception:
        pass

class Lyrics:
    def __init__(self):
        self.lines = []
        self._lock = threading.Lock()

    def load_text(self, text: str):
        pat = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")
        lines = []
        for raw in text.splitlines():
            m = pat.match(raw.strip())
            if not m:
                continue
            t = int(m.group(1)) * 60 + float(m.group(2))
            txt = m.group(3).strip()
            if txt:
                lines.append((t, txt))
        lines.sort(key=lambda x: x[0])
        with self._lock:
            self.lines = lines

    def current(self, pos: float, offset_ms: int = 0):
        with self._lock:
            if not self.lines:
                return None
            pos += offset_ms / 1000.0
            cur = None
            for t, txt in self.lines:
                if t <= pos:
                    cur = txt
                else:
                    break
            return cur

class LyricsFetcher(QThread):
    fetched = pyqtSignal(str, str)

    def __init__(self, artist, title):
        super().__init__()
        self.artist, self.title = artist, title

    def run(self):
        key = f"{self.artist} - {self.title}".lower()
        safe = re.sub(r'[^\w\-. ]', '_', f"{self.artist} - {self.title}").strip()
        cache = LYRICS_DIR / f"{safe}.lrc"
        if cache.exists():
            try:
                self.fetched.emit(key, cache.read_text(encoding="utf-8"))
                return
            except Exception:
                pass
        try:
            data = http_get_json("https://lrclib.net/api/get",
                                 {"artist_name": self.artist, "track_name": self.title})
            lrc = data.get("syncedLyrics") or ""
            if lrc:
                try:
                    cache.write_text(lrc, encoding="utf-8")
                except Exception:
                    pass
                self.fetched.emit(key, lrc)
                return
        except Exception:
            pass
        try:
            arr = http_get_json("https://lrclib.net/api/search",
                                {"q": f"{self.artist} {self.title}"})
            for item in arr:
                lrc = item.get("syncedLyrics") or ""
                if lrc:
                    try:
                        cache.write_text(lrc, encoding="utf-8")
                    except Exception:
                        pass
                    self.fetched.emit(key, lrc)
                    return
        except Exception:
            pass
        self.fetched.emit(key, "")

class MediaPoller(QThread):
    updated = pyqtSignal(object)

    def __init__(self, interval=0.35):
        super().__init__()
        self.interval = interval
        self._stop = False
        self._cmd_queue = []
        self._lock = threading.Lock()
        self._last_pos = 0.0
        self._last_wall = time.time()
        self._last_playing = False
        self._last_title = ""

    def stop(self):
        self._stop = True

    def send(self, action: str):
        with self._lock:
            self._cmd_queue.append(action)

    def run(self):
        if not HAS_WINRT:
            return
        asyncio.run(self._loop())

    async def _loop(self):
        mgr = await MediaManager.request_async()
        while not self._stop:
            try:
                s = mgr.get_current_session()
                with self._lock:
                    cmds = self._cmd_queue[:]
                    self._cmd_queue.clear()
                if s:
                    for c in cmds:
                        try:
                            if c == "playpause":
                                await s.try_toggle_play_pause_async()
                            elif c == "next":
                                await s.try_skip_next_async()
                            elif c == "prev":
                                await s.try_skip_previous_async()
                            elif c == "play":
                                await s.try_play_async()
                            elif c == "pause":
                                await s.try_pause_async()
                        except Exception:
                            pass

                if s:
                    props = await s.try_get_media_properties_async()
                    tl = s.get_timeline_properties()
                    info = s.get_playback_info()
                    title = props.title or ""
                    artist = props.artist or ""
                    duration = tl.end_time.total_seconds() if tl and tl.end_time else 0.0
                    playing = bool(info and info.playback_status.name == "PLAYING")
                    raw_pos = tl.position.total_seconds() if tl else 0.0

                    now = time.time()
                    track_changed = (title != self._last_title)
                    seeked = abs(raw_pos - self._last_pos) > 1.5

                    if not playing:
                        self._last_pos = raw_pos
                    elif track_changed or seeked:
                        self._last_pos = raw_pos
                    else:
                        self._last_pos = self._last_pos + (now - self._last_wall) if self._last_playing else raw_pos
                    self._last_wall = now
                    self._last_playing = playing
                    self._last_title = title

                    pos = self._last_pos
                    if duration > 0:
                        pos = min(pos, duration)

                    art_url = ""
                    try:
                        if props.thumbnail:
                            art_url = await self._thumb_to_data(props.thumbnail)
                    except Exception:
                        art_url = ""

                    self.updated.emit(Track(
                        title=title,
                        artist=artist,
                        album=props.album_title or "",
                        art_url=art_url,
                        position=pos,
                        duration=duration,
                        playing=playing,
                    ))
                else:
                    self.updated.emit(Track())
            except Exception:
                self.updated.emit(Track())
            await asyncio.sleep(self.interval)

    async def _thumb_to_data(self, thumb_ref):
        stream = await thumb_ref.open_read_async()
        size = stream.size
        buf = Buffer(int(size))
        await stream.read_async(buf, buf.capacity, InputStreamOptions.READ_AHEAD)
        reader = DataReader.from_buffer(buf)
        data = bytearray(buf.length)
        reader.read_bytes(data)
        return "bytes://" + base64.b64encode(bytes(data)).decode("ascii")

def draw_vinyl(p: QPainter, cx: float, cy: float, r: float, angle: float):
    p.save()
    p.translate(cx, cy)

    grad = QRadialGradient(0, 0, r)
    grad.setColorAt(0.0, QColor(28, 28, 32))
    grad.setColorAt(0.75, QColor(16, 16, 18))
    grad.setColorAt(1.0, QColor(6, 6, 8))
    p.setBrush(QBrush(grad))
    p.setPen(QPen(QColor(255, 255, 255, 26), max(1.0, r * 0.012)))
    p.drawEllipse(QPointF(0, 0), r, r)

    p.setPen(QPen(QColor(255, 255, 255, 16), max(0.6, r * 0.006)))
    for i in range(1, 9):
        rr = r * (0.45 + i * 0.055)
        if rr < r * 0.96:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(0, 0), rr, rr)

    p.save()
    p.rotate(angle)
    cone = QConicalGradient(0, 0, 0)
    cone.setColorAt(0.00, QColor(255, 255, 255, 0))
    cone.setColorAt(0.10, QColor(255, 255, 255, 34))
    cone.setColorAt(0.16, QColor(255, 255, 255, 0))
    cone.setColorAt(0.50, QColor(255, 255, 255, 0))
    cone.setColorAt(0.60, QColor(255, 255, 255, 24))
    cone.setColorAt(0.66, QColor(255, 255, 255, 0))
    cone.setColorAt(1.00, QColor(255, 255, 255, 0))
    path = QPainterPath()
    path.addEllipse(QRectF(-r * 0.97, -r * 0.97, r * 1.94, r * 1.94))
    p.setPen(Qt.PenStyle.NoPen)
    p.fillPath(path, QBrush(cone))
    p.restore()

    label_r = r * 0.34
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(8, 8, 10))
    p.drawEllipse(QPointF(0, 0), label_r * 1.18, label_r * 1.18)

    red = QRadialGradient(0, 0, label_r)
    red.setColorAt(0.0, QColor(230, 32, 32))
    red.setColorAt(0.8, QColor(200, 20, 22))
    red.setColorAt(1.0, QColor(150, 12, 14))
    p.setBrush(QBrush(red))
    p.drawEllipse(QPointF(0, 0), label_r, label_r)

    p.setBrush(QColor(245, 245, 245))
    p.drawEllipse(QPointF(0, 0), max(1.6, r * 0.045), max(1.6, r * 0.045))
    p.restore()

class IslandWidget(QWidget):
    def __init__(self, cfg: dict, poller: MediaPoller):
        super().__init__()
        self.cfg = cfg
        self.poller = poller
        self.track = Track()
        self.lyrics = Lyrics()
        self._lyric_text = ""
        self._lyric_fade = 1.0
        self._disk_angle = 0.0
        self._art_pix = None
        self._art_key = None
        self._lyric_key_loaded = None
        self._hover_btn = None
        self._volume = int(cfg.get("volume", 60))
        self._volume_drag = False

        self._local_pos = 0.0
        self._local_wall = time.time()
        self._was_playing = False

        self._chunks = []
        self._chunk_idx = 0
        self._chunk_wall = time.time()
        self._chunk_last_width = 0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool |
            Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(cfg["width"], cfg["height"])
        self.move(cfg["x"], cfg["y"])
        self.setMouseTracking(True)
        self.drag_pos = None

        self.tick = QTimer(self)
        self.tick.timeout.connect(self._on_tick)
        self.tick.start(33)

        self.fade_timer = QTimer(self)
        self.fade_timer.timeout.connect(self._animate_lyric)
        self.fade_timer.start(16)

        self.poller.updated.connect(self._on_media)

    def _on_media(self, t: Track):
        prev_title = self.track.title
        was_playing = self._was_playing
        self.track = t
        self._was_playing = t.playing

        # если только что встали на паузу — зафиксировать точную позицию
        if was_playing and not t.playing:
            self._local_pos = self._current_position()
            self._local_wall = time.time()
        elif not t.playing:
            # на паузе жёстко следуем за плеером
            self._local_pos = t.position
            self._local_wall = time.time()
        elif t.title and t.title != prev_title:
            self._local_pos = t.position
            self._local_wall = time.time()
        elif abs(t.position - self._local_pos) > 2.0:
            self._local_pos = t.position
            self._local_wall = time.time()

        if t.art_url and t.art_url != self._art_key:
            self._art_key = t.art_url
            self._load_art(t.art_url)

        key = f"{t.artist} - {t.title}".lower()
        if t.title and key != self._lyric_key_loaded:
            self._lyric_key_loaded = key
            self._lyric_text = ""
            self._chunks = []
            if self.cfg.get("online_lyrics"):
                self._fetcher = LyricsFetcher(t.artist, t.title)
                self._fetcher.fetched.connect(self._on_lyrics)
                self._fetcher.start()
            else:
                for f in LYRICS_DIR.glob("*.lrc"):
                    if f.stem.lower() in key or key in f.stem.lower():
                        self.lyrics.load_text(f.read_text(encoding="utf-8", errors="ignore"))
                        break
        self.update()

    def _load_art(self, url):
        try:
            if url.startswith("bytes://"):
                raw = base64.b64decode(url[len("bytes://"):])
            else:
                raw = http_get(url, timeout=6)
            img = QImage.fromData(raw)
            self._art_pix = QPixmap.fromImage(img) if not img.isNull() else None
        except Exception:
            self._art_pix = None
        self.update()

    def _on_lyrics(self, key, text):
        if key == self._lyric_key_loaded and text:
            self.lyrics.load_text(text)

    def _current_position(self):
        if self.track.playing:
            return self._local_pos + (time.time() - self._local_wall)
        return self._local_pos

    def _on_tick(self):
        if self.track.playing:
            self._disk_angle = (self._disk_angle + self.cfg["disk_speed"] * 0.033) % 360

        if self.cfg.get("show_lyrics"):
            cur = self.lyrics.current(self._current_position(), self.cfg["lyrics_offset_ms"])
            if cur and cur != self._lyric_text:
                self._lyric_text = cur
                self._lyric_fade = 0.0
                self._chunks = []
                self._chunk_idx = 0
                self._chunk_wall = time.time()
                self._chunk_last_width = 0
        self.update()

    def _animate_lyric(self):
        if self._lyric_fade < 1.0:
            self._lyric_fade = min(1.0, self._lyric_fade + 0.09)
            self.update()

    def _art_rect(self):
        h = self.height()
        pad = 10
        size = h - pad * 2
        return QRectF(pad, pad, size, size)

    def _controls_rects(self):
        h = self.height()
        w = self.width()
        btn = int(min(26, h * 0.24))
        gap = 8
        total = btn * 3 + gap * 2
        x = int(w * 0.46) - total // 2
        y = int(h - btn - 10)
        return [QRect(x + i * (btn + gap), y, btn, btn) for i in range(3)], btn

    def _volume_rect(self):
        w = self.width()
        h = self.height()
        vw = 96
        return QRectF(w - vw - 22, h - 34, vw, 12)

    def _lyric_area(self):
        w = self.width()
        art = self._art_rect()
        tx = art.right() + 12
        ctrl_y = self._controls_rects()[0][0].top()
        return QRectF(tx, 52, w * 0.60 - tx, max(18, ctrl_y - 56))

    def _split_text(self, text: str, fm, max_w: int):
        words = text.split(" ")
        chunks = []
        cur = ""
        for wd in words:
            cand = (cur + " " + wd).strip()
            if fm.horizontalAdvance(cand) <= max_w:
                cur = cand
            else:
                if cur:
                    chunks.append(cur)
                cur = wd
        if cur:
            chunks.append(cur)
        out = []
        for c in chunks:
            if fm.horizontalAdvance(c) <= max_w:
                out.append(c)
            else:
                buf = ""
                for ch in c:
                    if fm.horizontalAdvance(buf + ch) <= max_w:
                        buf += ch
                    else:
                        if buf:
                            out.append(buf)
                        buf = ch
                if buf:
                    out.append(buf)
        return out or [text]

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        w, h = self.width(), self.height()

        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, w, h), h / 2, h / 2)
        p.fillPath(path, QColor(0, 0, 0, 255))
        p.setPen(QPen(QColor(255, 255, 255, 30), 1.0))
        p.drawPath(path)

        art = self._art_rect()
        clip = QPainterPath()
        clip.addEllipse(art)
        p.save()
        p.setClipPath(clip)
        if self._art_pix:
            p.drawPixmap(art.toRect(), self._art_pix)
        else:
            p.fillRect(art, QColor(20, 20, 22))
            p.setPen(QColor(130, 130, 140))
            p.setFont(QFont("Segoe UI", 8))
            p.drawText(art, Qt.AlignmentFlag.AlignCenter, "♪")
        p.restore()

        vr = art.width() * 0.34
        vcx = art.right() - vr * 0.55
        vcy = art.bottom() - vr * 0.55
        draw_vinyl(p, vcx, vcy, vr, self._disk_angle)

        tx = art.right() + 12
        tw = w - tx - 20
        title = self.track.title or "Ничего не играет"
        artist = self.track.artist or "—"

        p.setPen(QColor(255, 255, 255, 240))
        f = QFont("Segoe UI", 12)
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.drawText(QRectF(tx, 10, tw, 20),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self._elide(title, p.fontMetrics(), tw))

        p.setPen(QColor(150, 150, 160, 255))
        f2 = QFont("Segoe UI", 9)
        p.setFont(f2)
        p.drawText(QRectF(tx, 30, tw, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self._elide(artist, p.fontMetrics(), tw))

        pos = self._current_position()
        if self.track.duration > 0:
            prog = max(0.0, min(1.0, pos / self.track.duration))
            bar_y = 48
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 28))
            p.drawRoundedRect(QRectF(tx, bar_y, tw, 2.5), 1.2, 1.2)
            p.setBrush(QColor(self.cfg["accent"]))
            p.drawRoundedRect(QRectF(tx, bar_y, tw * prog, 2.5), 1.2, 1.2)

        if self.cfg.get("show_lyrics") and self._lyric_text:
            area = self._lyric_area()
            f3 = QFont("Segoe UI", self.cfg["lyrics_font_size"])
            f3.setWeight(QFont.Weight.Medium)
            p.setFont(f3)
            fm = p.fontMetrics()

            if not self._chunks or int(area.width()) != self._chunk_last_width:
                self._chunks = self._split_text(self._lyric_text, fm, int(area.width()))
                self._chunk_idx = min(self._chunk_idx, max(0, len(self._chunks) - 1))
                self._chunk_last_width = int(area.width())

            now = time.time()
            if len(self._chunks) > 1 and now - self._chunk_wall > 1.8:
                self._chunk_idx = (self._chunk_idx + 1) % len(self._chunks)
                self._chunk_wall = now

            chunk = self._chunks[self._chunk_idx] if self._chunks else self._lyric_text

            p.save()
            p.setOpacity(self._lyric_fade)
            p.setPen(QColor(self.cfg["lyric_color"]))
            p.drawText(area,
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       chunk)
            p.restore()

        if self.cfg.get("show_controls"):
            rects, btn = self._controls_rects()
            labels = ["⏮", "⏯", "⏭"]
            for i, (r, lab) in enumerate(zip(rects, labels)):
                hovered = self._hover_btn == i
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, 40 if hovered else 20))
                p.drawEllipse(r)
                p.setPen(QColor(255, 255, 255, 245 if hovered else 200))
                f4 = QFont("Segoe UI Symbol", int(btn * 0.42))
                p.setFont(f4)
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, lab)

        self._draw_volume(p)
        p.end()

    def _draw_volume(self, p: QPainter):
        r = self._volume_rect()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 28))
        p.drawRoundedRect(QRectF(r.left(), r.center().y() - 2, r.width(), 4), 2, 2)
        frac = max(0.0, min(1.0, self._volume / 100.0))
        p.setBrush(QColor(self.cfg["accent"]))
        p.drawRoundedRect(QRectF(r.left(), r.center().y() - 2, r.width() * frac, 4), 2, 2)
        hx = r.left() + r.width() * frac
        p.setBrush(QColor(255, 255, 255, 240))
        p.drawEllipse(QRectF(hx - 5, r.center().y() - 5, 10, 10))
        p.setPen(QColor(180, 180, 190))
        p.setFont(QFont("Segoe UI Symbol", 9))
        p.drawText(QRectF(r.left() - 20, r.top() - 4, 16, 18), Qt.AlignmentFlag.AlignCenter, "🔊")

    @staticmethod
    def _elide(text, fm, width):
        return fm.elidedText(text, Qt.TextElideMode.ElideRight, int(width))

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            pos = e.position().toPoint()
            if self.cfg.get("show_controls"):
                rects, _ = self._controls_rects()
                for i, r in enumerate(rects):
                    if r.contains(pos):
                        if i == 0:
                            self.poller.send("prev")
                        elif i == 1:
                            self.poller.send("playpause")
                        elif i == 2:
                            self.poller.send("next")
                        return
            if self._volume_rect().adjusted(-10, -10, 10, 10).contains(e.position()):
                self._volume_drag = True
                self._set_volume_from_x(e.position().x())
                return
            self.drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        elif e.button() == Qt.MouseButton.RightButton:
            self._context_menu(e.globalPosition().toPoint())

    def mouseMoveEvent(self, e):
        if self.drag_pos and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self.drag_pos)
        if self._volume_drag:
            self._set_volume_from_x(e.position().x())
        new_hover = None
        if self.cfg.get("show_controls"):
            rects, _ = self._controls_rects()
            for i, r in enumerate(rects):
                if r.contains(e.position().toPoint()):
                    new_hover = i
        if new_hover != self._hover_btn:
            self._hover_btn = new_hover
            self.update()

    def mouseReleaseEvent(self, e):
        if self.drag_pos:
            self.cfg["x"], self.cfg["y"] = self.x(), self.y()
            save_config(self.cfg)
            self.drag_pos = None
        self._volume_drag = False

    def wheelEvent(self, e):
        delta = 5 if e.angleDelta().y() > 0 else -5
        self._volume = max(0, min(100, self._volume + delta))
        self.cfg["volume"] = self._volume
        set_process_volume(self.cfg.get("target_process", "chrome.exe"), self._volume)
        save_config(self.cfg)
        self.update()

    def _set_volume_from_x(self, x):
        r = self._volume_rect()
        frac = max(0.0, min(1.0, (x - r.left()) / max(1.0, r.width())))
        self._volume = int(frac * 100)
        self.cfg["volume"] = self._volume
        set_process_volume(self.cfg.get("target_process", "chrome.exe"), self._volume)
        save_config(self.cfg)
        self.update()

    def _context_menu(self, pos):
        m = QMenu(self)
        m.setStyleSheet("""
            QMenu { background:#0A0A0C; color:#E8E8EE; border:1px solid #26262C; border-radius:10px; padding:6px; }
            QMenu::item { padding:7px 16px; border-radius:6px; }
            QMenu::item:selected { background:#0A84FF; }
        """)
        m.addAction("Загрузить .lrc вручную", self._load_lrc_for_track)
        m.addAction("Сдвиг текста +0.5с", lambda: self._shift_lyrics(500))
        m.addAction("Сдвиг текста -0.5с", lambda: self._shift_lyrics(-500))
        m.addAction("Скорость диска...", self._set_disk_speed)
        m.addSeparator()
        m.addAction("Выход", QApplication.instance().quit)
        m.exec(pos)

    def _load_lrc_for_track(self):
        if not self.track.title:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Выбери .lrc", str(LYRICS_DIR), "LRC (*.lrc)")
        if path:
            self.lyrics.load_text(Path(path).read_text(encoding="utf-8", errors="ignore"))

    def _shift_lyrics(self, ms):
        self.cfg["lyrics_offset_ms"] += ms
        save_config(self.cfg)

    def _set_disk_speed(self):
        val, ok = QInputDialog.getDouble(self, "Скорость диска", "Градусов/сек:",
                                         self.cfg["disk_speed"], 0, 120, 1)
        if ok:
            self.cfg["disk_speed"] = val
            save_config(self.cfg)

def load_config():
    if CONFIG_PATH.exists():
        try:
            return {**DEFAULT_CONFIG, **json.loads(CONFIG_PATH.read_text(encoding="utf-8"))}
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)

def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)
    cfg = load_config()

    poller = MediaPoller(0.35)
    poller.start()
    island = IslandWidget(cfg, poller)
    island.show()

    tray = QSystemTrayIcon(QApplication.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay), app)
    tray.setToolTip("Muzik Bar")
    menu = QMenu()
    menu.addAction("Показать", island.show)
    menu.addAction("Выход", app.quit)
    tray.setContextMenu(menu)
    tray.show()

    sys.exit(app.exec())

if __name__ == "__main__":
    main()
