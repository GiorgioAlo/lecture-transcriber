# -*- mode: python ; coding: utf-8 -*-
"""Build del pacchetto Linux 'Trascrivi Lezioni' (PyInstaller, usato per l'AppImage).

Gemello di app_mac.spec / app.spec, adattato a Linux:
  - produce una directory onedir che viene poi impacchettata in un AppImage;
  - i binari ffmpeg/ffprobe/yt-dlp (build Linux) stanno in packaging/bin-linux/,
    preparati dal workflow GitHub Actions (NON versionati nel repo);
  - keyring usa SecretService su Linux (gnome-keyring / KWallet / keepassxc).
"""
from pathlib import Path

ROOT = Path(SPECPATH).parent
BINL = Path(SPECPATH) / "bin-linux"

binaries = [
    (str(BINL / "ffmpeg"), "."),
    (str(BINL / "ffprobe"), "."),
]

datas = [
    (str(ROOT / "ui"), "ui"),
    (str(ROOT / "modelli.json"), "."),
    (str(BINL / "yt-dlp"), "."),
]

hiddenimports = [
    "keyring.backends.SecretService",
    "gi",
    "gi.repository.Gtk",
    "gi.repository.Gdk",
    "gi.repository.GLib",
    "gi.repository.WebKit2",
]

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="trascrivi-lezioni",
    debug=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="trascrivi-lezioni",
)
