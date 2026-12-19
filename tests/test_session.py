"""End-to-end Cursor transport against a real loopback listener, no game IO."""
import os
os.environ['OPENBLAS_NUM_THREADS']='1'
import asyncio
import io
import logging
import json
import threading
import tempfile
from types import SimpleNamespace as NS
from pathlib import Path
import sys
import unittest

from aiohttp.test_utils import TestServer,TestClient
import numpy as np

from central.api import build
from central.packets import sha
from central.storage import Store
from client_example import example


@unittest.skipUnless(os.environ.get('BTD6_TRAINER'),'Set BTD6_TRAINER for real transport test')
class TrainerTransport(unittest.IsolatedAsyncioTestCase):
    async def test_cursor_connection(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        base=Path(td.name)
        src=Path(os.environ['BTD6_TRAINER'])
        sys.path.insert(0,str(src))
        self.addCleanup(sys.path.pop,0)
        from btd6ai.config import load_config
        from btd6ai.dist.session import DistSession
        from btd6ai.dist.ws import client_connect
        from btd6ai.dqn import DQNAgent
        from btd6ai.buildmodel import BuildModel,Knowledge
        store=await asyncio.to_thread(Store,base/'server')
        app=build(store,'test-admin')
        client=TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        url=str(client.make_url('/')).rstrip('/')
        args=NS(runs=str(base/'runs'))
        def make():
            cfg=load_config(str(src/'config.json'))
            cfg['distributed']=dict(base_url=url,background=False,display_name='Integration test')
            obj=DistSession(args,cfg,threading.Event(),logging.getLogger('test'),str(base/'scratch'))
            obj.http.max_attempts=1
            return obj
        d=make()
        async def admin(route,**kwargs):
            r=await client.post('/admin/'+route,json=kwargs,headers={'Authorization':'Bearer test-admin'})
            self.assertEqual(r.status,200,await r.text())
            return await r.json()
        self.assertEqual(await asyncio.to_thread(d.bootstrap),'pending_approval')
        tid=d.identity['device_id']
        await admin('approve',id=tid)
        d=make()
        self.assertEqual(await asyncio.to_thread(d.bootstrap),'connected',d.last_error)
        self.assertEqual(d.fingerprint,store.profiles['skull_tweak']['fingerprint'])
        self.assertTrue(d.cache.has_verified_model())
        self.assertEqual(d.cache.model_sha(),store.current('skull_tweak')['sha256'])
        await asyncio.to_thread(d.send_heartbeat)
        self.assertTrue(d.connected)
        await admin('command',id=tid,action='exploration',percent=25)
        await asyncio.to_thread(d.send_heartbeat)
        cmd=d._ws_queue.pop()
        await asyncio.to_thread(d.handle_command,cmd)
        with store.db() as db:
            self.assertEqual(db.execute('SELECT status FROM commands').fetchone()[0],'applied')
        def ws_check():
            ws=client_connect(d._ws_url())
            try:
                ws.send_text(json.dumps(dict(type='hello',device_id=tid,session_id=d.session_id,
                                              trainer_token=d.identity['trainer_token'])))
                return json.loads(ws.recv_text(timeout=4))
            finally:
                ws.close()
        await admin('command',id=tid,action='exploration',percent=18)
        event=await asyncio.to_thread(ws_check)
        self.assertEqual(event['action'],'exploration')
        await asyncio.to_thread(d.handle_command,event)
        # Transport-only fixture: simulate a capture matching the canonical
        # reference frame. Real clients must verify their actual screenshot.
        if hasattr(d,'verify_alignment') and d._needs_alignment():
            geometry=d.cache.read_geometry()
            frame=geometry['geometry']['canonical']['frame']
            d.cfg['screen']={**d.cfg.get('screen',{}),'w':frame['w'],'h':frame['h']}
            self.assertTrue(d.verify_alignment(matrix=np.eye(3)),d.block_reason)
        agent=DQNAgent(392,1038,d.cfg['agent'],np.random.default_rng())
        model=BuildModel(d.cfg,Knowledge(d.cache.knowledge_path()),np.random.default_rng())
        env=NS(model=model,rounds_done=20)
        if hasattr(agent,'install_published'):
            self.assertTrue(d.attach(agent,env),d.block_reason)
        else:
            agent.load(d.cache.active_model_path())
            d.installed=d.ready=True
        self.assertTrue(await asyncio.to_thread(d.begin_game,env,agent))
        gid=d.game_id
        fixture=example(tid,{**store.current('skull_tweak'),'fingerprint':d.fingerprint})
        with np.load(io.BytesIO(fixture['replay.npz'])) as rows:
            for i,a in enumerate(rows['a']):
                d.recorder.actions.append({'i':i,'action':int(a)})
                agent.replay.add(*(rows[k][i] for k in ('s','a','r','s2','m2','d','g')))
            agent._ep_steps=len(rows['a'])
        digest=await asyncio.to_thread(d.finish,env,agent,'defeat',{'ret':-2.5})
        self.assertEqual(d.journal.outstanding(),0,d.journal.get('skull_tweak',gid))
        self.assertEqual(d.review['sha256'],digest)
        for _ in range(150):
            if store.current('skull_tweak')['version']==2:
                break
            await asyncio.sleep(.1)
        self.assertEqual(store.current('skull_tweak')['version'],2)
        await asyncio.to_thread(d.full_sync)
        self.assertEqual(d.cache.model_sha(),store.current('skull_tweak')['sha256'])
        await asyncio.to_thread(d.close)
