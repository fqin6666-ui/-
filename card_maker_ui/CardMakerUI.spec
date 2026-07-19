# -*- mode: python ; coding: utf-8 -*-

import os


skill_scripts = os.environ.get('ORDER_CARD_SKILL_SCRIPTS', '').strip()
search_paths = ['..'] + ([skill_scripts] if skill_scripts else [])

a = Analysis(
    ['server.py'],
    pathex=search_paths,
    binaries=[],
    datas=[('static', 'static'), ('..\\clear_generated_ps_layers.vbs', '.'), ('..\\clear_generated_ps_layers.jsx', '.')],
    hiddenimports=['batch_order_cards', 'match_order_card_template'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='CardMakerUI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='CardMakerUI',
)
