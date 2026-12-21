import io
import base64
import tempfile
import unittest
from pathlib import Path
import numpy as np
from aiohttp.test_utils import TestClient, TestServer
from central.storage import Store,validate_model,write
from central import api, calibration, sweeps
from central.packets import sha,uid
from client_example import example,pack

BASE='/api/v1'
ADMIN={'Authorization':'Bearer test-admin'}
MID='skull_tweak'

class CalibrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=Store(self.root)
        self.client=TestClient(TestServer(api.build(self.store,'test-admin',worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.device=uid()
        self.h={'Authorization':'Bearer '+self.store.provision('calibrator')}
        data=dict(device_id=self.device,trainer_name='calibrator',protocol_version=1)
        await self.post(BASE+'/trainers/register',data)
        self.h['X-Session-ID']=(await self.post(BASE+'/trainers/connect',data))['session_id']
        self.cfg=self.store.profiles[MID]
        self.seed=self.store.current(MID)
        self.rev,self.geo=sweeps.active(self.store,MID)
        self.jpg=(self.store.folder(MID)/'geometry/reference.jpg').read_bytes()

    async def post(self,path,body,headers=None,code=200):
        r=await self.client.post(path,json=body,headers=headers or self.h)
        self.assertEqual(r.status,code,await r.text())
        return await r.json()

    async def get(self,path,headers=None,code=200,**kwargs):
        r=await self.client.get(path,headers=headers or self.h,**kwargs)
        self.assertEqual(r.status,code,await r.text() if code!=200 else '')
        return r

    def fixture(self,mid):
        scan=self.geo['scan'];w=len(scan['land_grid'][0]);h=len(scan['land_grid'])
        # Synthetic track fixture: two clean, disconnected line segments.
        track=[['0']*w for _ in range(h)]
        for x in range(15,75):track[28][x]='1'
        for y in range(32,65):track[y][85]='1'
        return dict(map_id=mid,base_fingerprint=self.cfg['fingerprint'] if mid==MID else None,
          base_sweep_revision=self.rev if mid==MID else 0,
          reference_screen=self.geo['canonical']['frame'],field=self.geo['field'],reference_sha256=sha(self.jpg),
          reference_jpeg=base64.b64encode(self.jpg).decode() if mid!=MID else '',
          step_x=scan['step_x'],step_y=scan['step_y'],land_grid=scan['land_grid'],water_grid=scan['water_grid'],
          large_grid=scan['land_grid'],track_grid=[''.join(r) for r in track],frames=35,bloon_color='purple',
          prepared=True,water_scanned=True,land_scanned=True,large_scanned=True,track_complete=True,
          alignment_verified=True,round_end='victory')

    async def request(self,mid):
        o=dict(map_id=mid,id=self.device,prepared=True,reason='Operator challenge ready')
        j=await self.post('/admin/calibration_request',o,ADMIN)
        beat=await self.post(BASE+'/trainers/heartbeat',dict(game_id=None,state='connected'))
        self.assertEqual(beat['calibration_assignments'][0]['id'],j['id'])
        self.assertEqual(j['slot_count'],64)
        await self.post(BASE+'/calibrations/'+j['id']+'/claim',dict(prepared=True))
        return j['id']

    async def submit(self,j,body):
        return await self.post(BASE+'/calibrations/'+j+'/submit',body)

    async def test_expand_preserve_replay_and_restart(self):
        j=await self.request(MID)
        body=self.fixture(MID)
        invalid=dict(body,track_grid=['0'*len(body['track_grid'][0])]*len(body['track_grid']))
        await self.post(BASE+'/calibrations/'+j+'/submit',invalid,code=422)
        self.assertEqual((await self.submit(j,body))['status'],'submitted')
        self.assertEqual((await self.submit(j,body))['status'],'submitted')
        before=await (await self.get('/admin/calibrations/'+j,ADMIN)).json()
        self.assertEqual(before['geometry']['scan']['canonical_slots'][:32],self.cfg['spec']['slots'])
        proposal=await self.post('/admin/calibration_regenerate',dict(id=j,weights={'proximity':10,'coverage':10,'dispersion':70,'clearance':10}),ADMIN)
        self.assertEqual(len(proposal['geometry']['scan']['canonical_slots']),64)
        self.assertEqual(self.store.current(MID),self.seed)
        done=await self.post('/admin/calibration_approve',dict(id=j,reason='Verified track'),ADMIN)
        self.assertEqual(done['status'],'published')
        cfg=self.store.profiles[MID];new=self.store.current(MID)
        self.assertEqual(cfg['spec']['n_actions'],1934)
        self.assertEqual(cfg['spec']['slots'][:32],self.cfg['spec']['slots'])
        self.assertEqual(new['samples'],self.seed['samples'])
        self.assertNotEqual(cfg['fingerprint'],self.cfg['fingerprint'])
        self.assertEqual(new['version'],self.seed['version']+1)
        a=self.root/'old.npz';b=self.root/'new.npz'
        write(a,self.store.artifact(self.seed,'models'));write(b,self.store.artifact(new,'models'))
        a=validate_model(a,self.cfg);b=validate_model(b,cfg)
        mapping=np.r_[np.arange(142),142+(np.arange(28)[:,None]*64+np.arange(32)[None,:]).ravel()]
        with np.load(io.BytesIO(self.store.artifact(self.seed,'replays'))) as oldrows,np.load(io.BytesIO(self.store.artifact(new,'replays'))) as newrows:
            self.assertTrue(np.array_equal(newrows['a'],mapping[oldrows['a']]))
            self.assertTrue(np.array_equal(newrows['m2'][:,mapping],oldrows['m2']))
            self.assertTrue(np.array_equal(newrows['r'],oldrows['r']))
            self.assertTrue(np.allclose(a.net.forward(oldrows['s'][:64]),b.net.forward(newrows['s'][:64])[:,mapping],rtol=1e-5,atol=1e-4))
        await self.get(BASE+'/models/'+self.seed['id'],params=dict(map_id=MID,fingerprint=cfg['fingerprint']),code=404)
        await self.post('/admin/rollback',dict(id=self.seed['id']),ADMIN,409)
        # Late old-layout games remain archived and cannot train.
        packet=pack(example(self.device,{**self.seed,'fingerprint':self.cfg['fingerprint']}))
        r=await self.client.post(BASE+'/games/upload',data=packet,headers={**self.h,'X-Sha256':sha(packet)})
        self.assertEqual(r.status,201,await r.text())
        receipt=await r.json()
        self.assertEqual(receipt['state'],'archived')
        r=await self.client.post(BASE+'/games/upload',data=packet,headers={**self.h,'X-Sha256':sha(packet)})
        self.assertEqual(r.status,200,await r.text())
        self.assertTrue((await r.json())['duplicate'])
        # Restart and backup restoration load the DB profile rather than the 32-slot seed.
        restored=Store(self.root)
        self.assertEqual(restored.profiles[MID]['fingerprint'],cfg['fingerprint'])
        backup=Store(self.store.backup())
        self.assertEqual(backup.current(MID),new)
        self.assertEqual(backup.profiles[MID]['spec']['n_actions'],1934)
        # A future full sweep keeps the complete 64-slot geometry unchanged.
        self.cfg=cfg;self.rev=2;self.geo=sweeps.active(self.store,MID)[1]
        j=await self.request(MID)
        await self.submit(j,self.fixture(MID))
        await self.post('/admin/calibration_approve',dict(id=j,reason='Terrain refresh'),ADMIN)
        self.assertEqual(self.store.current(MID),new)
        self.assertEqual(self.store.profiles[MID]['fingerprint'],cfg['fingerprint'])
        self.assertEqual(sweeps.active(self.store,MID)[0],3)
        # Optional observation migration must also support an already-calibrated 64-slot map.
        from central.raw_observations import expand, RAW_DIM
        expanded=expand(self.store,MID)
        cfg2=self.store.profiles[MID]
        self.assertEqual(cfg2['spec']['obs_dim'],RAW_DIM)
        self.assertEqual(cfg2['spec']['slots'],cfg['spec']['slots'])
        self.assertEqual(cfg2['spec']['n_actions'],1934)
        self.assertEqual(expanded['samples'],new['samples'])
        self.assertEqual(sweeps.active(self.store,MID)[0],3)
        self.assertEqual(Store(self.root).profiles[MID]['fingerprint'],cfg2['fingerprint'])

    async def test_new_map_and_no_cross_map_weights(self):
        j=await self.request('new_map')
        await self.submit(j,self.fixture('new_map'))
        await self.post('/admin/calibration_approve',dict(id=j,reason='Verified new map'),ADMIN)
        cfg=self.store.profiles['new_map'];m=self.store.current('new_map')
        self.assertEqual(len(cfg['spec']['slots']),64)
        self.assertEqual(m['samples'],0)
        self.assertEqual(m['updates'],0)
        with np.load(io.BytesIO(self.store.artifact(m,'replays'))) as rows:
            self.assertEqual(rows['m2'].shape,(0,1934))
        self.assertEqual(self.store.current(MID),self.seed)
        from central.training import train_one
        packet=pack(example(self.device,{**m,'fingerprint':cfg['fingerprint'],'n_actions':1934,'sweep_revision':1}))
        result=await self.client.post(BASE+'/games/upload',data=packet,headers={**self.h,'X-Sha256':sha(packet)})
        self.assertEqual(result.status,201,await result.text())
        self.assertEqual((await result.json())['state'],'queued')
        self.assertTrue(train_one(self.store,steps=1))
        m=self.store.current('new_map')
        self.assertEqual(m['samples'],32)
        self.assertEqual(m['version'],2)
        restored=Store(self.root)
        self.assertEqual(restored.current('new_map'),m)
        self.assertEqual(restored.profiles['new_map']['fingerprint'],cfg['fingerprint'])
        geom=await (await self.get(BASE+'/maps/new_map')).json()
        self.assertEqual(geom['sweep_revision'],1)
        self.assertEqual(len(geom['slots']),64)

    async def test_prepared_and_no_training_during_scan(self):
        await self.post('/admin/calibration_request',dict(map_id=MID,id=self.device,prepared=False,reason='test'),ADMIN,422)
        j=await self.request(MID)
        await self.post(BASE+'/games/start',dict(map_id=MID,fingerprint=self.cfg['fingerprint'],game_id=uid(),model_id=self.seed['id']),code=409)
        await self.post('/admin/calibration_cancel',dict(id=j,reason='Operator cancelled'),ADMIN)
        await self.post(BASE+'/calibrations/'+j+'/submit',self.fixture(MID),code=409)
    async def test_reasonless_admin_and_terminal_idle_heartbeat(self):
        unknown='new_map'
        j=await self.post('/admin/calibration_request',dict(map_id=unknown,id=self.device,prepared=True),ADMIN)
        self.assertIn('Operator requested',j['reason'])
        assignments=await (await self.get(BASE+'/calibrations/assignments')).json()
        self.assertEqual(assignments['assignments'][0]['id'],j['id'])
        idle=dict(game_id=None,state='connected',map_id=unknown,calibration_job_id=j['id'],
                  calibration_phase='Awaiting prepared challenge',calibration_detail='Waiting for Scan')
        beat=await self.post(BASE+'/trainers/heartbeat',idle)
        self.assertEqual(beat['calibration_status']['status'],'assigned')
        await self.post(BASE+'/calibrations/'+j['id']+'/claim',dict(prepared=True))
        beat=await self.post(BASE+'/trainers/heartbeat',idle)
        self.assertEqual(beat['calibration_status']['status'],'scanning')
        done=await self.post('/admin/calibration_cancel',dict(id=j['id']),ADMIN)
        self.assertEqual(done['decision'],'Operator cancelled calibration')
        beat=await self.post(BASE+'/trainers/heartbeat',idle)
        self.assertEqual(beat['calibration_assignments'],[])
        self.assertEqual(beat['calibration_status']['status'],'cancelled')
        state=await (await self.get('/admin/state',ADMIN)).json()
        self.assertTrue(state['trainers'][0]['online'])
        self.assertIsNone(state['trainers'][0]['status']['map_id'])
        await self.post(BASE+'/trainers/heartbeat',dict(idle,game_id=uid()),code=409)
        await self.post(BASE+'/trainers/heartbeat',dict(idle,map_id='unrelated'),code=409)
        normal=await self.post(BASE+'/trainers/heartbeat',dict(idle,map_id=MID,game_id=uid()))
        self.assertEqual(normal['calibration_status']['status'],'cancelled')
        state=await (await self.get('/admin/state',ADMIN)).json()
        self.assertTrue(state['trainers'][0]['can_skip_round'])
        self.assertNotIn('calibration_job_id',state['trainers'][0]['status'])

    async def test_reasonless_reject_and_publish(self):
        j=await self.request(MID)
        await self.submit(j,self.fixture(MID))
        beat=await self.post(BASE+'/trainers/heartbeat',dict(game_id=None,state='connected',map_id=MID,calibration_job_id=j))
        self.assertEqual(beat['calibration_status']['status'],'submitted')
        done=await self.post('/admin/calibration_reject',dict(id=j),ADMIN)
        self.assertEqual(done['decision'],'Operator rejected calibration')
        self.assertEqual(self.store.current(MID),self.seed)
        j=await self.request('new_map')
        await self.submit(j,self.fixture('new_map'))
        done=await self.post('/admin/calibration_approve',dict(id=j),ADMIN)
        self.assertEqual(done['status'],'published')
        self.assertEqual(done['decision'],'Operator approved calibration')

    async def test_legacy_conflict_visible_and_explicitly_dismissible(self):
        old=await self.post('/admin/sweep_request',dict(map_id=MID,id=self.device,reason='Old workflow'),ADMIN)
        state=await (await self.get('/admin/state',ADMIN)).json()
        self.assertEqual(state['legacy_sweeps'][0]['id'],old['id'])
        await self.post('/admin/calibration_request',dict(map_id=MID,id=self.device,prepared=True),ADMIN,409)
        await self.post('/admin/sweep_cancel',dict(id=old['id'],reason='Operator dismissed obsolete terrain-only sweep'),ADMIN)
        state=await (await self.get('/admin/state',ADMIN)).json()
        self.assertEqual(state['legacy_sweeps'],[])
        j=await self.post('/admin/calibration_request',dict(map_id=MID,id=self.device,prepared=True),ADMIN)
        self.assertEqual(j['status'],'assigned')

    async def test_track_timeout_retry_and_review_evidence(self):
        old=await self.request(MID)
        failed=await self.post(BASE+'/calibrations/'+old+'/fail',dict(reason='Track timeout: no verified wave end'))
        self.assertEqual(failed['status'],'failed')
        self.assertFalse(failed['has_proposal'])
        self.assertEqual(self.store.current(MID),self.seed)
        self.assertEqual(sweeps.active(self.store,MID)[0],self.rev)
        self.assertEqual((await (await self.get(BASE+'/calibrations/'+old)).json())['decision'],
                         'Track timeout: no verified wave end')
        await self.post(BASE+'/calibrations/'+old+'/submit',self.fixture(MID),code=409)

        # Retry is a fresh, explicitly assigned job. No server-side reopening
        # or partial publication; the trainer may reuse verified terrain locally.
        fresh=await self.request(MID)
        self.assertNotEqual(fresh,old)
        body=self.fixture(MID)
        body['round_end']='wave_empty'
        slot=self.cfg['spec']['slots'][0]
        x,y,_,_=body['field']
        c=round((slot['xy'][0]-x)/body['step_x'])
        r=round((slot['xy'][1]-y)/body['step_y'])
        line=body['track_grid'][r]
        body['track_grid'][r]=line[:c]+'1'+line[c+1:]
        self.assertEqual((await self.submit(fresh,body))['status'],'submitted')
        preview=await (await self.get('/admin/calibrations/'+fresh,ADMIN)).json()
        facts=preview['track_review']
        self.assertEqual(facts['round_end'],'wave_empty')
        self.assertEqual(facts['bloon_color'],'purple')
        self.assertEqual(facts['usable_frames'],35)
        self.assertIn(slot['id'],facts['slot_track_overlaps'])
        self.assertEqual(preview['geometry']['scan']['canonical_slots'][:32],self.cfg['spec']['slots'])
        self.assertEqual(self.store.current(MID),self.seed)
        self.assertEqual(sweeps.active(self.store,MID)[0],self.rev)
        # A late failure from the old job must not fail the newly submitted job.
        self.assertEqual((await self.post(BASE+'/calibrations/'+old+'/fail',dict(reason='Late timeout')))['status'],'failed')
        self.assertEqual((await (await self.get(BASE+'/calibrations/'+fresh)).json())['status'],'submitted')

        # The preview must not present damaged evidence/reference to an operator.
        with self.store.db(True) as db:
            saved=db.execute('SELECT payload,reference FROM calibration_jobs WHERE id=?',(fresh,)).fetchone()
            db.execute('UPDATE calibration_jobs SET payload=? WHERE id=?',(b'corrupt',fresh))
        await self.get('/admin/calibrations/'+fresh,ADMIN,code=503)
        with self.store.db(True) as db:
            db.execute('UPDATE calibration_jobs SET payload=?,reference=? WHERE id=?',(saved['payload'],b'corrupt',fresh))
        await self.get('/admin/calibrations/'+fresh,ADMIN,code=503)
        with self.store.db(True) as db:
            db.execute('UPDATE calibration_jobs SET reference=? WHERE id=?',(saved['reference'],fresh))
        await self.get('/admin/calibrations/'+fresh,ADMIN)
        self.assertEqual(self.store.current(MID),self.seed)

