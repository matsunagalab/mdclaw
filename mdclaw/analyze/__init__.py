"""Analyze server package.

Behavior-preserving split of the former ``mdclaw.analyze_server`` module.
Public tool functions are re-exported here and assembled into ``TOOLS``."""

from mdclaw.analyze.concat import (
    concat_trajectory,
)
from mdclaw.analyze.fit import (
    fit_trajectory,
)
from mdclaw.analyze.metrics import (
    analyze_rmsd,
    analyze_distance,
    analyze_q_value,
    analyze_rmsf,
    analyze_contact_frequency,
)
from mdclaw.analyze.equilibration import (
    detect_equilibration,
)
from mdclaw.analyze.mmpbsa import (
    analyze_mmpbsa,
)
from mdclaw.analyze.mmpbsa_replicates import (
    aggregate_mmpbsa_replicates,
)
from mdclaw.analyze.registry import (
    register_analysis_result,
)
from mdclaw.analyze.tempering import (
    analyze_tempering,
)
from mdclaw.analyze.metadynamics import (
    analyze_metadynamics,
)

TOOLS = {
    fn.__name__: fn
    for fn in (
        concat_trajectory,
        fit_trajectory,
        analyze_rmsd,
        analyze_distance,
        analyze_q_value,
        analyze_rmsf,
        analyze_contact_frequency,
        analyze_mmpbsa,
        aggregate_mmpbsa_replicates,
        detect_equilibration,
        register_analysis_result,
        analyze_tempering,
        analyze_metadynamics,
    )
}

__all__ = [*TOOLS, "TOOLS"]
