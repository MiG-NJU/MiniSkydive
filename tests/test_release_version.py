from zipfile import ZipFile

import pytest

from windows import release_version as versions


@pytest.mark.parametrize("floor,tags,expected", [
    ("0.3.5", [], "0.3.5"),
    ("0.3.5", ["v0.3.4", "v0.4.0-beta", "other"], "0.3.5"),
    ("0.3.5", ["v0.3.9", "v0.3.10", "v0.3.5"], "0.3.11"),
    ("0.3.5", ["v1.0.0", "v0.3.50"], "1.0.1"),
    ("0.4.0", ["v0.3.12"], "0.4.0"),
])
def test_next_version(floor, tags, expected):
    assert versions.next_version(floor, tags) == expected


def test_staged_packages_and_previous_zip(tmp_path, monkeypatch):
    monkeypatch.setattr(versions.subprocess, "check_output", lambda *a, **kw: "v0.3.5\n")
    pkg = tmp_path / "MiniSkydive-Windows"
    runtime = pkg / versions.INIT
    runtime.parent.mkdir(parents=True)
    project = pkg / "pyproject.toml"
    previous = tmp_path / "portable.zip"
    for expected in ("0.3.6", "0.3.7"):
        runtime.write_text('__version__ = "0.3.5"\n', encoding="utf8")
        project.write_text('[project]\nversion = "0.3.5"\n', encoding="utf8")
        assert versions.stamp(pkg, previous) == expected
        with ZipFile(previous, "w") as z:
            for path in [runtime, project]:
                z.write(path, path.relative_to(tmp_path))
        assert versions.archive_version(previous) == expected
    runtime.write_text('__version__ = "9.9.9"\n', encoding="utf8")
    with pytest.raises(ValueError, match="disagree"):
        versions.stamp(pkg, previous)
