"""Session-scoped, expiring operator requests shared by Discord and HTTP."""
import json
import time
from datetime import datetime, timedelta, timezone

from .packets import encode, identifier, number, require, uid, utc
from .storage import audit

ACTIONS={'stop','resume','skip_round','kill_switch','clear_kill','sync','exploration'}
ALLOWED={'status','game_id','map_id','model_id','round','lives','money','exploration','pending_uploads',
         'task','error','kill_latched','calibration','reward','elapsed','tower_count','paused','sync_state',
         'map_revision','sweep_revision','alignment_status','alignment_rms','disabled_slots','calibration_job_id','calibration_phase','calibration_detail'}


def online(t):
    return bool(t['connected'] and time.time()-t['seen']<=18)


def locked(status):
    return bool(status.get('kill_latched') or status.get('status')=='killed')


def can_skip_round(status):
    game=status.get('game_id')
    return (isinstance(game,str) and bool(game.strip()) and
            status.get('status') in ('playing','running','waiting') and
            not status.get('paused') and not locked(status))


def public_trainer(t):
    status=json.loads(t['status'])
    connected=online(t)
    return dict(id=t['id'],name=t['name'],seen=t['seen'],online=connected,held=bool(t['held']),
                status=status,can_skip_round=connected and can_skip_round(status))


def send(store,target,action,operator,percent=None,expected=None):
    require(action in ACTIONS,'Unknown action')
    params={}
    if action=='exploration':
        require(number(percent,0,100),'Exploration must be 0–100 percent')
        params['percent']=percent
    with store.db(True) as db:
        t=db.execute('SELECT * FROM trainers WHERE id=?',(identifier(target),)).fetchone()
        require(t and online(t),'Trainer offline. Use local F10 if needed.',409)
        require(expected is None or t['session']==expected,'Session changed. Refresh first.',409)
        status=json.loads(t['status'])
        if action in ('resume','stop','skip_round'):
            require(not locked(status),'Clear kill switch first',409)
        if action=='resume':
            require(status.get('paused') or status.get('status')=='paused','Trainer is not paused',409)
        if action=='skip_round':
            require(can_skip_round(status),'Trainer is not playing',409)
            params['game_id']=status['game_id']
        if action=='clear_kill':
            require(locked(status),'Kill switch is not latched',409)
        now=datetime.now(timezone.utc)
        expiry=(now+timedelta(seconds=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        if action=='kill_switch':
            db.execute("""UPDATE commands SET status='expired' WHERE trainer_id=?
                       AND status IN ('pending','received')""",(target,))
        else:
            require(not db.execute("""SELECT 1 FROM commands WHERE trainer_id=? AND session_id=?
                    AND status IN ('pending','received') AND expires_at>?""",(target,t['session'],utc())).fetchone(),
                    'Awaiting acknowledgement',409)
        cid=uid()
        db.execute('INSERT INTO commands VALUES(?,?,?,?,?,?,?,?,?,?)',
            (cid,target,t['session'],operator,action,json.dumps(params),utc(),expiry,'pending',''))
        audit(db,operator,target,action,cid)
        return cid


def heartbeat(store,trainer,session,data):
    status={k:v for k,v in data.items() if k in ALLOWED}
    if 'state' in data:
        status['status']='killed' if data.get('kill_latched') else 'paused' if data.get('paused') else 'playing' if data.get('game_id') else 'ready'
        status['model_id']=data.get('active_model_id')
        status['pending_uploads']=data.get('outstanding_uploads',0)
        if status.get('exploration') is None:
            status.pop('exploration',None)
    require(len(encode(status))<=4096 and all(isinstance(v,(int,float,str,bool,type(None)))
             for v in status.values()),'Invalid telemetry')
    if 'exploration' in status:
        require(number(status['exploration'],0,100),'Invalid exploration')
    # A terminal calibration may still be cached on an idle discovery client.
    # Keep its connection alive without turning an unknown map into a playable profile.
    from .calibration import public as calibration_public,jobs
    calibration_status=None
    with store.db(True) as db:
        jid=status.get('calibration_job_id')
        job=db.execute('SELECT * FROM calibration_jobs WHERE id=? AND device_id=?',
                       (jid,trainer)).fetchone() if isinstance(jid,str) else None
        if job:
            calibration_status=calibration_public(job)
        if status.get('map_id') and status['map_id'] not in store.profiles:
            require(not status.get('game_id'),'Unknown map',409)
            active=db.execute("SELECT 1 FROM calibration_jobs WHERE map_id=? AND device_id=? AND status IN ('assigned','scanning','submitted')",
                              (status['map_id'],trainer)).fetchone()
            if not active:
                require(job and job['map_id']==status['map_id'],'Unknown map',409)
                status['map_id']=None
        if status.get('game_id'):
            # Real game telemetry wins over stale calibration decorations.
            for field in ('calibration_job_id','calibration_phase','calibration_detail'):
                status.pop(field,None)
        require(db.execute('UPDATE trainers SET seen=?,status=?,connected=1 WHERE id=? AND session=?',
             (time.time(),json.dumps(status),trainer,session)).rowcount,'Stale session',401)
        # Cancel undelivered skip requests if the game ended, changed, or became held.
        for row in db.execute("SELECT command_id,params FROM commands WHERE trainer_id=? AND session_id=? AND action='skip_round' AND status='pending'",(trainer,session)).fetchall():
            if not can_skip_round(status) or json.loads(row['params']).get('game_id')!=status.get('game_id'):
                db.execute("UPDATE commands SET status='expired',reason='Game no longer eligible' WHERE command_id=?",(row['command_id'],))
    commands=pending(store,trainer,session)
    from .sweeps import assignments,current_revision
    with store.db() as db:
        joined=db.execute('SELECT map_id FROM sessions WHERE id=?',(session,)).fetchone()
        sweep_rev=current_revision(db,joined['map_id']) if joined and joined['map_id'] else None
    return {'ok':True,'calibration_status':calibration_status,'calibration_assignments':jobs(store,trainer),'commands':commands,'pending_commands':commands,'server_time':utc(),
            'sweep_assignments':assignments(store,trainer),'current_sweep_revision':sweep_rev}


def pending(store,trainer,session):
    with store.db() as db:
        t=db.execute('SELECT status FROM trainers WHERE id=? AND session=?',(trainer,session)).fetchone()
        if not t:
            return []
        status=json.loads(t['status'])
        rows=db.execute("""SELECT commands.* FROM commands JOIN trainers ON trainers.id=commands.trainer_id
            WHERE trainer_id=? AND session_id=? AND trainers.session=session_id
            AND commands.status='pending' AND expires_at>? ORDER BY issued_at""",(trainer,session,utc()))
        return [{**dict(r),'id':r['command_id'],'device_id':trainer,'action':'kill' if r['action']=='kill_switch' else r['action'],
                 'params':json.loads(r['params'])} for r in rows
                if r['action']!='skip_round' or (can_skip_round(status) and
                   json.loads(r['params']).get('game_id')==status.get('game_id'))]


def acknowledge(store,trainer,session,cid,data):
    status=data.get('status',data.get('result'))
    timed_out=status=='timed_out'
    if timed_out:
        status='failed'
    require(status in ('received','applied','rejected','failed'),'Bad acknowledgement')
    with store.db(True) as db:
        row=db.execute('SELECT * FROM commands WHERE trainer_id=? AND session_id=? AND command_id=?',
                       (trainer,session,identifier(cid))).fetchone()
        require(row,'Unknown command',404)
        if row['status']==status:
            return {'status':status}
        require((timed_out or row['expires_at']>utc()) and row['status'] in ('pending','received'),'Expired or final command',409)
        db.execute('UPDATE commands SET status=?,reason=? WHERE command_id=?',(status,str(data.get('reason',''))[:220],cid))
        audit(db,trainer,cid,status)
    return {'status':status}


def summary(store):
    with store.db() as db:
        def data(sql):
            return list(map(dict,db.execute(sql)))
        requests=data('SELECT device_id,name,requested FROM applicants')
        history=data('SELECT * FROM history_files ORDER BY rowid DESC LIMIT 100')
        trainers=[public_trainer(t) for t in db.execute('SELECT * FROM trainers ORDER BY name')]
        games=data("""SELECT g.*,t.name,sm.sweep_revision,sm.alignment_verified FROM games g JOIN trainers t ON g.trainer_id=t.id LEFT JOIN sweep_game_meta sm ON sm.game_id=g.game_id
                    ORDER BY g.rowid DESC LIMIT 150""")
        held=data("""SELECT g.*,t.name,sm.sweep_revision,sm.alignment_verified FROM games g JOIN trainers t ON g.trainer_id=t.id LEFT JOIN sweep_game_meta sm ON sm.game_id=g.game_id
                     WHERE state='held' ORDER BY g.rowid DESC""")
        for g in games+held:
            g['evidence']=json.loads(g['evidence'])
        models=data('SELECT * FROM models ORDER BY rowid DESC LIMIT 100')
        totals=data("""SELECT map_id, count(*) as games,sum(outcome='victory') as wins,
                    avg(rounds_done) as avg_rounds,max(rounds_done) as best,avg(reward) as avg_reward
                    FROM games WHERE state='trained' AND legacy=0 GROUP BY map_id""")
        audit_log=data('SELECT * FROM audit ORDER BY rowid DESC LIMIT 50')
        queue=data("SELECT state,count(*) as n FROM games GROUP BY state")
        legacy_sweeps=data("SELECT id,map_id,device_id,status FROM sweep_jobs WHERE status IN ('assigned','scanning','submitted')")
        commands=data("""SELECT command_id,trainer_id,action,issued_at,expires_at,status,reason FROM commands
                       ORDER BY rowid DESC LIMIT 25""")
        for cmd in commands:
            if cmd['status'] in ('pending','received') and cmd['expires_at']<utc():
                cmd['status']='timed out'
    maps=[]
    for mid,cfg in list(store.profiles.items()):
        model=store.current(mid)
        k=json.loads(store.artifact(model,'knowledge'))
        maps.append(dict(map_id=mid,mode=cfg['spec']['mode'],hero=cfg['spec']['hero'],model=model,
                   slots=cfg['spec']['slots'],scores=k.get('score_log',[]),placements=k.get('placement_counts',{}),
                   placement_slots=k.get('placement_slot_counts',{})))
    from .calibration import jobs, model_compatible
    for model in models: model['compatible']=model_compatible(store,model)
    return dict(calibrations=jobs(store),legacy_sweeps=legacy_sweeps,maps=maps,requests=requests,history=history,trainers=trainers,games=games,held=held,models=models,totals=totals,audit=audit_log,
                commands=commands,queue=queue,server_time=utc())
