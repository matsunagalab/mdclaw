"""Shared test fixtures for MDClaw test suite."""

import os
import re
import sys
import textwrap
from pathlib import Path

import pytest

# Add servers directory to path for direct imports
servers_dir = Path(__file__).parent.parent / "mdclaw"
sys.path.insert(0, str(servers_dir))

# The suite integrates tiny systems on the CPU in node mode. On a Slurm login
# node the MD stage tools refuse that (md_outside_allocation); set before any
# test runs so CLI subprocesses inherit it. tests/test_md_run_guard.py removes
# it to exercise the refusal.
os.environ["MDCLAW_ALLOW_LOCAL_MD"] = "1"



# --- Ordered pipeline-step guard --------------------------------------------
# The ``test_pipeline_*_dag.py`` classes are ONE logical DAG pipeline split into
# ordered ``test_stepN_*`` methods that share class state (step1 builds the DAG
# that step2+ consume via ``self.__class__.<id>``). They must run in order and
# as a set. When a ``-k``/``-m`` selection picks a later step without its
# predecessors, the shared state is missing and the test crashes with a
# confusing ``AttributeError``. These two hooks turn that into a clean skip:
# each passing step is recorded on its class, and a step whose predecessors did
# not pass in this selection is skipped with an explanatory message. Full-file
# runs are unaffected (step1 passes first, so step2+ proceed normally).
_STEP_RE = re.compile(r"test_step(\d+)")


def _step_num(name: str):
    m = _STEP_RE.search(name or "")
    return int(m.group(1)) if m else None


def pytest_runtest_setup(item):
    n = _step_num(item.name)
    cls = getattr(item, "cls", None)
    if n is None or cls is None:
        return
    passed = getattr(cls, "_steps_passed", set())
    expected_prior = {
        _step_num(name)
        for name in dir(cls)
        if _step_num(name) is not None and _step_num(name) < n
    }
    missing = sorted(expected_prior - passed)
    if missing:
        pytest.skip(
            f"prerequisite pipeline step(s) {missing} did not run/pass in this "
            "selection; these test_stepN methods share class state and must run "
            "in order (run the whole class, or include the earlier steps)"
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    n = _step_num(item.name)
    cls = getattr(item, "cls", None)
    if n is not None and cls is not None and report.when == "call" and report.passed:
        passed = getattr(cls, "_steps_passed", set())
        passed.add(n)
        cls._steps_passed = passed


@pytest.fixture(autouse=True)
def _allow_host_local_submit_paths(monkeypatch):
    """pytest's tmp_path lives under /tmp, which submit_job refuses for a
    compute node (``submission_path_not_shared``). Tests of that refusal
    delete the variable."""
    monkeypatch.setenv("MDCLAW_ALLOW_LOCAL_SUBMIT_PATHS", "1")


@pytest.fixture
def isolated_cli_registry(monkeypatch):
    """In-process CLI tests can discover synthetic tools and broken signatures.

    Keep those registries local to the invocation. Slurm preflight in the
    same interpreter otherwise inherits the last CLI test's tool table.
    """
    from mdclaw import _cli

    monkeypatch.setattr(_cli, "_TOOLS", {})
    monkeypatch.setattr(_cli, "_TOOL_FLAG_CACHE", {})


# --- Minimal PDB fixtures ---


@pytest.fixture
def openmm_cpu_platform():
    """Return CPU only after proving OpenMM can create a CPU Context."""
    openmm = pytest.importorskip("openmm")
    try:
        platform = openmm.Platform.getPlatformByName("CPU")
        system = openmm.System()
        system.addParticle(1.0)
        integrator = openmm.VerletIntegrator(0.001)
        context = openmm.Context(system, integrator, platform)
        context.setPositions([[0.0, 0.0, 0.0]])
        del context, integrator
    except Exception as exc:
        pytest.skip(f"OpenMM CPU platform is not usable on this host: {exc}")
    return "CPU"


ALANINE_DIPEPTIDE_PDB = textwrap.dedent("""\
REMARK   Alanine dipeptide (ACE-ALA-NME) for testing
ATOM      1  CH3 ACE A   1       2.000   1.000   0.000  1.00  0.00           C
ATOM      2  C   ACE A   1       0.517   0.768   0.000  1.00  0.00           C
ATOM      3  O   ACE A   1       0.018   0.768  -1.133  1.00  0.00           O
ATOM      4  N   ALA A   2      -0.150   0.540   1.114  1.00  0.00           N
ATOM      5  CA  ALA A   2      -1.600   0.308   1.114  1.00  0.00           C
ATOM      6  HA  ALA A   2      -1.949  -0.013   0.138  1.00  0.00           H
ATOM      7  CB  ALA A   2      -1.905  -0.770   2.152  1.00  0.00           C
ATOM      8  C   ALA A   2      -2.326   1.608   1.432  1.00  0.00           C
ATOM      9  O   ALA A   2      -1.738   2.399   2.170  1.00  0.00           O
ATOM     10  N   NME A   3      -3.537   1.817   0.909  1.00  0.00           N
ATOM     11  CH3 NME A   3      -4.300   3.029   1.180  1.00  0.00           C
TER
END
""")

SMALL_PROTEIN_PDB = textwrap.dedent("""\
REMARK   Small protein fragment (5 residues) for testing
ATOM      1  N   ALA A   1       1.000   1.000   1.000  1.00 10.00           N
ATOM      2  CA  ALA A   1       2.450   1.000   1.000  1.00 10.00           C
ATOM      3  C   ALA A   1       3.000   2.400   1.000  1.00 10.00           C
ATOM      4  O   ALA A   1       2.300   3.400   1.000  1.00 10.00           O
ATOM      5  CB  ALA A   1       3.000   0.200   2.200  1.00 10.00           C
ATOM      6  N   GLY A   2       4.300   2.400   1.000  1.00 10.00           N
ATOM      7  CA  GLY A   2       5.000   3.700   1.000  1.00 10.00           C
ATOM      8  C   GLY A   2       6.500   3.600   1.000  1.00 10.00           C
ATOM      9  O   GLY A   2       7.100   2.500   1.000  1.00 10.00           O
ATOM     10  N   ALA A   3       7.100   4.700   1.000  1.00 10.00           N
ATOM     11  CA  ALA A   3       8.550   4.800   1.000  1.00 10.00           C
ATOM     12  C   ALA A   3       9.100   6.200   1.000  1.00 10.00           C
ATOM     13  O   ALA A   3       8.400   7.200   1.000  1.00 10.00           O
ATOM     14  CB  ALA A   3       9.100   4.000   2.200  1.00 10.00           C
ATOM     15  N   GLY A   4      10.400   6.200   1.000  1.00 10.00           N
ATOM     16  CA  GLY A   4      11.100   7.500   1.000  1.00 10.00           C
ATOM     17  C   GLY A   4      12.600   7.400   1.000  1.00 10.00           C
ATOM     18  O   GLY A   4      13.200   6.300   1.000  1.00 10.00           O
ATOM     19  N   ALA A   5      13.200   8.500   1.000  1.00 10.00           N
ATOM     20  CA  ALA A   5      14.650   8.600   1.000  1.00 10.00           C
ATOM     21  C   ALA A   5      15.200  10.000   1.000  1.00 10.00           C
ATOM     22  O   ALA A   5      14.500  11.000   1.000  1.00 10.00           O
ATOM     23  CB  ALA A   5      15.200   7.800   2.200  1.00 10.00           C
TER
END
""")


# Two CYS residues positioned so the SG-SG distance is ~2.04 Å, plus an
# explicit SSBOND record. Geometry is simplified (not chemically realistic
# elsewhere) — the test only needs the SSBOND line and SG positions.
SSBOND_MINI_PDB = textwrap.dedent("""\
SSBOND   1 CYS A   10    CYS A   20                          1555   1555  2.04
ATOM      1  N   CYS A  10      -2.000   0.000   0.000  1.00  0.00           N
ATOM      2  CA  CYS A  10      -1.000   0.000   0.000  1.00  0.00           C
ATOM      3  C   CYS A  10      -0.500   1.000   0.000  1.00  0.00           C
ATOM      4  O   CYS A  10      -1.000   2.000   0.000  1.00  0.00           O
ATOM      5  CB  CYS A  10      -0.500  -1.000   0.000  1.00  0.00           C
ATOM      6  SG  CYS A  10       0.000  -1.500   0.000  1.00  0.00           S
ATOM      7  N   CYS A  20       4.000   0.000   0.000  1.00  0.00           N
ATOM      8  CA  CYS A  20       3.000   0.000   0.000  1.00  0.00           C
ATOM      9  C   CYS A  20       2.500   1.000   0.000  1.00  0.00           C
ATOM     10  O   CYS A  20       3.000   2.000   0.000  1.00  0.00           O
ATOM     11  CB  CYS A  20       2.500  -1.000   0.000  1.00  0.00           C
ATOM     12  SG  CYS A  20       2.040  -1.500   0.000  1.00  0.00           S
TER
END
""")


# Acetic acid HETATM block (simplest possible ligand for testing)
ACETIC_ACID_PDB = textwrap.dedent("""\
HETATM    1  C1  ACE A   1       0.000   0.000   0.000  1.00  0.00           C
HETATM    2  C2  ACE A   1       1.520   0.000   0.000  1.00  0.00           C
HETATM    3  O1  ACE A   1       2.180   1.040   0.000  1.00  0.00           O
HETATM    4  O2  ACE A   1       2.080  -1.100   0.000  1.00  0.00           O
END
""")

# Synthetic frcmod with no issues
SAMPLE_FRCMOD_CLEAN = textwrap.dedent("""\
remark goes here
MASS

BOND
c3-c   300.9    1.508

ANGLE
c3-c -o    68.7   123.1

DIHE
hc-c3-c -o    1    0.800       180.000          -1.

IMPROPER
c3-o -c -o          1.1          180.0         2.0

NONBON

""")

# Synthetic frcmod with ATTN warnings (estimated parameters)
SAMPLE_FRCMOD_ATTN = textwrap.dedent("""\
remark goes here
MASS

BOND
x1-x2   300.0    1.500       ATTN, need revision

ANGLE
x1-x2-x3    50.0   120.0       ATTN, need revision
x2-x3-x4    50.0   109.5       ATTN, need revision
x3-x4-x5    50.0   109.5       ATTN, need revision
x4-x5-x6    50.0   109.5       ATTN, need revision

DIHE

IMPROPER

NONBON

""")

# Synthetic frcmod with zero force constants (causes NaN energies)
SAMPLE_FRCMOD_ZERO = textwrap.dedent("""\
remark goes here
MASS

BOND
x1-x2   0.0    0.0

ANGLE
x1-x2-x3    0.0   0.0       ATTN, need revision

DIHE

IMPROPER

NONBON

""")


@pytest.fixture
def acetic_acid_pdb(tmp_path):
    """Create an acetic acid HETATM PDB file for testing."""
    pdb_file = tmp_path / "acetic_acid.pdb"
    pdb_file.write_text(ACETIC_ACID_PDB)
    return str(pdb_file)


@pytest.fixture
def sample_frcmod_clean(tmp_path):
    """Create a clean frcmod file with no warnings."""
    frcmod_file = tmp_path / "clean.frcmod"
    frcmod_file.write_text(SAMPLE_FRCMOD_CLEAN)
    return frcmod_file


@pytest.fixture
def sample_frcmod_attn(tmp_path):
    """Create a frcmod file with ATTN warnings."""
    frcmod_file = tmp_path / "attn.frcmod"
    frcmod_file.write_text(SAMPLE_FRCMOD_ATTN)
    return frcmod_file


@pytest.fixture
def sample_frcmod_zero(tmp_path):
    """Create a frcmod file with zero force constants."""
    frcmod_file = tmp_path / "zero.frcmod"
    frcmod_file.write_text(SAMPLE_FRCMOD_ZERO)
    return frcmod_file


@pytest.fixture
def small_pdb(tmp_path):
    """Create a small protein PDB file for testing."""
    pdb_file = tmp_path / "small_protein.pdb"
    pdb_file.write_text(SMALL_PROTEIN_PDB)
    return str(pdb_file)


@pytest.fixture
def alanine_dipeptide_pdb(tmp_path):
    """Create an alanine dipeptide PDB file for testing."""
    pdb_file = tmp_path / "alanine_dipeptide.pdb"
    pdb_file.write_text(ALANINE_DIPEPTIDE_PDB)
    return str(pdb_file)


@pytest.fixture
def ssbond_mini_pdb(tmp_path):
    """Minimal PDB with an explicit SSBOND record and two close CYS SGs."""
    pdb_file = tmp_path / "ssbond_mini.pdb"
    pdb_file.write_text(SSBOND_MINI_PDB)
    return str(pdb_file)
