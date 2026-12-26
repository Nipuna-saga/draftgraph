from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arti_core.state import SupervisorVerdict


class SupervisorVoting:
    """Aggregates verdicts from multiple supervisor agents into a pass/fail decision."""

    def __init__(self, strategy: str = "average", threshold: float = 8.0):
        self.strategy = strategy  # "average" | "unanimous" | "majority"
        self.threshold = threshold  # score out of 10

    def aggregate(self, verdicts: list[SupervisorVerdict]) -> dict:
        """
        Input: flat list of all verdicts from all supervisors (multiple sections each).
        Output: {
            'overall_approved': bool,
            'section_results': {
                'section_0_intro': {
                    'approved': True, 'avg_score': 8.5,
                    'individual_scores': [8.0, 9.0], 'combined_feedback': '...'
                }, ...
            },
            'sections_to_revise': [...],
            'sections_approved': [...],
        }
        """
        by_section: dict[str, list] = defaultdict(list)
        for v in verdicts:
            by_section[v.section_id].append(v)

        section_results: dict = {}
        sections_to_revise: list[str] = []
        sections_approved: list[str] = []

        for section_id, sverdicts in by_section.items():
            scores = [v.score for v in sverdicts]
            avg = sum(scores) / len(scores) if scores else 0.0

            if self.strategy == "unanimous":
                approved = self._unanimous_strategy(sverdicts)
            elif self.strategy == "majority":
                approved = self._majority_strategy(sverdicts)
            else:  # default: average
                approved = self._average_strategy(sverdicts)

            feedback = " | ".join(
                v.feedback for v in sverdicts if v.feedback and v.feedback.strip()
            )

            section_results[section_id] = {
                "approved": approved,
                "avg_score": round(avg, 2),
                "individual_scores": scores,
                "combined_feedback": feedback,
            }

            if approved:
                sections_approved.append(section_id)
            else:
                sections_to_revise.append(section_id)

        return {
            "overall_approved": len(sections_to_revise) == 0,
            "section_results": section_results,
            "sections_to_revise": sections_to_revise,
            "sections_approved": sections_approved,
        }

    def _average_strategy(self, verdicts: list) -> bool:
        if not verdicts:
            return False
        avg = sum(v.score for v in verdicts) / len(verdicts)
        return avg >= self.threshold

    def _unanimous_strategy(self, verdicts: list) -> bool:
        return all(v.verdict == "approve" for v in verdicts)

    def _majority_strategy(self, verdicts: list) -> bool:
        approve_count = sum(1 for v in verdicts if v.verdict == "approve")
        return approve_count > len(verdicts) / 2
