"""Removing two cysteine hydrogens shifts every subsequent component."""
from pathlib import Path

from mdclaw.fep.abfe import extract_ligand
from mdclaw.structure.phosphorylation import phosphorylate_residues
from mdclaw.structure.prepare_complex import prepare_complex


def test_disulfide_and_phosphorylation_compose(tmp_path):
    fragment = Path(__file__).with_name("data") / "6kuy_trp99_piece1.pdb"
    first, second = [], []
    for row in fragment.read_text().splitlines():
        if row.startswith("ATOM") and 103 <= int(row[22:26]) <= 107:
            first.append(row.replace("TRP", "SER"))
            if " CB  TRP" in row:
                first.append(row[:12] + " OG  SER" + row[20:30] + "  36.850  -8.855  54.713" + row[54:76] + " O  ")
    for row in first:
        x, y = float(row[30:38]), float(row[38:46])
        second.append(row[:21] + "B" + row[22:30] + f"{68.230-x:8.3f}{-3.870-y:8.3f}" + row[46:])
    ligand = [
        f"ATOM  {i:5d} {name:<4} {res} C{n:4d}    {x:8.3f}{y:8.3f}{0.:8.3f}"
        f"{1.:6.2f}{15.:6.2f}          {name[0]:>2}"
        for i, (res, n, name, x, y) in enumerate([("ALA", 1, "C1", 20., 0), ("ALA", 1, "O1", 21.43, 0),
                                                 ("GLY", 2, "C1", 22.1, 1.18), ("GLY", 2, "O1", 23.52, 1.1)], 1)]
    path = tmp_path / "input.pdb"
    rows = first + ["TER"] + second + ["TER"] + ligand + ["END"]
    path.write_text("".join((r[:6] + f"{i:5d}" + r[11:] if r.startswith("ATOM") else r) + "\n"
                            for i, r in enumerate(rows, 1)))
    prep = prepare_complex(str(path), output_dir=str(tmp_path / "direct"), select_chains=["A", "B", "C"],
                           ligand_components=[dict(selection="C:1-2", residue_name="LIG", smiles="COCO")])
    assert prep["success"] and prep["cys_cyx_reconciliation"]["stripped_hg_from_cyx"] == 2
    for stage in range(2):
        source = prep["merged_pdb" if stage == 0 else "output_path"]
        actual = [row for row in Path(source).read_text().splitlines() if row.startswith(("ATOM", "HETATM"))]
        start = next(i for i, row in enumerate(actual) if row[17:20] == "LIG")
        owner = prep["chain_identity_map"]["components"][-1]
        assert (owner["atom_index_start"], owner["atom_index_end_exclusive"]) == (start, start + 10)
        records = prep["ligand_chemistry"]
        for match in (records[0], owner):
            assert [a["merged_atom_index"] for a in match["source_conversion"]["heavy_atom_mapping"]] == list(
                range(start, start + 4))
        result = extract_ligand(pdb_file=source, ligand_chemistry=records, output_dir=str(tmp_path))
        assert result["success"] and result["n_atoms"] == 10, result
        if stage == 0:
            prep = phosphorylate_residues(pdb_file=source, sites_str="A:105:SEP", output_dir=str(tmp_path / "phos"))
            assert prep["success"], prep
