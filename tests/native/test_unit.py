from pathlib import Path
import subprocess
import pytest
from tests.native.build import ROOT, compile_modules

def test_line_channel(tmp_path):
    native = ROOT / 'build/native/common'
    output = tmp_path / 'linechan'
    compile_modules(output, ('native/common/linechan.c',), flags=('-I', str(native)),
                    extra_sources=(Path(__file__).parent / 'unit/test_linechan.c',))
    run = subprocess.run([str(output), str(tmp_path / 'short-write')], capture_output=True, text=True, timeout=5)
    assert run.returncode == 0, run.stderr


def test_error_classes(tmp_path):
    native = ROOT / 'build/native/telemetry'
    output = tmp_path / 'errclass'
    compile_modules(output, ('native/telemetry/errclass.c',), flags=('-I', str(native)),
                    extra_sources=(Path(__file__).parent / 'unit/test_errclass.c',))
    run = subprocess.run([str(output)], capture_output=True, text=True, timeout=5)
    assert run.returncode == 0, run.stderr


def run_entropy(tmp_path, mode):
    native = ROOT / 'build/native/service'
    output = tmp_path / 'entropy'
    compile_modules(output, ('native/service/entropy.c', 'native/vendor/sha512.c'),
                    flags=('-I', str(native)), extra_sources=(Path(__file__).parent / 'unit/test_entropy.c',))
    return subprocess.run([str(output), *mode], capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize('mode', [[], ['unseeded']])
def test_entropy_needs_one_descriptor_only_for_its_seed(tmp_path, mode):
    run = run_entropy(tmp_path, mode)
    assert run.returncode == 0, run.stderr


def test_unique_bytes_do_not_repeat_where_the_urandom_seed_does(tmp_path):
    run = run_entropy(tmp_path, ['repeated'])
    assert run.returncode == 0, run.stderr
