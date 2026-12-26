"""The CLI's terminal gates delegate to the interactive prompt modules."""

from __future__ import annotations

from unittest.mock import AsyncMock

from arti_core.state import PipelineState

from arti_cli import terminal_gates


class TestTerminalGates:
    async def test_query_gate_delegates_to_cli(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "arti_cli.query_review.run_query_review", AsyncMock(return_value=["edited query"])
        )
        state = PipelineState(
            topic="T", preferences={}, project_path=str(tmp_path), search_queries=["q"]
        )
        result = await terminal_gates().query_gate(state)
        assert result.search_queries == ["edited query"]

    async def test_angle_gate_delegates_to_cli(self, tmp_path, monkeypatch):
        approved = PipelineState(
            topic="T", preferences={}, project_path=str(tmp_path), chosen_angle_id=1
        )
        monkeypatch.setattr(
            "arti_cli.human_approval.run_human_approval", AsyncMock(return_value=approved)
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        result = await terminal_gates().angle_gate(state)
        assert result is not None
        assert result.chosen_angle_id == 1

    async def test_image_gate_delegates_to_cli(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "arti_cli.image_approval.run_image_approval", AsyncMock(return_value=None)
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        assert await terminal_gates().image_gate(state) is None
