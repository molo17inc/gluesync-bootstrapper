# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all
import os
import sys

# Add current directory to sys.path to ensure root modules are found
current_dir = os.path.dirname(os.path.abspath(SPEC))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

exe_name = 'gluesync-automator-linux'
runtime_tmpdir = '/tmp'

datas = [
    ('automator_app/static', 'static'),
    ('automator_app/VERSION', 'automator_app'),
    ('agents.json', '.'),
]
binaries = []
hiddenimports = [
    'create_user_defined_functions',
    'create_all_tables',
    'create_all_entities',
    'commons',
    'courier_support',
    'courier_inbound_support',
    'courier_routine_entities',
    'courier_export',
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
    'automator_app.app',
    'automator_app.cli',
    'automator_app.corehub',
    'automator_app.state',
    'automator_app.version',
]


a = Analysis(
    [
        'run_automator.py',
        'create_user_defined_functions.py',
        'create_all_tables.py', 
        'create_all_entities.py',
        'commons.py',
        'main.py',
        'dbmoto-converter/parse_dbmoto_metadata_xml.py',
    ],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['pyi_rth_linux_root_modules.py'],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=exe_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=runtime_tmpdir,
    console=True,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='automator_app/static/favicon.ico',
)
