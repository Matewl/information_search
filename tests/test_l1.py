#!/usr/bin/env python3
"""Independent checks for trec_eval-compatible optimization and benchmark protocol."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from l1_train import TrainingSet, coordinate_ascent
from beir_benchmark import evaluate_row, PUBLIC, PRIVATE, CQA, evaluation_split, retrieve


class L1Tests(unittest.TestCase):
    def test_graded_metric_and_empty_queries(self):
        rows = [{"query_id": "q", "hits": [
            {"doc_id": 1, "id": "d1", "features": [1, 0, 0, 0, 0]},
            {"doc_id": 0, "id": "d0", "features": [1, 0, 0, 0, 0]}]},
            {"query_id": "empty", "hits": []}]
        qrels = {"q": {"d0": 1, "d1": 3, "missing": 2}, "empty": {"missing": 1}}
        train = TrainingSet(rows, qrels)
        ranked = {"query_id": "q", "hits": list(reversed(rows[0]["hits"]))}
        reference = evaluate_row(ranked, qrels["q"])["NDCG@10"] / 2
        self.assertAlmostEqual(train.ndcg([1, 0, 0, 0, 0]), reference)
        self.assertEqual(evaluate_row(rows[1], qrels["empty"])["NDCG@10"], 0)

    def test_coordinate_ascent_improves_and_is_reproducible(self):
        rows = [{"query_id": "q", "hits": [
            {"doc_id": 0, "id": "bad", "features": [2, 0, 0, 0, 0]},
            {"doc_id": 1, "id": "good", "features": [1, 1, 1, 1, 1]}]}]
        train = TrainingSet(rows, {"q": {"good": 1}})
        w, history = coordinate_ascent(train, train, seed=12, restarts=2)
        self.assertEqual((w, history), coordinate_ascent(train, train, seed=12, restarts=2))
        self.assertGreater(train.ndcg(w), train.ndcg([1, 0, 0, 0, 0]))
        self.assertAlmostEqual(sum(w), 1)
        for run in history[1:]:
            self.assertEqual(run["trace"], sorted(run["trace"]))

    def test_dev_does_not_select_worse_restart(self):
        rows = [{"query_id": "q", "hits": [
            {"doc_id": 0, "id": "bad", "features": [2, 0, 0, 0, 0]},
            {"doc_id": 1, "id": "good", "features": [1, 1, 1, 1, 1]}]}]
        train = TrainingSet(rows, {"q": {"good": 1}})
        dev = TrainingSet(rows, {"q": {"bad": 1}})
        w, _ = coordinate_ascent(train, dev, restarts=2)
        self.assertEqual(w, [1, 0, 0, 0, 0])

    def test_suite_and_self_matches(self):
        self.assertNotIn("dbpedia-entity", PUBLIC)
        self.assertNotIn("msmarco", PUBLIC)
        self.assertEqual(evaluation_split("msmarco"), "dev")
        self.assertEqual(evaluation_split("nfcorpus"), "test")
        self.assertEqual(len(CQA), 12)
        self.assertEqual(len(PRIVATE), 4)
        with self.assertRaises(ValueError):
            evaluate_row({"query_id": "q", "hits": [{"id": "q"}]}, {"q": 1})

    def test_msmarco_independent_query_and_passage_ids(self):
        from types import SimpleNamespace
        row = {"query_id": "123", "hits": [{"id": "123"}, {"id": "456"}]}
        self.assertEqual(evaluate_row(row, {"123": 1}, ignore_identical_ids=False)["MRR@10"], 1)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "docs.tsv").write_text("123\tword word\n456\tother\n")
            binary = ROOT / "build/release/l0"
            subprocess.run([str(binary), "build-text", "--input", str(root / "docs.tsv"),
                            "--output", str(root / "index")], check=True, capture_output=True)
            args = SimpleNamespace(binary=binary, candidates=1000, k1=1.2, b=.75, include_identical_ids=True)
            rows = list(retrieve(args, root / "index", {"123": "word"}, [1, 0, 0, 0, 0], warmups=1))
            self.assertEqual(rows[0]["query_id"], "123")
            self.assertEqual(rows[0]["hits"][0]["id"], "123")
            args.include_identical_ids = False
            self.assertEqual(list(retrieve(args, root / "index", {"123": "word"}, [1, 0, 0, 0, 0]))[0]["hits"], [])

    def test_cli_model_batch_and_ties(self):
        binary = ROOT / "build/release/l0"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "docs.tsv").write_text("a\tx x\nb\tx y\nc\tx y\nz\t\n")
            subprocess.run([str(binary), "build-text", "--input", str(root / "docs.tsv"),
                            "--output", str(root / "idx")], check=True, capture_output=True)
            (root / "queries.tsv").write_text("b\tx y\nempty\t\n")
            (root / "model").write_text("0 0 0 0 1\n")
            command = [str(binary), "batch-text", "--index", str(root / "idx"), "--queries",
                       str(root / "queries.tsv"), "--model", str(root / "model"), "--limit", "3"]
            rows = [json.loads(line) for line in subprocess.check_output(command, text=True).splitlines()]
            self.assertEqual([hit["id"] for hit in rows[0]["hits"]], ["c", "a"])
            self.assertEqual(rows[1]["hits"], [])
            self.assertGreater(rows[0]["cpu_ms"], 0)
            (root / "model").write_text("")
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
            (root / "model").write_text("1 2\n")
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
