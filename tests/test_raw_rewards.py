"""Reward-only replay regression and append-only schema migration."""
import io
import tempfile
import unittest

import numpy as np
from central.packets import decode, replay, uid
from central.storage import Store, validate_model
from central.training import train_one
from central.raw_observations import expand, widen_state, RAW_DIM, AGE_AT, clean_active
from client_example import example, pack

MID='skull_tweak'

class RawRewards(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store=Store(self.tmp.name)
        self.device=uid()
        with self.store.db(True) as db:
            db.execute('INSERT INTO trainers(id) VALUES(?)',(self.device,))

    def game(self,seed=17):
        cfg=self.store.profiles[MID]
        m=self.store.current(MID)
        return example(self.device,{**m,'fingerprint':cfg['fingerprint'],'spec':cfg['spec'],'sweep_revision':1},seed=seed)

    def test_invalid_retired_counter_does_not_block_valid_replay(self):
        g=self.game()
        g['knowledge_delta.json']={'semantics':'replace_changed_keys','keys':{
            'type_eff':{'set':{'dart_monkey':[12345,999]}},
            'slot_eff':{'set':{'dart_monkey|3':[0,0]}},
            'open_rec':{'set':{'dart_monkey|3':[0,999]}}}}
        result,_=self.store.ingest(pack(g),self.device)
        self.assertEqual(result['state'],'queued')
        self.assertTrue(train_one(self.store,steps=1))
        k=decode(self.store.artifact(self.store.current(MID),'knowledge'))
        for field in ('type_eff','slot_eff','open_rec','placement_bans'):
            self.assertNotIn(field,k)
        self.assertEqual(k['placement_counts']['dart_monkey'],1)
        self.assertEqual(self.store.current(MID)['samples'],5820)

    def test_expand_preserves_old_q_values_and_replay(self):
        cfg=self.store.profiles[MID];old=self.store.current(MID)
        root=self.store.folder(MID)
        a=validate_model(root/'models'/(old['id']+'.npz'),cfg)
        previous=replay(self.store.artifact(old,'replays'),cfg['spec'],True)
        new=expand(self.store,MID)
        nc=self.store.profiles[MID]
        self.assertEqual(nc['spec']['obs_dim'],RAW_DIM)
        self.assertNotEqual(nc['fingerprint'],cfg['fingerprint'])
        self.assertEqual(nc['spec']['slots'],cfg['spec']['slots'])
        b=validate_model(root/'models'/(new['id']+'.npz'),nc)
        after=replay(self.store.artifact(new,'replays'),nc['spec'],True)
        self.assertEqual(new['samples'],old['samples'])
        np.testing.assert_array_equal(after['s'][:,:392],previous['s'])
        self.assertTrue((after['s'][:,AGE_AT:]==-1).all())
        for k in ('a','r','m2','d','g'):
            np.testing.assert_array_equal(after[k],previous[k])
        np.testing.assert_allclose(a.net.forward(previous['s'][:7]),b.net.forward(widen_state(previous['s'][:7])),rtol=1e-5,atol=1e-5)
        self.assertEqual(Store(self.tmp.name).current(MID)['id'],new['id'])
        self.assertEqual(expand(self.store,MID)['id'],new['id'])
        # New-schema packet actually trains, not merely validates.
        result,_=self.store.ingest(pack(self.game()),self.device)
        self.assertEqual(result['state'],'queued')
        self.assertTrue(train_one(self.store,steps=1))
        self.assertEqual(self.store.current(MID)['samples'],old['samples']+32)

    def test_old_game_archived_after_schema_switch(self):
        g=self.game()
        expand(self.store,MID)
        result,_=self.store.ingest(pack(g),self.device)
        self.assertEqual(result['state'],'archived')
        self.assertFalse(train_one(self.store,steps=1))

