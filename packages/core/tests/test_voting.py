from __future__ import annotations

from arti_core.state import SupervisorVerdict
from arti_core.voting.supervisor_voting import SupervisorVoting


def _v(supervisor_id: str, section_id: str, score: float, verdict: str) -> SupervisorVerdict:
    return SupervisorVerdict(
        supervisor_id=supervisor_id,
        section_id=section_id,
        score=score,
        verdict=verdict,
        feedback="test feedback",
        plan_adherence=True,
    )


class TestAverageStrategy:
    def test_all_approved_above_threshold(self):
        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [
            _v("a", "sec_1", 9.0, "approve"),
            _v("b", "sec_1", 8.5, "approve"),
        ]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is True
        assert "sec_1" in result["sections_approved"]
        assert result["section_results"]["sec_1"]["avg_score"] == 8.75

    def test_below_threshold_requires_revision(self):
        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [
            _v("a", "sec_1", 6.0, "revise"),
            _v("b", "sec_1", 7.0, "revise"),
        ]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is False
        assert "sec_1" in result["sections_to_revise"]

    def test_exactly_at_threshold_is_approved(self):
        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [_v("a", "sec_1", 8.0, "approve")]
        result = voting.aggregate(verdicts)
        assert result["section_results"]["sec_1"]["approved"] is True

    def test_mixed_sections_one_fails(self):
        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [
            _v("a", "sec_1", 9.0, "approve"),
            _v("a", "sec_2", 5.0, "revise"),
        ]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is False
        assert "sec_1" in result["sections_approved"]
        assert "sec_2" in result["sections_to_revise"]

    def test_custom_threshold(self):
        voting = SupervisorVoting(strategy="average", threshold=6.0)
        verdicts = [_v("a", "sec_1", 7.0, "approve")]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is True

    def test_empty_verdicts_list_is_not_approved(self):
        """Defensive guard: aggregate() never calls this with an empty list
        (by_section is built only from real verdicts), but the strategy
        method itself should fail closed if ever called directly."""
        voting = SupervisorVoting(strategy="average", threshold=8.0)
        assert voting._average_strategy([]) is False


class TestUnanimousStrategy:
    def test_all_approve(self):
        voting = SupervisorVoting(strategy="unanimous")
        verdicts = [
            _v("a", "sec_1", 9.0, "approve"),
            _v("b", "sec_1", 8.0, "approve"),
        ]
        result = voting.aggregate(verdicts)
        assert result["section_results"]["sec_1"]["approved"] is True

    def test_one_revise_fails_unanimous(self):
        voting = SupervisorVoting(strategy="unanimous")
        verdicts = [
            _v("a", "sec_1", 9.0, "approve"),
            _v("b", "sec_1", 6.0, "revise"),
        ]
        result = voting.aggregate(verdicts)
        assert result["section_results"]["sec_1"]["approved"] is False

    def test_single_approve_passes(self):
        voting = SupervisorVoting(strategy="unanimous")
        verdicts = [_v("a", "sec_1", 9.0, "approve")]
        result = voting.aggregate(verdicts)
        assert result["section_results"]["sec_1"]["approved"] is True


class TestMajorityStrategy:
    def test_majority_approve(self):
        voting = SupervisorVoting(strategy="majority")
        verdicts = [
            _v("a", "sec_1", 9.0, "approve"),
            _v("b", "sec_1", 9.0, "approve"),
            _v("c", "sec_1", 4.0, "revise"),
        ]
        result = voting.aggregate(verdicts)
        assert result["section_results"]["sec_1"]["approved"] is True

    def test_tie_fails(self):
        voting = SupervisorVoting(strategy="majority")
        verdicts = [
            _v("a", "sec_1", 9.0, "approve"),
            _v("b", "sec_1", 4.0, "revise"),
        ]
        result = voting.aggregate(verdicts)
        # 1 > 2/2=1 is False
        assert result["section_results"]["sec_1"]["approved"] is False

    def test_all_revise_fails(self):
        voting = SupervisorVoting(strategy="majority")
        verdicts = [
            _v("a", "sec_1", 3.0, "revise"),
            _v("b", "sec_1", 4.0, "revise"),
        ]
        result = voting.aggregate(verdicts)
        assert result["section_results"]["sec_1"]["approved"] is False


class TestAggregateOutput:
    def test_individual_scores_preserved(self):
        voting = SupervisorVoting()
        verdicts = [
            _v("sup_a", "sec_1", 8.0, "approve"),
            _v("sup_b", "sec_1", 9.0, "approve"),
        ]
        result = voting.aggregate(verdicts)
        scores = result["section_results"]["sec_1"]["individual_scores"]
        assert sorted(scores) == [8.0, 9.0]

    def test_combined_feedback_joins_non_empty(self):
        voting = SupervisorVoting()
        verdicts = [
            SupervisorVerdict(
                supervisor_id="a",
                section_id="s",
                score=8.0,
                verdict="approve",
                feedback="Good flow.",
                plan_adherence=True,
            ),
            SupervisorVerdict(
                supervisor_id="b",
                section_id="s",
                score=9.0,
                verdict="approve",
                feedback="  ",
                plan_adherence=True,
            ),
            SupervisorVerdict(
                supervisor_id="c",
                section_id="s",
                score=7.0,
                verdict="approve",
                feedback="Nice detail.",
                plan_adherence=True,
            ),
        ]
        result = voting.aggregate(verdicts)
        fb = result["section_results"]["s"]["combined_feedback"]
        assert "Good flow." in fb
        assert "Nice detail." in fb
        # Empty / whitespace-only should be excluded
        assert fb.count("|") == 1  # two items joined by one separator

    def test_empty_verdicts_returns_all_approved(self):
        voting = SupervisorVoting()
        result = voting.aggregate([])
        assert result["overall_approved"] is True
        assert result["sections_to_revise"] == []
        assert result["sections_approved"] == []

    def test_multiple_supervisors_multiple_sections(self):
        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [
            _v("sup_1", "s0_intro", 9.0, "approve"),
            _v("sup_2", "s0_intro", 8.5, "approve"),
            _v("sup_1", "s1_body", 6.0, "revise"),
            _v("sup_2", "s1_body", 7.0, "revise"),
            _v("sup_1", "s2_conclusion", 8.0, "approve"),
            _v("sup_2", "s2_conclusion", 9.0, "approve"),
        ]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is False
        assert "s0_intro" in result["sections_approved"]
        assert "s1_body" in result["sections_to_revise"]
        assert "s2_conclusion" in result["sections_approved"]
