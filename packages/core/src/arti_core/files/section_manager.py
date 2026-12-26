from __future__ import annotations

from pathlib import Path


class SectionManager:
    """Handles reading, writing, and assembling article sections on disk."""

    def __init__(self, project_path: str):
        self.project_path = Path(project_path)

    # ── Write / Read ──────────────────────────────────────────────────────────

    def write_section(self, section_id: str, content: str, version: int) -> None:
        """Save section to drafts/v{version}/{section_id}.md"""
        section_dir = self.project_path / "drafts" / f"v{version}"
        section_dir.mkdir(parents=True, exist_ok=True)
        (section_dir / f"{section_id}.md").write_text(content)

    def read_section(self, section_id: str, version: int | None = None) -> str:
        """Read a section. version=None reads latest version."""
        if version is None:
            version = self.get_latest_version()
        path = self.project_path / "drafts" / f"v{version}" / f"{section_id}.md"
        return path.read_text()

    def read_all_sections(self, version: int | None = None) -> dict[str, str]:
        """Read all sections for a version, ordered by section ID prefix."""
        if version is None:
            version = self.get_latest_version()
        section_dir = self.project_path / "drafts" / f"v{version}"
        if not section_dir.exists():
            return {}

        files = [f for f in section_dir.glob("*.md") if f.name != "assembled.md"]
        # Sort by the numeric prefix in section IDs (section_0_..., section_1_..., etc.)
        files.sort(key=lambda f: self._section_sort_key(f.stem))
        return {f.stem: f.read_text() for f in files}

    # ── Assembly ──────────────────────────────────────────────────────────────

    def assemble(self, version: int) -> str:
        """Stitch all sections into one document with HTML comment markers.
        Saves to drafts/v{version}/assembled.md and returns the content."""
        sections = self.read_all_sections(version)
        parts = []
        for section_id, content in sections.items():
            parts.append(f"<!-- section:{section_id} -->")
            parts.append(content.strip())
            parts.append("")  # blank line between sections

        assembled = "\n".join(parts).strip()
        out_path = self.project_path / "drafts" / f"v{version}" / "assembled.md"
        out_path.write_text(assembled)
        return assembled

    # ── Writer Context ────────────────────────────────────────────────────────

    def get_writer_context(self, section_id: str, version: int) -> dict:
        """Return context for a section writer:
        - assignment: the section's own content (or empty string on first draft)
        - other_sections: all other sections keyed by section_id
        - formatted_prompt: ready-to-use read-only context string
        """
        all_sections = self.read_all_sections(version)
        assignment = all_sections.pop(section_id, "")
        other_sections = all_sections  # remaining after popping own section

        lines = ["## FULL ARTICLE CONTEXT (read-only, for tone and flow)\n"]
        for sid, content in other_sections.items():
            lines.append(f"### {sid}\n")
            lines.append(content.strip())
            lines.append("")
        formatted_prompt = "\n".join(lines)

        return {
            "assignment": assignment,
            "other_sections": other_sections,
            "formatted_prompt": formatted_prompt,
        }

    # ── Versioning ────────────────────────────────────────────────────────────

    def get_latest_version(self) -> int:
        """Scan drafts/ dir, return highest version number. Returns 0 if none."""
        drafts_dir = self.project_path / "drafts"
        if not drafts_dir.exists():
            return 0
        versions = []
        for d in drafts_dir.iterdir():
            if d.is_dir() and d.name.startswith("v"):
                try:
                    versions.append(int(d.name[1:]))
                except ValueError:
                    pass
        return max(versions) if versions else 0

    def get_changed_sections(self, v1: int, v2: int) -> list[str]:
        """Return section_ids that differ between two versions."""
        s1 = self.read_all_sections(v1)
        s2 = self.read_all_sections(v2)
        all_ids = set(s1) | set(s2)
        return [sid for sid in all_ids if s1.get(sid) != s2.get(sid)]

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _section_sort_key(section_id: str) -> tuple[int, str]:
        """Sort section_0_intro before section_1_body by numeric prefix."""
        parts = section_id.split("_")
        for part in parts:
            if part.isdigit():
                return (int(part), section_id)
        return (999, section_id)
