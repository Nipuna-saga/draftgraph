import pytest

from arti_core.files.section_manager import SectionManager


@pytest.fixture
def manager(tmp_path):
    (tmp_path / "drafts").mkdir()
    return SectionManager(str(tmp_path))


def test_write_and_read_section(manager, tmp_path):
    manager.write_section("section_0_intro", "Hello world", version=1)
    content = manager.read_section("section_0_intro", version=1)
    assert content == "Hello world"


def test_read_latest_version(manager):
    manager.write_section("section_0_intro", "v1 content", version=1)
    manager.write_section("section_0_intro", "v2 content", version=2)
    # version=None should pick up v2
    assert manager.read_section("section_0_intro") == "v2 content"


def test_read_all_sections_ordered(manager):
    manager.write_section("section_2_concerns", "C", version=1)
    manager.write_section("section_0_intro", "A", version=1)
    manager.write_section("section_1_body", "B", version=1)

    sections = manager.read_all_sections(version=1)
    keys = list(sections.keys())
    assert keys == ["section_0_intro", "section_1_body", "section_2_concerns"]


def test_assemble_includes_markers(manager):
    manager.write_section("section_0_intro", "Intro content", version=1)
    manager.write_section("section_1_body", "Body content", version=1)
    assembled = manager.assemble(version=1)

    assert "<!-- section:section_0_intro -->" in assembled
    assert "<!-- section:section_1_body -->" in assembled
    assert "Intro content" in assembled
    assert "Body content" in assembled


def test_assemble_saved_to_disk(manager, tmp_path):
    manager.write_section("section_0_intro", "Hello", version=1)
    manager.assemble(version=1)
    assert (tmp_path / "drafts" / "v1" / "assembled.md").exists()


def test_get_writer_context_splits_own_and_others(manager):
    manager.write_section("section_0_intro", "Intro", version=1)
    manager.write_section("section_1_body", "Body", version=1)
    manager.write_section("section_2_conclusion", "Conclusion", version=1)

    ctx = manager.get_writer_context("section_1_body", version=1)
    assert ctx["assignment"] == "Body"
    assert "section_0_intro" in ctx["other_sections"]
    assert "section_2_conclusion" in ctx["other_sections"]
    assert "section_1_body" not in ctx["other_sections"]


def test_get_writer_context_formatted_prompt(manager):
    manager.write_section("section_0_intro", "Intro", version=1)
    manager.write_section("section_1_body", "Body", version=1)

    ctx = manager.get_writer_context("section_1_body", version=1)
    assert "section_0_intro" in ctx["formatted_prompt"]
    assert "FULL ARTICLE CONTEXT" in ctx["formatted_prompt"]


def test_get_latest_version_no_drafts(manager):
    assert manager.get_latest_version() == 0


def test_get_latest_version_multiple(manager):
    manager.write_section("section_0_intro", "v1", version=1)
    manager.write_section("section_0_intro", "v2", version=2)
    manager.write_section("section_0_intro", "v3", version=3)
    assert manager.get_latest_version() == 3


def test_get_changed_sections(manager):
    manager.write_section("section_0_intro", "Same intro", version=1)
    manager.write_section("section_1_body", "Original body", version=1)

    manager.write_section("section_0_intro", "Same intro", version=2)
    manager.write_section("section_1_body", "Revised body", version=2)

    changed = manager.get_changed_sections(1, 2)
    assert "section_1_body" in changed
    assert "section_0_intro" not in changed


def test_get_changed_sections_new_section(manager):
    manager.write_section("section_0_intro", "Intro", version=1)
    manager.write_section("section_0_intro", "Intro", version=2)
    manager.write_section("section_1_body", "New section", version=2)

    changed = manager.get_changed_sections(1, 2)
    assert "section_1_body" in changed


def test_read_all_sections_defaults_to_latest_version(manager):
    manager.write_section("section_0_intro", "v1", version=1)
    manager.write_section("section_0_intro", "v2", version=2)
    assert manager.read_all_sections()["section_0_intro"] == "v2"


def test_read_all_sections_missing_version_dir_returns_empty(manager):
    assert manager.read_all_sections(version=5) == {}


def test_get_latest_version_no_drafts_dir_at_all(tmp_path):
    from arti_core.files.section_manager import SectionManager

    manager = SectionManager(str(tmp_path))  # no "drafts" dir created at all
    assert manager.get_latest_version() == 0


def test_get_latest_version_ignores_non_numeric_version_dirs(manager, tmp_path):
    (tmp_path / "drafts" / "v1").mkdir()
    (tmp_path / "drafts" / "vabc").mkdir()  # malformed version dir, should be skipped
    assert manager.get_latest_version() == 1


def test_section_sort_key_falls_back_when_no_digit_present(manager):
    from arti_core.files.section_manager import SectionManager

    assert SectionManager._section_sort_key("no_digits_here") == (999, "no_digits_here")
