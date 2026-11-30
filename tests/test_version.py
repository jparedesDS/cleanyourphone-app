import subprocess
import sys

from cleanyourphone_app.version import __version__


def test_app_version_0_5_0():
    assert __version__ == "0.5.0"


def test_module_version_flag():
    result = subprocess.run(
        [sys.executable, "-m", "cleanyourphone_app", "--version"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "CleanYourPhone app 0.5.0"
