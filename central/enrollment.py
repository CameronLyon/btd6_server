"""Bridge the trainer's per-device enrollment and per-map inventory to protocol v1."""
import re
from .packets import encode, sha, require, utc, identifier, decode, replay
from .storage import audit,write,serialized


def request_approval(store,token,data):
    device=identifier(data.get('device_id'))
    name=data.get('display_name')
    require(isinstance(name,str) and name.strip() and len(name)<=64 and name.isprintable(),'Invalid display name')
    require(len(token)>=32 and token==data.get('trainer_token'),'Unknown credential',401)
    key=sha(token.encode())
    with store.db(True) as db:
        existing=db.execute('SELECT revoked,owner FROM credentials WHERE hash=?',(key,)).fetchone()
        if existing:
            require(existing['owner'] in (None,device),'Token already bound to another device',409)
            return
        require(not db.execute('SELECT 1 FROM credentials WHERE owner=?',(device,)).fetchone(),
                'Device already has a different credential',409)
        applicant=db.execute('SELECT device_id,hash FROM applicants WHERE device_id=? OR hash=?',(device,key)).fetchone()
        if applicant:
            require(applicant['device_id']==device and applicant['hash']==key,'Pending registration token mismatch',409)
        else:
            require(db.execute('SELECT count(*) FROM applicants').fetchone()[0]<100,'Too many requests',429)
            db.execute('INSERT INTO applicants VALUES(?,?,?,?)',(device,name,key,utc()))
    require(False,'Waiting for host approval. Approve in Trainers, then restart the trainer.',403)


def approve(store,device,accepted):
    with store.db(True) as db:
        row=db.execute('SELECT * FROM applicants WHERE device_id=?',(identifier(device),)).fetchone()
        require(row,'Request no longer pending',409)
        require(not db.execute('SELECT 1 FROM credentials WHERE owner=?',(device,)).fetchone(),'Already enrolled',409)
        db.execute('INSERT INTO credentials(hash,label,owner,revoked) VALUES(?,?,?,?)',
                   (row['hash'],row['name'],device if accepted else None,int(not accepted)))
        db.execute('DELETE FROM applicants WHERE device_id=?',(device,))
        audit(db,'admin',device,'approved' if accepted else 'denied',row['name'])


@serialized
def cursor_inventory(store,device,session,data):
    require(isinstance(data['maps'],list) and len(data['maps'])<=200,'Bad map inventory')
    upload=[]
    conflicts=[]
    known=[]
    with store.db(True) as db:
        joined=db.execute('SELECT map_id FROM sessions WHERE id=?',(session,)).fetchone()
        require(joined and joined[0] in store.profiles,'Connect with a provisioned map',409)
        active=joined[0]
        for entry in data['maps']:
            require(isinstance(entry,dict) and isinstance(entry.get('map_id'),str),'Bad map entry')
            mid=entry['map_id']
            if mid not in store.profiles:
                continue
            for g in entry.get('games',[]):
                gid=identifier(g.get('game_id'))
                old=db.execute('SELECT * FROM games WHERE game_id=?',(gid,)).fetchone()
                if old and (old['map_id']!=mid or old['trainer_id']!=device or old['sha256']!=g.get('sha256')):
                    conflicts.append(gid)
                elif not old:
                    upload.append(dict(kind='game',game_id=gid,map_id=mid))
                else:
                    store.verify_game(old)
                    known.append(store.receipt(old))
            for kind in ('replay','knowledge'):
                legacy=entry.get('legacy') or {}
                item=legacy.get(kind,{})
                if not item or legacy.get('unknown_ancestry'):
                    continue
                path=str(item.get('path_label','')).split('/')
                if len(path)!=3 or path[0]!='runs' or path[1]!=mid+'__'+store.profiles[mid]['spec']['mode']:
                    continue
                if not db.execute('SELECT 1 FROM history_files WHERE map_id=? AND kind=? AND hash=?',
                                  (mid,kind,item.get('sha256'))).fetchone():
                    upload.append(dict(kind='legacy_'+kind,map_id=mid,run=path[1],unknown_ancestry=True))
        m=dict(db.execute('SELECT models.* FROM models JOIN maps ON maps.current=models.id WHERE maps.id=?',(active,)).fetchone())
        db.execute('UPDATE sessions SET pinned=? WHERE id=?',(m['id'],session))
        from .sweeps import current_revision
        sweep_rev=current_revision(db,active)
    return dict(upload=upload,conflicts=conflicts,known=known,already_stored=known,
        models=[dict(map_id=active,model_id=m['id'],version=m['version'],sha256=m['sha256'],
                     fingerprint=store.profiles[active]['fingerprint'],schema='btd6ai-npz-1')],
        knowledge=[dict(map_id=active,sha256=m['knowledge_sha256'],fingerprint=store.profiles[active]['fingerprint'])],geometry=[dict(map_id=active,sweep_revision=sweep_rev)])


def historical_file(store,device,mid,kind,data):
    require(kind in ('legacy_replay','legacy_knowledge'),'Unknown legacy file')
    kind=kind[7:]
    dest=store.folder(mid)/'historical'
    digest=sha(data)
    if kind=='knowledge':
        decode(data)
    # Raw historical files lack trustworthy game, hero and layout provenance.
    # Keep them separate until a verified envelope can be supplied.
    with store.db(True) as db:
        if not db.execute('SELECT 1 FROM history_files WHERE map_id=? AND kind=? AND hash=?',(mid,kind,digest)).fetchone():
            write(dest/(digest+('.npz' if kind=='replay' else '.json')),data)
            db.execute('INSERT INTO history_files VALUES(?,?,?,?,?)',(mid,kind,digest,device,utc()))
            audit(db,device,mid,'historical file held',kind+' '+digest)
    return dict(sha256=digest,stored=True,durable=True,review_state='held',training='not_promised',reason='Historical file requires provenance review')

def queue_history(store,mid,digest,reason):
    """Convert an operator-verified historical buffer into a held, deduplicated import."""
    import io
    import uuid
    import zipfile
    from .packets import Problem
    root=store.folder(mid)
    cfg=store.profiles[mid]
    require(isinstance(digest,str) and re.fullmatch('[0-9a-f]{64}',digest),'Bad historical hash')
    require(isinstance(reason,str) and 3<=len(reason.strip())<=500,'Record how the source was verified')
    with store.db() as db:
        row=db.execute("SELECT * FROM history_files WHERE kind='replay' AND map_id=? AND hash=?",(mid,digest)).fetchone()
        require(row,'No matching historical buffer',404)
    raw=(root/'historical'/(digest+'.npz')).read_bytes()
    require(sha(raw)==digest,'Historical buffer changed')
    spec=cfg['spec']
    gid=str(uuid.uuid5(uuid.NAMESPACE_URL,'btd6ai/'+mid+'/'+digest))
    meta={'legacy':True,'map_id':mid,'device_id':row['device_id'],'game_id':gid,'fingerprint':cfg['fingerprint'],
          'hero':spec['hero'],'mode':spec['mode'],'original_sha256':digest}
    members={'metadata.json':encode(meta),'replay.npz':raw}
    members['manifest.json']=encode({'protocol_version':1,'files':{k:sha(v) for k,v in members.items()}})
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w') as z:
        for name,data in members.items():
            z.writestr(zipfile.ZipInfo(name),data)
    result,_=store.ingest(stream.getvalue(),row['device_id'],True)
    with store.db(True) as db:
        audit(db,'admin',gid,'verified historical layout',reason)
    return result
