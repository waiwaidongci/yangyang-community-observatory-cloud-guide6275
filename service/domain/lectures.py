"""Compatibility alias for :mod:`service.domain.lecture`."""
from .lecture import *  # noqa: F401,F403
from . import lecture  # noqa: F401
from .lecture import (  # noqa: F401
    Spec,
    analyze_replan,
    apply_replan,
    build_replan_analysis,
    create_batch,
    enumerate_arrangements,
    issue_script,
    optimize_replan,
    pareto_frontier,
    preview,
    read_issue,
    read_session,
    replan_curve,
    revise_version,
    solve_capped_assignment,
)
