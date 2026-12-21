"""Operator-prepared, one-round calibration and transactional 64-slot publication."""
import base64
import copy
import io
import json
import re
import tempfile
import time
from pathlib import Path

import numpy as np

from .packets import Problem, encode, decode, sha, require, identifier, uid, utc, replay, digest_rows
from .storage import audit, write, validate_model
from .learner import DQNAgent

COUNT=64
BASE=142
WEIGHTS=dict(proximity=35,coverage=30,dispersion=25,clearance=10)
ACTIVE=('assigned','scanning','submitted')
SCHEMA="""
CREATE TABLE IF NOT EXISTS calibration_jobs(
 id TEXT PRIMARY KEY,map_id TEXT NOT NULL,device_id TEXT NOT NULL, status TEXT NOT NULL,
 base_fingerprint TEXT, base_revision INTEGER NOT NULL, created TEXT NOT NULL,updated TEXT NOT NULL,
 weights TEXT NOT NULL, reason TEXT NOT NULL, decision TEXT, payload BLOB, payload_sha TEXT,
 proposal BLOB, proposal_sha TEXT, reference BLOB, published_revision INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS one_calibration_map ON calibration_jobs(map_id)
 WHERE status IN ('assigned','scanning','submitted');
CREATE UNIQUE INDEX IF NOT EXISTS one_calibration_device ON calibration_jobs(device_id)
 WHERE status IN ('assigned','scanning','submitted');
CREATE TABLE IF NOT EXISTS layout_profiles(
 map_id TEXT PRIMARY KEY, profile BLOB NOT NULL, first_model_version INTEGER NOT NULL, first_sweep_revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS layout_history(
 map_id TEXT NOT NULL,fingerprint TEXT NOT NULL,profile BLOB NOT NULL,PRIMARY KEY(map_id,fingerprint));
CREATE TABLE IF NOT EXISTS archived_layout_games(game_id TEXT PRIMARY KEY);
"""


def weights(value=None):
    v=WEIGHTS if value is None else value
    require(isinstance(v,dict) and v.keys()==WEIGHTS.keys() and
            all(type(x) in (float,int) and np.isfinite(x) and 0<=x<=100 for x in v.values()) and sum(v.values())>0,
            'Provide four nonnegative weights, at least one positive')
    return {k:float(v[k])*100/sum(v.values()) for k in WEIGHTS}


def _job(db,jid):
    row=db.execute('SELECT * FROM calibration_jobs WHERE id=?',(identifier(jid),)).fetchone()
    require(row,'Unknown calibration',404)
    return row


def public(row):
    out={k:row[k] for k in row.keys() if k not in ('payload','reference','proposal','payload_sha')}
    out['weights']=json.loads(out['weights'])
    out['has_proposal']=row['proposal'] is not None
    out['slot_count']=COUNT
    return out


def jobs(store,device=None):
    with store.db() as db:
        if device:
            rows=db.execute("SELECT * FROM calibration_jobs WHERE device_id=? AND status IN ('assigned','scanning') ORDER BY created",(device,))
        else:
            rows=db.execute('SELECT * FROM calibration_jobs ORDER BY rowid DESC LIMIT 100')
        return [public(r) for r in rows]


def operator_reason(value, default):
    """Optional operator note; retain deterministic audit text without prompting."""
    if value is None or (isinstance(value,str) and not value.strip()):
        return default
    require(isinstance(value,str) and len(value.strip())<=500,'Invalid operator note (maximum 500 characters)')
    return value.strip()


def request(store,mid,device,prepared,weight,reason=None):
    require(isinstance(mid,str) and re.fullmatch('[a-z0-9_]{1,60}',mid),'Use a canonical map slug')
    require(prepared is True,'Operator must prepare the correct empty one-round challenge first')
    reason=operator_reason(reason,'Operator requested prepared full calibration')
    from .sweeps import current_revision
    with store.layout_lock,store.db(True) as db:
        t=db.execute('SELECT t.held,c.revoked FROM trainers t JOIN credentials c ON c.owner=t.id WHERE t.id=?',(identifier(device),)).fetchone()
        require(t and not t['held'] and not t['revoked'],'Choose an approved trainer not on hold',409)
        require(not db.execute("SELECT 1 FROM calibration_jobs WHERE (map_id=? OR device_id=?) AND status IN ('assigned','scanning','submitted')",(mid,device)).fetchone(),'Resolve existing calibration first',409)
        require(not db.execute("SELECT 1 FROM sweep_jobs WHERE (map_id=? OR device_id=?) AND status IN ('assigned','scanning','submitted')",(mid,device)).fetchone(),'Resolve existing terrain sweep first',409)
        cfg=store.profiles.get(mid)
        rev=current_revision(db,mid) if cfg else 0
        jid=uid()
        db.execute('INSERT INTO calibration_jobs(id,map_id,device_id,status,base_fingerprint,base_revision,created,updated,weights,reason) VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (jid,mid,device,'assigned',cfg['fingerprint'] if cfg else None,rev,utc(),utc(),json.dumps(weights(weight)),reason.strip()))
        audit(db,'admin',jid,'calibration assigned',mid)
        return public(_job(db,jid))


def eligible(db,row,device,session=None,leasing=False):
    require(row['device_id']==device,'Wrong calibration assignee',403)
    trainer=db.execute('SELECT t.*,c.revoked FROM trainers t JOIN credentials c ON c.owner=t.id WHERE t.id=?',(device,)).fetchone()
    require(trainer and not trainer['held'] and not trainer['revoked'],'Trainer not eligible',409)
    if session:
        require(trainer['session']==session,'Stale session',401)
    if leasing:
        status=json.loads(trainer['status'])
        require(not status.get('game_id') and not status.get('kill_latched') and status.get('status')!='killed' and not status.get('paused'),'Trainer must be idle and not held',409)
    return trainer


def status(store,jid,device):
    with store.db() as db:
        r=_job(db,jid)
        require(r['device_id']==device,'Wrong calibration assignee',403)
        return public(r)


def claim(store,jid,device,session,prepared):
    require(prepared is True,'Confirm the operator-prepared challenge before claiming')
    with store.db(True) as db:
        r=_job(db,jid)
        eligible(db,r,device,session,True)
        require(r['status'] in ('assigned','scanning'),'Calibration is not active',409)
        db.execute("UPDATE calibration_jobs SET status='scanning',updated=? WHERE id=?",(utc(),jid))
        return public(_job(db,jid))


def fail(store,jid,device,reason):
    require(isinstance(reason,str) and 2<=len(reason)<=500,'Describe the failure')
    with store.db(True) as db:
        r=_job(db,jid)
        require(r['device_id']==device,'Wrong calibration assignee',403)
        if r['status']=='failed':
            return public(r)
        require(r['status'] in ('assigned','scanning'),'Calibration is not active',409)
        db.execute("UPDATE calibration_jobs SET status='failed',updated=?,decision=? WHERE id=?",(utc(),reason,jid))
        audit(db,device,jid,'calibration failed',reason)
        return public(_job(db,jid))


def _grid(obj,key,h,w):
    a=obj.get(key)
    require(isinstance(a,list) and len(a)==h and all(isinstance(s,str) and len(s)==w and set(s)<=set('01') for s in a),'Invalid '+key)
    return np.array([list(s) for s in a])=='1'


def _jpeg(raw):
    # Validate JPEG SOF dimensions and bounded reference bytes without new image dependencies.
    require(4<=len(raw)<=400000 and raw[:2]==b'\xff\xd8' and raw[-2:]==b'\xff\xd9','Invalid reference JPEG')
    pos=2
    while pos+4<=len(raw):
        require(raw[pos]==255,'Invalid reference JPEG marker')
        while pos<len(raw) and raw[pos]==255: pos+=1
        if pos>=len(raw): break
        mark=raw[pos]; pos+=1
        if mark in (0xda,0xd9): break
        if mark in (1,*range(0xd0,0xd8)): continue
        size=int.from_bytes(raw[pos:pos+2],'big')
        require(size>=2 and pos+size<=len(raw),'Invalid JPEG segment')
        if mark in (0xc0,0xc1,0xc2):
            require(size>=8,'Invalid JPEG dimensions')
            h=int.from_bytes(raw[pos+3:pos+5],'big'); w=int.from_bytes(raw[pos+5:pos+7],'big')
            require(100<=w<=1920 and 100<=h<=1200,'Reference JPEG dimensions out of range')
            return w,h
        pos+=size
    raise Problem('Reference JPEG has no supported frame')


def validate(store,row,body):
    require(isinstance(body,dict) and body.get('map_id')==row['map_id'],'Wrong calibration map')
    require(body.get('base_fingerprint')==row['base_fingerprint'] and body.get('base_sweep_revision')==row['base_revision'],'Calibration base changed',409)
    require(all(body.get(k) is True for k in ('prepared','water_scanned','land_scanned','large_scanned','track_complete','alignment_verified')),
            'Complete all probes, track wave and alignment checks first')
    require(body.get('round_end') in ('victory','wave_empty'),'Calibration wave has not ended')
    frames=body.get('frames')
    require(type(frames) is int and 10<=frames<=10000,'At least ten usable track frames required')
    require(body.get('bloon_color') in ('purple','blue'),'Expected purple or blue calibration wave')
    frame=body.get('reference_screen')
    field=body.get('field')
    require(isinstance(frame,dict) and set(frame)=={'w','h'} and all(type(v) is int and 400<=v<=5000 for v in frame.values()),'Invalid canonical screen')
    require(isinstance(field,list) and len(field)==4 and all(type(x) is int for x in field),'Invalid field')
    x,y,right,bottom=field
    require(0<=x<right<frame['w'] and 0<=y<bottom<frame['h'] and right-x>=200 and bottom-y>=200,'Field outside screen')
    dx,dy=body.get('step_x'),body.get('step_y')
    require(type(dx) is int and type(dy) is int and 8<=dx<=100 and 8<=dy<=100,'Invalid lattice spacing')
    w=(right-x)//dx+1; h=(bottom-y)//dy+1
    require(w*h<=30000,'Calibration lattice too large')
    land,water,large,track=[_grid(body,k,h,w) for k in ('land_grid','water_grid','large_grid','track_grid')]
    require(not (land&water).any() and not (large&~land).any(),'Overlapping terrain or invalid large probe')
    require((land|water).sum()>=COUNT,'Not enough placement samples')
    points=np.argwhere(track)
    require(12<=len(points)<=w*h*.45 and max(np.ptp(points,axis=0))>=6,'Track is missing or implausibly broad')
    # Reject fragmented specks, but allow multiple paths and disconnected sections behind scenery.
    neighbour=np.zeros(track.shape,bool)
    for oy in (-1,0,1):
        for ox in (-1,0,1):
            if ox or oy:
                padded=np.pad(track,1)
                neighbour|=padded[1+oy:1+oy+h,1+ox:1+ox+w]
    require((track&neighbour).sum()>=len(points)*.85,'Track is mostly isolated detections')
    mid=row['map_id']
    cfg=store.profiles.get(mid)
    if cfg:
        from .sweeps import active
        rev,geo=active(store,mid)
        require(cfg['fingerprint']==row['base_fingerprint'] and rev==row['base_revision'],'Layout changed, request a fresh calibration',409)
        require(frame==geo['canonical']['frame'] and field==geo['field'] and dx==geo['scan']['step_x'] and dy==geo['scan']['step_y']
                and body.get('reference_sha256')==geo['reference_sha256'],'Existing map must register to its canonical reference',409)
        jpg=(store.folder(mid)/'geometry/reference.jpg').read_bytes()
        require(sha(jpg)==geo['reference_sha256'],'Stored reference checksum failed',503)
    else:
        require(row['base_fingerprint'] is None and row['base_revision']==0,'Map already created',409)
        try:
            jpg=base64.b64decode(body.get('reference_jpeg',''),validate=True)
        except (ValueError,TypeError):
            raise Problem('Invalid reference encoding') from None
        jw,jh=_jpeg(jpg)
        require(abs(jw/jh-frame['w']/frame['h'])<.02 and body.get('reference_sha256')==sha(jpg),'Reference geometry or checksum mismatch')
    return jpg


def _points(mask,field,dx,dy):
    jj,ii=np.nonzero(mask)
    return np.column_stack((field[0]+ii*dx,field[1]+jj*dy)).astype(float)


def _dist(a,b):
    return np.sqrt(((a[:,None,:]-b[None,:,:])**2).sum(axis=2))


def propose(store,row,body,weight):
    field=body['field']; dx=body['step_x']; dy=body['step_y']
    w=len(body['land_grid'][0]); h=len(body['land_grid'])
    land,water,large,track=[_grid(body,k,h,w) for k in ('land_grid','water_grid','large_grid','track_grid')]
    points=_points((land|water)&~track,field,dx,dy)
    tr=_points(track,field,dx,dy)
    # Bound pairwise scoring cost and use deterministic ordering.
    tr_score=tr[np.linspace(0,len(tr)-1,min(1200,len(tr)),dtype=int)]
    distances=np.empty(len(points)); coverage=np.empty(len(points)); nearest_track=np.empty(len(points),dtype=int)
    radius=max(dx,dy)*9
    for i in range(0,len(points),256):
        d=_dist(points[i:i+256],tr_score)
        distances[i:i+len(d)]=d.min(axis=1)
        nearest_track[i:i+len(d)]=d.argmin(axis=1)
        coverage[i:i+len(d)]=np.maximum(0,1-d/radius).sum(axis=1)
    proximity=np.exp(-distances/(max(dx,dy)*5))
    coverage/=max(1,coverage.max(initial=0))
    xy=np.rint(points).astype(int)
    cc=np.rint((xy[:,0]-field[0])/dx).astype(int); rr=np.rint((xy[:,1]-field[1])/dy).astype(int)
    padded=np.pad(land,1)
    room=sum(padded[1+oy:1+oy+h,1+ox:1+ox+w].astype(int)
             for oy in (-1,0,1) for ox in (-1,0,1) if ox or oy)
    rooms=np.where(water[rr,cc],0,np.where(large[rr,cc],8,np.minimum(room[rr,cc],7)))
    cfg=store.profiles.get(row['map_id'])
    kept=copy.deepcopy(cfg['spec']['slots']) if cfg else []
    selected=[s['xy'] for s in kept]
    for s in kept:
        r=round((s['xy'][1]-field[1])/dy); c=round((s['xy'][0]-field[0])/dx)
        require(0<=r<h and 0<=c<w and (water if s['kind']=='water' else land)[r,c]
                and (not s['large'] or large[r,c]),'Existing slot '+str(s['id'])+' no longer valid; preserve layout and rescan',409)
    available=np.ones(len(points),bool)
    if selected:
        nearest=np.full(len(points),np.inf)
        for s in selected: nearest=np.minimum(nearest,np.linalg.norm(points-s,axis=1))
        available &= nearest>0
    else:
        nearest=np.full(len(points),max(dx,dy)*12)
    require(len(points)>=COUNT-len(kept),'Not enough non-track placement samples')
    track_load=np.zeros(len(tr_score),float)
    for pos in selected:
        track_load+=np.maximum(0,1-np.linalg.norm(tr_score-pos,axis=1)/radius)
    weight=weights(weight)
    # Reserve some new water and large positions if terrain supports them; never force invalid slots.
    while len(kept)<COUNT:
        space=.5*np.minimum(nearest/(max(dx,dy)*7),1)+.5/(1+track_load[nearest_track])
        score=weight['proximity']*proximity+weight['coverage']*coverage+weight['dispersion']*space+weight['clearance']*(rooms/8)
        water_quota=min(8,int(water.sum()))
        large_quota=min(8,int(large.sum()))
        unmet_water=sum(s['kind']=='water' for s in kept)<water_quota
        unmet_large=sum(s['large'] for s in kept)<large_quota
        # Eligibility relaxes spacing only; never duplicate or use unverified terrain.
        choice=None
        for category in ([water[rr,cc]] if unmet_water else [])+([large[rr,cc]] if unmet_large else [])+[np.ones(len(points),bool)]:
            for sep in (4,3,2,1):
                valid=available&category&(nearest>=min(dx,dy)*sep)
                if valid.any():
                    choice=int(np.argmax(np.where(valid,score,-np.inf)));break
            if choice is not None:break
        require(choice is not None,'Not enough distinct placement sites for 64 slots')
        j=choice;r,c=rr[j],cc[j];x,y=xy[j].tolist()
        big=bool(large[r,c] and unmet_large and not water[r,c])
        kept.append(dict(id=len(kept),xy=[x,y],u=(x-field[0])/(field[2]-field[0]),v=(y-field[1])/(field[3]-field[1]),
                         kind='water' if water[r,c] else 'land',large=big,room=int(rooms[j])))
        available[j]=False
        nearest=np.minimum(nearest,np.linalg.norm(points-xy[j],axis=1))
        track_load+=np.maximum(0,1-np.linalg.norm(tr_score-xy[j],axis=1)/radius)
    # Global aim: approximate firing-ray coverage; individual targets are alternative aims.
    targets=tr[np.linspace(0,len(tr)-1,min(180,len(tr)),dtype=int)]
    scores=[]
    for s in kept:
        origin=np.asarray(s['xy']); rays=targets-origin; norms=np.maximum(np.linalg.norm(rays,axis=1),1)
        rays=rays/norms[:,None]; delta=tr_score-origin
        dot=delta@rays.T
        perp=np.abs(delta[:,0,None]*rays[None,:,1]-delta[:,1,None]*rays[None,:,0])
        scores.append(((dot>=0)&(perp<=max(dx,dy)*1.3)).sum(axis=0))
    scores=np.asarray(scores)
    aim=targets[int(np.argmax(scores.sum(axis=0)))].astype(int).tolist()
    per=[targets[int(np.argmax(v))].astype(int).tolist() for v in scores]
    safe_points=_points(land&~track,field,dx,dy)
    require(len(safe_points)>0,'No safe land click')
    safe_distance=np.min(_dist(safe_points,np.asarray([s['xy'] for s in kept])),axis=1)
    safe=safe_points[int(np.argmax(safe_distance))].astype(int).tolist()
    ordinary=[s for s in kept if not s['large']]; big=[s for s in kept if s['large']]
    scan={k:body[k] for k in ('land_grid','water_grid','large_grid','track_grid','step_x','step_y')}
    scan.update(slug=row['map_id'],water_scanned=True,scanned=utc(),step=dx,grid_cells=w*h,
                valid_land_cells=int(land.sum()),valid_water_cells=int(water.sum()),path_cells=int(track.sum()),
                slots=[s['xy'] for s in ordinary],slot_kinds=[s['kind'] for s in ordinary],room=[s['room'] for s in ordinary],
                big_slots=[s['xy'] for s in big],aim=[per[s['id']] for s in ordinary],big_aim=[per[s['id']] for s in big],
                safe_click=safe,canonical_slots=kept,dartling_spot=aim,slot_aim=per,
                track_frames=body['frames'],bloon_color=body['bloon_color'])
    canonical=dict(frame=body['reference_screen'],made=utc(),made_by=row['device_id'],
                   info={k:scan[k] for k in ('slots','slot_kinds','room','big_slots','aim','big_aim','safe_click','canonical_slots','dartling_spot','slot_aim')})
    # Preserve the existing reference metadata for registration; the new reference is a reduced full frame.
    if cfg:
        from .sweeps import active
        _,old=active(store,row['map_id'])
        canonical['ref']=old['canonical'].get('ref',{})
    else:
        jw,jh=_jpeg(base64.b64decode(body['reference_jpeg']));canonical['ref']=dict(w=jw,h=jh,scale=jw/body['reference_screen']['w'])
    return dict(field=field,reference_sha256=body['reference_sha256'],canonical=canonical,scan=scan)


def submit(store,jid,device,session,body):
    payload=encode({k:v for k,v in body.items() if k not in ('device_id','session_id')})
    digest=sha(payload)
    with store.layout_lock:
        with store.db() as db:
            row=_job(db,jid)
            eligible(db,row,device,session)
            if row['payload'] is not None:
                require(row['payload_sha']==digest,'Calibration already submitted with different data',409)
                return public(row)
            require(row['status']=='scanning','Claim calibration before submitting',409)
        jpg=validate(store,row,body)
        geo=propose(store,row,body,json.loads(row['weights']))
        raw=encode(geo)
        with store.db(True) as db:
            r=_job(db,jid)
            require(r['status']=='scanning','Calibration cancelled',409)
            eligible(db,r,device,session)
            db.execute("UPDATE calibration_jobs SET status='submitted',updated=?,payload=?,payload_sha=?,proposal=?,proposal_sha=?,reference=? WHERE id=?",
                       (utc(),payload,digest,raw,sha(raw),jpg,jid))
            audit(db,device,jid,'calibration submitted')
            return public(_job(db,jid))


def preview(store,jid):
    with store.db() as db:
        row=_job(db,jid);out=public(row)
        if row['proposal'] is not None:
            require(sha(row['proposal'])==row['proposal_sha'],'Proposal checksum failed',503)
            require(row['payload'] is not None and sha(row['payload'])==row['payload_sha'],
                    'Calibration evidence checksum failed',503)
            geo=decode(row['proposal'])
            require(row['reference'] is not None and sha(row['reference'])==geo['reference_sha256'],
                    'Reference checksum failed',503)
            evidence=decode(row['payload'])
            scan=geo['scan']
            # New slots already exclude track cells. Retained slots may coincide
            # with a rasterized centerline (e.g. quantization or an overpass).
            # Flag for visual review; never move or discard learned slot IDs.
            x,y,_,_=geo['field'];dx,dy=scan['step_x'],scan['step_y']
            track=scan['track_grid']
            overlaps=[]
            for slot in scan['canonical_slots']:
                c=round((slot['xy'][0]-x)/dx);r=round((slot['xy'][1]-y)/dy)
                if 0<=r<len(track) and 0<=c<len(track[r]) and track[r][c]=='1':
                    overlaps.append(slot['id'])
            out['track_review']=dict(round_end=evidence['round_end'],bloon_color=evidence['bloon_color'],
                                     usable_frames=evidence['frames'],slot_track_overlaps=overlaps)
            out['geometry']=geo
            out['reference_image']='data:image/jpeg;base64,'+base64.b64encode(row['reference']).decode()
        return out


def regenerate(store,jid,weight):
    w=weights(weight)
    with store.layout_lock:
        with store.db() as db:
            row=_job(db,jid)
            require(row['status']=='submitted','Calibration not awaiting review',409)
            require(sha(row['payload'])==row['payload_sha'],'Calibration checksum failed',503)
        geo=propose(store,row,decode(row['payload']),w)
        raw=encode(geo)
        with store.db(True) as db:
            require(_job(db,jid)['status']=='submitted','Calibration no longer pending',409)
            db.execute('UPDATE calibration_jobs SET weights=?,proposal=?,proposal_sha=?,updated=? WHERE id=?',(json.dumps(w),raw,sha(raw),utc(),jid))
        return preview(store,jid)


def build_profile(template,mid,geo,revision,seed_hash):
    cfg=copy.deepcopy(template)
    spec=cfg['spec']; fingerprint=cfg['fingerprint_body']
    slots=geo['scan']['canonical_slots']
    for k,v in dict(map_id=mid,n_actions=BASE+28*COUNT).items():
        spec[k]=v;fingerprint[k]=v
    spec.update(slots=slots,geometry_sha256=seed_hash)
    fingerprint.update(map_revision=revision,slots=[[round(s['u'],6),round(s['v'],6)] for s in slots])
    cfg['spec_sha256']=sha(encode(spec));cfg['fingerprint']=sha(encode(fingerprint))
    return cfg


def migrate(store,old,cfg,td):
    """Retain exact old coordinates and action meaning. New slots have no historical visits."""
    mid=old['map_id']; oldcfg=store.profiles[mid]
    agent=DQNAgent(cfg['spec']['obs_dim'],cfg['spec']['n_actions'],cfg['agent'],np.random.default_rng(67))
    rows={}
    if old:
        oldpath=Path(td)/'old.npz';write(oldpath,store.artifact(old,'models'))
        a=validate_model(oldpath,oldcfg)
        mapping=np.r_[np.arange(BASE),BASE+(np.arange(28)[:,None]*64+np.arange(32)[None,:]).ravel()]
        for src,dst in ((a.net,agent.net),(a.target,agent.target)):
            for i in (0,1):
                dst.W[i][:]=src.W[i];dst.b[i][:]=src.b[i]
            # Occupied fraction is now /64 instead of /32. Retain equivalent Q values.
            dst.W[0][6]*=2
            dst.W[-1][:,mapping]=src.W[-1]
            dst.b[-1][mapping]=src.b[-1]
        agent.episodes=a.episodes;agent.updates=a.updates;agent.env_steps=a.env_steps
        agent.eps_origin=agent.episodes
        # Intentional fresh Adam moments for the changed parametrization.
        rows=replay(store.artifact(old,'replays'),oldcfg['spec'],True)
        rows['s']=rows['s'].copy();rows['s2']=rows['s2'].copy()
        rows['s'][:,6]*=.5;rows['s2'][:,6]*=.5
        rows['a']=mapping[rows['a']].astype(np.int32)
        mask=np.zeros((len(rows['a']),1934),bool);mask[:,mapping]=rows['m2'];rows['m2']=mask
        n=len(rows['a']);agent.replay.n=n;agent.replay.i=n%agent.replay.cap
        for key,v in rows.items():getattr(agent.replay,key)[:n]=v
        from .reward_only import clean
        k=clean(decode(store.artifact(old,'knowledge')))
        av=k.get('action_visits',{}).get('counts',{})
        k['action_visits']={'n':1934,'counts':{str(int(mapping[int(i)])):v for i,v in av.items() if str(i).isdigit() and int(i)<len(mapping)}}
    else:
        k={'hero_trained':cfg['spec']['hero'],'games':{'n':0},'score_log':[],'action_visits':{'n':1934,'counts':{}}}
    model=Path(td)/'new.npz';rp=Path(td)/'replay.npz'
    agent.save(str(model),str(rp));validate_model(model,cfg)
    return model.read_bytes(),encode(k),rp.read_bytes(),agent,rows


def review(store,jid,action,reason=None):
    require(action in ('approve','reject','cancel'),'Unknown calibration operation')
    reason=operator_reason(reason,dict(approve='Operator approved calibration',
        reject='Operator rejected calibration',cancel='Operator cancelled calibration')[action])
    from .sweeps import current_revision
    with store.layout_lock:
        with store.db() as db:
            row=_job(db,jid)
            if action=='approve' and row['status']=='published':return public(row)
            if action!='approve':
                require((action=='cancel' and row['status'] in ('assigned','scanning')) or
                        (action=='reject' and row['status']=='submitted'),'Calibration cannot be changed',409)
            else:
                require(row['status']=='submitted','Calibration not awaiting review',409)
                eligible(db,row,row['device_id'])
        if action!='approve':
            with store.db(True) as db:
                db.execute('UPDATE calibration_jobs SET status=?,updated=?,decision=? WHERE id=?',('cancelled' if action=='cancel' else 'rejected',utc(),reason,jid))
                audit(db,'admin',jid,'calibration '+('cancelled' if action=='cancel' else 'rejected'),reason)
                return public(_job(db,jid))
        mid=row['map_id'];cfg=store.profiles.get(mid)
        require(sha(row['proposal'])==row['proposal_sha'] and sha(row['payload'])==row['payload_sha'],'Proposal checksum failed',503)
        geo=decode(row['proposal']);raw=encode(geo)
        require(sha(row['reference'])==geo['reference_sha256'],'Reference checksum failed',503)
        with store.db() as db:
            require((cfg['fingerprint'] if cfg else None)==row['base_fingerprint'] and (current_revision(db,mid) if cfg else 0)==row['base_revision'],'Calibration stale',409)
            require(not db.execute("SELECT 1 FROM games WHERE map_id=? AND state IN ('queued','training')",(mid,)).fetchone(),'Wait for queued games to finish before publishing',409)
            for t in db.execute('SELECT status FROM trainers WHERE connected=1 AND seen>?',(time.time()-18,)):
                s=json.loads(t[0])
                require(s.get('map_id')!=mid or not s.get('game_id'),'Wait for active games on this map to finish',409)
        rev=row['base_revision']+1
        new_layout=not cfg or len(cfg['spec']['slots'])!=COUNT
        old=store.current(mid) if cfg else None
        if not new_layout:
            # Already 64: immutable slot layout; only terrain/track refresh.
            require(geo['scan']['canonical_slots']==cfg['spec']['slots'],'Slot layout differs',409)
            with store.db(True) as db:
                db.execute('INSERT INTO sweep_revisions VALUES(?,?,?,?,?,?,?)',(mid,rev,raw,sha(raw),jid,utc(),reason))
                db.execute("UPDATE calibration_jobs SET status='published',updated=?,decision=?,published_revision=? WHERE id=?",(utc(),reason,rev,jid))
                return public(_job(db,jid))
        template=cfg or next(iter(store.profiles.values()))
        profile=build_profile(template,mid,geo,(cfg['fingerprint_body']['map_revision']+1 if cfg else 1),cfg['spec']['geometry_sha256'] if cfg else sha(raw))
        with tempfile.TemporaryDirectory(dir=store.home) as td:
            if old:
                model,k,replays,agent,rows=migrate(store,old,profile,td)
            else:
                agent=DQNAgent(profile['spec']['obs_dim'],profile['spec']['n_actions'],profile['agent'],np.random.default_rng())
                # New map: no training samples or weights from another map.
                p=Path(td)/'model.npz';r=Path(td)/'replay.npz';agent.save(str(p),str(r))
                validate_model(p,profile);model=p.read_bytes();replays=r.read_bytes();rows={}
                k=encode({'hero_trained':profile['spec']['hero'],'games':{'n':0},'score_log':[],'action_visits':{'n':1934,'counts':{}}})
        dest=store.home/'maps'/mid
        version=old['version']+1 if old else 1;vid=uid()
        for sub,ext,data in [('models','.npz',model),('replays','.npz',replays),('knowledge','.json',k)]:
            write(dest/sub/(vid+ext),data)
        if not cfg:
            write(dest/'geometry/geometry.json',raw);write(dest/'geometry/reference.jpg',row['reference'])
            write(dest/'geometry/profile.json',encode(profile));write(dest/'placements/slots.json',encode(profile['spec']['slots']))
        write(dest/'placements'/('layout-'+str(profile['fingerprint_body']['map_revision'])+'.json'),encode(profile['spec']['slots']))
        # The DB is authoritative for the active profile and checkpoint; seed files remain immutable.
        with store.db(True) as db:
            r=_job(db,jid);require(r['status']=='submitted','Calibration cancelled',409);eligible(db,r,r['device_id'])
            if old:
                require(db.execute('SELECT current FROM maps WHERE id=?',(mid,)).fetchone()[0]==old['id'],'Model changed',409)
                db.execute('INSERT OR IGNORE INTO layout_history VALUES(?,?,?)',(mid,cfg['fingerprint'],encode(cfg)))
                db.execute('INSERT OR IGNORE INTO archived_layout_games SELECT game_id FROM games WHERE map_id=? AND state=\'held\'',(mid,))
                db.execute('UPDATE maps SET fingerprint=?,current=? WHERE id=?',(profile['fingerprint'],vid,mid))
            else:
                db.execute('INSERT INTO maps VALUES(?,?,?)',(mid,profile['fingerprint'],vid))
            db.execute('INSERT INTO layout_profiles VALUES(?,?,?,?) ON CONFLICT(map_id) DO UPDATE SET profile=excluded.profile,first_model_version=excluded.first_model_version,first_sweep_revision=excluded.first_sweep_revision',
                       (mid,encode(profile),version,rev))
            db.execute('INSERT INTO models VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (vid,mid,version,sha(model),sha(k),len(rows['a']) if rows else 0,agent.updates,agent.episodes,None,'calibration '+jid,utc(),old['id'] if old else None,sha(replays)))
            if rows:db.executemany('INSERT OR IGNORE INTO transitions VALUES(?,?)',((mid,h) for h in digest_rows(rows)))
            db.execute('INSERT INTO sweep_revisions VALUES(?,?,?,?,?,?,?)',(mid,rev,raw,sha(raw),jid,utc(),reason))
            db.execute('UPDATE sessions SET pinned=NULL WHERE map_id=?',(mid,))
            db.execute("UPDATE calibration_jobs SET status='published',updated=?,decision=?,published_revision=? WHERE id=?",(utc(),reason,rev,jid))
            audit(db,'admin',mid,'64-slot layout published',vid)
        store.profiles[mid]=profile
        return preview(store,jid)


def model_compatible(store,model):
    with store.db() as db:
        row=db.execute('SELECT first_model_version FROM layout_profiles WHERE map_id=?',(model['map_id'],)).fetchone()
        return row is None or model['version']>=row[0]
