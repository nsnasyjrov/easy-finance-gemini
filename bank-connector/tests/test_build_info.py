from easy_finance.build_info import _source_digest, get_build_info


def test_build_info_identifies_the_loaded_source_tree() -> None:
    info = get_build_info()

    assert info.package_version
    assert info.source_version.startswith(info.package_version + "+source.")
    assert info.build_id.startswith("easy-finance-")
    assert len(info.build_id.removeprefix("easy-finance-")) == 16


def test_source_digest_changes_when_source_changes(tmp_path) -> None:
    source = tmp_path / "sample.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    before = _source_digest(tmp_path)
    source.write_text("VALUE = 2\n", encoding="utf-8")

    assert _source_digest(tmp_path) != before
