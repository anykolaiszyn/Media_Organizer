# spec file for PyInstaller single-file build
# To use: pyinstaller media_organizer.spec

block_cipher = None

import os
a_project_root = os.path.abspath('.')
pathex = [a_project_root]
script_path = 'media_organizer/app/main.py'
a = Analysis(
    [script_path],
    pathex=pathex,
    # ExifTool is not bundled: build_exe.ps1 copies ExifTool/ next to the exe,
    # which is where get_exiftool_path() looks when frozen.
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='media_organizer',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,  # Hide console window for GUI app
)
