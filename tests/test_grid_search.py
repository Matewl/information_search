#!/usr/bin/env python3
"""Check exact top-10 boundary ties and BM25 parameter feature extraction."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import numpy as np
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/'scripts'))
from grid_search_l1 import FeatureSet,K1,B,WEIGHTS


class GridTest(unittest.TestCase):
    def test_top10_against_stable_full_sort(self):
        rng=np.random.default_rng(42)
        for width in [10,31,1000]:
            features=rng.integers(0,4,size=(5,13,width)).astype(float)
            gains=rng.integers(0,4,size=(13,width)).astype(float)
            valid=rng.random((13,width))>.2
            valid[0]=False
            gains[~valid]=0
            ideal=np.array([sum(v/np.log2(i+2) for i,v in enumerate(sorted(row,reverse=True)[:10])) or 1 for row in gains])
            data=FeatureSet(features,gains,valid,ideal)
            for weights in [[1,0,0,0,0],[1,1,1,1,1],[0,0,0,0,0],[1,.5,2,4,8]]:
                scores=np.einsum('fqc,f->qc',features,weights);scores[~valid]=-np.inf
                ids=np.argsort(-scores,axis=1,kind='stable')[:,:10]
                top=np.take_along_axis(gains,ids,axis=1)
                ndcg=float(((top/(np.log2(np.arange(10)+2))).sum(axis=1)/ideal).mean())
                mrr=float(np.mean([next((1/(i+1) for i,v in enumerate(row) if v>0),0) for row in top]))
                result=data.metrics(weights)
                self.assertAlmostEqual(result['NDCG@10'],ndcg)
                self.assertAlmostEqual(result['MRR@10'],mrr)

    def test_bm25_parameter_feature_parity(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'docs').write_text('1\ta b a b\n2\ta a x x x x x b\n3\tb\n')
            subprocess.run([str(ROOT/'build/release/l0'),'build-text','--input',str(root/'docs'),'--output',str(root/'index')],check=True,capture_output=True)
            (root/'weights').write_text('1 0 0 0 0\n')
            for k1,b in [(.6,.25),(1.2,.75),(1.8,.5)]:
                reference=json.loads(subprocess.check_output([str(ROOT/'build/release/l0'),'search-text','--index',str(root/'index'),
                    '--query','a b','--limit','3','--k1',str(k1),'--b',str(b)],text=True))
                result=subprocess.run([str(ROOT/'build/release/l1_grid_candidates'),str(root/'index'),str(root/'weights'),
                    '--features','--k1',str(k1),'--b',str(b)],input='1\ta b\t0,1,2\n',text=True,capture_output=True,check=True)
                actual={h['id']:h for h in json.loads(result.stdout)['hits']}
                for hit in reference['hits']:
                    for a,c in zip(hit['features'],actual[hit['id']]['features']):self.assertAlmostEqual(a,c)
        self.assertEqual(len(K1)*len(B)*len(WEIGHTS),11664)
        self.assertEqual(len(set(WEIGHTS)),len(WEIGHTS))


if __name__=='__main__':unittest.main()
