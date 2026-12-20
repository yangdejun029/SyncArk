# PyInstaller 打包配置：在 Windows 上 pyinstaller syncark-win.spec
# 产物 dist/SyncArk/SyncArk.exe（目录版，启动快；整个目录一起发）
import sys
from PyInstaller.utils.hooks import collect_submodules

hidden = ["plat", "sftp_sync", "sftp_par", "sftpd", "cloud", "tray", "pystray", "PIL",
          "encodings.idna"]   # getfqdn 会用到，漏了会启动即崩 + collect_submodules("paramiko") + collect_submodules("cryptography")

a = Analysis(
    ["app/run_win.py"],
    pathex=["app"],
    binaries=[],
    datas=[("app/web", "web"), ("app/_build.txt", ".")],
    hiddenimports=hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SyncArk",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="installer/syncark.ico",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="SyncArk")
