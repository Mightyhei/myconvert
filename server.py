#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
myconvert · 本地服务
================================
纯 Python 标准库实现，驱动本机 ffmpeg 完成批量转换。

启动:  python3 server.py
访问:  http://127.0.0.1:8765

功能:
  - 多文件上传（wav/dsf/flac/ogg/wma/mp3/m4a 等）
  - 输出 FLAC / MP3 / AAC(m4a)，无损或可选码率
  - 输出目录可设置（本机绝对路径，支持 ~）
  - 保留元数据（曲名/歌手/专辑/年份/流派）与专辑封面
  - CUE 自动识别分轨（手工解析 CUE + ffmpeg -ss/-t 切片，兼容无 cue demuxer 的构建）
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import webbrowser
import zipfile
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

# PyInstaller 打包后：index.html 等静态文件与 exe 同目录（__file__ 在 _MEIPASS 里）
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent
STATIC_HTML = APP_DIR / "index.html"


def _data_dir():
    """运行数据目录（uploads、ISO 挂载点等）。
    - MC_DATA_DIR 环境变量优先（.app 启动器会设置）
    - 运行在 .app 包内时放 Application Support，避免往包体里写数据
    - 否则放脚本同级目录（开发模式）
    """
    env = os.environ.get("MC_DATA_DIR")
    if env:
        return Path(env).expanduser()
    if "/.app/" in str(APP_DIR):
        return Path.home() / "Library" / "Application Support" / "MusicConvert"
    return APP_DIR


DATA_DIR = _data_dir()
UPLOAD_ROOT = DATA_DIR / "uploads"
HOST = "127.0.0.1"
PORT = 8765

# 打包后 exe 无控制台：ffmpeg（控制台程序）子进程必须带 CREATE_NO_WINDOW，
# 否则每次调用都会闪现一个终端窗口
if os.name == "nt":
    _NO_WINDOW = subprocess.CREATE_NO_WINDOW
else:
    _NO_WINDOW = 0


def _cleanup_runtime_files():
    """退出时清掉 port/pid 文件（仅当 PID 匹配，避免误删新实例的文件）。"""
    try:
        p = DATA_DIR / "pid"
        if p.is_file() and p.read_text().strip() == str(os.getpid()):
            p.unlink()
            (DATA_DIR / "port").unlink(missing_ok=True)
    except Exception:
        pass


import atexit  # noqa: E402
atexit.register(_cleanup_runtime_files)

OUTPUT_FORMATS = ("flac", "mp3", "aac")
OUT_EXT = {"flac": "flac", "mp3": "mp3", "aac": "m4a"}
AUDIO_EXTS = {".wav", ".dsf", ".dff", ".flac", ".ogg", ".oga", ".opus",
              ".wma", ".wmv", ".mp3", ".m4a", ".aac", ".m4b", ".mp4",
              ".ape", ".wv", ".mid", ".aiff", ".aif", ".oga", ".oga", ".oga"}
CUE_EXTS = {".cue", ".txt"}
ISO_EXTS = {".iso", ".img"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


# ---------------------------------------------------------------- ffmpeg 定位
def find_ffmpeg():
    """返回 (路径, 来源说明)；找不到返回 (None, None)。"""
    env = os.environ.get("FFMPEG")
    if env:
        p = Path(env).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p), "FFMPEG 环境变量"
    wp = shutil.which("ffmpeg")
    if wp:
        return wp, "系统 PATH"
    for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg",
              os.path.expanduser("~/bin/ffmpeg")):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p, "常见安装路径"
    bili = "/Users/alex/Library/Application Support/bilibili/ffmpeg/ffmpeg"
    if os.path.isfile(bili) and os.access(bili, os.X_OK):
        return bili, "应用自带（bilibili，临时可用；建议安装正式版 ffmpeg）"
    return None, None


FFMPEG, FFMPEG_SRC = find_ffmpeg()


_FFMPEG_VER_CACHE = None


def ffmpeg_version():
    global _FFMPEG_VER_CACHE
    if _FFMPEG_VER_CACHE is not None:
        return _FFMPEG_VER_CACHE
    if not FFMPEG:
        return None
    try:
        out = subprocess.run([FFMPEG, "-version"], capture_output=True,
                             timeout=15, creationflags=_NO_WINDOW)
        lines = (out.stdout or b"").decode("utf-8", errors="replace").splitlines()
        _FFMPEG_VER_CACHE = lines[0] if lines else "unknown"
        return _FFMPEG_VER_CACHE
    except Exception:
        _FFMPEG_VER_CACHE = "unknown"
        return _FFMPEG_VER_CACHE


def _log(msg):
    print("[音乐转换] " + msg, flush=True)


# ---------------------------------------------------------------- 探测
def probe(path):
    """解析 `ffmpeg -i` 输出 → duration / 音轨 / 封面流 / 元数据 / 采样率。"""
    res = {"duration": 0.0, "audio": [], "video": [], "meta": {},
           "sample_rate": None}
    p = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                       capture_output=True, timeout=120,
                       creationflags=_NO_WINDOW)
    # ffmpeg 输出按 UTF-8 解码（勿用 locale 解码，中文路径/元数据会触发 UnicodeDecodeError）
    err = (p.stderr or b"").decode("utf-8", errors="replace")
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    if m:
        res["duration"] = (int(m.group(1)) * 3600 + int(m.group(2)) * 60
                           + float(m.group(3)))
    # 兼容 "Stream #0:0: Audio"、"Stream #0:0(und):"、"Stream #0:0[0x1](und):"
    # （ffmpeg 6.x 会为 mp4/m4a 流附加 [0x1] 之类的索引标记）
    for sm in re.finditer(
            r"Stream #(\d+):(\d+)(?:\[[^\]]*\])?(?:\([^)]*\))?(?:/[\d/]+)?:\s*(\w+):\s*(.+)", err):
        idx, kind, rest = f"{sm.group(1)}:{sm.group(2)}", sm.group(3), sm.group(4).strip()
        codec = rest.split(",")[0].strip()
        if kind == "Audio":
            res["audio"].append({"idx": idx, "codec": codec})
            if res["sample_rate"] is None:
                rm = re.search(r"(\d{3,8})\s*Hz", rest)
                if rm:
                    res["sample_rate"] = int(rm.group(1))
        elif kind != "Data":
            res["video"].append({"idx": idx, "codec": codec, "rest": rest})
    # 元数据块：Metadata:/Comment: 之后的更深缩进行均为 key : value
    # （ffmpeg -i 的标签形如 "    title           : xxx"，冒号前可能有多个空格；
    #  ogg 的标签在流级 "    Metadata:" 下，缩进更深）
    meta, in_meta, meta_indent = {}, False, 0
    for line in err.splitlines():
        bm = re.match(r"^(\s*)(?:Metadata|Comment):\s*$", line)
        if bm:
            in_meta = True
            meta_indent = len(bm.group(1))
            continue
        if in_meta:
            indent = len(line) - len(line.lstrip(" "))
            if indent <= meta_indent:
                in_meta = False
                continue
            tm = re.match(r"^([A-Za-z0-9_@]+)\s*:\s*(.*)$", line.lstrip(" "))
            if tm:
                meta[tm.group(1).lower()] = tm.group(2).strip()
    res["meta"] = meta
    return res


def is_dsd_stream(codec, sample_rate):
    """判断是否 DSD 源。

    codec 已知时严格按 codec 名判断（dsd_lsbf_planar / dsd_uint_sc32 / …）；
    codec 缺失时用启发式兜底：ffprobe 把 DSD 速率报成 DSD_HZ/8
    （DSD64→352800 / DSD128→705600 / DSD256→1411200 / DSD512→2822400 …），
    即采样率为 352800 的整数倍且 ≥ 352800。
    """
    if codec:
        return str(codec).lower().startswith("dsd")
    return bool(sample_rate and sample_rate >= 352800
                and sample_rate % 352800 == 0)


def dsd_pcm_rate(sample_rate):
    """DSD→PCM 采样率：ffprobe 报 DSD_HZ/8，故 DSD64→44100 / DSD128→88200 / DSD256→176400。"""
    return int(sample_rate // 8)


def _first_codec(pinfo):
    for a in pinfo.get("audio") or []:
        return a.get("codec")
    return None


def flac_rate_args(fmt, flac_quality, sample_rate, codec=None):
    """音频输出的采样率/位深参数。

    FLAC + cd  : 降采样到 16bit/44.1kHz（CD 音质）。
    FLAC + full: 保持原采样率（无损）；DSD 源换算为其 PCM 采样率。
    MP3/AAC    : DSD 源统一降到 44100（编码器上限 48k，无法表达更高 DSD 速率）；
                 非 DSD 保持原采样率，码率由编码器参数控制。
    """
    if fmt == "flac" and flac_quality == "cd":
        return ["-ar", "44100", "-sample_fmt", "s16"]
    if is_dsd_stream(codec, sample_rate):
        if fmt == "flac":
            return ["-ar", str(dsd_pcm_rate(sample_rate))]
        return ["-ar", "44100"]
    return []


# ---------------------------------------------------------------- 封面
def _flac_picture_bytes(src):
    """纯 Python 解析 flac 的 PICTURE 元数据块，返回第一张封面的原始字节（或 None）。

    部分 ffmpeg 构建的 flac 解封装器不会把 PICTURE 暴露成流（尤其是 PICTURE
    位于 PADDING 块之后时），这里直接按 FLAC 规范扫描块头兜底。
    PICTURE 负载布局: source(4) mime_len(4) mime(n) pic_type(4) width(4)
    height(4) depth(4) colors(4) data_len(4) data(m)。
    """
    try:
        with open(src, "rb") as fh:
            data = fh.read(1 << 24)
    except Exception:
        return None
    if data[:4] != b"fLaC":
        return None
    i = 4
    while i + 4 <= len(data):
        h = data[i]
        t = h & 0x7F
        last = bool(h & 0x80)
        ln = int.from_bytes(data[i + 1:i + 4], "big")
        if ln > len(data) - i - 4:
            break
        if t == 6:
            p = data[i + 4:i + 4 + ln]
            if len(p) >= 48:
                try:
                    mime_len = int.from_bytes(p[4:8], "big")
                    base = 8 + mime_len + 20
                    if base + 4 <= len(p):
                        data_len = int.from_bytes(p[base:base + 4], "big")
                        img = p[base + 4:base + 4 + data_len]
                        if (img[:3] == b"\xff\xd8\xff" or img[:4] == b"\x89PNG\r\n\x1a\n") and 0 < len(img) <= len(p):
                            return img
                except Exception:
                    pass
            for sig in (b"\xff\xd8\xff", b"\x89PNG"):
                pos = p.find(sig)
                if pos != -1:
                    return p[pos:]
            return None
        if last:
            break
        i += 4 + ln
    return None


def extract_cover(src, probe_info, out_jpg):
    """把源文件内嵌封面抽出成图片文件；没有封面返回 None。"""
    vs = probe_info.get("video") or []
    if vs:
        v = vs[0]
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-y",
               "-i", str(src), "-map", str(v["idx"]), "-frames:v", "1",
               "-q:v", "2", str(out_jpg)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                               creationflags=_NO_WINDOW)
            if r.returncode == 0 and os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 0:
                return out_jpg
        except Exception:
            pass
    if str(src).lower().endswith(".flac"):
        img = _flac_picture_bytes(src)
        if img:
            try:
                with open(out_jpg, "wb") as fh:
                    fh.write(img)
                return out_jpg
            except Exception:
                pass
    return None


# ---------------------------------------------------------------- CUE 解析
def parse_cue(text):
    """解析 CUE 文本 → {file, artist, album, tracks:[{num,title,performer,start}]}。

    惯例：FILE 行前的非 REM 行，第 1 行为歌手、第 2 行为专辑名。
    INDEX 01 的时基按 CDDA 75 帧/秒。
    """
    pre_file = []
    tracks = []
    cur = None
    file_ref = None
    in_file = False

    def clean(s):
        s = s.strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
            s = s[1:-1]
        return re.sub(r"\s+", " ", s).strip()

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r'^FILE\s+(?:"([^"]*)"|\'([^\']*)\'|(\S+?))\s*([A-Za-z]+)?\s*$',
                     line, re.I)
        if m:
            file_ref = clean(m.group(1) if m.group(1) is not None
                             else m.group(2) if m.group(2) is not None
                             else m.group(3))
            in_file = True
            cur = None
            continue
        if not in_file:
            if not line.upper().startswith("REM"):
                pre_file.append(clean(line))
            continue
        mt = re.match(r'^TRACK\s+(\d+)\s+(\w+)', line, re.I)
        if mt:
            if mt.group(2).upper() == "AUDIO":
                cur = {"num": int(mt.group(1)), "title": "",
                       "performer": "", "start": None}
                tracks.append(cur)
            else:
                cur = None
            continue
        if cur is None:
            continue
        mtr = re.match(r'^TITLE\s+(.*)$', line, re.I)
        if mtr:
            cur["title"] = clean(mtr.group(1))
            continue
        mpf = re.match(r'^PERFORMER\s+(.*)$', line, re.I)
        if mpf:
            cur["performer"] = clean(mpf.group(1))
            continue
        mi = re.match(r'^INDEX\s+(\d+)\s*(\d{1,2}):(\d{2}):(\d{2})', line)
        if mi and int(mi.group(1)) == 1:
            cur["start"] = (int(mi.group(2)) * 60 + int(mi.group(3))
                            + int(mi.group(4)) / 75.0)

    artist = pre_file[0] if len(pre_file) >= 1 else ""
    album = pre_file[1] if len(pre_file) >= 2 else (pre_file[0] if len(pre_file) == 1 and False else "")
    if len(pre_file) == 1:
        album = pre_file[0]
    return {"file": file_ref, "artist": artist, "album": album, "tracks": tracks}


def match_audio_for_cue(cue_text, available):
    """available: {小写basename: 路径}。按 CUE 的 FILE 引用找音频。"""
    m = re.search(r'^\s*FILE\s+(?:"([^"]*)"|\'([^\']*)\'|(\S+))',
                  cue_text, re.I | re.M)
    if not m:
        return None
    ref = m.group(1) if m.group(1) is not None else (
        m.group(2) if m.group(2) is not None else m.group(3))
    ref = (ref or "").strip()
    if not ref:
        return None
    ref_base = os.path.basename(ref).lower()
    if ref_base in available:
        return available[ref_base]
    stem = os.path.splitext(ref_base)[0]
    for lb, p in available.items():
        if os.path.splitext(lb)[0] == stem:
            return p
    if len(available) == 1:
        return next(iter(available.values()))
    return None


# ---------------------------------------------------------------- 工具
def sanitize(name, maxlen=80):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(name))
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:maxlen].strip() or "未命名"


def safe_name(fn):
    fn = os.path.basename(fn).replace("\x00", "")
    fn = re.sub(r"[^\w\-.()\[\] ]+", "_", fn, flags=re.UNICODE)
    return (fn or "unnamed")[:150]


def unique_path(p):
    p = Path(p)
    if not p.exists():
        return p
    stem, suffix = p.stem, p.suffix
    i = 1
    while True:
        q = p.with_name("%s (%d)%s" % (stem, i, suffix))
        if not q.exists():
            return q
        i += 1


def read_body_content_length(handler):
    return int(handler.headers.get("Content-Length") or 0)


# ---------------------------------------------------------------- 任务
class Task:
    def __init__(self, id_, label, src, out, cmd, duration=None, note="", origin=None):
        self.id = id_
        self.label = label
        self.src = str(src)
        self.out = out
        self.cmd = cmd
        self.duration = duration or 0.0
        self.status = "pending"      # pending / running / done / error
        self.pct = 0.0
        self.message = note
        self.error = None
        # origin: 该任务属于上传文件列表里的哪个文件（前端按文件名归位显示进度）
        self.origin = origin or (os.path.basename(str(src)) if src else label)

    def to_dict(self):
        return {
            "id": self.id, "label": self.label, "status": self.status,
            "origin": self.origin,
            "pct": round(self.pct, 1), "message": self.message,
            "error": self.error,
            "output": str(self.out) if self.out else None,
            "duration": round(self.duration, 2),
        }


class Job:
    def __init__(self, jid, outdir):
        self.id = jid
        self.outdir = outdir
        self.tasks = []
        self.finished = False
        self.fatal_error = None
        self.log = []
        self.lock = threading.Lock()
        self.stop_flag = False
        self.procs = []
        self.mounts = []
        self.thread = None

    def add_log(self, line):
        with self.lock:
            self.log.append(line)
            if len(self.log) > 400:
                del self.log[:100]

    def to_dict(self):
        with self.lock:
            return {
                "id": self.id,
                "outdir": self.outdir,
                "finished": self.finished,
                "fatal_error": self.fatal_error,
                "tasks": [t.to_dict() for t in self.tasks],
                "log": self.log[-60:],
            }


JOBS = {}
JOBS_LOCK = threading.Lock()


def gc_jobs():
    """清掉 6 小时前结束的任务记录。"""
    import time
    now = time.time()
    with JOBS_LOCK:
        for jid in [k for k, v in JOBS.items()
                    if v.finished and now - getattr(v, "end_ts", 0) > 6 * 3600]:
            JOBS.pop(jid, None)


# ---------------------------------------------------------------- 转换任务构建
def build_single_task(jid, name, src, outdir, fmt, bitrate, probe_info, workdir,
                      cover_path=None, flac_quality="full", origin=None):
    ext = OUT_EXT[fmt]
    out = unique_path(Path(outdir) / (Path(name).stem + "." + ext))
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-y",
           "-progress", "pipe:1", "-nostats"]
    duration = probe_info["duration"]
    if cover_path:
        cover = str(cover_path)
    else:
        cover = extract_cover(src, probe_info,
                              os.path.join(workdir, "cover_%s.jpg" % uuid.uuid4().hex[:8]))
    if cover:
        cmd += ["-i", str(src), "-i", cover,
                "-map", "0:a:0", "-map", "1:0"]
    else:
        cmd += ["-i", str(src), "-map", "0:a:0"]
    cmd += ["-map_metadata", "0"]
    if fmt == "flac":
        cmd += ["-c:a", "flac", "-compression_level", "5"]
    elif fmt == "mp3":
        cmd += ["-c:a", "libmp3lame", "-b:a", "%dk" % bitrate]
    else:
        cmd += ["-c:a", "aac", "-b:a", "%dk" % bitrate]
    cmd += flac_rate_args(fmt, flac_quality, probe_info["sample_rate"],
                          _first_codec(probe_info))
    if cover:
        # 该 ffmpeg 构建需要显式 attached_pic 处置位才会把图片写入 flac PICTURE / m4a covr。
        # 静态图片封面只有一帧，无需 -frames:v 1（ffmpeg 9.0 中该参数会让整个输出提前终止）。
        cmd += ["-c:v", "png"]
        if fmt in ("flac", "aac"):
            cmd += ["-disposition:v:0", "attached_pic"]
        cmd += ["-metadata:s:v", "title=Album cover",
                "-metadata:s:v", "mtype=cover"]
    cmd += [str(out)]
    return Task(jid + "-s-" + safe_name(name), name, src, out, cmd,
                duration=duration,
                note="单文件整曲转换" + ("（含封面）" if cover else ""),
                origin=origin or name)


def build_cue_tasks(jid, cue_name, cue_path, audio_path, outdir, fmt,
                    bitrate, workdir, cover_path=None, flac_quality="full",
                    origin=None):
    """一个 CUE → 若干分轨任务。返回 (tasks, error_or_None)。"""
    try:
        text = cue_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        text = cue_path.read_text(encoding="gbk", errors="replace")
    cue = parse_cue(text)
    if not cue["tracks"]:
        return [], "CUE 中没有可识别的 AUDIO 轨道"
    pinfo = probe(audio_path)
    duration = pinfo["duration"]
    ext = OUT_EXT[fmt]
    tasks, errs = [], []

    album_dir = Path(outdir) / (sanitize(cue["album"]) if cue["album"]
                                else "未命名专辑")
    album_dir.mkdir(parents=True, exist_ok=True)
    if cover_path:
        cover = str(cover_path)
    else:
        cover = extract_cover(audio_path, pinfo,
                              os.path.join(workdir, "cover_%s.jpg" % uuid.uuid4().hex[:8]))
    dsd_ar = flac_rate_args(fmt, flac_quality, pinfo["sample_rate"],
                            _first_codec(pinfo))

    meta_extra = {}
    for k in ("date", "year", "genre", "comment"):
        if pinfo["meta"].get(k):
            meta_extra[k] = pinfo["meta"][k]

    for i, tr in enumerate(cue["tracks"]):
        start = tr["start"]
        if start is None:
            errs.append("第 %d 轨缺少 INDEX 01 时间点" % tr["num"])
            continue
        end = cue["tracks"][i + 1]["start"] if i + 1 < len(cue["tracks"]) and cue["tracks"][i + 1]["start"] is not None else (duration if duration > 0 else None)
        if end is not None and end <= start + 0.3:
            errs.append("第 %d 轨时长异常（起点 %.2fs / 终点 %.2fs）"
                        % (tr["num"], start, end))
            continue
        tlen = (end - start) if end is not None else 0.0
        title = tr["title"] or ("Track %02d" % tr["num"])
        out = unique_path(album_dir / ("%02d - %s.%s" %
                                       (tr["num"], sanitize(title), ext)))
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-y",
               "-progress", "pipe:1", "-nostats",
               "-ss", "%.3f" % start]
        if tlen > 0:
            cmd += ["-t", "%.3f" % tlen]
        src_inputs = [str(audio_path)]
        if cover:
            src_inputs = [str(audio_path), cover]
        for inp in src_inputs:
            cmd += ["-i", inp]
        if cover:
            cmd += ["-map", "0:a:0", "-map", "1:0"]
        else:
            cmd += ["-map", "0:a:0"]
        if fmt == "flac":
            cmd += ["-c:a", "flac", "-compression_level", "5"]
        elif fmt == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", "%dk" % bitrate]
        else:
            cmd += ["-c:a", "aac", "-b:a", "%dk" % bitrate]
        cmd += dsd_ar
        if cover:
            # 该 ffmpeg 构建需要显式 attached_pic 处置位才会把图片写入 flac PICTURE / m4a covr。
            # 静态图片封面只有一帧，无需 -frames:v 1（ffmpeg 9.0 中该参数会让整个输出提前终止）。
            cmd += ["-c:v", "png"]
            if fmt in ("flac", "aac"):
                cmd += ["-disposition:v:0", "attached_pic"]
        artist = tr["performer"] or cue["artist"] or pinfo["meta"].get("artist", "")
        album = cue["album"] or pinfo["meta"].get("album", "")
        tags = []
        if title:
            tags += ["-metadata", "title=%s" % title]
        if artist:
            tags += ["-metadata", "artist=%s" % artist]
        if album:
            tags += ["-metadata", "album=%s" % album]
        tags += ["-metadata", "track=%d" % tr["num"]]
        for k, v in meta_extra.items():
            tags += ["-metadata", "%s=%s" % (k, v)]
        if cover:
            tags += ["-metadata:s:v", "title=Album cover",
                     "-metadata:s:v", "mtype=cover"]
        cmd += tags + [str(out)]
        tasks.append(Task(
            jid + "-t%02d" % tr["num"],
            "%s — %s" % (cue["album"] or "专辑", title),
            audio_path, out, cmd, duration=tlen,
            note="CUE 分轨 %d/%d · %.0fs" % (i + 1, len(cue["tracks"]), tlen or 0),
            origin=origin or audio_path.name))
    return tasks, ("；".join(errs) if errs else None)


# ---------------------------------------------------------------- ISO 挂载
def mount_iso(iso_path, job):
    """用 hdiutil 挂载 ISO 镜像（数据光盘：内含 wav/flac + CUE 或裸音频）。
    成功返回挂载点 Path；失败返回 None（原因写入 job 日志）。"""
    mp = UPLOAD_ROOT / job.id / ("mount_%s" % uuid.uuid4().hex[:8])
    mp.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            ["hdiutil", "attach", "-nobrowse", "-noverify", "-readonly",
             "-mountpoint", str(mp), str(iso_path)],
            capture_output=True, text=True, timeout=180)
        if r.returncode == 0 and mp.is_dir() and any(mp.iterdir()):
            job.mounts.append(str(mp))
            job.add_log("已挂载 %s → %s" % (iso_path.name, mp))
            return mp
        job.add_log("挂载失败: %s" % ((r.stderr or r.stdout or "").strip()[:300]))
    except Exception as e:
        job.add_log("挂载异常: %s" % e)
    return None


def unmount_iso(job):
    for mp in list(job.mounts):
        try:
            subprocess.run(["hdiutil", "detach", "-force", mp],
                           capture_output=True, timeout=60)
        except Exception:
            pass
        if mp in job.mounts:
            job.mounts.remove(mp)


def plan_conversion(job, files, fmt, bitrate, outdir, use_cue, flac_quality="full"):
    """files: 已上传文件列表 [Path]。生成任务列表。"""
    workdir = UPLOAD_ROOT / job.id / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    tasks, notes = [], []
    # 单独上传的图片 → 用作专辑封面，不参与转换
    image_files = [f for f in files if f.suffix.lower() in IMAGE_EXTS]
    cover_path = image_files[0] if image_files else None
    if image_files:
        msg = "图片 %s 将用作专辑封面" % image_files[0].name
        if len(image_files) > 1:
            msg += "（多张图片仅使用第一张）"
        notes.append(msg)
    cues = [f for f in files if f.suffix.lower() in CUE_EXTS]
    audios = [f for f in files
              if f.suffix.lower() not in CUE_EXTS and f.suffix.lower() not in IMAGE_EXTS]
    available = {f.name.lower(): f for f in audios}

    if use_cue and cues:
        consumed = set()
        for cue_path in cues:
            try:
                text = cue_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                text = ""
            audio = match_audio_for_cue(text, available)
            if audio is None:
                tasks.append(Task(job.id + "-cuefail-" + safe_name(cue_path.name),
                                  cue_path.name, cue_path,
                                  None, None, note="未找到 CUE 对应的音频文件"))
                tasks[-1].status = "error"
                tasks[-1].error = "CUE 引用的音频不在本次上传中（FILE 指向 %s）" % (
                    parse_cue(text)["file"] or "?")
                continue
            consumed.add(audio.name.lower())
            try:
                ctasks, cerr = build_cue_tasks(job.id, cue_path.name, cue_path,
                                               audio, outdir, fmt, bitrate,
                                               str(workdir), cover_path=cover_path,
                                               flac_quality=flac_quality)
            except Exception as e:
                ctasks, cerr = [], "CUE 解析失败: %s" % e
            if ctasks:
                tasks.extend(ctasks)
            if cerr:
                tasks.append(Task(job.id + "-cuewarn", cue_path.name,
                                  audio, None, None, note=cerr))
                tasks[-1].status = "error"
                tasks[-1].error = cerr
        remaining = [f for f in audios if f.name.lower() not in consumed]
    else:
        remaining = audios
        if cues:
            notes.append("分轨未启用，%d 个 CUE 文件被忽略" % len(cues))

    for f in remaining:
        if f.suffix.lower() in ISO_EXTS:
            # ISO 镜像：用 hdiutil 挂载后按 CUE/音频文件正常处理
            mounted = mount_iso(f, job)
            if mounted is None:
                tasks.append(Task(job.id + "-iso-" + safe_name(f.name), f.name, f,
                                  None, None, note="ISO 镜像"))
                tasks[-1].status = "error"
                tasks[-1].error = ("无法挂载/读取该 ISO（可能需要 sudo，或不是数据光盘，"
                                   "如纯 CDDA 音频盘请提供 ISO + CUE 组合）")
                continue
            iso_files = [p for p in mounted.rglob("*") if p.is_file()]
            iso_cues = [p for p in iso_files if p.suffix.lower() in CUE_EXTS]
            iso_audios = [p for p in iso_files
                          if p.suffix.lower() in AUDIO_EXTS and p.suffix.lower() not in CUE_EXTS]
            iso_images = [p for p in iso_files if p.suffix.lower() in IMAGE_EXTS]
            iso_cover = iso_images[0] if iso_images else None
            if iso_cues:
                avail = {p.name.lower(): p for p in iso_audios}
                for cue_path in iso_cues:
                    try:
                        text = cue_path.read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        text = ""
                    audio = match_audio_for_cue(text, avail)
                    if audio is None:
                        tasks.append(Task(job.id + "-isocue-" + safe_name(cue_path.name),
                                          "%s（%s 内）" % (f.name, cue_path.name),
                                          f, None, None, note="CUE 未匹配到音频"))
                        tasks[-1].status = "error"
                        tasks[-1].error = "CUE 引用的音频文件不在 ISO 内"
                        continue
                    try:
                        ctasks, cerr = build_cue_tasks(job.id, cue_path.name, cue_path,
                                                      audio, outdir, fmt, bitrate,
                                                      str(workdir), cover_path=iso_cover,
                                                      flac_quality=flac_quality,
                                                      origin=f.name)
                    except Exception as e:
                        ctasks, cerr = [], "CUE 解析失败: %s" % e
                    if ctasks:
                        tasks.extend(ctasks)
                    if cerr:
                        tasks.append(Task(job.id + "-isocuewarn", cue_path.name,
                                          f, None, None, note=cerr))
                        tasks[-1].status = "error"
                        tasks[-1].error = cerr
            elif iso_audios:
                for a in iso_audios:
                    try:
                        pinfo = probe(a)
                    except Exception as e:
                        tasks.append(Task(job.id + "-iso-" + safe_name(a.name), a.name,
                                          a, None, None, note="无法解析"))
                        tasks[-1].status = "error"
                        tasks[-1].error = "探测失败: %s" % e
                        continue
                    if not pinfo["audio"]:
                        continue
                    try:
                        tasks.append(build_single_task(job.id, a.name, a, outdir, fmt,
                                                       bitrate, pinfo, str(workdir),
                                                       cover_path=iso_cover,
                                                       flac_quality=flac_quality,
                                                       origin=f.name))
                    except Exception as e:
                        tasks.append(Task(job.id + "-isoerr-" + safe_name(a.name), a.name,
                                          a, None, None, note="构建失败",
                                          origin=f.name))
                        tasks[-1].status = "error"
                        tasks[-1].error = str(e)
            else:
                tasks.append(Task(job.id + "-iso-" + safe_name(f.name), f.name, f,
                                  None, None, note="ISO 镜像"))
                tasks[-1].status = "error"
                tasks[-1].error = "ISO 内未找到音频文件或 CUE（纯 CDDA 音频盘暂不支持）"
            continue
        try:
            pinfo = probe(f)
        except Exception as e:
            tasks.append(Task(job.id + "-probe-" + safe_name(f.name), f.name,
                              f, None, None, note="无法解析"))
            tasks[-1].status = "error"
            tasks[-1].error = "探测失败: %s" % e
            continue
        if not pinfo["audio"]:
            tasks.append(Task(job.id + "-noaudio-" + safe_name(f.name), f.name,
                              f, None, None, note="无音轨"))
            tasks[-1].status = "error"
            tasks[-1].error = "文件中未找到音频流（%s）" % f.name
            continue
        try:
            tasks.append(build_single_task(job.id, f.name, f, outdir, fmt,
                                           bitrate, pinfo, str(workdir),
                                           cover_path=cover_path,
                                           flac_quality=flac_quality))
        except Exception as e:
            tasks.append(Task(job.id + "-err-" + safe_name(f.name), f.name,
                              f, None, None, note="构建失败"))
            tasks[-1].status = "error"
            tasks[-1].error = str(e)

    for n in notes:
        job.add_log("提示: " + n)
    return tasks


# ---------------------------------------------------------------- 执行
def run_job(job):
    try:
        for task in job.tasks:
            if job.stop_flag:
                if task.status == "pending":
                    task.status = "error"
                    task.error = "已手动停止"
                continue
            if task.status == "error":
                continue
            task.status = "running"
            task.message = "正在转换…"
            # 运行前再次检查输出路径：多个源文件同名（如 test.mp3/test.ogg/test.wma）
            # 可能在计划阶段拿到同一路径，先写的会被后写的覆盖 → 现取唯一路径
            if task.out and os.path.exists(task.out):
                task.out = str(unique_path(Path(task.out)))
                task.cmd[-1] = task.out
            job.add_log("▶ %s" % task.label)
            errfile = tempfile.NamedTemporaryFile(
                mode="w", prefix="ffmpeg_err_", suffix=".log",
                dir=UPLOAD_ROOT / job.id, delete=False)
            proc = None
            try:
                proc = subprocess.Popen(
                    task.cmd, stdout=subprocess.PIPE, stderr=errfile,
                    text=True, bufsize=1, creationflags=_NO_WINDOW)
                with job.lock:
                    job.procs.append(proc)
                total = task.duration
                for line in proc.stdout:
                    if job.stop_flag:
                        proc.kill()
                    m = re.match(r"out_time=(\d+):(\d+):([\d.]+)", line.strip())
                    if m and total > 0:
                        t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                        task.pct = min(99.0, t / total * 100.0)
                rc = proc.wait()
            except Exception as e:
                rc = 1
                job.add_log("异常: %s" % e)
            finally:
                if proc:
                    with job.lock:
                        if proc in job.procs:
                            job.procs.remove(proc)
            err_tail = ""
            try:
                errfile.close()
                with open(errfile.name, "r", errors="replace") as fh:
                    lines = fh.read().splitlines()
                err_tail = "\n".join(lines[-25:])
            except Exception:
                pass
            try:
                os.unlink(errfile.name)
            except Exception:
                pass
            out_ok = (rc == 0 and task.out and os.path.isfile(task.out)
                      and os.path.getsize(task.out) > 0)
            if out_ok:
                task.status = "done"
                task.pct = 100.0
                task.message = "完成 · %.1f MB" % (os.path.getsize(task.out) / 1048576.0)
                job.add_log("✔ %s" % Path(task.out).name)
            else:
                task.status = "error"
                task.pct = 0.0
                reason = err_tail.strip().splitlines()[-1] if err_tail.strip() else ("ffmpeg 退出码 %s" % rc)
                task.error = reason
                task.message = "失败"
                job.add_log("✘ %s → %s" % (task.label, reason))
                if err_tail.strip():
                    for l in err_tail.splitlines()[-6:]:
                        job.add_log("   " + l)
        job.finished = True
    except Exception as e:
        job.finished = True
        job.fatal_error = str(e)
        job.add_log("致命错误: %s" % e)
    finally:
        unmount_iso(job)  # 无论成功失败/手动停止，都卸载已挂载的 ISO
    import time
    job.end_ts = time.time()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "myconvert/1.1.0"

    def log_message(self, fmt, *args):  # 安静一点
        _log("%s %s" % (self.address_string(), fmt % args))

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, data, ctype, filename=None, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if filename:
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''%s" %
                             _urlquote(filename))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream_file(self, path, filename):
        path = Path(path)
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''%s" % _urlquote(filename))
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _read_json(self):
        n = read_body_content_length(self)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return {}

    # ---------------- GET
    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path == "/":
            try:
                html = STATIC_HTML.read_text(encoding="utf-8")
            except Exception as e:
                self._send_json({"error": "index.html 缺失: %s" % e}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
        elif path == "/api/status":
            self._send_json({
                "ok": bool(FFMPEG),
                "ffmpeg": FFMPEG,
                "ffmpeg_source": FFMPEG_SRC,
                "ffmpeg_version": ffmpeg_version(),
                "default_output_dir": os.path.join(
                    os.path.expanduser("~"), "Music", "转换输出"),
                "python": sys.version.split()[0],
            })
        elif path == "/api/progress":
            jid = (q.get("job") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send_json({"error": "任务不存在"}, 404)
                return
            self._send_json(job.to_dict())
        elif path == "/api/download":
            jid = (q.get("job") or [""])[0]
            fname = (q.get("file") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send_json({"error": "任务不存在"}, 404)
                return
            target = None
            for t in job.tasks:
                if t.status == "done" and t.out and Path(t.out).name == fname:
                    target = Path(t.out)
                    break
            if not target or not target.is_file():
                self._send_json({"error": "文件不存在"}, 404)
                return
            self._stream_file(target, target.name)
        elif path == "/api/zip":
            jid = (q.get("job") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send_json({"error": "任务不存在"}, 404)
                return
            done = [t for t in job.tasks if t.status == "done" and t.out
                    and os.path.isfile(t.out)]
            if not done:
                self._send_json({"error": "没有可打包的结果"}, 400)
                return
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for t in done:
                    p = Path(t.out)
                    try:
                        arc = os.path.relpath(str(p), str(job.outdir))
                    except ValueError:
                        arc = p.name
                    zf.write(str(p), arc)
            buf.seek(0)
            self._send_bytes(buf.read(), "application/zip",
                              "转换结果_%s.zip" % jid[:8])
        else:
            self._send_json({"error": "not found"}, 404)

    # ---------------- POST
    def do_POST(self):
        from urllib.parse import urlparse
        path = urlparse(self.path).path
        if path == "/api/upload":
            from urllib.parse import unquote
            jid = self.headers.get("X-Job") or str(uuid.uuid4())
            jid = re.sub(r"[^A-Za-z0-9-]", "", jid)[:32] or uuid.uuid4().hex
            name = unquote(self.headers.get("X-File-Name") or "unnamed")
            name = safe_name(name)
            n = read_body_content_length(self)
            if n <= 0:
                self._send_json({"error": "空文件"}, 400)
                return
            d = UPLOAD_ROOT / jid
            d.mkdir(parents=True, exist_ok=True)
            dest = unique_path(d / name)
            remaining = n
            try:
                with open(dest, "wb") as out:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        out.write(chunk)
                        remaining -= len(chunk)
            except Exception as e:
                self._send_json({"error": "写入失败: %s" % e}, 500)
                return
            _log("上传 %s → %s (%.1f MB)" % (name, dest, os.path.getsize(dest) / 1048576.0))
            self._send_json({"ok": True, "job": jid,
                             "saved": dest.name, "bytes": os.path.getsize(dest)})
        elif path == "/api/convert":
            data = self._read_json()
            jid = re.sub(r"[^A-Za-z0-9-]", "", str(data.get("job") or ""))[:32]
            fmt = str(data.get("format") or "flac").lower()
            bitrate = int(data.get("bitrate") or 256)
            flac_quality = str(data.get("flac_quality") or "full").lower()
            if flac_quality not in ("full", "cd"):
                flac_quality = "full"
            outdir = str(data.get("output_dir") or "").strip()
            use_cue = bool(data.get("use_cue", True))
            if fmt not in OUTPUT_FORMATS:
                self._send_json({"error": "不支持的格式: %s" % fmt}, 400)
                return
            if not (128 <= bitrate <= 320):
                bitrate = 256
            if not outdir:
                self._send_json({"error": "缺少输出目录"}, 400)
                return
            outdir = os.path.abspath(os.path.expanduser(outdir))
            d = UPLOAD_ROOT / jid
            if not d.is_dir():
                self._send_json({"error": "未找到上传文件（job=%s）" % jid}, 400)
                return
            files = [p for p in sorted(d.iterdir())
                     if p.is_file() and not p.name.startswith("work")]
            files = [p for p in files if not p.name.startswith("cover_")]
            if not files:
                self._send_json({"error": "没有可转换的文件"}, 400)
                return
            if not FFMPEG:
                self._send_json({"error": "未找到 ffmpeg，无法转换"}, 400)
                return
            os.makedirs(outdir, exist_ok=True)
            job = Job(jid, outdir)
            tasks = plan_conversion(job, files, fmt, bitrate, outdir, use_cue,
                                    flac_quality=flac_quality)
            runnable = [t for t in tasks if t.status == "pending"]
            if not runnable:
                self._send_json({"error": "没有可执行的任务",
                                 "tasks": [t.to_dict() for t in tasks]}, 400)
                return
            job.tasks = tasks
            with JOBS_LOCK:
                JOBS[job.id] = job
            gc_jobs()  # 注意：JOBS_LOCK 不可重入，gc 必须在锁外调用
            job.thread = threading.Thread(target=run_job, args=(job,), daemon=True)
            job.thread.start()
            _log("任务 %s 开始：%d 个任务 → %s" % (jid, len(runnable), outdir))
            self._send_json({"ok": True, "job": jid,
                             "tasks": [t.to_dict() for t in tasks],
                             "outdir": outdir})
        elif path == "/api/stop":
            data = self._read_json()
            jid = str(data.get("job") or "")
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send_json({"error": "任务不存在"}, 404)
                return
            job.stop_flag = True
            with job.lock:
                for p in job.procs:
                    try:
                        p.kill()
                    except Exception:
                        pass
            self._send_json({"ok": True})
        elif path == "/api/reveal":
            data = self._read_json()
            jid = str(data.get("job") or "")
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send_json({"error": "任务不存在"}, 404)
                return
            target = None
            fname = data.get("file")
            if fname:
                for t in job.tasks:
                    if t.out and Path(t.out).name == fname:
                        target = str(t.out)
                        break
            if target is None:
                for t in job.tasks:
                    if t.status == "done" and t.out and os.path.exists(t.out):
                        target = str(t.out)
                        break
            if target is None:
                target = job.outdir
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", target])
                self._send_json({"ok": True, "target": target})
            elif sys.platform == "win32":
                if os.path.isfile(target):
                    folder_for_front = os.path.basename(os.path.dirname(target))
                else:
                    folder_for_front = os.path.basename(str(target).rstrip(os.sep))
                if os.environ.get("MC_NO_BROWSER"):
                    # 应用窗口模式：由前端调用窗口进程（点击时持前台锁）的
                    # reveal_folder 打开资源管理器并置顶，这里只返回路径、不打开
                    self._send_json({"ok": True, "target": target,
                                     "folder": folder_for_front})
                else:
                    try:
                        if os.path.isfile(target):
                            # 资源管理器：打开所在目录并选中该文件
                            _sh_open_and_select(target)
                        else:
                            subprocess.Popen(["explorer.exe", target])
                        # server 无前台锁，shell 窗口可能开在后面 → 强制提到最前
                        def _force_thread():
                            try:
                                r = _win_force_explorer_top(folder_for_front)
                                _log("[reveal] force_explorer_top(%s) -> %s"
                                     % (folder_for_front, r))
                            except Exception as e:
                                _log("[reveal] force_explorer_top failed: %r" % e)
                        threading.Thread(target=_force_thread, daemon=True).start()
                        self._send_json({"ok": True, "target": target,
                                         "folder": folder_for_front})
                    except Exception as e:
                        self._send_json({"ok": False, "error": str(e)})
            else:
                self._send_json({"ok": False,
                                 "hint": "仅 macOS / Windows 支持打开所在位置"})
        elif path == "/api/pick-dir":
            # 原生弹窗选择输出目录，返回绝对路径
            data = self._read_json()
            if sys.platform == "win32":
                try:
                    import tkinter as tk
                    from tkinter import filedialog
                    root = tk.Tk()
                    root.withdraw()
                    try:
                        # 用程序图标替换 tkinter 默认"羽毛"图标（按主题选亮/暗版）
                        base = getattr(sys, "_MEIPASS", str(APP_DIR))
                        tf = DATA_DIR / "theme"
                        name = "app-dark.ico" if (tf.exists() and
                                                  tf.read_text().strip() == "dark") \
                            else "app.ico"
                        ico = os.path.join(base, name)
                        if os.path.exists(ico):
                            root.iconbitmap(ico)
                            root.iconbitmap(default=ico)
                    except Exception:
                        pass
                    kw = {}
                    ip = (data or {}).get("path")
                    if ip and os.path.isdir(ip):
                        kw["initialdir"] = ip
                    p = filedialog.askdirectory(parent=root, title="选择输出目录", **kw)
                    root.destroy()
                    if p:
                        self._send_json({"ok": True, "path": p})
                    else:
                        self._send_json({"ok": False, "cancelled": True})
                except Exception as e:
                    self._send_json({"ok": False, "cancelled": False, "error": str(e)})
                return
            if sys.platform != "darwin":
                self._send_json({"ok": False, "cancelled": True,
                                 "error": "系统不支持文件夹选择弹窗（仅 macOS/Windows）"})
                return
            try:
                r = subprocess.run(
                    ["osascript", "-e",
                     'POSIX path of (choose folder with prompt "选择输出目录")'],
                    capture_output=True, text=True, timeout=600)
                p = (r.stdout or "").strip()
                if r.returncode == 0 and p:
                    p = p.rstrip("/") or "/"
                    self._send_json({"ok": True, "path": p})
                else:
                    self._send_json({"ok": False, "cancelled": True})
            except Exception as e:
                self._send_json({"ok": False, "cancelled": False, "error": str(e)})
            return
        else:
            self._send_json({"error": "not found"}, 404)


def _win_force_window_top(title, timeout=15.0):
    """把指定标题的窗口提到最前并置顶（Win32，供目录选择弹窗使用）。

    供后台线程调用：轮询等待弹窗出现，然后 SetWindowPos(HWND_TOPMOST) +
    SetForegroundWindow（必要时 AttachThreadInput 绕过前台锁定）。
    """
    import ctypes
    import time
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_uint]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.AttachThreadInput.argtypes = [ctypes.c_uint, ctypes.c_uint,
                                         ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_uint)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint
    SWP_NOSIZE, SWP_NOMOVE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0040
    deadline = time.time() + timeout
    while time.time() < deadline:
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.BringWindowToTop(hwnd)
            fg = user32.GetForegroundWindow()
            pid = ctypes.c_uint()
            fg_thread = user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
            cur_thread = ctypes.windll.kernel32.GetCurrentThreadId()
            if fg_thread and fg_thread != cur_thread:
                user32.AttachThreadInput(cur_thread, fg_thread, True)
                user32.SetForegroundWindow(hwnd)
                user32.AttachThreadInput(cur_thread, fg_thread, False)
            else:
                user32.SetForegroundWindow(hwnd)
            return True
        time.sleep(0.2)
    return False


def _win_force_explorer_top(folder_name, timeout=8.0):
    """把资源管理器中"显示目标目录"的窗口强制提到最前（Win32）。

    server 进程不持前台锁，shell 新开/复用的资源管理器窗口常落在其它
    窗口后面。按"窗口类=CabinetWClass/ExploreWClass 且 标题(去后缀)=目录名"
    定位，然后 SetWindowPos(HWND_TOPMOST)+AttachThreadInput+SetForegroundWindow。
    供守护线程调用（资源管理器窗口可能要稍后才出现/改标题）。
    """
    import ctypes
    import time
    user32 = ctypes.windll.user32
    user32.GetClassNameW.argtypes = [ctypes.c_void_p,
                                     ctypes.c_wchar_p, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p,
                                      ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_uint]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.AttachThreadInput.argtypes = [ctypes.c_uint, ctypes.c_uint,
                                         ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_uint)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint
    import re
    want = (folder_name or "").strip().lower()
    if not want:
        return False
    SWP_NOSIZE, SWP_NOMOVE = 0x0001, 0x0002
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                     ctypes.c_void_p)

    def norm_title(title):
        # 资源管理器窗口标题归一化为"活动标签页的目录名"：
        # "test_out3 - 文件资源管理器" / "test_out3 和 1 个其他选项卡" 等
        t = (title or "").strip().lower()
        for suffix in (" - 文件资源管理器", " - 资源管理器"):
            if t.endswith(suffix):
                t = t[: -len(suffix)]
        m = re.match(r"^(.*?)\s*和\s*\d+\s*个其他选项卡$", t)
        if m:
            t = m.group(1)
        return t.strip()

    def find():
        found = []

        def cb(hwnd, _lparam):
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls, 64)
            if cls.value in ("CabinetWClass", "ExploreWClass") \
                    and user32.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, title, 512)
                if norm_title(title.value) == want:
                    found.append(hwnd)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return found[0] if found else None

    deadline = time.time() + timeout
    hwnd = None
    while time.time() < deadline:
        hwnd = find()
        if hwnd:
            break
        time.sleep(0.2)
    if not hwnd:
        return False
    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
    user32.BringWindowToTop(hwnd)
    fg = user32.GetForegroundWindow()
    pid = ctypes.c_uint()
    fg_thread = user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
    cur = ctypes.windll.kernel32.GetCurrentThreadId()
    if fg_thread and fg_thread != cur:
        user32.AttachThreadInput(cur, fg_thread, True)
        user32.SetForegroundWindow(hwnd)
        user32.AttachThreadInput(cur, fg_thread, False)
    else:
        user32.SetForegroundWindow(hwnd)
    return True


def _sh_open_and_select(path):
    """在资源管理器中打开所在目录并选中该文件（SHOpenFolderAndSelectItems）。

    比 `explorer /select,` 可靠：已存在资源管理器窗口时会新开标签页，
    而不是仅仅激活父目录标签页。纯 ctypes，无第三方依赖。
    注意：HTTP 处理线程调用前必须先初始化 COM（否则 0x8004000F）。
    """
    import ctypes
    from ctypes import wintypes
    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    S_OK, S_FALSE = 0, 0x8001000F
    hr0 = ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    if hr0 not in (S_OK, S_FALSE):
        raise OSError("CoInitializeEx 失败: 0x%08X" % hr0)
    shell32.SHParseDisplayName.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    shell32.SHParseDisplayName.restype = ctypes.c_long
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    pidl = ctypes.c_void_p()
    try:
        hr = shell32.SHParseDisplayName(path, None, ctypes.byref(pidl), 0, None)
        if hr != 0 or not pidl.value:
            raise OSError("SHParseDisplayName 失败: 0x%08X" % hr)
        hr2 = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        if hr2 != 0:
            raise OSError("SHOpenFolderAndSelectItems 失败: 0x%08X" % hr2)
    finally:
        ole32.CoTaskMemFree(pidl)
        if hr0 == S_OK:
            ole32.CoUninitialize()


def _urlquote(s):
    from urllib.parse import quote
    return quote(s)


def main():
    global PORT
    UPLOAD_ROOT.mkdir(exist_ok=True)
    if not FFMPEG:
        _log("⚠ 未找到 ffmpeg！请安装（brew install ffmpeg）或设置 FFMPEG 环境变量。")
    else:
        _log("ffmpeg: %s（%s）%s" % (FFMPEG, FFMPEG_SRC, ffmpeg_version() or ""))
    last_err = None
    for port in range(PORT, PORT + 10):
        try:
            httpd = ThreadingHTTPServer((HOST, port), Handler)
            PORT = port
            break
        except OSError as e:
            last_err = e
            continue
    else:
        _log("端口被占用: %s" % last_err)
        sys.exit(1)
    # 记录端口与 PID，.app 启动器用它判断服务是否已在运行
    try:
        (DATA_DIR / "port").write_text(str(PORT))
        (DATA_DIR / "pid").write_text(str(os.getpid()))
    except Exception:
        pass
    url = "http://%s:%d" % (HOST, PORT)
    _log("服务已启动 → " + url)
    print(url, flush=True)
    if not os.environ.get("MC_NO_BROWSER"):
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _log("再见 👋")


if __name__ == "__main__":
    main()
