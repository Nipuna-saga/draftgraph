"""Human-gate records.

A gate is a decision the pipeline needs from a person: which search queries to
run, which angle to take, which images to keep. In CLI mode the gate callable
blocks on a terminal prompt and no row is ever written. In web mode the handler
records a pending gate, parks the job (scheduler.TaskParked), and a later resume
picks up the answer — see docs/productionization_plan.md §4.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel


class GateKind(str, Enum):
    QUERY = "query"
    ANGLE = "angle"
    IMAGE = "image"


class GateStatus(str, Enum):
    PENDING = "pending"
    RESOLVED = "resolved"
    # The pipeline has read the answer and acted on it. Distinct from RESOLVED so
    # an image "regenerate" answer can't be replayed into the next round's gate.
    CONSUMED = "consumed"
    CANCELLED = "cancelled"


class Gate(BaseModel):
    id: str
    job_id: str
    kind: GateKind
    payload: dict
    status: GateStatus = GateStatus.PENDING
    answer: dict | None = None
    created_at: datetime
    resolved_at: datetime | None = None
