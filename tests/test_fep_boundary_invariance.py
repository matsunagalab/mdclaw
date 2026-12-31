"""Thresholds and tied scores cannot depend on the chosen representation."""
import json
from itertools import permutations
from pathlib import Path

import numpy as np
import pytest

from mdclaw.fep.analysis import analyze_fep
from mdclaw.fep.boresch import select_boresch_restraint
from mdclaw.fep.protocol import windows_from_schedule
from tests.test_fep import _harmonic_windows


def test_nearly_equal_lambdas_across_parents_do_not_move_contributions(tmp_path):
    pytest.importorskip("pymbar")
    files, path, _ = _harmonic_windows(tmp_path, split_nodes=True)
    other = json.loads(path.read_text())
    other["windows"] = windows_from_schedule([0, .2500000001, .5, .75, 1])
    alternate = tmp_path / "alt.json"
    alternate.write_text(json.dumps(other))
    files[1].write_text(json.dumps({**json.loads(files[1].read_text()), "fep_protocol_file": str(alternate)}))
    results = []
    for pair in permutations(map(str, files)):
        result = analyze_fep(list(pair), output_dir=str(tmp_path), subsample=False, discard_fraction=0)
        assert result["success"], result
        report = json.loads(Path(result["fep_result"]).read_text())
        results.append((report["phases"], report["warnings"], report["dG_kj_mol"]))
    assert results[0] == results[1]
    phases, warnings, total = results[0]
    assert total == pytest.approx(1.7056276344)
    assert not phases and any("parent" in w and "phase" in w.lower() for w in warnings)


@pytest.mark.parametrize("degrees", [None, 25., 4/3, 26.])
def test_periodic_fluctuations_and_modal_ties(degrees):
    app = pytest.importorskip("openmm.app")
    topology = app.Topology()
    chain = topology.addChain()
    for name, atoms in (("ALA", ("N", "C", "CA")), ("LIG", ("C1", "C2", "C3"))):
        residue = topology.addResidue(name, chain)
        for atom in atoms:
            topology.addAtom(atom, app.element.carbon, residue)
    xyz = np.array([[0, .09, .13], [0, .15, 0], [0, 0, 0], [1.5, 0, 0], [1.5, 0, .14], [1.5, .13, .19]])
    frames = np.repeat(xyz[None], 10, axis=0)
    if degrees is None:
        frames[5:, 3:, 0] -= .3
    else:
        for i in range(10):
            angle = np.deg2rad(4 + (degrees if i < 5 else -degrees))
            frames[i, 5, 0] += .13 * np.sin(angle)
            frames[i, 5, 1] = .13 * np.cos(angle)
    boxes = np.repeat((4 * np.eye(3))[None], 10, axis=0)
    phi = []
    for n in [0, 1, -1, 2, -2]:
        shifted = frames.copy()
        shifted[:, 3:, 0] += 4 * n
        r = select_boresch_restraint(topology, shifted, boxes, [3, 4, 5], bonds=[(3, 4), (4, 5)])
        assert bool(r.statistics["reorients"]) == (degrees == 26.)
        phi.append(r.phi_c0)
    assert np.ptp(phi) < 1e-10
