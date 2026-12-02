"""Data routing: converters, local tools, and a matrix of tool-to-tool references.

Offline and fast. The matrix reads every tool's declared `returns` and `params` from
the default catalog and, wherever the conventions in docs/flow-conventions.md say one
tool's output should feed another's argument, builds a two-step spec, validates it and
runs it through the real engine with fake handlers (local tools keep their real ones).
It asserts the argument the consumer receives has the right type. A new tool that
follows the conventions is picked up with no change here.
"""

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow import skillgen
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog, Ctx, Result, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import local

SEQS = ["MQIFVKTLTGKTITLEVEP", "MKIFVKTEDGKVIELEVNP", "MTIFVKTEDGEIIELEVKP"]

CIF = """data_model
#
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_alt_id
_atom_site.label_comp_id
_atom_site.label_seq_id
_atom_site.auth_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.label_asym_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
_atom_site.label_entity_id
_atom_site.auth_asym_id
_atom_site.auth_comp_id
_atom_site.B_iso_or_equiv
_atom_site.pdbx_PDB_model_num
ATOM 1 N N . MET 1 1 ? X 8.772357 -0.29551202 -11.376183 1.000 1 A MET 0.95 1
ATOM 2 C CA . MET 1 1 ? X 7.63247 -1.1172711 -11.691564 1.000 1 A MET 0.95 1
ATOM 3 C CA A GLN 2 12 ? X 6.0 -1.0 -10.0 1.000 1 A GLN 0.50 1
ATOM 4 C CA B GLN 2 12 ? X 6.1 -1.1 -10.1 1.000 1 A GLN 0.50 1
ATOM 5 N N . ILE 1 5 ? Y -3.5 2.25 1.0 1.000 2 B ILE 0.80 1
HETATM 6 O O . HOH . 101 ? Z 1.0 1.0 1.0 1.000 3 C HOH 20.0 1
HETATM 7 C "C1'" . LIG . 102 ? W 2.0 2.0 2.0 1.000 4 D LIG 10.0 1
ATOM 8 N N . MET 1 1 ? X 99.0 99.0 99.0 1.000 1 A MET 0.95 2
#
"""


def fake_boltz_data(ctx: Ctx):
    return {"ptm": 0.9, "iptm": 0.0, "plddt": 0.93, "confidence": 0.7, "n_structures": 1}


def value_for(key: str, ctx: Ctx, files: dict):
    """A realistic value for a declared return field, by convention name."""
    if key == "sequences" or key == "unique_sequences":
        return list(SEQS)
    if key in ("scores", "values"):
        return [0.59, 0.58, 0.57]
    if key == "structure_file":
        files["model_0.cif"] = CIF
        return ctx.rel("model_0.cif")
    if key == "structure_format":
        return "mmcif"
    if key == "a3m":
        return ">query\nMQIFVKTLTGK\n>hit1\nMQIFVKTLTGR\n"
    if key == "a3m_file":
        return ctx.rel("msa.a3m")
    if key in ("ptm", "iptm", "plddt", "confidence"):
        return 0.9
    if key in ("count", "n_structures", "depth"):
        return 3
    if key == "ids":
        return ["a", "b", "c"]
    if key == "items":
        return [{"sequence": s, "score": 0.5 + i / 10} for i, s in enumerate(SEQS)]
    if key == "indices":
        return [0, 1]
    if key == "fasta":
        return ">a\nMKV\n"
    return "x"


class Recorder:
    """Wraps non-local handlers: records the arguments, checks structure arguments resolve, returns canned data."""

    def __init__(self):
        self.args: dict[str, dict] = {}

    def spy(self, tool: cat.Tool) -> cat.Tool:
        """A local tool keeps its real handler; only the arguments it receives are recorded."""
        def handler(args, ctx, tool=tool):
            self.args[tool.name] = args
            return tool.handler(args, ctx)

        return replace(tool, handler=handler, status="ok")

    def wrap(self, tool: cat.Tool) -> cat.Tool:
        def handler(args, ctx, tool=tool):
            self.args[tool.name] = args
            for p in tool.params:
                if p.type == "structure" and p.name in args:
                    text = cat.load_structure_pdb(args[p.name], ctx)
                    assert "\nATOM" in text or text.startswith("ATOM"), "structure did not resolve to PDB"
            files: dict[str, str] = {}
            data = {k: value_for(k, ctx, files) for k in tool.returns}
            return Result(data, files)

        return replace(tool, handler=handler, status="ok", gate=None, requires_approval=False)  # fake handlers spend nothing


# Scientific post-processing tools that refuse synthetic data by design (too-short sequences, a chain that is not in the
# structure, a PAE that does not match it). The matrix checks wiring and validation with a fake handler; their real
# behaviour is covered in tests/test_flow_local_{aggregation,ipsae,geometry}.py.
FAKED_LOCAL = {"local.aggregation", "local.ipsae", "local.self_consistency", "local.calibrate"}


def fake_catalog() -> tuple[Catalog, Recorder]:
    rec = Recorder()
    tools = []
    for t in default_catalog().tools.values():
        if not t.runnable and t.handler is None:
            continue
        if t.name.startswith("local.") and t.name not in FAKED_LOCAL:
            tools.append(rec.spy(t))
        else:
            tools.append(rec.wrap(t))
    return Catalog(tools, routes=cat.ROUTES, known_dead=cat.KNOWN_DEAD), rec


def sample_args(tool: cat.Tool) -> dict:
    """Valid literal arguments for a tool (required ones only)."""
    table = {
        "local.select_top": {"items": [{"sequence": s, "score": 0.5 + i / 10} for i, s in enumerate(SEQS)], "key": "score", "n": 2},
        "local.filter": {"items": [{"sequence": s, "score": 0.5 + i / 10} for i, s in enumerate(SEQS)], "key": "score", "threshold": 0.4},
        "local.zip_fields": {"fields": {"sequence": SEQS, "score": [0.1, 0.2, 0.3]}},
        "local.to_fasta": {"sequences": SEQS},
        "local.diversity": {"sequences": SEQS},
        "local.parse_fasta": {"text": ">a\nMKVL\n>b\nMKVA\n"},
        "local.qc": {"sequence": "MKVLA", "must_pass": False},
    }
    if tool.name in table:
        return dict(table[tool.name])
    by_type = {"string": SEQS[0], "fasta": ">a\nMKV\n", "structure": "pdb:7DJN", "integer": 1, "number": 1.0,
               "boolean": False, "json": {"A": SEQS[0]}, "list": ["A1"]}
    return {p.name: by_type[p.type] for p in tool.params if p.required}


# (a field, b param) -> how to wire it and what B must receive
def routes(a: cat.Tool, b: cat.Tool):
    """Yield (label, b_args_override, map_over, check) for every convention that links a's returns to b's params."""
    for field in a.returns:
        for p in b.params:
            if field == "sequences" and p.name == "sequences" and p.type == "list":
                yield ("sequences->sequences", {p.name: "${steps.a.sequences}"}, None,
                       lambda got: isinstance(got, list) and all(isinstance(s, str) for s in got))
            if field == "sequences" and p.name == "sequence" and p.type in ("string", "fasta"):
                yield ("sequences->sequence (map)", {p.name: "${item}"}, "${steps.a.sequences}",
                       lambda got: isinstance(got, str))
            if field == "sequences" and p.name == "chains" and p.type == "json":
                yield ("sequences->chains (map)", {p.name: {"A": "${item}"}}, "${steps.a.sequences}",
                       lambda got: isinstance(got, dict) and all(isinstance(v, str) for v in got.values()))
            if field == "structure_file" and p.type == "structure":
                # Many provider fixtures are CA-only; Ramachandran needs N/CA/C on consecutive residues.
                if b.name == "local.ramachandran":
                    continue
                yield ("structure_file->structure", {p.name: "${steps.a.structure_file}"}, None,
                       lambda got: isinstance(got, str) and got.startswith("steps/"))
            if field == "a3m" and p.name == "msas":
                yield ("a3m->msas", {p.name: {"A": "${steps.a.a3m}"}}, None,
                       lambda got: isinstance(got, dict) and got["A"].startswith(">"))
            if field in ("scores", "values") and b.name in ("local.select_top", "local.filter") and p.name == "items":
                yield ("scores->items", {p.name: f"${{steps.a.{field}}}"}, None,
                       lambda got: isinstance(got, list) and all(isinstance(v, float) for v in got))
            if field == "items" and b.name in ("local.select_top", "local.filter") and p.name == "items":
                yield ("items->items", {p.name: "${steps.a.items}", "key": "score"}, None,
                       lambda got: isinstance(got, list) and all(isinstance(v, dict) for v in got))
            if field == "ids" and p.name == "ids":
                over = {p.name: "${steps.a.ids}"}
                if "sequences" in a.returns and b.param("sequences"):
                    over["sequences"] = "${steps.a.sequences}"  # ids must line up with the sequences
                yield ("ids->ids", over, None, lambda got: isinstance(got, list))
            if field == "fasta" and p.type == "fasta":
                yield ("fasta->fasta", {p.name: "${steps.a.fasta}"}, None, lambda got: isinstance(got, str) and got.startswith(">"))


class CifToPdbTest(unittest.TestCase):
    def test_converts_first_model_without_waters(self):
        pdb = cat.structure_as_pdb(CIF)
        lines = [l for l in pdb.splitlines() if l.startswith(("ATOM", "HETATM"))]
        self.assertEqual(len(lines), 5)  # 2 + first altloc only + chain B + ligand; no water, no model 2
        self.assertTrue(all(l[21] in "AB" or l.startswith("HETATM") for l in lines))
        first = lines[0]
        self.assertEqual((first[12:16], first[17:20], first[21], int(first[22:26])), (" N  ", "MET", "A", 1))
        self.assertEqual(float(first[30:38]), 8.772)
        self.assertEqual(float(first[60:66]), 0.95)
        self.assertEqual(first[76:78].strip(), "N")
        self.assertEqual(int(lines[2][22:26]), 12)  # auth_seq_id, not label_seq_id 2
        self.assertEqual(lines[3][21], "B")  # chain from auth_asym_id (B), not label_asym_id (Y)
        self.assertNotIn("99.000", pdb)
        self.assertIn("TER", pdb)
        self.assertNotIn("HOH", pdb)
        self.assertIn("C1'", pdb)  # quoted atom name survives

    def test_pdb_passes_through_and_slice_works_on_converted(self):
        text = (cat.REPO / "data/structures/7DJN.pdb").read_text()
        self.assertEqual(cat.structure_as_pdb(text), text)
        sliced = cat.slice_pdb(cat.structure_as_pdb(CIF), "A", "1-5")
        self.assertEqual(sum(l.startswith("ATOM") for l in sliced.splitlines()), 2)

    def test_load_structure_accepts_cif_and_bare_run_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "steps" / "fold").mkdir(parents=True)
            (run / "steps" / "fold" / "model_0.cif").write_text(CIF)
            ctx = Ctx(run, run, cat.REPO, "k")
            self.assertTrue(cat.is_mmcif(cat.load_structure(CIF, ctx)))
            self.assertTrue(cat.is_mmcif(cat.load_structure("steps/fold/model_0.cif", ctx)))
            self.assertTrue(cat.is_mmcif(cat.load_structure("file:steps/fold/model_0.cif", ctx)))
            self.assertTrue(cat.load_structure_pdb("steps/fold/model_0.cif", ctx).startswith("ATOM"))
            for bad in ("steps/../../etc/passwd", "/etc/passwd", "steps/missing.cif"):
                with self.assertRaises(StepError, msg=bad):
                    cat.load_structure(bad, ctx)

    def test_bad_cif(self):
        with self.assertRaises(StepError):
            cat.structure_as_pdb("data_x\n_cell.length_a 1\n")


class LocalToolsTest(unittest.TestCase):
    ctx = Ctx(Path("/tmp/x"), Path("/tmp/x/steps/t"), cat.REPO, "k")

    def test_zip_select_filter(self):
        zipped = local._zip_fields({"fields": {"sequence": ["AAA", "CCD", "EEF"], "score": [0.9, 0.5, 0.7]}}, self.ctx).data
        self.assertEqual(zipped["count"], 3)
        top = local._select_top({"items": zipped["items"], "key": "score", "n": 2, "order": "asc"}, self.ctx).data
        self.assertEqual(top["indices"], [1, 2])
        self.assertEqual(top["sequences"], ["CCD", "EEF"])
        self.assertEqual(top["values"], [0.5, 0.7])
        best = local._select_top({"items": [3, 9, 1], "n": 1}, self.ctx).data
        self.assertEqual((best["items"], best["indices"]), ([9], [1]))
        kept = local._filter({"items": zipped["items"] + [{"_error": "boom"}], "key": "score", "op": ">", "threshold": 0.6}, self.ctx).data
        self.assertEqual((kept["indices"], kept["dropped"]), ([0, 2], 2))
        with self.assertRaises(StepError):
            local._zip_fields({"fields": {"a": [1], "b": [1, 2]}}, self.ctx)
        with self.assertRaises(StepError):
            local._select_top({"items": [{"a": 1}], "n": 1}, self.ctx)  # no key
        with self.assertRaises(StepError):
            local._select_top({"items": [{"a": 1}], "key": "z", "n": 1}, self.ctx)  # nothing numeric

    def test_to_fasta_and_diversity(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Ctx(Path(tmp), Path(tmp) / "steps" / "f", cat.REPO, "k")
            res = local._to_fasta({"sequences": ["mkv", "ACD"], "ids": ["a b", "c"]}, ctx)
            self.assertEqual(res.files["sequences.fasta"], ">a_b\nMKV\n>c\nACD\n")
            self.assertEqual(res.data["fasta_file"], "steps/f/sequences.fasta")
            with self.assertRaises(StepError):
                local._to_fasta({"sequences": ["MK V"]}, ctx)
        same = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
        near = same[:-5] + "AAAAA"
        other = "GSHMASMTGGQQMGRGSEFELRRQACGRTRAPPPPPLRSGC"
        d = local._diversity({"sequences": [same, near, other]}, self.ctx).data
        self.assertFalse(d["ok"])
        self.assertEqual(len(d["redundant_pairs"]), 1)
        self.assertEqual(d["unique_indices"], [0, 2])
        self.assertTrue(local._diversity({"sequences": [same, other]}, self.ctx).data["ok"])


class ResolutionCornerCases(unittest.TestCase):
    def test_nested_and_list_of_lists(self):
        scope = {
            "steps": {"m": {"items": [{"seqs": ["A", "B"], "ptm": 0.5}, {"_error": "x"}, {"seqs": ["C"], "ptm": 0.7}], "count": 3}},
            "item": {"sequence": "MKV", "meta": {"n": 3}},
            "index": 2,
        }
        self.assertEqual(specmod.resolve("${steps.m.items.*.seqs}", scope), [["A", "B"], ["C"]])  # failed item skipped
        self.assertEqual(specmod.resolve("${steps.m.items.*.seqs.0}", scope), ["A", "C"])
        self.assertEqual(specmod.resolve({"chains": {"A": "${item.sequence}", "B": ["${item.meta.n}", "x${index}"]}}, scope),
                         {"chains": {"A": "MKV", "B": [3, "x2"]}})
        self.assertEqual(specmod.resolve("n=${item.meta.n} ${steps.m.items.*.ptm}", scope), "n=3 [0.5, 0.7]")


def run_spec(catalog: Catalog, spec: dict, inputs: dict | None = None):
    with tempfile.TemporaryDirectory() as tmp:
        store = RunStore(tmp, catalog, 5.0)
        run_id, _ = store.create(spec, inputs or {})
        state = Executor(store).execute(run_id)
        steps = {sid: _out(store, run_id, sid) for sid in state["steps"]}
        outputs = json.loads((store.path(run_id) / "outputs.json").read_text()) if state["status"] == "succeeded" else None
        return state, steps, outputs


def _out(store, run_id, sid):
    try:
        return store.step_output(run_id, sid)
    except KeyError:
        return None


class RoutingMatrixTest(unittest.TestCase):
    def test_every_conventional_pair_validates_and_runs(self):
        catalog, rec = fake_catalog()
        tools = [t for t in catalog.tools.values() if t.runnable]
        tried, failures = [], []
        for a in tools:
            for b in tools:
                if a is b:
                    continue
                for label, b_over, map_over, check in routes(a, b):
                    name = f"{a.name} -> {b.name} [{label}]"
                    b_args = {**sample_args(b), **b_over}
                    b_step = {"id": "b", "tool": b.name, "args": b_args}
                    if map_over:
                        b_step["map_over"] = map_over
                        b_step["est_items"] = 3
                    spec = {"spec_version": "0.1", "name": "route", "budget": {"usd_max": 5},
                            "steps": [{"id": "a", "tool": a.name, "args": sample_args(a)}, b_step]}
                    report = specmod.validate(spec, catalog)
                    if not report["ok"]:
                        failures.append((name, "validate", report["errors"]))
                        continue
                    rec.args.clear()
                    state, steps, _ = run_spec(catalog, spec)
                    if state["status"] != "succeeded":
                        failures.append((name, "run", state["error"]))
                        continue
                    param = next(iter(b_over))
                    got = rec.args.get(b.name, {}).get(param)
                    if got is None or not check(got):
                        failures.append((name, "type", repr(got)[:120]))
                        continue
                    tried.append(name)
        if __import__("os").environ.get("ROUTING_VERBOSE"):
            print("\n".join(tried))
        self.assertFalse(failures, "\n".join(map(str, failures)))
        self.assertGreater(len(tried), 25, tried)
        # the headline routes of the brief must all be in the matrix
        wanted = [
            "nvidia.proteinmpnn -> nvidia.boltz2 [sequences->chains (map)]",
            "nvidia.boltz2 -> nvidia.proteinmpnn [structure_file->structure]",
            "nvidia.msa_search -> nvidia.boltz2 [a3m->msas]",
            "local.parse_fasta -> local.qc [sequences->sequence (map)]",
            "nvidia.proteinmpnn -> local.select_top [scores->items]",
            "local.zip_fields -> local.select_top [items->items]",
            "local.select_top -> nvidia.boltz2 [sequences->chains (map)]",
            "local.filter -> local.select_top [items->items]",
        ]
        for w in wanted:
            self.assertIn(w, tried)


class ChainsOfflineTest(unittest.TestCase):
    """The skill examples that chain several tools run end to end with fake NVIDIA handlers."""

    def test_new_examples_run_offline(self):
        catalog, rec = fake_catalog()
        for ex in skillgen.EXAMPLES:
            report = specmod.validate(ex["spec"], catalog, ex["inputs"])
            self.assertTrue(report["ok"], (ex["title"], report["errors"]))
            state, steps, outputs = run_spec(catalog, ex["spec"], ex["inputs"])
            self.assertEqual(state["status"], "succeeded", (ex["title"], state["error"]))
            self.assertTrue(outputs)
            self.assertFalse(any(isinstance(v, dict) and "_error" in v for v in outputs.values()), outputs)

    def test_rank_then_fold_picks_the_best_two(self):
        catalog, rec = fake_catalog()
        ex = next(e for e in skillgen.EXAMPLES if e["spec"]["name"] == "design-rank-refold")
        state, steps, outputs = run_spec(catalog, ex["spec"])
        self.assertEqual(state["status"], "succeeded", state["error"])
        # fake scores are [0.59, 0.58, 0.57] for 3 fake sequences; ascending, top 2 = indices 2 and 1
        self.assertEqual(steps["top"]["indices"], [2, 1])
        self.assertEqual(steps["top"]["sequences"], [SEQS[2], SEQS[1]])
        self.assertEqual(steps["fold"]["count"], 2)
        self.assertEqual(outputs["structures"], ["steps/fold/0/model_0.cif", "steps/fold/1/model_0.cif"])

    def test_fold_then_redesign_converts_cif(self):
        catalog, rec = fake_catalog()
        ex = next(e for e in skillgen.EXAMPLES if e["spec"]["name"] == "fold-redesign-refold")
        state, steps, _ = run_spec(catalog, ex["spec"], ex["inputs"])
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(rec.args["nvidia.proteinmpnn"]["structure"], "steps/fold/model_0.cif")


class ConventionsTest(unittest.TestCase):
    def test_declared_returns_follow_conventions(self):
        for t in default_catalog().tools.values():
            r = t.returns
            if "structure_file" in r:
                self.assertIn("structure_format", r, t.name)
            for old in ("cif_file", "pdb_file"):  # step-relative names: only as a deprecated alias next to structure_file
                if old in r:
                    self.assertIn("structure_file", r, f"{t.name}: use structure_file, not {old}")
            if "scores" in r:
                self.assertIn("sequences", r, f"{t.name}: scores must align with sequences")

    def test_new_tools_are_in_the_skill(self):
        text = skillgen.render(default_catalog())
        for name in ("local.select_top", "local.zip_fields", "local.filter", "local.to_fasta", "local.diversity"):
            self.assertIn(f"`{name}`", text)
        for ex in skillgen.EXAMPLES:
            self.assertNotIn("cif_file", json.dumps(ex["spec"]))

    def test_skill_states_budget_cap_reference_form_and_boltz_advice(self):
        text = skillgen.render(default_catalog(), max_run_usd=7)
        self.assertIn("per-run ceiling of $7", text)
        self.assertIn("`${steps.fold.iptm}` works", text)
        self.assertIn("bare `${steps.fold}` is rejected", text)
        boltz = default_catalog().get("nvidia.boltz2").note
        for s in ("diffusion_samples 5", "recycling_steps 10", "cropped target", "where it bound"):
            self.assertIn(s, boltz)
        names = {p.name for p in default_catalog().get("nvidia.boltz2").params}
        self.assertTrue({"diffusion_samples", "recycling_steps"} <= names)


if __name__ == "__main__":
    unittest.main()
