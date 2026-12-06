#!/usr/bin/env python3
"""Compare fixed-candidate features to the existing L1 implementation on a full fixture."""
import json
import math
from pathlib import Path
import subprocess
import tempfile
import unittest
ROOT=Path(__file__).resolve().parent.parent


class CandidateTest(unittest.TestCase):
    def test_features_filter_and_namespaces(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            # Numeric query/passage ID overlap is valid in MS MARCO.
            (root/'docs.tsv').write_text('1\ta b a\n2\tb a\n3\ta x b\n4\ta a b\n5\tother\n6\t\n')
            subprocess.run([str(ROOT/'build/release/l0'),'build-text','--input',str(root/'docs.tsv'),
                            '--output',str(root/'index')],check=True,capture_output=True)
            (root/'weights').write_text('1 1 1 1 1\n')
            for query in ['a b','a a','missing a','b a','a']:
                reference=json.loads(subprocess.check_output([str(ROOT/'build/release/l0'),'search-text',
                    '--index',str(root/'index'),'--query',query,'--limit','6','--candidates','6',
                    '--weights','1,1,1,1,1'],text=True))
                result=subprocess.run([str(ROOT/'build/release/l1_candidates'),str(root/'index'),str(root/'weights'),'--features'],
                    input='1\t'+query+'\t0,1,2,3,4,5\n',capture_output=True,text=True,check=True)
                row=json.loads(result.stdout)
                self.assertEqual(len(row['hits']),6)
                byid={hit['id']:hit for hit in row['hits']}
                for hit in reference['hits']:
                    for a,b in zip(hit['features'],byid[hit['id']]['features']):self.assertAlmostEqual(a,b)
                    self.assertAlmostEqual(hit['score'],byid[hit['id']]['score'])
                self.assertIn('1',byid)
            restricted=subprocess.run([str(ROOT/'build/release/l1_candidates'),str(root/'index'),str(root/'weights')],
                input='1\ta b\t2,4\n',capture_output=True,text=True,check=True)
            self.assertEqual({hit['id'] for hit in json.loads(restricted.stdout)['hits']},{'3','5'})
            for candidates in ['0,0','99']:
                result=subprocess.run([str(ROOT/'build/release/l1_candidates'),str(root/'index'),str(root/'weights')],
                    input='1\ta b\t'+candidates+'\n',capture_output=True,text=True)
                self.assertNotEqual(result.returncode,0)


if __name__=='__main__':unittest.main()
