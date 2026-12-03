# -*- mode: python ; coding: utf-8 -*-
# 音乐格式转换 · PyInstaller 打包配置
# 产出：dist/音乐格式转换.exe（onefile 窗口程序，无控制台）
# 运行时需与 exe 同目录放置：index.html、ffmpeg/bin/（数据目录 data/ 自动创建）

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    datas=[('app.ico', '.'), ('app-dark.ico', '.')],  # tkinter 对话框按主题选用，替换默认"羽毛"图标
    hiddenimports=[
        'server',        # app.py 的 --server 分支 import server
        'clr_loader',    # pythonnet 的 .NET 运行时加载器（pythonnet 钩子可能不收集其数据）
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 本机环境里与程序无关的重型包，防止被误拉进依赖图
        'openpyxl', 'lxml', 'pypdf2', 'pycryptodome', 'requests',
        'certifi', 'urllib3', 'charset_normalizer', 'idna', 'yaml',
        # 运行期用不到：cffi 仅在可选分支引 setuptools；本应用只跑 http/localhost
        'setuptools', 'pkg_resources', 'pip', 'wheel',
        'unittest', 'doctest', 'pdb', 'profile', 'cProfile', 'stats',
        'pydoc_data', '_pyrepl', 'decimal', 'getpass',
        'netrc', 'ftplib', 'poplib', 'imaplib', 'nntplib', 'smtplib',
        'telnetlib', 'xdrlib', 'optparse',
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='myconvert',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon='app.ico',
    version='version_info.txt',
)
