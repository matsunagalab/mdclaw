"""Energy terms of one ZAFF site: MDClaw's OpenMM templates against tleap.

Helper of ``test_zaff.py``.  Both builds are ff14SB in vacuum at the same
coordinates, evaluated in OpenMM.
The tleap build reads a copy of ZAFF whose atom types are renamed, because the
published names overwrite Amber's own; see ``mdclaw/amber/zaff.py``.  A site
passes when bond, angle and torsion terms agree to 0.01 kcal/mol and nonbonded
to 0.01 %.
"""

import re
import subprocess
from pathlib import Path

from openmm import Context, VerletIntegrator, unit
from openmm.app import AmberInpcrdFile, AmberPrmtopFile, ForceField, NoCutoff, PDBFile

from mdclaw.amber import zaff


def renamed_zaff(paths, work):
    """ZAFF with every type renamed z0..zS; site 8's free oxygen gets a copy of O2."""
    prep = paths["ZAFF.prep"].read_text(errors="ignore")
    frcmod = paths["ZAFF.frcmod"].read_text(errors="ignore").splitlines()
    types = [name for name, _ in zaff.read_frcmod(paths["ZAFF.frcmod"])["MASS"]]
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVW"
    new = {name: "z" + alphabet[k] for k, name in enumerate(types)}
    out, residue = [], ""
    for line in prep.splitlines():
        if line.split()[1:] == ["INT", "1"]:
            residue = line.split()[0]
        match = re.match(r"( +\d+ +\S+ +)(\S+)( +\S +-?\d+ .*)", line)
        if match and match[2] in new and match[2] != "DU":
            # AP1's OD1 is an ordinary carboxylate oxygen.
            kind = "zZ" if (residue, match[2]) == ("AP1", "O2") else new[match[2]]
            line = f"{match[1]}{kind:<{len(match[2])}}{match[3]}"
        out.append(line)
    (work / "z.prep").write_text("\n".join(out) + "\n")
    out, width = [], 1
    for line in frcmod:
        key = line.strip()[:4]
        if len(line.split()) == 1 and key in ("MASS", "BOND", "ANGL", "DIHE", "IMPR", "NONB"):
            width = {"BOND": 2, "ANGL": 3, "DIHE": 4, "IMPR": 4}.get(key, 1)
            out.append(line)
            continue
        fields = [part.strip() for part in line[: 3 * width - 1].split("-")] if width > 1 else (
            line.split()[:1])
        if not set(fields) & set(new):
            out.append(line)
            continue
        rest = line[3 * width - 1:] if width > 1 else " " + line.split(None, 1)[1]
        if width == 1 and fields == ["O2"]:
            out.append("zZ  16.000" if len(rest.split()) == 1 else "zZ  1.6612  0.2100")
        copies = [new]
        if {"O2", "D1"} <= set(fields):
            copies.append({**new, "O2": "zZ"})
        for names in copies:
            out.append("-".join(f"{names.get(name, name):<2}" for name in fields) + rest)
    text = "\n".join(out)
    # The free oxygen's own C-O bond and CT-C-O angle, as ff14SB has them.
    text = text.replace("\nANGL", "\nC -zZ  656.0    1.250\n\nANGL", 1) if "\n\nANGL" not in text \
        else text.replace("\n\nANGL", "\nC -zZ  656.0    1.250\n\nANGL", 1)
    text = text.replace("\n\nDIHE", "\nCT-C -zZ    70.0      117.00\n\nDIHE", 1)
    (work / "z.frcmod").write_text(text + "\n")
    elements = {"S": "S", "N": "N", "E": "N", "O": "O", "D": "O", "Z": "Zn"}
    lines = [f'{{ "{code}" "{elements[name[0]]}" "sp3" }}' for name, code in new.items()]
    return " ".join(lines + ['{ "zZ" "O" "sp3" }'])


def energies(system, positions):
    groups = {}
    for index, force in enumerate(system.getForces()):
        force.setForceGroup(index)
        groups[type(force).__name__] = index
    context = Context(system, VerletIntegrator(0.001))
    context.setPositions(positions)
    out = {name: context.getState(getEnergy=True, groups={index}).getPotentialEnergy()
           .value_in_unit(unit.kilocalorie_per_mole) for name, index in groups.items()}
    return {name: value for name, value in out.items() if name != "CMMotionRemover"}


def compare(zaff_dir, pdb_file, work):
    """``(passed, report lines)`` for one capped site."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    paths = zaff.locate_files(zaff_dir)

    body = [line for line in Path(pdb_file).read_text().splitlines()
            if line.startswith(("ATOM", "HETATM", "TER"))]
    source = work / "in.pdb"
    source.write_text("\n".join(body) + "\nEND\n")
    plan = zaff.match_sites(source)

    # MDClaw's route.
    # OpenMM's reader has no bonds for CYM; MDClaw's own loader reads it as CYS too.
    (work / "openmm.pdb").write_text(source.read_text().replace(" CYM ", " CYS "))
    pdb = PDBFile(str(work / "openmm.pdb"))
    templates = zaff.bond_sites(pdb.topology, pdb.positions, plan)
    field = ForceField("amber/protein.ff14SB.xml", "amber/tip3p_standard.xml")
    zaff.load_templates(field, zaff.forcefield_xml(
        paths, sorted({site["site_id"] for site in plan["sites"]})))
    system = field.createSystem(pdb.topology, nonbondedMethod=NoCutoff, constraints=None,
                                rigidWater=False, residueTemplates=templates)
    report = zaff.verify_system(system, pdb.topology, templates, plan, paths)
    mine = energies(system, pdb.positions)

    # tleap's route: the same residues, renamed to the ZAFF ones and renumbered.
    rename = {site["zinc_position"]: site["zinc_template"] for site in plan["sites"]}
    rename.update({ligand["position"]: ligand["template"]
                   for site in plan["sites"] for ligand in site["ligands"]})
    blocks, key = [], None
    for line in body:
        if line.startswith("TER"):
            blocks.append(["TER"])
            key = None
            continue
        if line[17:27] != key:
            key = line[17:27]
            blocks.append([])
        blocks[-1].append(line)
    number, lines, index = 0, [], {}
    for block in blocks:
        if block == ["TER"]:
            lines.append("TER")
            continue
        number += 1
        where = [tuple(float(line[k:k + 8]) for k in (30, 38, 46)) for line in block]
        name = next((rename[xyz] for xyz in where if xyz in rename), block[0][17:20])
        index.update({xyz: number for xyz in where if xyz in rename})
        start = name not in ("ACE", "NME") and {"H2", "H3"} <= {
            line[12:16].strip() for line in block}
        for line in block:
            atom = {"HO": "H1"}.get(line[12:16].strip()) if name == "OH1" else None
            if line[12:16].strip() == "H":
                # tleap's names: H1 on a chain start, HN in ZAFF's cysteines.
                atom = "H1" if start else "HN" if name[:2] == "CY" and name[2:].isdigit() else None
            line = line[:12] + (f" {atom:<3s}" if atom else line[12:16]) + line[16:]
            lines.append(line[:17] + f"{name:>3s} " + line[21] + f"{number:4d} " + line[27:])
    (work / "leap.pdb").write_text("\n".join(lines) + "\nEND\n")
    script = ["source leaprc.protein.ff14SB", "source leaprc.water.tip3p",
              f"addAtomTypes {{ {renamed_zaff(paths, work)} }}",
              "loadamberprep z.prep", "loadamberparams z.frcmod", "mol = loadpdb leap.pdb"]
    donors = {name: atom for name, atom in zaff._donor_types_by_name(paths).items()}
    for site in plan["sites"]:
        for ligand in site["ligands"]:
            script.append(f"bond mol.{index[site['zinc_position']]}.ZN "
                          f"mol.{index[ligand['position']]}.{donors[ligand['template']]}")
    script += [f"bond mol.{one.residue.index + 1}.SG mol.{two.residue.index + 1}.SG"
               for one, two in pdb.topology.bonds() if one.name == two.name == "SG"]
    script += ["set default PBRadii mbondi", "saveamberparm mol z.prmtop z.inpcrd", "quit"]
    (work / "leap.in").write_text("\n".join(script) + "\n")
    leap = subprocess.run(["tleap", "-f", "leap.in"], cwd=work, capture_output=True, text=True)
    if not (work / "z.inpcrd").is_file() or not (work / "z.inpcrd").stat().st_size:
        raise RuntimeError("tleap failed:\n" + "\n".join(
            [line for line in leap.stdout.splitlines() if "rror" in line or "Could" in line][:20]))
    prmtop = AmberPrmtopFile(str(work / "z.prmtop"))
    reference = energies(
        prmtop.createSystem(nonbondedMethod=NoCutoff, constraints=None, rigidWater=False),
        AmberInpcrdFile(str(work / "z.inpcrd")).positions)

    mapped = [(site["zinc"], site["site_id"], site["reference_rmsd_angstrom"])
              for site in plan["sites"]]
    counts = (pdb.topology.getNumAtoms(), prmtop.topology.getNumAtoms())
    lines = [f"sites {mapped} system check {report['status']} atoms {counts}"]
    passed = counts[0] == counts[1]
    for name, value in reference.items():
        gap = mine[name] - value
        limit = max(abs(value) * 1e-4, 0.01) if name == "NonbondedForce" else 0.01
        passed &= abs(gap) <= limit
        lines.append(f"  {name:22s} mdclaw {mine[name]:16.4f}  tleap {value:16.4f}  diff "
                     f"{gap:10.5f}{'' if abs(gap) <= limit else '   <-- above tolerance'}")
    return passed, lines
