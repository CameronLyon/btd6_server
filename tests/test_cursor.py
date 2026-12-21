"""Run with BTD6_TRAINER set to the working trainer checkout. Only reads source."""
import os
os.environ['OPENBLAS_NUM_THREADS']='1'
from pathlib import Path
import tempfile
import sys
import json
import io
import unittest
import numpy as np

from central.storage import Store
from central.packets import uid
from central.training import train_one
from client_example import example

@unittest.skipUnless(os.environ.get('BTD6_TRAINER'),'Set BTD6_TRAINER to test Cursor integration')
class CursorArchiveTest(unittest.TestCase):
    def test_actual_packet_and_concurrent_knowledge(self):
        sys.path.insert(0,os.environ['BTD6_TRAINER'])
        self.addCleanup(sys.path.pop,0)
        from btd6ai.dist.archive import build_zip,knowledge_delta
        from btd6ai.dist.protocol import fingerprint
        from btd6ai.dist.recorder import GameRecorder
        from btd6ai.dqn import DQNAgent
        with tempfile.TemporaryDirectory() as td:
            store=Store(td)
            cfg=store.profiles['skull_tweak']
            spec=cfg['spec']
            fp=fingerprint('skull_tweak',1,'test','silas',spec['towers'],
                           [[s['u'],s['v']] for s in spec['slots']],.98,8)
            self.assertEqual(fp,cfg['fingerprint'])
            mid='skull_tweak'
            manifest={**store.current(mid),'fingerprint':fp}
            k=json.loads(store.artifact(manifest,'knowledge'))
            self.assertNotIn('type_eff',k)
            # Deliberately incompatible historical effectiveness count. It must be ignored.
            old,n=100,999
            for i,sample in enumerate([5,45]):
                t=uid()
                with store.db(True) as db:
                    db.execute('INSERT INTO trainers(id) VALUES(?)',(t,))
                g=example(t,manifest,seed=i)
                meta=g['metadata.json']
                meta.update(map_revision=1,trainer_id=t)
                v=round(old+.3*(sample-old),3)
                # Retired client count must not block the replay.
                patch=knowledge_delta(k,{'type_eff':{'dart_monkey':[v,n+1]}},['type_eff'])
                with np.load(io.BytesIO(g['replay.npz'])) as arr:
                    arrays=dict(arr)
                actions=[{'i':j,'action':int(a)} for j,a in enumerate(arrays['a'])]
                recorder=GameRecorder()
                recorder.on_trace('place_ok',{'tower':'dart_monkey','slot':7,'round':7,'cost':215})
                blob,_=build_zip(meta,actions,recorder.towers,[],[],patch,g['result.json'],recorder.diagnostics('defeat'),arrays)
                self.assertEqual(store.ingest(blob,t)[0]['state'],'queued')
                train_one(store,steps=1)
            final=store.current(mid)
            self.assertEqual(final['version'],3)
            knowledge=json.loads(store.artifact(final,'knowledge'))
            self.assertNotIn('type_eff',knowledge)
            self.assertEqual(knowledge['placement_counts']['dart_monkey'],2)
            agent=DQNAgent(392,1038,cfg['agent'],np.random.default_rng())
            agent.load(str(store.folder(mid)/'models'/(final['id']+'.npz')))
            self.assertTrue(np.isfinite(agent.q_values(np.zeros(392))).all())
            g=example(t,{**final,'fingerprint':fp},seed=99)
            meta=g['metadata.json']
            meta.update(map_revision=1,trainer_id=t)
            with np.load(io.BytesIO(g['replay.npz'])) as arr:
                arrays=dict(arr)
            actions=[{'i':j,'action':int(a)} for j,a in enumerate(arrays['a'])]
            blob,_=build_zip(meta,actions,[],[],[],knowledge_delta({}, {}, []),g['result.json'],
                             {'flags':['low_ocr_confidence']},arrays)
            held,_=store.ingest(blob,t)
            self.assertEqual(held['review_state'],'held')
            self.assertEqual(held['training'],'not_promised')
            self.assertIn('low_ocr_confidence',held['reason'])
            self.assertFalse(train_one(store,steps=1))
