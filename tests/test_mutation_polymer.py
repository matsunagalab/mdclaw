"""Derived preparation must preserve untargeted chemistry and peptide connectivity."""

from pathlib import Path

import pytest

from mdclaw import sidechain_packer
from mdclaw.structure.mutation import create_mutated_structure
from mdclaw.structure.phosphorylation import phosphorylate_residues
from tests.test_sidechain_packer import FakeHPacker, _atom_line


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch):
    monkeypatch.setattr(sidechain_packer, "_load_hpacker_class", lambda: (FakeHPacker, "test"))


def _residue(start, name, number, offset, extra=(), *, icode=" ", record="ATOM"):
    atoms = [
        ("N", 0, 0, 0), ("CA", 1.4, 0, 0), ("C", 2, 1.4, 0),
        ("O", 1.3, 2.4, 0), ("CB", 1.9, -0.8, 1.2), *extra,
    ]
    lines = []
    for serial, (atom, x, y, z) in enumerate(atoms, start):
        line = _atom_line(serial, atom, name, "A", number, x + offset, y, z, atom[0], record=record)
        lines.append(line[:26] + icode + line[27:])
    return lines


@pytest.mark.parametrize("variant", ["CYM", "CYX"])
@pytest.mark.parametrize("request_args", [{"mutations": ["A:E106AA"]}, {"sequence": "cA"}])
def test_inserted_mutation_preserves_uninserted_variant(tmp_path, monkeypatch, variant, request_args):
    # Mimic a hydrogen rebuild that supplies HG for a temporary CYS.
    def rebuild(input_pdb, output_pdb, reference_pdb):
        sg = next(line for line in input_pdb.read_text().splitlines() if line[12:16].strip() == "SG")
        hg = _atom_line(20, "HG", "CYS", "A", 106, 4, 0, 0, "H")
        output_pdb.write_text(input_pdb.read_text().replace(sg, sg + "\n" + hg))

    monkeypatch.setattr(sidechain_packer, "_rebuild_protein_hydrogens", rebuild)
    source = tmp_path / "source.pdb"
    source.write_text("\n".join([
        *_residue(1, variant, 106, 0, [("SG", 3, 0, 0)]),
        *_residue(7, "GLU", 106, 3.3, icode="A"), "END", "",
    ]))
    result = create_mutated_structure(str(source), output_dir=str(tmp_path), **request_args)
    assert result["success"], result
    lines = Path(result["output_path"]).read_text().splitlines()
    assert [line[17:27] for line in lines if line[12:16].strip() == "CA"] == [
        f"{variant} A 106 ", "ALA A 106A",
    ]
    assert all(line[12:16].strip() != "HG" for line in lines)


def _phosphorylate(tmp_path, *, start=1):
    source = tmp_path / "source.pdb"
    source.write_text("\n".join([
        *_residue(start, "ALA", 105, 0),
        *_residue(start + 5, "SER", 106, 3.3, [("OG", 3.2, -1, 1), ("HG", 4, -1, 1)], icode="B"),
        *_residue(start + 12, "ALA", 107, 6.6),
        "TER",
        _atom_line(start + 17, "C1", "BEN", "B", 1, 20, 0, 0, "C", record="HETATM"),
        _atom_line(start + 18, "C2", "BEN", "B", 1, 21, 0, 0, "C", record="HETATM"),
        f"CONECT{start + 10:5d}{start + 9:5d}{start + 11:5d}",
        f"CONECT{start + 11:5d}{start + 10:5d}",
        f"CONECT{start + 17:5d}{start + 18:5d}", "END", "",
    ]))
    result = phosphorylate_residues(
        str(source), sites=[{"chain": "A", "resnum": 106, "icode": "B", "target": "SEP"}],
        output_dir=str(tmp_path),
    )
    assert result["success"], result
    return Path(result["output_path"])


def _check_serials_and_bonds(path):
    lines = path.read_text().splitlines()
    atoms = [line for line in lines if line.startswith(("ATOM", "HETATM"))]
    names = {int(line[6:11]): line[12:16].strip() for line in atoms}
    assert len(names) == len(atoms)
    bonds = set()
    for line in lines:
        if line.startswith("CONECT"):
            source, *targets = [names[int(line[i:i + 5])] for i in range(6, len(line.rstrip()), 5)]
            bonds.update((source, target) for target in targets)
    assert ("C1", "C2") in bonds
    assert ("OG", "CB") in bonds
    assert not any("OG" in pair and set(pair) - {"OG", "CB", "P"} for pair in bonds)


@pytest.mark.parametrize("start", [1, 10000])
def test_phosphorylation_serials_and_conect(tmp_path, start):
    _check_serials_and_bonds(_phosphorylate(tmp_path, start=start))


def _check_backbone(path, first):
    from openmm.app import PDBFile

    topology = PDBFile(str(path)).topology
    assert [[res.name for res in chain.residues()] for chain in topology.chains()] == [
        [first, "SEP", "ALA"], ["BEN"],
    ]
    external = {
        frozenset(((a.residue.id, a.name), (b.residue.id, b.name)))
        for a, b in topology.bonds() if a.residue != b.residue
    }
    assert external == {
        frozenset((("105", "C"), ("106", "N"))),
        frozenset((("106", "C"), ("107", "N"))),
    }


def test_phosphorylated_residue_connected_on_both_sides(tmp_path):
    _check_backbone(_phosphorylate(tmp_path), "ALA")


@pytest.mark.parametrize("record", ["ATOM  ", "HETATM"])
def test_non_target_phosphoresidue_keeps_sequence_and_bonds(tmp_path, record):
    source = _phosphorylate(tmp_path, start=10000)
    source.write_text("\n".join(
        record + line[6:] if line[17:20] == "SEP" else line
        for line in source.read_text().splitlines()
    ) + "\n")
    result = create_mutated_structure(str(source), mutations=["A:A105V"], output_dir=str(tmp_path))
    assert result["success"], result
    output = Path(result["output_path"])
    _check_backbone(output, "VAL")
    _check_serials_and_bonds(output)

    def phospho_atoms(path):
        return [line[11:54] for line in path.read_text().splitlines() if line[17:20] == "SEP"]

    assert phospho_atoms(output) == phospho_atoms(source)


@pytest.mark.parametrize("record", ["ATOM", "HETATM"])
def test_unsupported_backbone_rejected_before_packing(tmp_path, monkeypatch, record):
    source = tmp_path / "source.pdb"
    source.write_text("\n".join([
        *_residue(1, "ALA", 105, 0),
        *_residue(6, "MSE", 106, 3.3, record=record),
        *_residue(11, "ALA", 107, 6.6), "END", "",
    ]))
    monkeypatch.setattr(sidechain_packer, "_load_hpacker_class", lambda: pytest.fail("reached HPacker"))
    result = create_mutated_structure(str(source), mutations=["A:A105V"], output_dir=str(tmp_path))
    assert not result["success"]
    assert result["code"] == "mutation_validation_failed"
    assert "MSE" in result["errors"][0]


@pytest.mark.parametrize("target,source,atoms", [
    ("SEP", "SER", ["OG", "H", "HA", "HB2", "HB3"]),
    ("TPO", "THR", ["OG1", "CG2", "HB", "HG21", "HG22", "HG23"]),
    ("PTR", "TYR", ["CG", "CD1", "CE1", "CZ", "OH", "CD2", "CE2", "HD1", "HD2", "HE1", "HE2"]),
])
def test_adjacent_phosphoresidues_retain_all_bonds(tmp_path, monkeypatch, target, source, atoms):
    from openmm.app import PDBFile

    def copy_proxy(input_pdb, output_pdb, reference_pdb):
        output_pdb.write_text(input_pdb.read_text())

    monkeypatch.setattr(sidechain_packer, "_rebuild_protein_hydrogens", copy_proxy)
    pdb = tmp_path / "peptide.pdb"
    pdb.write_text("\n".join([
        *_residue(1, "ALA", 105, 0),
        *_residue(10, source, 106, 3.3, [(name, 3+i, 0, 0) for i, name in enumerate(atoms)]),
        *_residue(30, "SER", 107, 6.6, [("OG", 3, 0, 0)]),
        "TER",
        *_residue(40, "ALA", 108, 9.9),
        "END", "",
    ]).replace("ALA A 108", "ALA B 108"))
    result = phosphorylate_residues(str(pdb), sites_str=f"A:106:{target},A:107:SEP", output_dir=str(tmp_path))
    assert result["success"], result
    result = create_mutated_structure(result["output_path"], mutations=["B:A108V"], output_dir=str(tmp_path))
    assert result["success"], result
    topology = PDBFile(result["output_path"]).topology
    assert [[res.name for res in chain.residues()] for chain in topology.chains()] == [
        ["ALA", target, "SEP"], ["VAL"],
    ]
    connected = {a.index for bond in topology.bonds() for a in bond}
    assert all(a.index in connected for a in topology.atoms())
    assert {(a.residue.id, b.residue.id) for a, b in topology.bonds() if a.residue != b.residue} == {
        ("105", "106"), ("106", "107"),
    }


@pytest.mark.parametrize("damage", ["missing-N", "missing-C", "missing-OG", "missing-O2P", "TER", "duplicate-site", "broken-link"])
def test_unrepresentable_peptide_refused_before_hpacker(tmp_path, monkeypatch, damage):
    source = _phosphorylate(tmp_path)
    lines = source.read_text().splitlines()
    if damage == "TER":
        lines.insert(5, "TER")
    elif damage == "broken-link":
        lines = [line[:30] + "  23.500" + line[38:] if line[17:20] == "SEP"
                 and line[12:16].strip() == "N" else line for line in lines]
    elif damage == "duplicate-site":
        lines = [line.replace("SEP A 106B", "SEP A 105 ") for line in lines]
    else:
        lines = [line for line in lines if not (
            line[17:20] == "SEP" and line[12:16].strip() == damage.split("-")[1]
        )]
    source.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(sidechain_packer, "_load_hpacker_class", lambda: pytest.fail("reached HPacker"))
    result = create_mutated_structure(str(source), mutations=["A:A105V"], output_dir=str(tmp_path))
    assert not result["success"]
    assert result["code"] == "mutation_validation_failed"


def test_variant_hydrogen_removal_preserves_other_conect_targets(tmp_path):
    from mdclaw.structure.mutation import _restore_variants

    pdb = tmp_path / "variant.pdb"
    pdb.write_text("\n".join([
        *_residue(1, "CYS", 106, 0, [("SG", 3, 0, 0), ("HG", 4, 0, 0)]),
        "CONECT    6    7    5", "CONECT    7    6", "END", "",
    ]))
    _restore_variants(pdb, {("A", " 106", " "): "CYM"})
    assert [line for line in pdb.read_text().splitlines() if line.startswith("CONECT")] == [
        "CONECT    6    5",
    ]


def test_overlapping_water_cannot_steal_a_phosphate_bond(tmp_path):
    from openmm.app import PDBFile

    source = _phosphorylate(tmp_path)
    water = _atom_line(300, "O", "HOH", "A", 106, 30, 30, 30, "O", record="HETATM")
    lines = source.read_text().splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("CONECT"))
    lines[index:index] = ["TER", water[:26] + "B" + water[27:]]
    source.write_text("\n".join(lines) + "\n")
    result = create_mutated_structure(str(source), mutations=["A:A105V"], output_dir=str(tmp_path))
    assert result["success"], result
    topology = PDBFile(result["output_path"]).topology
    assert sum(r.name == "HOH" for r in topology.residues()) == 1
    assert all("HOH" not in (a.residue.name, b.residue.name)
               for a, b in topology.bonds() if a.residue != b.residue)
