"""The v1 trainer service and a separate, administrator-only dashboard."""
import asyncio
import logging
import secrets
import time
from pathlib import Path

from aiohttp import web, WSMsgType

from . import operator, enrollment, sweeps, calibration
from .packets import MIB, Problem, decode, encode, identifier, require, sha, uid, utc
from .storage import ROOT, audit
from .training import rollback, train_one

LOG=logging.getLogger('server')
API='/api/v1'
JS=web.json_response


@web.middleware
async def errors(request, handler):
    try:
        response=await handler(request)
    except Problem as e:
        response=JS({'error':str(e)},status=e.code)
    except web.HTTPException as e:
        response=JS({'error':e.reason},status=e.status)
    except Exception:
        LOG.exception('Request failed')
        response=JS({'error':'Internal error. Check server log.'},status=500)
    if not response.prepared:
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
          'Content-Security-Policy':"default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
          'Referrer-Policy':'no-referrer'})
    return response


async def body(r):
    require((r.content_length or 0)<=MIB, 'JSON too large',413)
    data=await r.read()
    require(len(data)<=MIB, 'JSON too large',413)
    return decode(data)


def bearer(r):
    scheme,_,token=r.headers.get('Authorization','').partition(' ')
    require(scheme.lower()=='bearer' and token and token.isascii(),'Authentication required',401)
    return token


def build(store,admin_token,worker=True,discord_config=None):
    app=web.Application(middlewares=[errors],client_max_size=32*MIB)
    routes=web.RouteTableDef()
    ingestion=asyncio.Semaphore(2)
    wake=asyncio.Event()
    stop=asyncio.Event()
    admin_lock=asyncio.Lock()
    discord_state={'enabled':bool(discord_config),'connected':False}
    store.recover()

    def auth(r,joining=False,hello=None,body_data=None):
        token=hello.get('trainer_token') if hello is not None else bearer(r)
        require(isinstance(token,str) and token,'Missing credentials',401)
        key=sha(token.encode())
        with store.db() as db:
            row=db.execute('SELECT c.*,t.session,s.cursor FROM credentials c LEFT JOIN trainers t ON c.owner=t.id LEFT JOIN sessions s ON s.id=t.session WHERE hash=?',
                           (key,)).fetchone()
        require(row and not row['revoked'],'Invalid or revoked trainer token',401)
        if joining:
            return key
        if hello is not None:
            require(hello.get('type')=='hello' and hello.get('device_id')==row['owner'],'Wrong websocket owner',403)
        payload=hello if hello is not None else (body_data or {})
        if 'device_id' in payload:
            require(payload['device_id']==row['owner'],'Device mismatch',403)
        session=r.headers.get('X-Session-ID') or payload.get('session_id')
        if not session and row['cursor'] and hello is None:
            session=row['session']
        require(session and session==row['session'],'Reconnect to establish a session',401)
        return row['owner'],session

    def admin(r):
        require(secrets.compare_digest(bearer(r),admin_token),'Administrator token required',403)

    @routes.get(API+'/health')
    async def health(r):
        now=utc()
        return JS({'ok':True,'protocol_version':1,'time':now,'server_time':now})

    @routes.post(API+'/trainers/register')
    @routes.post(API+'/trainers/connect')
    async def join(r):
        data=await body(r)
        if r.path.endswith('/register') and 'trainer_token' in data:
            enrollment.request_approval(store,bearer(r),data)
        key=auth(r,True)
        device=identifier(data.get('device_id'))
        name=data.get('trainer_name',data.get('display_name'))
        require(isinstance(name,str) and name.strip() and len(name)<=64 and name.isprintable(),'Invalid trainer name')
        require(str(data.get('protocol_version'))=='1','Protocol mismatch',409)
        connect=r.path.endswith('/connect')
        answer={'protocol_version':1,'device_id':device,'trainer_id':device,'display_name':name.strip(),
                'maps':list(store.profiles),'server_time':utc()}
        registration={k:data[k] for k in ('connection_date','requested_at','client_version','resolution','map_id') if k in data}
        with store.db(True) as db:
            cred=db.execute('SELECT * FROM credentials WHERE hash=?',(key,)).fetchone()
            require(cred['owner'] in (None,device),'Token already bound to another device',409)
            existing=db.execute('SELECT hash FROM credentials WHERE owner=?',(device,)).fetchone()
            require(not existing or existing['hash']==key,'Device already registered with a different token',409)
            db.execute('UPDATE credentials SET owner=? WHERE hash=?',(device,key))
            db.execute("""INSERT INTO trainers(id,name,joined,registration) VALUES(?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET name=excluded.name,registration=excluded.registration""",
                       (device,name.strip(),utc(),str(registration)[:2048]))
            if connect:
                session=uid()
                mid=data.get('map_id')
                cursor=int('display_name' in data and 'trainer_name' not in data)
                if mid is not None:
                    require(isinstance(mid,str) and mid in store.profiles,'Map not provisioned',409)
                    cfg=store.profiles[mid]
                    require(data.get('mode',cfg['spec']['mode'])==cfg['spec']['mode'],'Wrong mode',409)
                    answer.update(hero=cfg['spec']['hero'],hero_locked=True,map_id=mid,mode=cfg['spec']['mode'],
                                  fingerprint=cfg['fingerprint'],map_revision=cfg['fingerprint_body']['map_revision'],
                                  sweep_revision=sweeps.current_revision(db,mid))
                db.execute('DELETE FROM sessions WHERE id IN (SELECT session FROM trainers WHERE id=?)',(device,))
                db.execute('INSERT INTO sessions VALUES(?,?,NULL,?)',(session,mid,cursor))
                answer['session_id']=session
                db.execute("""UPDATE trainers SET session=?,connected=1,seen=?,status='{}' WHERE id=?""",
                           (session,time.time(),device))
                db.execute("UPDATE commands SET status='expired' WHERE trainer_id=? AND status IN ('pending','received')",(device,))
            audit(db,device,device,'connect' if connect else 'register')
        return JS(answer)

    @routes.post(API+'/trainers/heartbeat')
    async def beat(r):
        data=await body(r)
        return JS(operator.heartbeat(store,*auth(r,body_data=data),data))

    @routes.post(API+'/trainers/disconnect')
    async def disconnect(r):
        device,session=auth(r,body_data=await body(r))
        with store.db(True) as db:
            db.execute('UPDATE trainers SET session=NULL,connected=0 WHERE id=? AND session=?',(device,session))
        return JS({'ok':True})

    @routes.get(API+'/live')
    async def live(r):
        header_auth='Authorization' in r.headers
        if header_auth:
            device,session=auth(r)
        ws=web.WebSocketResponse(heartbeat=15,max_msg_size=16384)
        await ws.prepare(r)
        sent={}
        try:
            hello=None
            if not header_auth:
                msg=await ws.receive(timeout=5)
                require(msg.type==WSMsgType.TEXT,'Hello required')
                hello=decode(msg.data)
                device,session=auth(r,hello=hello)
            ping=time.monotonic()
            while not ws.closed:
                require(auth(r,hello=hello)==(device,session),'Session replaced',401)
                if hello and time.monotonic()-ping>4:
                    await ws.send_json({'type':'ping'})
                    ping=time.monotonic()
                for cmd in operator.pending(store,device,session):
                    cid=cmd['command_id']
                    if time.time()-sent.get(cid,0)>3:
                        await ws.send_json({'type':'command',**cmd,'command':cmd})
                        sent[cid]=time.time()
                try:
                    msg=await ws.receive(timeout=.35)
                except asyncio.TimeoutError:
                    continue
                if msg.type!=WSMsgType.TEXT:
                    break
                obj=decode(msg.data)
                require(obj.get('type')=='heartbeat' and isinstance(obj.get('data'),dict),'Use heartbeat messages')
                reply=operator.heartbeat(store,device,session,obj['data'])
                await ws.send_json({'type':'heartbeat',**reply})
                sent={k:v for k,v in sent.items() if time.time()-v<20}
        except asyncio.TimeoutError:
            await ws.close(code=1008)
        except Problem as e:
            await ws.close(code=1008,message=str(e).encode()[:100])
        finally:
            await ws.close()
        return ws

    @routes.post(API+'/commands/{cid}/ack')
    async def ack(r):
        data=await body(r)
        return JS(operator.acknowledge(store,*auth(r,body_data=data),r.match_info['cid'],data))

    def profile(data, mismatch=409):
        mid=data.get('map_id')
        require(isinstance(mid,str) and mid in store.profiles,'Map not provisioned',404)
        require(data.get('fingerprint')==store.profiles[mid]['fingerprint'],'Training profile mismatch',mismatch)
        return mid

    @routes.get(API+'/maps/{mid}')
    async def geometry(r):
        auth(r)
        mid=r.match_info['mid']
        value=r.query.get('sweep_revision')
        require(value is None or (value.isdigit() and value.isascii() and len(value)<=9 and int(value)>0),'Invalid sweep revision')
        payload=await asyncio.to_thread(sweeps.geometry_packet,store,mid,int(value) if value else None)
        decoded=decode(payload)
        return web.Response(body=payload,content_type='application/json',headers={'X-Sha256':sha(payload),
                   'X-Revision':str(decoded['revision']),'X-Sweep-Revision':str(decoded['sweep_revision'])})

    @routes.get(API+'/sweeps/assignments')
    async def sweep_assignments(r):
        device,_=auth(r)
        return JS({'assignments':await asyncio.to_thread(sweeps.assignments,store,device)})

    @routes.get(API+'/sweeps/{jid}')
    async def sweep_status(r):
        device,_=auth(r)
        return JS(await asyncio.to_thread(sweeps.job_status,store,r.match_info['jid'],device))

    @routes.post(API+'/sweeps/{jid}/claim')
    @routes.post(API+'/sweeps/{jid}/submit')
    @routes.post(API+'/sweeps/{jid}/fail')
    async def sweep_action(r):
        data=await body(r)
        device,session=auth(r,body_data=data)
        jid=r.match_info['jid']
        action=r.path.rsplit('/',1)[-1]
        if action=='claim':
            result=await asyncio.to_thread(sweeps.claim,store,jid,device,session)
        elif action=='fail':
            result=await asyncio.to_thread(sweeps.fail,store,jid,device,data.get('reason'))
        else:
            result=await asyncio.to_thread(sweeps.submit,store,jid,device,data)
        return JS(result)

    @routes.get(API+'/calibrations/assignments')
    async def calibration_assignments(r):
        device,_=auth(r)
        return JS({'assignments':await asyncio.to_thread(calibration.jobs,store,device)})

    @routes.get(API+'/calibrations/{jid}')
    async def calibration_status(r):
        device,_=auth(r)
        return JS(await asyncio.to_thread(calibration.status,store,r.match_info['jid'],device))

    @routes.post(API+'/calibrations/{jid}/claim')
    @routes.post(API+'/calibrations/{jid}/submit')
    @routes.post(API+'/calibrations/{jid}/fail')
    async def calibration_action(r):
        data=await body(r)
        device,session=auth(r,body_data=data)
        jid=r.match_info['jid'];action=r.path.rsplit('/',1)[-1]
        if action=='claim': result=await asyncio.to_thread(calibration.claim,store,jid,device,session,data.get('prepared'))
        elif action=='fail': result=await asyncio.to_thread(calibration.fail,store,jid,device,data.get('reason'))
        else: result=await asyncio.to_thread(calibration.submit,store,jid,device,session,data)
        return JS(result)

    @routes.get('/admin/calibrations/{jid}')
    async def calibration_preview(r):
        admin(r)
        return JS(await asyncio.to_thread(calibration.preview,store,r.match_info['jid']))

    @routes.get('/admin/maps/{mid}/sweeps')
    async def map_sweeps(r):
        admin(r)
        return JS(await asyncio.to_thread(sweeps.dashboard,store,r.match_info['mid']))

    @routes.get(API+'/maps/{mid}/reference')
    async def reference(r):
        auth(r)
        path=store.folder(r.match_info['mid'])/'geometry/reference.jpg'
        raw=path.read_bytes()
        _,geo=await asyncio.to_thread(sweeps.active,store,r.match_info['mid'])
        require(sha(raw)==geo['reference_sha256'],'Stored reference checksum failed',503)
        return web.Response(body=raw,content_type='image/jpeg',headers={'X-Sha256':sha(raw)})

    @routes.get(API+'/models/manifest')
    async def latest(r):
        auth(r)
        def snapshot():
            with store.layout_lock:
                mid=profile(r.query,404)
                model=store.current(mid)
                cfg=store.profiles[mid]
                url=API+'/models/'+model['id']
                return {**model,'model_id':model['id'],'download_url':url,'knowledge_url':url+'/knowledge',
                    **cfg['fingerprint_body'],'spec':cfg['spec'],'fingerprint':cfg['fingerprint']}
        return JS(await asyncio.to_thread(snapshot))

    @routes.get(API+'/models/latest')
    @routes.get(API+'/models/{vid}')
    @routes.get(API+'/models/{vid}/knowledge')
    @routes.get(API+'/knowledge/latest')
    async def download(r):
        _,session=auth(r)
        def snapshot():
            with store.layout_lock:
                with store.db() as db:
                    pinned=db.execute('SELECT * FROM sessions WHERE cursor=1 AND id=?',(session,)).fetchone()
                mid=profile(r.query,404)
                if 'vid' in r.match_info:
                    m=store.model(r.match_info['vid'])
                    require(m['map_id']==mid,'Model belongs to another profile',404)
                elif pinned and pinned['pinned'] and pinned['map_id']==mid:
                    m=store.model(pinned['pinned'])
                else:
                    m=store.current(mid)
                require(calibration.model_compatible(store,m),'Model belongs to a previous slot layout',404)
                return m
        m=await asyncio.to_thread(snapshot)
        is_model='knowledge' not in r.path
        data=await asyncio.to_thread(store.artifact,m,'models' if is_model else 'knowledge')
        return web.Response(body=data,content_type='application/octet-stream' if is_model else 'application/json',
                           headers={'X-Model-ID':m['id'],'X-Content-SHA256':sha(data),'X-Sha256':sha(data)})

    @routes.post(API+'/sync/inventory')
    async def inventory(r):
        auth(r)
        data=await body(r)
        device,session=auth(r,body_data=data)
        if 'maps' in data:
            return JS(await asyncio.to_thread(enrollment.cursor_inventory,store,device,session,data))
        ans={'missing_games':[],'missing_legacy':[],'conflicts':[],'known':[],'already_stored':[]}
        with store.db() as db:
            for group in ('games','legacy'):
                items=data.get(group,[])
                require(isinstance(items,list) and len(items)<=500,'Inventory batch limit is 500')
                for item in items:
                    require(isinstance(item,dict) and isinstance(item.get('sha256'),str)
                            and len(item['sha256'])==64 and item.get('map_id') in store.profiles,'Invalid inventory entry')
                    if group=='games':
                        key=identifier(item.get('game_id'))
                        row=db.execute('SELECT * FROM games WHERE game_id=?',(key,)).fetchone()
                    else:
                        key=item['sha256']
                        row=db.execute('SELECT * FROM games WHERE sha256=? AND trainer_id=?',(key,device)).fetchone()
                    if not row:
                        ans['missing_'+group].append(key)
                    elif row['trainer_id']!=device or row['sha256']!=item['sha256'] or row['map_id']!=item['map_id']:
                        ans['conflicts'].append(key)
                    else:
                        store.verify_game(row)
                        receipt=store.receipt(row)
                        ans['known'].append(receipt)
                        if group=='games':
                            ans['already_stored'].append(receipt)
        return JS(ans)

    @routes.post(API+'/games/start')
    async def start(r):
        o=await body(r)
        device,_=auth(r,body_data=o)
        mid=profile(o)
        vid=identifier(o.get('model_id'))
        gid=identifier(o.get('game_id'))
        require(o.get('calibration') is not True and o.get('calibration_job_id') is None,'Calibration is not training data',409)
        model=store.model(vid)
        require(model['map_id']==mid and calibration.model_compatible(store,model),'Model belongs to another map or layout',409)
        with store.db() as db:
            require(not db.execute("SELECT 1 FROM calibration_jobs WHERE device_id=? AND status='scanning'",(device,)).fetchone(),'Calibration in progress, no gameplay',409)
        with store.db(True) as db:
            db.execute('INSERT OR IGNORE INTO starts VALUES(?,?,?,?,?)',(gid,device,mid,vid,utc()))
            existing=db.execute('SELECT * FROM starts WHERE game_id=?',(gid,)).fetchone()
            require(tuple(existing)[1:4]==(device,mid,vid),'Game already claimed',409)
        return JS({'game_id':gid,'ok':True})

    @routes.post(API+'/sync/import')
    @routes.post(API+'/games/upload')
    async def upload(r):
        device,sess=auth(r)
        require(not r.headers.get('Content-Encoding'),'Send raw ZIP bytes',415)
        async with ingestion:
            try:
                data=await asyncio.wait_for(r.read(),timeout=60)
            except asyncio.TimeoutError:
                raise Problem('Upload timed out',408)
            require(sha(data)==(r.headers.get('X-Content-SHA256') or r.headers.get('X-Sha256')),'Archive checksum missing or wrong')
            require(auth(r)==(device,sess),'Stale session',401)
            try:
                if r.path.endswith('/import') and 'X-Kind' in r.headers:
                    return JS(await asyncio.to_thread(enrollment.historical_file,store,device,
                                    r.headers.get('X-Map-Id'),r.headers['X-Kind'],data))
                answer,code=await asyncio.to_thread(store.ingest,data,device,r.path.endswith('/import'),
                                                     r.headers.get('X-Game-Id'),r.headers.get('X-Map-Id'))
            except Problem as exc:
                with store.db(True) as db:
                    audit(db,device,sha(data)[:16],'invalid packet',str(exc))
                raise
        wake.set()
        return JS(answer,status=code)

    @routes.get(API+'/games/{gid}/status')
    async def status(r):
        device,_=auth(r)
        with store.db() as db:
            row=db.execute('SELECT * FROM games WHERE game_id=? AND trainer_id=?',
                           (identifier(r.match_info['gid']),device)).fetchone()
        require(row,'Unknown game',404)
        store.verify_game(row)
        return JS(store.receipt(row))

    @routes.get('/admin/state')
    async def state(r):
        admin(r)
        return JS({**await asyncio.to_thread(operator.summary,store),'discord':discord_state})

    @routes.post('/admin/{action}')
    async def manage(r):
        admin(r)
        data=await body(r)
        action=r.match_info['action']
        target=data.get('id')
        if action.startswith('calibration_'):
            async with admin_lock:
                if action=='calibration_request':
                    result=await asyncio.to_thread(calibration.request,store,data.get('map_id'),target,data.get('prepared'),data.get('weights'),data.get('reason'))
                elif action=='calibration_regenerate':
                    result=await asyncio.to_thread(calibration.regenerate,store,target,data.get('weights'))
                else:
                    require(action in ('calibration_approve','calibration_reject','calibration_cancel'),'Unknown calibration operation')
                    result=await asyncio.to_thread(calibration.review,store,target,action[12:],data.get('reason'))
            return JS(result)
        if action.startswith('sweep_'):
            async with admin_lock:
                if action=='sweep_request':
                    result=await asyncio.to_thread(sweeps.request,store,data.get('map_id'),target,data.get('reason'))
                elif action=='sweep_import':
                    result=await asyncio.to_thread(sweeps.import_scan,store,data.get('map_id'),data.get('candidate'),data.get('reason'))
                else:
                    result=await asyncio.to_thread(sweeps.review,store,target,action[6:],data.get('reason'))
            return JS(result)
        if action=='historical':
            async with admin_lock:
                answer=await asyncio.to_thread(enrollment.queue_history,store,data.get('map_id'),
                                               data.get('sha256'),data.get('reason'))
            return JS(answer)
        if action in ('approve','deny'):
            enrollment.approve(store,target,action=='approve')
            return JS({'ok':True})
        if action=='command':
            return JS({'command_id':operator.send(store,target,data.get('action'),'web',data.get('percent'))})
        if action=='provision':
            require(isinstance(data.get('label'),str) and data['label'].strip(),'Trainer label required')
            return JS({'token':store.provision(data['label'])})
        if action=='revoke':
            with store.db(True) as db:
                require(db.execute('UPDATE credentials SET revoked=1,owner=NULL WHERE owner=?',(identifier(target),)).rowcount,
                        'Trainer not bound',404)
                db.execute('UPDATE trainers SET connected=0,session=NULL WHERE id=?',(target,))
                audit(db,'admin',target,'revoked')
            return JS({'ok':True})
        if action=='backup':
            async with admin_lock:
                dest=await asyncio.to_thread(store.backup)
            return JS({'backup':dest.name})
        if action=='rollback':
            async with admin_lock:
                await asyncio.to_thread(rollback,store,target)
            return JS({'ok':True})
        await asyncio.to_thread(store.review,action,target,data.get('reason',''))
        wake.set()
        return JS({'ok':True})

    @routes.get('/')
    @routes.get('/app.js')
    @routes.get('/app.css')
    async def ui(r):
        name=r.path[1:] or 'index.html'
        return web.Response(body=(ROOT/'web'/name).read_bytes(),content_type={
            'index.html':'text/html','app.js':'text/javascript','app.css':'text/css'}[name])

    async def learner():
        while not stop.is_set():
            wake.clear()
            try:
                if await asyncio.to_thread(train_one,store):
                    continue
                await asyncio.wait_for(wake.wait(),timeout=5)
            except asyncio.TimeoutError:
                continue
            except Exception:
                LOG.exception('Worker error')
                await asyncio.sleep(3)

    async def resources(_):
        task=asyncio.create_task(learner()) if worker else None
        bot_task=None
        if discord_config:
            from .discord_feed import serve
            bot_task=asyncio.create_task(serve(store,discord_config,discord_state))
        yield
        stop.set()
        wake.set()
        if task:
            await task
        if bot_task:
            bot_task.cancel()
            await asyncio.gather(bot_task,return_exceptions=True)

    app.add_routes(routes)
    app.cleanup_ctx.append(resources)
    return app
