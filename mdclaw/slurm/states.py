"""Canonical Slurm states for dependencies, ownership, monitoring and recovery."""

FAILED_STATES = frozenset({
    "BOOT_FAIL", "CANCELLED", "DEADLINE", "FAILED", "NODE_FAIL", "OUT_OF_MEMORY",
    "PREEMPTED", "REVOKED", "TIMEOUT",
})
TERMINAL_STATES = FAILED_STATES | {"COMPLETED"}


def normalize_state(state: object) -> str | None:
    """Extract the state word from squeue and sacct, including 'CANCELLED by ...' and '+'."""
    if state is None:
        return None
    words = str(state).split()
    return words[0].rstrip("+").upper() if words else ""
