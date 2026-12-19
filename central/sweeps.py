"""Canonical terrain sweeps. Slot identity/reference and the model fingerprint never change here."""
import base64
import copy
import json
from .packets import encode, decode, sha, require, identifier, uid, utc
from .storage import audit, serialized

def _read(store,mid,db,revision=None):
    root=store.folder(mid)
    row=db.execute('SELECT * FROM sweep_revisions WHERE map_id=? '+(
        'ORDER BY revision DESC LIMIT 1' if revision is None else 'AND revision=?'),
        (mid,) if revision is None else (mid,revision)).fetchone()
    if row:
        raw=row['geometry']
        require(sha(raw)==row['sha256'],'Stored sweep checksum failed',503)
        return row['revision'],decode(raw)
    require(revision in (None,1),'Unknown sweep revision',404)
    raw=(root/'geometry/geometry.json').read_bytes()
    require(sha(raw)==store.profiles[mid]['spec']['geometry_sha256'],'Seed geometry checksum failed',503)
    return 1,decode(raw)


def active(store,mid,revision=None):
    with store.db() as db:
        return _read(store,mid,db,revision)


def current_revision(db,mid):
    return db.execute('SELECT coalesce(max(revision),1) FROM sweep_revisions WHERE map_id=?',(mid,)).fetchone()[0]


@serialized
def geometry_packet(store,mid,revision=None):
    rev,geo=active(store,mid,revision)
    cfg=store.profiles[mid]
    with store.db() as db:
        layout=db.execute('SELECT first_sweep_revision FROM layout_profiles WHERE map_id=?',(mid,)).fetchone()
    require(not layout or rev>=layout[0],'Sweep belongs to a previous slot layout',409)
    x,y,x1,y1=geo['field']
    spec=cfg['spec']
    return encode({'spec':spec,'fingerprint':cfg['fingerprint'],'geometry':geo,
        **cfg['fingerprint_body'],'slots':[{**s,'i':s['id']} for s in spec['slots']],
        'revision':cfg['fingerprint_body']['map_revision'],'sweep_revision':rev,
        'active_geometry_sha256':sha(encode(geo)),
        'reference_screen':geo['canonical']['frame'],'field':{'left':x,'top':y,'width':x1-x,'height':y1-y},
        'reference_url':'/api/v1/maps/'+mid+'/reference'})


def _stats(scan):
    land=scan['land_grid']
    water=scan['water_grid']
    l=sum(row.count('1') for row in land)
    w=sum(row.count('1') for row in water)
    return dict(rows=len(land),cols=len(land[0]),land=l,water=w,
                unplaceable=len(land)*len(land[0])-l-w)


def _diff(old,new):
    return sum(a!=b or c!=d for ar,br,cr,dr in zip(old['land_grid'],new['land_grid'],
        old['water_grid'],new['water_grid']) for a,b,c,d in zip(ar,br,cr,dr))


def _candidate(store,mid,base_revision,geo,body):
    require(isinstance(body,dict),'Sweep must be an object')
    cfg=store.profiles[mid]
    base=geo['scan']
    require(body.get('map_id')==mid and body.get('fingerprint')==cfg['fingerprint']
            and type(body.get('map_revision')) is int
            and body['map_revision']==cfg['fingerprint_body']['map_revision']
            and type(body.get('base_sweep_revision')) is int and body['base_sweep_revision']==base_revision,
            'Sweep profile or base revision changed',409)
    require(body.get('reference_sha256')==geo['reference_sha256'] and body.get('field')==geo['field']
            and body.get('reference_screen')==geo['canonical']['frame'],
            'Sweep must be registered to the original reference frame',409)
    require(body.get('step_x')==base['step_x'] and body.get('step_y')==base['step_y'],
            'Sweep lattice must match the reference lattice',409)
    require(body.get('water_scanned') is True,'Both terrain probes must be completed')
    source=body.get('source','')
    require(isinstance(source,str) and 1<=len(source.strip())<=300,'Describe sweep provenance')
    land,water=body.get('land_grid'),body.get('water_grid')
    height=len(base['land_grid'])
    width=len(base['land_grid'][0])
    for grid in (land,water):
        require(isinstance(grid,list) and len(grid)==height and
                all(isinstance(row,str) and len(row)==width and set(row)<=set('01') for row in grid),
                'Sweep grid dimensions/encoding must match the binary reference grid')
    require(not any(a==b=='1' for ar,br in zip(land,water) for a,b in zip(ar,br)),
            'Land and water overlap')
    # Every canonical slot must still have the same terrain at its nearest lattice cell.
    # This version cannot move/relabel a slot or change a large-tower action's meaning.
    x0,y0=geo['field'][:2]
    for slot in cfg['spec']['slots']:
        x,y=slot['xy']
        col=round((x-x0)/base['step_x'])
        row=round((y-y0)/base['step_y'])
        mask=water if slot['kind']=='water' else land
        require(0<=row<height and 0<=col<width and mask[row][col]=='1',
                'Sweep conflicts with canonical slot '+str(slot['id'])+'; layout migration required',409)
    new=copy.deepcopy(geo)
    scan=new['scan']
    scan.update(land_grid=land,water_grid=water,water_scanned=True,scanned=utc())
    stats=_stats(scan)
    scan.update(valid_land_cells=stats['land'],valid_water_cells=stats['water'],grid_cells=height*width)
    # The original path count and aim points are reference metadata, not newly measured by this sweep.
    return new,source.strip(),_diff(base,scan)


def _public(row):
    obj={k:row[k] for k in row.keys() if k not in ('candidate','payload_sha256')}
    obj['has_candidate']=row['candidate'] is not None
    return obj


def _job(db,jid):
    row=db.execute('SELECT * FROM sweep_jobs WHERE id=?',(identifier(jid),)).fetchone()
    require(row,'Unknown sweep request',404)
    return row


def _reason(value):
    require(isinstance(value,str) and 2<=len(value.strip())<=500,'Record a reason (2-500 characters)')
    return value.strip()


def _available(db,mid):
    require(not db.execute("SELECT 1 FROM calibration_jobs WHERE map_id=? AND status IN ('assigned','scanning','submitted')",(mid,)).fetchone(),'Resolve the existing calibration first',409)
    require(not db.execute("SELECT 1 FROM sweep_jobs WHERE map_id=? AND status IN ('assigned','scanning','submitted')",(mid,)).fetchone(),
            'Resolve the existing sweep for this map first',409)


def request(store,mid,device,reason):
    store.folder(mid)
    device=identifier(device)
    reason=_reason(reason)
    with store.db(True) as db:
        _available(db,mid)
        require(not db.execute("SELECT 1 FROM calibration_jobs WHERE device_id=? AND status IN ('assigned','scanning','submitted')",(device,)).fetchone(),'Trainer already assigned to full calibration',409)
        t=db.execute('SELECT t.*,c.revoked FROM trainers t JOIN credentials c ON c.owner=t.id WHERE t.id=?',(device,)).fetchone()
        require(t and not t['revoked'] and not t['held'],'Choose an approved trainer not on hold',409)
        jid=uid()
        rev=current_revision(db,mid)
        db.execute('INSERT INTO sweep_jobs(id,map_id,device_id,base_revision,status,created,updated,reason) VALUES(?,?,?,?,?,?,?,?)',
                   (jid,mid,device,rev,'assigned',utc(),utc(),reason))
        audit(db,'admin',jid,'sweep assigned',reason)
        return _public(_job(db,jid))


def assignments(store,device):
    with store.db() as db:
        rows=db.execute("SELECT * FROM sweep_jobs WHERE device_id=? AND status IN ('assigned','scanning') ORDER BY created",(device,)).fetchall()
        return [_public(row) for row in rows]


def job_status(store,jid,device):
    with store.db() as db:
        row=_job(db,jid)
        require(row['device_id']==device,'Wrong sweep assignee',403)
        return _public(row)


def claim(store,jid,device,session):
    with store.db(True) as db:
        row=_job(db,jid)
        require(row['device_id']==device,'Wrong sweep assignee',403)
        require(row['status'] in ('assigned','scanning'),'Sweep is no longer assigned',409)
        require(row['base_revision']==current_revision(db,row['map_id']),'Sweep base revision is stale',409)
        t=db.execute('SELECT * FROM trainers WHERE id=? AND session=?',(device,session)).fetchone()
        require(t and not t['held'],'Trainer not eligible',409)
        joined=db.execute('SELECT map_id FROM sessions WHERE id=?',(session,)).fetchone()
        status=json.loads(t['status'])
        require(joined and joined['map_id']==row['map_id'],'Connect with the assigned map first',409)
        require(not status.get('game_id') and not status.get('kill_latched') and status.get('status')!='killed',
                'Sweep must wait until the trainer is idle and not killed',409)
        if row['status']=='assigned':
            db.execute("UPDATE sweep_jobs SET status='scanning',updated=? WHERE id=?",(utc(),jid))
            audit(db,device,jid,'sweep claimed')
        return _public(_job(db,jid))


def fail(store,jid,device,reason):
    reason=_reason(reason)
    with store.db(True) as db:
        row=_job(db,jid)
        require(row['device_id']==device,'Wrong sweep assignee',403)
        if row['status']=='failed':
            return _public(row)
        require(row['status'] in ('assigned','scanning'),'Sweep is no longer active',409)
        db.execute("UPDATE sweep_jobs SET status='failed',updated=?,decision=? WHERE id=?",(utc(),reason,jid))
        audit(db,device,jid,'sweep failed',reason)
        return _public(_job(db,jid))


def _save_candidate(store,db,row,body,digest,actor):
    rev,geo=_read(store,row['map_id'],db)
    require(row['base_revision']==rev,'Sweep base revision is stale',409)
    new,source,changed=_candidate(store,row['map_id'],rev,geo,body)
    raw=encode(new)
    db.execute("""UPDATE sweep_jobs SET status='submitted',updated=?,candidate=?,sha256=?,
                payload_sha256=?,source=?,changed_cells=? WHERE id=?""",
               (utc(),raw,sha(raw),digest,source,changed,row['id']))
    audit(db,actor,row['id'],'sweep submitted',source)
    return _public(_job(db,row['id']))


def submit(store,jid,device,body):
    # The entire logical submission is immutable and retried under the same ID.
    digest=sha(encode({k:v for k,v in body.items() if k not in ('device_id','session_id')}))
    with store.db(True) as db:
        row=_job(db,jid)
        require(row['device_id']==device,'Wrong sweep assignee',403)
        if row['candidate'] is not None:
            require(row['payload_sha256']==digest,'Sweep ID already has different data',409)
            return _public(row)
        require(row['status']=='scanning','Claim the sweep before submitting it',409)
        t=db.execute('SELECT held FROM trainers WHERE id=?',(device,)).fetchone()
        require(t and not t['held'],'Trainer on hold',409)
        return _save_candidate(store,db,row,body,digest,device)


def import_scan(store,mid,body,reason):
    store.folder(mid)
    reason=_reason(reason)
    with store.db(True) as db:
        _available(db,mid)
        jid=uid()
        rev,geo=_read(store,mid,db)
        # Existing sweep JSON can be imported if it uses the original reference
        # coordinates. Require exact original slots and their terrain kinds.
        if isinstance(body,dict) and 'base_sweep_revision' not in body:
            raw=body.get('scan',body)
            require(isinstance(raw,dict),'Invalid scan')
            old=geo['scan']
            require(all(raw.get(k)==old.get(k) for k in ('slots','big_slots','slot_kinds')) and raw.get('slug')==mid,
                    'Existing scan does not preserve the canonical slot layout',409)
            if 'scan' in body:
                require(body.get('field')==geo['field'] and body.get('reference_sha256')==geo['reference_sha256'],
                        'Existing geometry has a different reference',409)
            body=dict(map_id=mid,fingerprint=store.profiles[mid]['fingerprint'],
                map_revision=store.profiles[mid]['fingerprint_body']['map_revision'],
                base_sweep_revision=rev,reference_sha256=geo['reference_sha256'],
                field=geo['field'],reference_screen=geo['canonical']['frame'],
                source='Operator verified original reference: '+reason[:250],
                **{k:raw.get(k) for k in ('step_x','step_y','water_scanned','land_grid','water_grid')})
        db.execute('INSERT INTO sweep_jobs(id,map_id,device_id,base_revision,status,created,updated,reason) VALUES(?,?,?,?,?,?,?,?)',
                   (jid,mid,None,rev,'scanning',utc(),utc(),reason))
        return _save_candidate(store,db,_job(db,jid),body,sha(encode(body)),'admin')


def review(store,jid,action,reason):
    reason=_reason(reason)
    with store.db(True) as db:
        row=_job(db,jid)
        if action=='cancel':
            require(row['status'] in ('assigned','scanning'),'Only active assignments can be cancelled',409)
            state='cancelled'
        else:
            require(action in ('approve','reject') and row['status']=='submitted','Sweep is not awaiting review',409)
            state='rejected'
            if action=='approve':
                if row['device_id'] is not None:
                    t=db.execute('SELECT t.held,c.revoked FROM trainers t JOIN credentials c ON c.owner=t.id WHERE t.id=?',(row['device_id'],)).fetchone()
                    require(t and not t['held'] and not t['revoked'],'Sweep trainer is on hold or revoked',409)
                rev,geo=_read(store,row['map_id'],db)
                require(row['base_revision']==rev,'Sweep base is stale; reject and rescan',409)
                require(sha(row['candidate'])==row['sha256'],'Candidate checksum failed',503)
                # An immutable DB revision and its decision are committed together.
                db.execute('INSERT INTO sweep_revisions VALUES(?,?,?,?,?,?,?)',
                          (row['map_id'],rev+1,row['candidate'],row['sha256'],jid,utc(),reason))
                state='published'
                db.execute('UPDATE sweep_jobs SET published_revision=? WHERE id=?',(rev+1,jid))
        db.execute('UPDATE sweep_jobs SET status=?,updated=?,decision=? WHERE id=?',(state,utc(),reason,jid))
        audit(db,'admin',jid,'sweep '+state,reason)
        return _public(_job(db,jid))


@serialized
def dashboard(store,mid):
    root=store.folder(mid)
    cfg=store.profiles[mid]
    with store.db() as db:
        rev,geo=_read(store,mid,db)
        rows=db.execute('SELECT * FROM sweep_jobs WHERE map_id=? ORDER BY rowid DESC LIMIT 60',(mid,)).fetchall()
        history=[dict(revision=1,sha256=cfg['spec']['geometry_sha256'],created=geo['canonical'].get('made'),reason='Original seed geometry')]
        history.extend(dict(r) for r in db.execute('SELECT revision,sha256,job_id,created,reason FROM sweep_revisions WHERE map_id=? ORDER BY revision',(mid,)))
        if len(history)>1 and history[1]['revision']==1:history.pop(0)
        pending=next((r for r in rows if r['status']=='submitted'),None)
        candidate=decode(pending['candidate']) if pending else None
    jpg=(root/'geometry/reference.jpg').read_bytes()
    require(sha(jpg)==geo['reference_sha256'],'Reference checksum failed',503)
    return dict(map_id=mid,map_revision=cfg['fingerprint_body']['map_revision'],sweep_revision=rev,
                fingerprint=cfg['fingerprint'],reference_sha256=geo['reference_sha256'],
                field=geo['field'],reference_screen=geo['canonical']['frame'],slots=cfg['spec']['slots'],
                scan=geo['scan'],stats=_stats(geo['scan']),candidate=candidate['scan'] if candidate else None,
                candidate_stats=_stats(candidate['scan']) if candidate else None,
                jobs=[_public(row) for row in rows],history=history,
                reference_image='data:image/jpeg;base64,'+base64.b64encode(jpg).decode('ascii'))


def game_flags(db,mid,meta):
    rev=meta.get('sweep_revision')
    current=current_revision(db,mid)
    layout=db.execute('SELECT first_sweep_revision FROM layout_profiles WHERE map_id=?',(mid,)).fetchone()
    if layout and (type(rev) is not int or rev<layout[0]):
        return ['Sweep revision belongs to a previous layout']
    if rev is None:
        # Original clients used revision one implicitly. After a changed sweep,
        # don't silently learn from a trainer unable to attest its frozen terrain.
        return ['Missing sweep revision after terrain update'] if current>1 else (['Trainer reports failed alignment'] if meta.get('alignment_verified') is False else [])
    if type(rev) is not int or rev<1 or rev>current:
        return ['Unknown sweep revision']
    if meta.get('alignment_verified') is not True:
        return ['Trainer did not attest canonical map alignment']
    return []
