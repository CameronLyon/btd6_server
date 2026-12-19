"""Sweep review tests use disposable SQLite and no BTD6 input."""
import os
os.environ['OPENBLAS_NUM_THREADS']='1'
import tempfile
import unittest
import io
import copy
from aiohttp.test_utils import TestClient, TestServer
from central import api,sweeps
from central.storage import Store
from central.packets import uid,sha
from client_example import pack,example

ADMIN={'Authorization':'Bearer test-admin'}
MID='skull_tweak'
BASE='/api/v1'


class SweepTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store=Store(temp.name)
        self.client=TestClient(TestServer(api.build(self.store,'test-admin',worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.device,self.headers=await self.join()
        self.initial=self.store.current(MID)

    async def join(self):
        device=uid()
        h={'Authorization':'Bearer '+self.store.provision('Test')}
        body=dict(device_id=device,trainer_name='Sweep test',protocol_version=1,map_id=MID,mode='test')
        await self.post(BASE+'/trainers/register',body,h)
        answer=await self.post(BASE+'/trainers/connect',body,h)
        h['X-Session-ID']=answer['session_id']
        return device,h

    async def post(self,path,data,headers=ADMIN,status=200):
        response=await self.client.post(path,json=data,headers=headers)
        self.assertEqual(response.status,status,await response.text())
        return await response.json()

    async def get(self,path,headers=ADMIN,status=200):
        response=await self.client.get(path,headers=headers)
        self.assertEqual(response.status,status,await response.text())
        return await response.json()

    def candidate(self):
        rev,geo=sweeps.active(self.store,MID)
        cfg=self.store.profiles[MID]
        scan=geo['scan']
        land=list(scan['land_grid'])
        # A required non-slot grid change exercises publication.
        self.assertEqual(land[0][0],'0')
        land[0]='1'+land[0][1:]
        return dict(map_id=MID,base_sweep_revision=rev,map_revision=cfg['fingerprint_body']['map_revision'],
             fingerprint=cfg['fingerprint'],reference_sha256=geo['reference_sha256'],
             field=geo['field'],reference_screen=geo['canonical']['frame'],
             step_x=scan['step_x'],step_y=scan['step_y'],land_grid=land,
             water_grid=scan['water_grid'],water_scanned=True,source='Fixture in canonical reference frame')

    async def request(self):
        return await self.post('/admin/sweep_request',dict(map_id=MID,id=self.device,reason='Test new scan'))

    async def test_assignment_review_publish_and_restore(self):
        a=await self.request()
        jid=a['id']
        self.assertEqual(a['status'],'assigned')
        await self.post('/admin/sweep_request',dict(map_id=MID,id=self.device,reason='Second scan'),status=409)
        other,h=await self.join()
        self.assertEqual((await self.get(BASE+'/sweeps/assignments',h))['assignments'],[])
        await self.post(BASE+'/sweeps/'+jid+'/claim',{},h,403)
        await self.post(BASE+'/trainers/heartbeat',{'game_id':uid()},self.headers)
        await self.post(BASE+'/sweeps/'+jid+'/claim',{},self.headers,409)
        beat=await self.post(BASE+'/trainers/heartbeat',{'game_id':None,'status':'ready'},self.headers)
        self.assertEqual(beat['sweep_assignments'][0]['id'],jid)
        self.assertEqual((await self.post(BASE+'/sweeps/'+jid+'/claim',{},self.headers))['status'],'scanning')
        body=self.candidate()
        self.assertEqual((await self.post(BASE+'/sweeps/'+jid+'/submit',body,self.headers))['status'],'submitted')
        self.assertEqual((await self.post(BASE+'/sweeps/'+jid+'/submit',body,self.headers))['status'],'submitted')
        changed=dict(body,source='Different data')
        await self.post(BASE+'/sweeps/'+jid+'/submit',changed,self.headers,409)
        page=await self.get('/admin/maps/'+MID+'/sweeps')
        self.assertEqual(page['sweep_revision'],1)
        self.assertTrue(page['candidate'])
        self.assertEqual(page['jobs'][0]['changed_cells'],1)
        response=await self.client.get(BASE+'/maps/'+MID,headers=self.headers)
        old=await response.json()
        self.assertEqual(response.headers['X-Sweep-Revision'],'1')
        self.assertEqual(sha(await response.read()),response.headers['X-Sha256'])
        result=await self.post('/admin/sweep_approve',{'id':jid,'reason':'Verified preview'})
        self.assertEqual(result['published_revision'],2)
        self.assertEqual((await self.get(BASE+'/sweeps/'+jid,self.headers))['status'],'published')
        await self.get(BASE+'/sweeps/'+jid,h,403)
        response=await self.client.get(BASE+'/maps/'+MID,headers=self.headers)
        new=await response.json()
        self.assertEqual(new['sweep_revision'],2)
        self.assertEqual(response.headers['X-Sweep-Revision'],'2')
        self.assertEqual(new['geometry']['scan']['land_grid'][0][0],'1')
        self.assertEqual(new['fingerprint'],old['fingerprint'])
        self.assertEqual(new['revision'],old['revision'])
        self.assertEqual(new['slots'],old['slots'])
        self.assertEqual(self.store.current(MID),self.initial)
        self.assertEqual((await self.get(BASE+'/maps/'+MID+'?sweep_revision=1',self.headers)),old)
        await self.get(BASE+'/maps/'+MID+'?sweep_revision=3',self.headers,404)
        await self.get('/admin/maps/'+MID+'/sweeps',self.headers,403)
        restored=Store(self.store.backup())
        self.assertEqual(sweeps.active(restored,MID)[0],2)
        self.assertEqual(restored.current(MID),self.initial)

    async def test_bad_candidate_rejected_and_cancellation(self):
        a=await self.request()
        jid=a['id']
        await self.post(BASE+'/sweeps/'+jid+'/claim',{},self.headers)
        body=self.candidate()
        await self.post(BASE+'/sweeps/'+jid+'/submit',dict(body,land_grid=['101']),self.headers,422)
        await self.post(BASE+'/sweeps/'+jid+'/submit',dict(body,step_x=999),self.headers,409)
        await self.post(BASE+'/sweeps/'+jid+'/submit',dict(body,reference_sha256='wrong'),self.headers,409)
        await self.post(BASE+'/sweeps/'+jid+'/submit',dict(body,water_grid=body['land_grid']),self.headers,422)
        wrong=copy.deepcopy(body)
        x,y=self.store.profiles[MID]['spec']['slots'][0]['xy']
        col=round((x-body['field'][0])/body['step_x'])
        row=round((y-body['field'][1])/body['step_y'])
        line=wrong['land_grid'][row]
        wrong['land_grid'][row]=line[:col]+'0'+line[col+1:]
        await self.post(BASE+'/sweeps/'+jid+'/submit',wrong,self.headers,409)
        await self.post('/admin/sweep_cancel',{'id':jid,'reason':'Cancelled by operator'})
        await self.post(BASE+'/sweeps/'+jid+'/submit',body,self.headers,409)
        self.assertEqual(sweeps.active(self.store,MID)[0],1)

    async def test_operator_import_reject_and_game_gate(self):
        body=self.candidate()
        a=await self.post('/admin/sweep_import',dict(map_id=MID,candidate=body,reason='Verified frame'))
        await self.post('/admin/sweep_reject',dict(id=a['id'],reason='Scan quality'))
        self.assertEqual(sweeps.active(self.store,MID)[0],1)
        original=copy.deepcopy(sweeps.active(self.store,MID)[1]['scan'])
        a=await self.post('/admin/sweep_import',dict(map_id=MID,candidate=original,reason='Verified reference sweep'))
        await self.post('/admin/sweep_approve',dict(id=a['id'],reason='Verified unchanged terrain'))
        self.assertEqual(sweeps.active(self.store,MID)[0],2)
        model={**self.initial,'fingerprint':body['fingerprint']}
        for idx,rev in enumerate((None,1,2,99,2)):
            members=example(self.device,model,seed=idx+50)
            if rev is not None:
                members['metadata.json']['sweep_revision']=rev
                members['metadata.json']['alignment_verified']=idx!=4
            raw=pack(members)
            r=await self.client.post(BASE+'/games/upload',data=io.BytesIO(raw),headers={**self.headers,'X-Sha256':sha(raw)})
            self.assertEqual(r.status,201,await r.text())
            receipt=await r.json()
            self.assertEqual(receipt['review_state'],'held' if rev in (None,99) or idx==4 else 'accepted')

        async_state=await self.get('/admin/state')
        self.assertEqual(async_state['games'][0]['sweep_revision'],2)
        self.assertFalse(async_state['games'][0]['alignment_verified'])

    async def test_fail_retry(self):
        a=await self.request()
        jid=a['id']
        await self.post(BASE+'/sweeps/'+jid+'/fail',{'reason':'Could not align'},self.headers)
        await self.post(BASE+'/sweeps/'+jid+'/fail',{'reason':'Could not align'},self.headers)
        self.assertEqual((await self.get(BASE+'/sweeps/assignments',self.headers))['assignments'],[])
        self.assertEqual((await self.request())['status'],'assigned')
