# -*- mode: python ; coding: utf-8 -*-

import os

block_cipher = None


exe_name = os.getenv('PYI_EXE_NAME', 'gluesync-automator')
runtime_tmpdir = os.getenv('PYI_RUNTIME_TMPDIR', '/tmp')


a = Analysis(
    ['run_automator.py'],
    pathex=['.'],
    binaries=[],
    datas=[('automator_app/static', 'static')],
    hiddenimports=[
        'create_user_defined_functions',
        'create_all_tables',
        'create_all_entities',
        'commons',
        'utils.log',
        'utils.core_hub_client',
        'utils.udf_signature',
        'utils.chronos_client',
        'utils.gluesync_sdk_client',
        'utils.sealed_secrets',
        'utils.storage_key',
        'corehub_seal',
        'export_secrets',
        'import_secrets',
        'cryptography.hazmat.primitives.ciphers.aead',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=exe_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=runtime_tmpdir,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
