"""Bundle the optional ABI library only in explicitly requested platform wheels."""
import ctypes
import os
import sys
import sysconfig
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class NativeWheel(BuildHookInterface):
    def initialize(self, version, build_data):
        source = os.environ.get('ASQUEEL_BUILD_LIBRARY')
        inspector = os.environ.get('ASQUEEL_BUILD_INSPECTOR')
        if inspector and not source:
            raise RuntimeError('ASQUEEL_BUILD_INSPECTOR requires ASQUEEL_BUILD_LIBRARY')
        if not source:
            return
        if sys.platform not in ('darwin', 'linux'):
            raise RuntimeError('Native wheel builds require macOS or Linux')
        path = Path(source).resolve(strict=True)
        lib = ctypes.CDLL(str(path))
        for symbol in ('open', 'compile', 'compile_optimized', 'free', 'close'):
            getattr(lib, 'asql_v1_' + symbol)
        suffix = 'dylib' if sys.platform == 'darwin' else 'so'
        platform = sysconfig.get_platform().replace('-', '_').replace('.', '_')
        if sys.platform == 'darwin':
            from packaging.tags import mac_platforms
            platform = next(mac_platforms())
        build_data['pure_python'] = False
        build_data['tag'] = 'py3-none-' + platform
        build_data['force_include'][str(path)] = 'asqueel/libasqueel_raw.' + suffix
        if inspector:
            binary = Path(inspector).resolve(strict=True)
            if not binary.is_file() or not os.access(binary, os.X_OK):
                raise RuntimeError('Expected an executable syntax inspector')
            build_data['force_include'][str(binary)] = 'asqueel/asqueel-inspect'
