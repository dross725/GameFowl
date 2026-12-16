import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).with_name("ensure_pywin32.py")
SPEC = importlib.util.spec_from_file_location("ensure_pywin32_for_test", MODULE_PATH)
assert SPEC and SPEC.loader
ensure_pywin32 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ensure_pywin32)


def _release(version, filename, url, yanked=False):
    return {
        "filename": filename,
        "url": url,
        "packagetype": "bdist_wheel",
        "yanked": yanked,
    }


def test_choose_wheel_picks_newest_matching_tag():
    data = {
        "info": {"version": "311"},
        "releases": {
            "310": [
                _release(
                    "310",
                    "pywin32-310-cp312-cp312-win_amd64.whl",
                    "https://files.example/310.whl",
                )
            ],
            "311": [
                _release(
                    "311",
                    "pywin32-311-cp312-cp312-win32.whl",
                    "https://files.example/311-win32.whl",
                ),
                _release(
                    "311",
                    "pywin32-311-cp312-cp312-win_amd64.whl",
                    "https://files.example/311-amd64.whl",
                ),
            ],
        },
    }
    assert ensure_pywin32.choose_wheel(data, "cp312", "win_amd64") == (
        "311",
        "pywin32-311-cp312-cp312-win_amd64.whl",
        "https://files.example/311-amd64.whl",
    )


def test_choose_wheel_skips_yanked_and_wrong_python():
    data = {
        "info": {"version": "311"},
        "releases": {
            "309": [
                _release(
                    "309",
                    "pywin32-309-cp311-cp311-win_amd64.whl",
                    "https://files.example/309.whl",
                )
            ],
            "311": [
                _release(
                    "311",
                    "pywin32-311-cp312-cp312-win_amd64.whl",
                    "https://files.example/yanked.whl",
                    yanked=True,
                )
            ],
        },
    }
    assert ensure_pywin32.choose_wheel(data, "cp312", "win_amd64") is None
    assert ensure_pywin32.choose_wheel(data, "cp311", "win_amd64") == (
        "309",
        "pywin32-309-cp311-cp311-win_amd64.whl",
        "https://files.example/309.whl",
    )


def test_enable_site_packages_uncomments_import_site(tmp_path):
    pth = tmp_path / "python312._pth"
    pth.write_text(
        "python312.zip\n.\n\n# Uncomment to run site.main() automatically\n#import site\n",
        encoding="utf-8",
    )
    assert ensure_pywin32.enable_site_packages(tmp_path) is True
    text = pth.read_text(encoding="utf-8")
    assert "\nimport site\n" in text
    assert "#import site" not in text
    assert r"Lib\site-packages" in text

    assert ensure_pywin32.enable_site_packages(tmp_path) is True
    assert pth.read_text(encoding="utf-8") == text


def test_enable_site_packages_ignores_system_python(tmp_path):
    assert ensure_pywin32.enable_site_packages(tmp_path) is False
