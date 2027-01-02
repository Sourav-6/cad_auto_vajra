"""Regression tests for multi-version SolidWorks detection and COM attach (2026 & 2027)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = REPO_ROOT / 'frontend'
SW_DIR = REPO_ROOT / 'scripts' / 'solidworks'
for _p in (FRONTEND_DIR, SW_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from studio import kernels  # noqa: E402
import solidworks_api  # noqa: E402


class SolidWorksMultiVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        self._tmp = tempfile.TemporaryDirectory()
        for k in ('SOLIDWORKS_EXE', 'SOLIDWORKS_VERSION', 'SOLIDWORKS_PROGID'):
            os.environ.pop(k, None)
        kernels._reset_solidworks_status_cache()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        kernels._reset_solidworks_status_cache()
        self._tmp.cleanup()

    def test_parse_local_server_exe_variants(self) -> None:
        self.assertEqual(
            kernels._parse_local_server_exe(r'"D:\SOLIDWORKS 2027\SOLIDWORKS\SLDWORKS.exe" -Embedding'),
            r'D:\SOLIDWORKS 2027\SOLIDWORKS\SLDWORKS.exe',
        )
        self.assertEqual(
            kernels._parse_local_server_exe(r'C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\sldworks.exe /Automation'),
            r'C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\sldworks.exe',
        )
        self.assertIsNone(kernels._parse_local_server_exe(''))

    def test_exe_override_and_filesystem_prefers_2027_over_2026(self) -> None:
        root = Path(self._tmp.name)
        sw26 = root / 'SOLIDWORKS 2026' / 'SOLIDWORKS' / 'SLDWORKS.exe'
        sw27 = root / 'SOLIDWORKS 2027' / 'SOLIDWORKS' / 'SLDWORKS.exe'
        sw26.parent.mkdir(parents=True)
        sw27.parent.mkdir(parents=True)
        sw26.write_bytes(b'26')
        sw27.write_bytes(b'27')

        with (
            mock.patch.object(kernels.os, 'name', 'nt'),
            mock.patch.object(kernels, '_solidworks_com_exe_and_version', return_value=(None, '', '')),
            mock.patch.dict(os.environ, {'ProgramW6432': str(root), 'ProgramFiles': '', 'ProgramFiles(x86)': ''}),
        ):
            self.assertEqual(kernels._solidworks_exe_path(), sw27)

        os.environ['SOLIDWORKS_EXE'] = str(sw26)
        with mock.patch.object(kernels.os, 'name', 'nt'):
            self.assertEqual(kernels._solidworks_exe_path(), sw26)

    def test_com_registry_detects_2027_and_2026_on_custom_drive(self) -> None:
        sw27 = Path(self._tmp.name) / 'SOLIDWORKS 2027' / 'SOLIDWORKS' / 'SLDWORKS.exe'
        sw27.parent.mkdir(parents=True)
        sw27.write_bytes(b'27')

        class _FakeKey:
            def __init__(self, val: str) -> None:
                self._val = val

            def __enter__(self) -> '_FakeKey':
                return self

            def __exit__(self, *_a) -> None:
                return None

        values = {
            r'SldWorks.Application.35\CLSID': '{SW27-CLSID}',
            r'CLSID\{SW27-CLSID}\LocalServer32': f'"{sw27}" -Embedding',
        }

        class _FakeWinreg:
            HKEY_CLASSES_ROOT = 1

            @staticmethod
            def OpenKey(_hive, subkey):
                if subkey not in values:
                    raise OSError('missing')
                return _FakeKey(values[subkey])

            @staticmethod
            def QueryValueEx(key, _name):
                return (key._val, 1)

        with (
            mock.patch.object(kernels.os, 'name', 'nt'),
            mock.patch.dict(sys.modules, {'winreg': _FakeWinreg}),
        ):
            exe, year, progid = kernels._solidworks_com_exe_and_version()
            self.assertEqual(exe, sw27)
            self.assertEqual(year, '2027')
            self.assertEqual(progid, 'SldWorks.Application.35')
            self.assertEqual(kernels._solidworks_exe_path(), sw27)
            self.assertEqual(kernels._solidworks_registry_version(), '2027')

    def test_candidate_progids_and_connect_fallback_2027_and_2026(self) -> None:
        self.assertEqual(
            solidworks_api.SolidWorksSession._candidate_progids()[:3],
            ['SldWorks.Application', 'SldWorks.Application.35', 'SldWorks.Application.34'],
        )
        os.environ['SOLIDWORKS_VERSION'] = '2027'
        self.assertEqual(
            solidworks_api.SolidWorksSession._candidate_progids()[0],
            'SldWorks.Application.35',
        )
        os.environ['SOLIDWORKS_VERSION'] = '2026'
        self.assertEqual(
            solidworks_api.SolidWorksSession._candidate_progids()[0],
            'SldWorks.Application.34',
        )
        os.environ.pop('SOLIDWORKS_VERSION', None)

        tried = []

        class _FakeApp:
            Visible = False
            RevisionNumber = '35.0'

        class _FakeCom:
            def GetActiveObject(self, progid):
                tried.append(('active', progid))
                raise RuntimeError('not running')

            def Dispatch(self, progid):
                tried.append(('dispatch', progid))
                if progid == 'SldWorks.Application.35':
                    return _FakeApp()
                raise RuntimeError('unavailable')

        session = solidworks_api.SolidWorksSession(com=_FakeCom(), timeout_s=5.0)
        try:
            session.connect()
            self.assertEqual(session.version, '35.0')
            self.assertIn(('dispatch', 'SldWorks.Application.35'), tried)
        finally:
            session.exit()

    def test_find_assembly_templates_prefers_2027_then_2026(self) -> None:
        pd = Path(self._tmp.name)
        t26 = pd / 'SOLIDWORKS' / 'SOLIDWORKS 2026' / 'templates' / 'Assembly.asmdot'
        t27 = pd / 'SOLIDWORKS' / 'SOLIDWORKS 2027' / 'templates' / 'Assembly.asmdot'
        t26.parent.mkdir(parents=True)
        t27.parent.mkdir(parents=True)
        t26.write_bytes(b'26')
        t27.write_bytes(b'27')

        found = solidworks_api.SolidWorksSession._find_assembly_templates(str(pd))
        self.assertEqual(found, [str(t27), str(t26)])


if __name__ == '__main__':
    unittest.main()
