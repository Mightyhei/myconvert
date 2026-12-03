#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""myconvert · Windows 桌面窗口版（pywebview）

双击"启动myconvert.bat"即可：本地起服务 + 原生窗口。
关闭窗口即停止本地服务。
"""
import ctypes
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime

FROZEN = getattr(sys, "frozen", False)
# PyInstaller 打包后：exe 所在目录（__file__ 在 _MEIPASS 解包目录里）
APP_DIR = (os.path.dirname(os.path.abspath(sys.executable)) if FROZEN
           else os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(APP_DIR, "data")
FFMPEG = os.path.join(APP_DIR, "ffmpeg", "bin", "ffmpeg.exe")
SERVER_PY = os.path.join(APP_DIR, "server.py")
APP_LOG = os.path.join(DATA_DIR, "app.log")
APP_PID_FILE = os.path.join(DATA_DIR, "app.pid")

os.makedirs(DATA_DIR, exist_ok=True)

# pythonw 无控制台：把 stdout/stderr 重定向到 app.log，traceback 才不会丢
_log_file = open(APP_LOG, "a", encoding="utf-8", buffering=1)
if sys.stdout is None:
    sys.stdout = _log_file
if sys.stderr is None:
    sys.stderr = _log_file


def _log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(APP_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


THEME_FILE = os.path.join(DATA_DIR, "theme")


def _tk_icon_path():
    """对话框图标路径：按上次保存的主题选 app.ico / app-dark.ico；
    打包后在 _MEIPASS 解包目录，开发模式在项目根目录。"""
    name = "app-dark.ico" if (os.path.exists(THEME_FILE)
                              and open(THEME_FILE).read().strip() == "dark") \
        else "app.ico"
    base = getattr(sys, "_MEIPASS", APP_DIR) if FROZEN else APP_DIR
    p = os.path.join(base, name)
    return p if os.path.exists(p) else None


def _set_tk_default_icon(root):
    """把 Tk 进程默认图标设为程序图标（替换 tkinter 自带的"羽毛"），
    之后创建的原生对话框标题栏都显示程序图标。"""
    try:
        ico = _tk_icon_path()
        if ico:
            root.iconbitmap(ico)
            root.iconbitmap(default=ico)
    except Exception:
        pass


def _msg(title, text):
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)
    except Exception:
        pass


def _process_needle():
    """tasklist 里匹配进程映像名：打包后进程名是 exe 名而非 python。"""
    if FROZEN:
        return os.path.basename(sys.executable).lower()
    return "python"


def _is_python_process(pid):
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "PID eq %s" % pid, "/NH"],
            creationflags=subprocess.CREATE_NO_WINDOW,
            capture_output=True, text=True,
        )
        return _process_needle() in (r.stdout or "").lower()
    except Exception:
        return False


def _kill(pid):
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def stop_existing():
    """结束遗留实例（窗口进程 + 独立服务），避免端口/窗口残留。"""
    for name, needle in (("app.pid", None), ("pid", None)):
        try:
            with open(os.path.join(DATA_DIR, name), encoding="ascii") as f:
                old = f.read().strip()
            if old.isdigit() and _is_python_process(old):
                _log("stopping stale %s pid=%s" % (name, old))
                _kill(old)
                time.sleep(0.5)
        except Exception:
            pass
    for name in ("port", "pid", "app.pid"):
        try:
            os.remove(os.path.join(DATA_DIR, name))
        except OSError:
            pass


def wait_ready(timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        pf = os.path.join(DATA_DIR, "port")
        if os.path.exists(pf):
            try:
                with open(pf, encoding="ascii") as f:
                    port = int(f.read().strip())
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/api/status" % port, timeout=1) as r:
                    if r.status == 200:
                        return port
            except Exception:
                pass
        time.sleep(0.3)
    return None


class FolderApi:
    """暴露给网页的 JS API（window.pywebview.api.*）

    由窗口所在进程（持前台焦点）直接操作：
    - pick_folder(): 弹"浏览文件夹"对话框，与选音频文件一样天然置顶；
    - save_zip(job): 打包下载全部——从服务取 zip 字节，弹"另存为"对话框，
      落盘到用户选定位置（WebView2 里 location.href 触发的下载没有 UI、
      默认不落盘，所以改走应用进程直接写文件）；
    - save_output(job, fname): 单文件下载，同上。
    """

    def __init__(self, port):
        self.port = port

    def _base_url(self):
        return "http://127.0.0.1:%d" % self.port

    def set_theme(self, theme):
        """网页切换亮暗模式时记录，供下次启动/对话框选对应品牌色图标。"""
        try:
            with open(THEME_FILE, "w", encoding="utf-8") as f:
                f.write("dark" if theme == "dark" else "light")
        except Exception:
            pass
        return {"ok": True}

    def _fetch(self, url, timeout=600):
        import urllib.request
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read()

    def _save_dialog(self, default_name):
        """弹"另存为"对话框（独立线程跑 tkinter）；取消返回 None。"""
        import os
        import threading
        import tkinter as tk
        from tkinter import filedialog
        result = []

        def worker():
            root = tk.Tk()
            root.withdraw()
            _set_tk_default_icon(root)
            kw = {"title": "保存文件", "initialfile": default_name}
            ext = os.path.splitext(default_name)[1]
            if ext:
                kw["defaultextension"] = ext
            try:
                dl = os.path.join(os.path.expanduser("~"), "Downloads")
                if os.path.isdir(dl):
                    kw["initialdir"] = dl
                p = filedialog.asksaveasfilename(parent=root, **kw)
            except Exception:
                p = ""
            finally:
                root.destroy()
            result.append(p or None)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join()
        return result[0] if result else None

    def pick_folder(self):
        import threading
        import tkinter as tk
        from tkinter import filedialog
        result = []

        def worker():
            root = tk.Tk()
            root.withdraw()
            _set_tk_default_icon(root)
            try:
                p = filedialog.askdirectory(parent=root, title="选择输出目录")
            except Exception:
                p = ""
            finally:
                root.destroy()
            result.append(p or None)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join()
        return {"path": result[0]} if result else {"path": None}

    def reveal_folder(self, target):
        """在资源管理器中打开目标文件所在目录并选中该文件（或打开目标目录）。

        由窗口进程执行（用户点按钮时窗口进程持前台锁），资源管理器窗口
        可靠置顶 —— 与 pick_folder 同一思路：凡是用户交互触发的窗口操作
        都放在持前台焦点的窗口进程，而不是后台服务进程。
        """
        import ctypes
        import os
        import threading
        from ctypes import wintypes

        target = str(target or "").strip()
        if not target:
            return {"ok": False, "error": "empty target"}

        result = {}

        def worker():
            try:
                user32 = ctypes.windll.user32
                shell32 = ctypes.windll.shell32
                ole32 = ctypes.windll.ole32
                ole32.CoInitializeEx.argtypes = [ctypes.c_void_p,
                                                 wintypes.DWORD]
                ole32.CoInitializeEx.restype = ctypes.c_long
                shell32.SHParseDisplayName.argtypes = [
                    wintypes.LPCWSTR, ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD)]
                shell32.SHParseDisplayName.restype = ctypes.c_long
                shell32.SHOpenFolderAndSelectItems.argtypes = [
                    ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
                    wintypes.DWORD]
                shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
                ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
                S_OK, S_FALSE = 0, 0x8001000F
                hr0 = ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
                try:
                    opened = False
                    if os.path.isfile(target):
                        pidl = ctypes.c_void_p()
                        hr = shell32.SHParseDisplayName(
                            target, None, ctypes.byref(pidl), 0, None)
                        if hr == 0 and pidl.value:
                            shell32.SHOpenFolderAndSelectItems(
                                pidl, 0, None, 0)
                            opened = True
                        ole32.CoTaskMemFree(pidl)
                    if not opened:
                        if os.path.isdir(target):
                            subprocess.Popen(["explorer", target])
                        else:
                            subprocess.Popen(["explorer",
                                              "/select," + target])
                        opened = True
                    result["ok"] = opened
                finally:
                    if hr0 == S_OK:
                        ole32.CoUninitialize()
                # 兜底：主动把对应资源管理器窗口提到最前（本进程持前台锁，可靠）
                time.sleep(0.4)
                if os.path.isfile(target):
                    folder = os.path.basename(os.path.dirname(target))
                else:
                    folder = os.path.basename(str(target).rstrip(os.sep))
                r = self._force_explorer_top_impl(folder)
                _log("[reveal] app reveal_folder(%s) -> %s"
                     % (target, r))
            except Exception as e:
                result["ok"] = False
                result["error"] = repr(e)
                _log("[reveal] app reveal_folder failed: %r" % e)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join()
        return result

    def save_zip(self, job):
        import os
        import urllib.parse
        jid = str(job or "")
        if not jid:
            return {"error": "缺少任务 ID"}
        # 先弹"另存为"对话框：此刻窗口进程仍持前台锁，对话框可靠置顶；
        # 若先下载再弹框，等弹框时锁已丢失，对话框开到其它窗口后面 → 看似"没反应"
        p = self._save_dialog("转换结果_%s.zip" % jid[:8])
        if not p:
            return {"cancelled": True}
        try:
            data = self._fetch(self._base_url() + "/api/zip?job="
                               + urllib.parse.quote(jid))
        except Exception as e:
            return {"error": "获取打包内容失败: %s" % e}
        try:
            with open(p, "wb") as f:
                f.write(data)
        except Exception as e:
            return {"error": "保存失败: %s" % e}
        return {"ok": True, "path": p, "bytes": len(data)}

    def save_output(self, job, fname):
        import os
        import urllib.parse
        jid, fn = str(job or ""), str(fname or "")
        if not jid or not fn:
            return {"error": "缺少参数"}
        # 先弹"另存为"对话框（窗口进程持前台锁，可靠置顶），再下载写盘
        p = self._save_dialog(fn)
        if not p:
            return {"cancelled": True}
        url = self._base_url() + "/api/download?job=" \
            + urllib.parse.quote(jid) + "&file=" + urllib.parse.quote(fn)
        try:
            data = self._fetch(url)
        except Exception as e:
            return {"error": "获取文件失败: %s" % e}
        try:
            with open(p, "wb") as f:
                f.write(data)
        except Exception as e:
            return {"error": "保存失败: %s" % e}
        return {"ok": True, "path": p, "bytes": len(data)}

    def force_explorer_top(self, folder_name):
        """把资源管理器中"显示指定目录"的窗口提到最前并激活。

        由用户点击窗口内按钮触发 → 此刻 app 进程是前台进程、持有前台锁，
        SetForegroundWindow 可稳定成功（server 后台线程抢前台不可靠，
        此方法作为权威路径，与 pick_folder 同一思路：弹窗/操作都走 app 进程）。
        定位策略：先找"调用后新出现"的资源管理器窗口，其次按"标题(去
        ' - 文件资源管理器' 后缀)=目标目录名"匹配（复用窗口/切标签的情况）。
        """
        import threading
        threading.Thread(target=self._force_explorer_top_impl,
                         args=(folder_name,), daemon=True).start()
        return {"started": True}

    def _force_explorer_top_impl(self, folder_name):
        import ctypes
        import re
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
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_uint]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.AttachThreadInput.argtypes = [ctypes.c_uint, ctypes.c_uint,
                                             ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
        user32.GetWindowThreadProcessId.restype = ctypes.c_uint
        want = (folder_name or "").strip().lower()
        if not want:
            return {"ok": False, "error": "empty folder name"}
        SWP_NOSIZE, SWP_NOMOVE = 0x0001, 0x0002
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                         ctypes.c_void_p)

        def list_windows():
            out = {}

            def cb(hwnd, _l):
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if cls.value in ("CabinetWClass", "ExploreWClass") \
                        and user32.IsWindowVisible(hwnd):
                    t = ctypes.create_unicode_buffer(512)
                    user32.GetWindowTextW(hwnd, t, 512)
                    out[hwnd] = t.value
                return True

            user32.EnumWindows(WNDENUMPROC(cb), 0)
            return out

        result = {"ok": False, "found": False}
        deadline = time.time() + 8.0
        before = list_windows()
        while time.time() < deadline:
            now = list_windows()
            hwnd = None
            for h in now:
                if h not in before:
                    hwnd = h
                    break
            if hwnd is None:
                for h, t in now.items():
                    # 归一化窗口标题：去掉 " - 文件资源管理器" 后缀及
                    # 多标签页的 " 和 N 个其他选项卡" 尾巴，再与目录名比对
                    norm = t.strip().lower()
                    for suffix in (" - 文件资源管理器", " - 资源管理器"):
                        if norm.endswith(suffix):
                            norm = norm[: -len(suffix)]
                    m = re.match(r"^(.*?)\s*和\s*\d+\s*个其他选项卡$", norm)
                    if m:
                        norm = m.group(1)
                    if norm.strip() == want:
                        hwnd = h
                        break
            if hwnd is not None:
                # 最小化则先恢复；SetWindowPos 带 SWP_SHOWWINDOW 确保可见
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 0x0009)  # SW_RESTORE
                # 前台锁处理：附加到当前前台线程取得设前台权限；
                # SetForegroundWindow 可能"假成功"（返回 True 但前台未真正
                # 切换），故每次调用后用 GetForegroundWindow 核实，失败则重试
                ok = False
                for _ in range(5):
                    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE | 0x0040)
                    user32.BringWindowToTop(hwnd)
                    fg = user32.GetForegroundWindow()
                    pid = ctypes.c_uint()
                    fg_thread = user32.GetWindowThreadProcessId(
                        fg, ctypes.byref(pid))
                    cur = ctypes.windll.kernel32.GetCurrentThreadId()
                    attached = False
                    if fg_thread and fg_thread != cur:
                        attached = bool(user32.AttachThreadInput(
                            cur, fg_thread, True))
                    try:
                        user32.SetForegroundWindow(hwnd)
                    finally:
                        if attached:
                            user32.AttachThreadInput(cur, fg_thread, False)
                    time.sleep(0.15)
                    if user32.GetForegroundWindow() == hwnd:
                        ok = True
                        break
                    time.sleep(0.3)
                if not ok:
                    # 兜底：先置 TOPMOST 再取消，强制把窗口翻到 Z 序最前
                    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE)
                    user32.SetForegroundWindow(hwnd)
                    user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0,
                                        SWP_NOMOVE | SWP_NOSIZE)
                    time.sleep(0.15)
                    ok = (user32.GetForegroundWindow() == hwnd)
                result = {"ok": ok, "found": True}
                break
            time.sleep(0.2)
        _log("[reveal] force_explorer_top(%s) -> %s" % (folder_name, result))
        return result


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    _log("app starting, pid=%d" % os.getpid())
    stop_existing()
    with open(APP_PID_FILE, "w", encoding="ascii") as f:
        f.write(str(os.getpid()))

    # 用带控制台的 python.exe 起服务（输出重定向到日志），避免 pythonw 下 print 崩溃；
    # 打包后：用自身 exe 加 --server 参数在子进程里跑服务
    if FROZEN:
        server_cmd = [sys.executable, "--server"]
    else:
        py_exe = sys.executable
        if os.path.basename(py_exe).lower().endswith("pythonw.exe"):
            py_exe = os.path.join(os.path.dirname(py_exe), "python.exe")
        server_cmd = [py_exe, SERVER_PY]

    log_path = os.path.join(DATA_DIR, "server.log")
    log = open(log_path, "ab")
    _log("spawning server: %s" % server_cmd)
    proc = subprocess.Popen(
        server_cmd,
        cwd=APP_DIR,
        env={**os.environ,
             "MC_DATA_DIR": DATA_DIR,
             "FFMPEG": FFMPEG,
             "MC_NO_BROWSER": "1",
             "PYTHONUTF8": "1"},
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    port = wait_ready()
    log.close()

    if port is None:
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                tail = f.read()[-800:]
        except Exception:
            tail = ""
        _log("server failed to become ready; log tail:\n" + tail)
        _msg("myconvert", "本地服务启动失败，请查看 data\\server.log：\n" + tail)
        _kill(proc.pid)
        sys.exit(1)

    _log("server ready on port %d" % port)
    import webview
    win = webview.create_window("myconvert",
                                "http://127.0.0.1:%d" % port,
                                width=1100, height=780, min_size=(900, 600),
                                js_api=FolderApi(port))
    win.events.closed += lambda *a: _log("[close] 窗口 closed 事件已触发")

    def cleanup():
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        for name in ("port", "pid", "app.pid"):
            try:
                os.remove(os.path.join(DATA_DIR, name))
            except OSError:
                pass

    shutdown_ok = threading.Event()
    shown = threading.Event()

    def _window_exists():
        user32 = ctypes.windll.user32
        user32.EnumWindows.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p,
                                          ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def cb(hwnd, _l):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if buf.value == "myconvert" and pid.value == os.getpid():
                    found.append(hwnd)
            return True

        user32.EnumWindows(cb, 0)
        return bool(found)

    def _watchdog():
        # 兜底：pywebview 冻结版偶发"窗口已销毁但 GUI 线程不退出"（含
        # WebView2 初始化期间被关闭的竞态）。一旦窗口消失而
        # webview.start() 迟迟不返回，强制收尾，避免残留后台进程。
        if not shown.wait(30):
            return
        while not shutdown_ok.wait(0.5):
            if not _window_exists():
                _log("[close] 窗口已消失，等待 GUI 线程退出…")
                if not shutdown_ok.wait(8):
                    _log("[close] GUI 线程卡死，强制收尾退出")
                    cleanup()
                    os._exit(0)
                return

    win.events.shown += lambda *a: shown.set()
    threading.Thread(target=_watchdog, daemon=True).start()
    try:
        _log("webview starting")
        webview.start()
        _log("window closed, shutting down")
    except BaseException:
        _log("webview FAILED:\n" + traceback.format_exc())
    finally:
        shutdown_ok.set()
        cleanup()
    _log("bye")


if __name__ == "__main__":
    if "--server" in sys.argv:
        # 打包后由父进程以 [exe, --server] 拉起：在自身进程内跑本地服务
        with open(os.path.join(DATA_DIR, "server.log"), "a",
                  encoding="utf-8", buffering=1) as f:
            sys.stdout = f
            sys.stderr = f
            import server
            server.main()
        sys.exit(0)
    main()
