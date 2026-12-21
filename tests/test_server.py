import os
os.environ['OPENBLAS_NUM_THREADS']='1'
import asyncio
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import numpy as np
from aiohttp.test_utils import TestServer, TestClient

from central import api,operator,training
from central.storage import Store,ROOT
from central.packets import uid,sha,encode,Problem
from client_example import example,pack

ADMIN={'Authorization':'Bearer admin-fixture'}
MID='skull_tweak'
BASE='/api/v1'


class ServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name)
        self.store=await asyncio.to_thread(Store,self.home)
        self.client=TestClient(TestServer(api.build(self.store,'admin-fixture',worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.trainer,self.headers=await self.join()
        self.initial=self.store.current(MID)
        self.model={**self.initial,'fingerprint':self.store.profiles[MID]['fingerprint']}
        self.game=example(self.trainer,self.model)
        self.gid=self.game['metadata.json']['game_id']

    async def join(self):
        device=uid()
        token=self.store.provision('Test')
        h={'Authorization':'Bearer '+token}
        for route in ('register','connect'):
            r=await self.client.post(BASE+'/trainers/'+route,json={'device_id':device,'trainer_name':'Same name',
                'protocol_version':1},headers=h)
            self.assertEqual(r.status,200,await r.text())
        h['X-Session-ID']=(await r.json())['session_id']
        return device,h

    async def post(self,path,obj,h=None,status=200):
        r=await self.client.post(path,json=obj,headers=h or self.headers)
        self.assertEqual(r.status,status,await r.text())
        return await r.json()

    async def submit(self,game=None,h=None,code=201,legacy=False):
        data=game if isinstance(game,bytes) else pack(game or self.game)
        r=await self.client.post(BASE+('/sync/import' if legacy else '/games/upload'),data=io.BytesIO(data),
            headers={**(h or self.headers),'X-Content-SHA256':sha(data),'Content-Type':'application/zip'})
        self.assertEqual(r.status,code,await r.text())
        return await r.json()

    async def test_seed_manifest_download(self):
        get=self.client.get
        health=await (await get(BASE+'/health')).json()
        self.assertTrue(health['ok'])
        self.assertEqual(health['time'],health['server_time'])
        self.assertEqual((await get('/admin/state',headers=self.headers)).status,403)
        self.assertEqual((await get(BASE+'/maps/'+MID)).status,401)
        geo=await get(BASE+'/maps/'+MID,params={'fingerprint':''},headers=self.headers)
        self.assertEqual(geo.headers['X-Revision'],'1')
        self.assertEqual(sha(await geo.read()),geo.headers['X-Sha256'])
        profile=await geo.json()
        self.assertEqual(len(profile['spec']['slots']),32)
        reference=await (await get(profile['reference_url'],headers=self.headers)).read()
        self.assertEqual(sha(reference),profile['geometry']['reference_sha256'])
        query={'map_id':MID,'fingerprint':self.model['fingerprint']}
        r=await get(BASE+'/models/manifest',params=query,headers=self.headers)
        m=await r.json()
        self.assertEqual(m['samples'],5788)
        weights=await (await get(m['download_url'],params=query,headers=self.headers)).read()
        latest=await get(BASE+'/models/latest',params=query,headers=self.headers)
        self.assertEqual(await latest.read(),weights)
        for path in ('/models/latest','/models/'+m['id'],'/knowledge/latest','/models/'+m['id']+'/knowledge'):
            bad=await get(BASE+path,params={**query,'fingerprint':'wrong'},headers=self.headers)
            self.assertEqual(bad.status,404)
        self.assertEqual(sha(weights),'0185564b69e519ac3a461dad0f3bc0954ac50b7d5343e95efd3f758b1d1cfe49')
        self.assertEqual(sha(await (await get(m['knowledge_url'],params=query,headers=self.headers)).read()),m['knowledge_sha256'])

    async def test_200_steps_backup_restore(self):
        await self.post(BASE+'/games/start',self.game['metadata.json'])
        self.assertEqual((await self.submit())['state'],'queued')
        self.assertTrue(await asyncio.to_thread(training.train_one,self.store))
        m=self.store.current(MID)
        self.assertEqual((m['version'],m['samples'],m['updates']),(2,5820,11200))
        self.assertNotEqual(m['sha256'],self.model['sha256'])
        before=json.loads(self.store.artifact(self.model,'knowledge'))
        after=json.loads(self.store.artifact(m,'knowledge'))
        self.assertEqual(after['games']['n'],before['games']['n']+1)
        self.assertNotIn('type_eff',after)
        self.assertEqual(after['placement_counts']['dart_monkey'],1)
        dest=await asyncio.to_thread(self.store.backup)
        restored=Store(dest)
        self.assertEqual(restored.current(MID),m)
        self.assertFalse(training.train_one(restored))
        await self.post('/admin/rollback',{'id':self.model['id']},ADMIN)
        published=self.store.current(MID)
        self.assertEqual(published['version'],3)
        self.assertEqual(published['sha256'],self.model['sha256'])
        self.assertEqual(published['replay_sha256'],m['replay_sha256'])

    async def test_retry_conflict_and_inventory(self):
        data=pack(self.game)
        first=await self.submit(data)
        retry=await self.submit(data,code=200)
        self.assertTrue(retry['duplicate'])
        self.assertEqual(retry['training'],'not_promised')
        self.assertEqual(first['training'],'queued')
        self.assertEqual(first['sha256'],retry['sha256'])
        inv=await self.post(BASE+'/sync/inventory',{'games':[first]})
        self.assertEqual(inv['known'][0]['game_id'],first['game_id'])
        self.assertEqual(inv['already_stored'],inv['known'])
        self.game['result.json']['rounds_done']=10
        await self.submit(code=409)
        session=await self.post(BASE+'/trainers/connect',dict(device_id=self.trainer,trainer_name='new',protocol_version=1))
        await self.post(BASE+'/trainers/heartbeat',{},status=401)
        self.headers['X-Session-ID']=session['session_id']
        s=await self.client.get(BASE+'/games/'+self.gid+'/status',headers=self.headers)
        self.assertEqual(await s.json(),inv['known'][0])

    async def test_two_devices_and_replay_copy(self):
        second,h=await self.join()
        a,b=await asyncio.gather(self.submit(),self.submit(example(second,self.model,seed=41),h))
        self.assertEqual([a['state'],b['state']],['queued','queued'])
        self.assertEqual((await self.submit(example(second,self.model),h))['state'],'held')
        with self.store.db(True) as db:
            db.execute("UPDATE games SET state='training' WHERE state='queued'")
        self.store.recover()
        for _ in range(2):
            self.assertTrue(await asyncio.to_thread(training.train_one,self.store,1))
        self.assertEqual(self.store.current(MID)['samples'],5852)
        self.assertFalse(training.train_one(self.store))

    async def test_irregularities_and_trainer_block(self):
        self.game['diagnostics.json']['ocr_failures']=6
        self.assertEqual((await self.submit())['state'],'held')
        self.assertFalse(training.train_one(self.store))
        self.assertEqual(self.store.current(MID),self.initial)
        await self.post('/admin/hold',dict(id=self.trainer,reason='Testing'),ADMIN)
        self.assertEqual((await self.submit(example(self.trainer,self.model,seed=23)))['state'],'held')
        decision=dict(id=self.gid,reason='Verified')
        await self.post('/admin/release',decision,ADMIN,409)
        await self.post('/admin/unhold',dict(id=self.trainer,reason='Verified'),ADMIN)
        await self.post('/admin/release',decision,ADMIN)
        await self.post('/admin/hold',dict(id=self.trainer,reason='Review'),ADMIN)
        await self.post('/admin/reject',decision,ADMIN)
        self.assertFalse(training.train_one(self.store))

    async def test_bad_packets(self):
        await self.submit(b'bad zip',code=422)
        self.game['../other']=b'test'
        await self.submit(code=422)
        del self.game['../other']
        self.game['metadata.json']['fingerprint']='wrong'
        await self.submit(code=409)
        self.game['metadata.json']['fingerprint']=self.model['fingerprint']
        with np.load(io.BytesIO(self.game['replay.npz'])) as z:
            vals=dict(z)
        vals['s'][0,0]=np.nan
        b=io.BytesIO()
        np.savez(b,**vals)
        self.game['replay.npz']=b.getvalue()
        await self.submit(code=422)
        self.assertFalse(training.train_one(self.store))

    async def test_technical_failure(self):
        self.game['result.json']['outcome']='technical_failure'
        del self.game['replay.npz']
        receipt=await self.submit()
        self.assertEqual(receipt['state'],'archived')
        self.assertEqual(receipt['review_state'],'rejected')
        self.assertEqual(receipt['training'],'not_promised')
        self.assertFalse(training.train_one(self.store))

    async def test_legacy_deduplication(self):
        self.game['metadata.json']['legacy']=True
        archive={'metadata.json':self.game['metadata.json'],'replay.npz':self.store.artifact(self.model,'replays')}
        self.assertEqual((await self.submit(archive,legacy=True))['state'],'held')
        self.store.review('release',self.gid,'Test identical history')
        await asyncio.to_thread(training.train_one,self.store,1)
        self.assertEqual(self.store.current(MID),self.initial)
        self.assertEqual(operator.summary(self.store)['games'][0]['state'],'duplicate')

    async def test_websocket_controls_and_kill(self):
        ws=await self.client.ws_connect(BASE+'/live',headers=self.headers)
        await ws.send_json(dict(type='heartbeat',data={'status':'playing','game_id':self.gid,'exploration':12}))
        self.assertEqual((await ws.receive_json(timeout=3))['type'],'heartbeat')
        await self.post('/admin/command',{'id':self.trainer,'action':'exploration','percent':101},ADMIN,422)
        for action in ('exploration','skip_round','stop','sync','kill_switch'):
            cid=(await self.post('/admin/command',{'id':self.trainer,'action':action,'percent':15},ADMIN))['command_id']
            event=await ws.receive_json(timeout=3)
            self.assertEqual(event['command']['command_id'],cid)
            for st in ('received','applied','applied'):
                await self.post(BASE+'/commands/'+cid+'/ack',{'status':st})
        await ws.close()
        await self.post(BASE+'/trainers/heartbeat',{'kill_latched':True})
        await self.post('/admin/command',{'id':self.trainer,'action':'resume'},ADMIN,409)
        await self.post('/admin/revoke',{'id':self.trainer},ADMIN)
        await self.post(BASE+'/trainers/heartbeat',{},status=401)

    async def test_idle_controls_and_remote_clear(self):
        from central.discord_feed import controls
        async def heartbeat(**state):
            return await self.post(BASE+'/trainers/heartbeat',{'state':'connected','game_id':None,**state})
        async def command(action,expected=200,**extra):
            return await self.post('/admin/command',{'id':self.trainer,'action':action,**extra},ADMIN,expected)
        async def applied(action,**extra):
            cid=(await command(action,**extra))['command_id']
            events=(await self.post(BASE+'/trainers/heartbeat',current))['pending_commands']
            self.assertEqual([e['id'] for e in events],[cid])
            self.assertEqual(events[0]['action'],'kill' if action=='kill_switch' else action)
            await self.post(BASE+'/commands/'+cid+'/ack',{'status':'applied'})
        def buttons():
            with self.store.db() as db:
                t=db.execute('SELECT * FROM trainers WHERE id=?',(self.trainer,)).fetchone()
            view=controls(self.store,{},t)
            result={b.label:b.disabled for b in view.children}
            view.stop()
            return result
        current={'state':'connected','game_id':None,'task':'connected, not playing','paused':False,'kill_latched':False}
        await self.post(BASE+'/trainers/heartbeat',current)
        self.assertEqual(buttons(),{'Stop':False,'Skip Round':True,'Kill Switch':False,'Sync with Server':False,'Exploration':False})
        self.assertTrue(operator.summary(self.store)['trainers'][0]['online'])
        self.assertFalse(operator.summary(self.store)['trainers'][0]['can_skip_round'])
        await command('skip_round',409)
        await command('clear_kill',409)
        await applied('stop')
        current['paused']=True
        await self.post(BASE+'/trainers/heartbeat',current)
        self.assertFalse(buttons()['Resume'])
        await applied('resume')
        current['paused']=False
        await applied('sync')
        await applied('exploration',percent=33)
        await applied('kill_switch')
        current.update(kill_latched=True,paused=True,task='kill latched')
        await self.post(BASE+'/trainers/heartbeat',current)
        self.assertEqual(buttons(),{'Resume':True,'Skip Round':True,'Kill Switch Off':False,'Sync with Server':False,'Exploration':False})
        for action in ('resume','stop','skip_round'):
            await command(action,409)
        await applied('sync')
        await applied('exploration',percent=42)
        await applied('clear_kill')
        # An ACK alone does not fake the trainer's actual latch state.
        self.assertIn('Kill Switch Off',buttons())
        current.update(kill_latched=False,paused=True,task='kill cleared')
        await self.post(BASE+'/trainers/heartbeat',current)
        self.assertFalse(buttons()['Resume'])
        self.assertIn('Kill Switch',buttons())
        await applied('resume')
        current.update(game_id=self.gid,paused=False)
        await self.post(BASE+'/trainers/heartbeat',current)
        self.assertFalse(buttons()['Skip Round'])
        self.assertTrue(operator.summary(self.store)['trainers'][0]['can_skip_round'])
        cid=(await command('skip_round'))['command_id']
        events=(await self.post(BASE+'/trainers/heartbeat',current))['pending_commands']
        self.assertEqual(events[0]['params']['game_id'],self.gid)
        current['game_id']=None
        self.assertEqual((await self.post(BASE+'/trainers/heartbeat',current))['pending_commands'],[])
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT status FROM commands WHERE command_id=?',(cid,)).fetchone()[0],'expired')
        # Even stale 'playing' status cannot enable Skip Round with no game ID.
        await self.post(BASE+'/trainers/heartbeat',{'status':'playing','game_id':None})
        await command('skip_round',409)
        await self.post(BASE+'/trainers/disconnect',{})
        self.assertTrue(all(buttons().values()))
        await command('clear_kill',409)

    async def test_discord_buttons_offline(self):
        from central.discord_feed import controls,render
        with self.store.db() as db:
            t=db.execute('SELECT * FROM trainers').fetchone()
        view=controls(self.store,{},t)
        self.assertEqual([b.label for b in view.children],['Stop','Skip Round','Kill Switch','Sync with Server','Exploration'])
        self.assertTrue(render(t,None).title)
        view.stop()

    async def test_map_isolation(self):
        profiles=self.home/'profiles'
        shutil.copytree(ROOT/'profiles',profiles)
        new=profiles/'fixture_map'
        shutil.copytree(profiles/MID,new)
        cfg=json.loads((new/'profile.json').read_bytes())
        cfg['spec']['map_id']='fixture_map'
        cfg['spec_sha256']=sha(encode(cfg['spec']))
        cfg['fingerprint_body']['map_id']='fixture_map'
        cfg['fingerprint']=sha(encode(cfg['fingerprint_body']))
        (new/'profile.json').write_bytes(encode(cfg))
        await asyncio.to_thread(self.store.install,new)
        initial=self.store.current('fixture_map')
        self.game['metadata.json'].update(map_id='fixture_map',fingerprint=cfg['fingerprint'])
        await self.submit(code=409)
        self.game['metadata.json']['model_id']=initial['id']
        await self.submit()
        await asyncio.to_thread(training.train_one,self.store,1)
        self.assertEqual(self.store.current('fixture_map')['version'],2)
        self.assertEqual(self.store.current(MID),self.initial)

    async def test_cursor_device_approval_and_revocation(self):
        device=uid()
        token=uid()+uid()
        hello=dict(device_id=device,trainer_token=token,display_name='Test Cursor',protocol_version='1')
        h={'Authorization':'Bearer '+token}
        await self.post(BASE+'/trainers/register',hello,h,403)
        await self.post(BASE+'/trainers/register',hello,h,403)
        wrong=uid()+uid()
        await self.post(BASE+'/trainers/register',dict(hello,trainer_token=wrong),{'Authorization':'Bearer '+wrong},409)
        state=await (await self.client.get('/admin/state',headers=ADMIN)).json()
        self.assertEqual(state['requests'][0]['device_id'],device)
        self.assertNotIn(token,str(state))
        await self.post('/admin/approve',{'id':device},ADMIN)
        reg=await self.post(BASE+'/trainers/register',hello,h)
        self.assertEqual((reg['device_id'],reg['display_name']),(device,'Test Cursor'))
        await self.post(BASE+'/trainers/register',dict(hello,trainer_token=wrong),{'Authorization':'Bearer '+wrong},409)
        answer=await self.post(BASE+'/trainers/connect',dict(hello,map_id=MID,mode='test'),h)
        self.assertEqual(answer['hero'],'silas')
        sid=answer['session_id']
        inv=await self.post(BASE+'/sync/inventory',dict(device_id=device,session_id=sid,maps=[{'map_id':MID}]),h)
        self.assertEqual(inv['models'][0]['sha256'],self.model['sha256'])
        game=example(device,self.model,seed=71)
        first=await self.submit(game,h)
        inv=await self.post(BASE+'/sync/inventory',dict(device_id=device,session_id=sid,maps=[{'map_id':MID,
            'games':[{'game_id':first['game_id'],'sha256':first['sha256'],'uploaded':False}]}]),h)
        self.assertEqual(inv['upload'],[])
        self.assertEqual(inv['already_stored'][0]['sha256'],first['sha256'])
        self.assertEqual(inv['already_stored'][0]['training'],'not_promised')
        self.assertTrue((await self.post(BASE+'/trainers/heartbeat',dict(device_id=device,session_id=sid),h))['ok'])
        wrongfp=await self.client.get(BASE+'/knowledge/latest',params={'map_id':MID,'fingerprint':'wrong'},headers=h)
        self.assertEqual(wrongfp.status,404)
        bad=dict(device_id=device,session_id=uid(),state='ready')
        await self.post(BASE+'/trainers/heartbeat',bad,h,401)
        await self.post('/admin/revoke',dict(id=device),ADMIN)
        await self.post(BASE+'/trainers/register',hello,h,401)

    async def test_history_requires_review(self):
        raw=self.game['replay.npz']
        digest=sha(raw)
        r=await self.client.post(BASE+'/sync/import',data=io.BytesIO(raw),headers={**self.headers,
            'X-Kind':'legacy_replay','X-Map-Id':MID,'X-Sha256':digest})
        self.assertEqual(r.status,200,await r.text())
        self.assertFalse(training.train_one(self.store))
        receipt=await self.post('/admin/historical',dict(map_id=MID,sha256=digest,reason='Confirmed same layout'),ADMIN)
        self.assertEqual(receipt['state'],'held')
        self.assertFalse(training.train_one(self.store))
        await self.post('/admin/release',dict(id=receipt['game_id'],reason='Approved'),ADMIN)
        self.assertTrue(await asyncio.to_thread(training.train_one,self.store,1))
        self.assertEqual(self.store.current(MID)['samples'],5820)

    async def test_checkpoint_damage_holds_game(self):
        await self.submit()
        p=self.store.folder(MID)/'models'/(self.model['id']+'.npz')
        p.write_bytes(b'broken')
        with self.assertLogs('learner',level='ERROR'):
            await asyncio.to_thread(training.train_one,self.store,1)
        self.assertEqual(self.store.current(MID),self.initial)
        self.assertEqual(operator.summary(self.store)['held'][0]['game_id'],self.gid)
        r=await self.client.get(BASE+'/models/'+self.model['id'],params={'map_id':MID,'fingerprint':self.model['fingerprint']},headers=self.headers)
        self.assertEqual(r.status,503)
