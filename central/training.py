"""A single serialized learner. Never publish a partial checkpoint."""
import io
import json
import logging
import tempfile
from pathlib import Path

import numpy as np

from .packets import FIELDS, digest_rows, encode, decode, parse_packet, require, sha, uid, utc
from .storage import audit, validate_model, write, serialized

LOG=logging.getLogger('learner')


def apply_events(k,packet,rows):
    visits=k.setdefault('action_visits',{'n':1038,'counts':{}})['counts']
    for a,n in zip(*np.unique(rows['a'],return_counts=True)):
        visits[str(a)]=visits.get(str(a),0)+int(n)
    if packet['legacy']:
        return
    k.setdefault('games',{'n':0})['n']+=1
    for tower in packet['towers']:
        k.setdefault('type_last_game',{})[tower['name']]=k['games']['n']
    delta=packet['delta']
    for e in delta.get('observations',[]):
        book=k.setdefault(e['field'],{})
        key=e['key']
        mean,n=book.get(key,[0,0])
        alpha=max(1/(n+1),0.4 if e['field']=='hero_eff' else 0.3)
        book[key]=[round(mean+alpha*(e['value']-mean),4 if e['field']=='hero_eff' else 3),min(n+1,1000)]
    for e in delta.get('openings',[]):
        entry=k.setdefault(e['field'],{}).setdefault(e['key'],[0,0])
        entry[0]+=int(e['success'])
        entry[1]+=1
    for e in delta.get('prices',[]):
        k.setdefault(e['field'],{})[e['key']]=int(e['value'])
    r=packet['result']
    k['score_log']=(k.get('score_log',[])+[dict(rounds=r['rounds_done'],won=r['outcome']=='victory',
                   lost=r['outcome']=='defeat',total=r['total_reward'],text=f"{r['outcome']} · {r['rounds_done']} rounds")])[-40:]


def advance(store,game,steps=None):
    mid,gid=game['map_id'],game['game_id']
    archive=(store.folder(mid)/'games'/(gid+'.zip')).read_bytes()
    require(sha(archive)==game['sha256'],'Archive checksum changed')
    pkt=parse_packet(archive,store.profiles,game['trainer_id'],bool(game['legacy']))
    rows=pkt['rows']
    digests=digest_rows(rows)
    # Legacy archives can contain a common prefix from the seed or other machines.
    if pkt['legacy']:
        keep=[]
        with store.db() as db:
            seen=set()
            for i,h in enumerate(digests):
                if h not in seen and not db.execute('SELECT 1 FROM transitions WHERE map_id=? AND digest=?',(mid,h)).fetchone():
                    keep.append(i)
                seen.add(h)
        if not keep:
            with store.db(True) as db:
                db.execute("UPDATE games SET state='duplicate' WHERE game_id=? AND state='training'",(gid,))
            return
        rows={k:v[keep] for k,v in rows.items()}
        digests=[digests[j] for j in keep]
    cfg=store.profiles[mid]
    old=store.current(mid)
    k=decode(store.artifact(old,'knowledge'))
    if pkt['delta'].get('semantics')=='replace_changed_keys':
        from .compat import merge_patch
        base=decode(store.artifact(store.model(pkt['meta']['model_id']),'knowledge'))
        merge_patch(k,base,pkt['delta'])
        pkt['delta']={}
    k.setdefault('action_visits',{'counts':{}})['n']=cfg['spec']['n_actions']
    apply_events(k,pkt,rows)
    with tempfile.TemporaryDirectory(dir=store.home) as td:
        path=Path(td)/'model.npz'
        write(path,store.artifact(old,'models'))
        agent=validate_model(path,cfg)
        agent.rng=np.random.default_rng(int(game['sha256'][:16],16))
        # Save the ring in chronological order so loaded i=n%capacity remains correct.
        with np.load(io.BytesIO(store.artifact(old,'replays'))) as previous:
            buf=agent.replay
            buf.n=min(int(previous['n'])+len(digests),buf.cap)
            buf.i=buf.n%buf.cap
            for name in FIELDS:
                getattr(buf,name)[:buf.n]=np.concatenate([previous[name],rows[name]])[-buf.n:]
        agent.episodes+=int(not pkt['legacy'])
        agent.env_steps+=len(digests)
        losses=[]
        for _ in range(cfg['agent']['episode_updates'] if steps is None else steps):
            loss=agent.learn()
            if loss is not None:
                require(np.isfinite(loss),'Nonfinite loss')
                losses.append(loss)
        mean=float(np.mean(losses)) if losses else None
        agent.save(str(path),str(Path(td)/'replay.npz'))
        validate_model(path,cfg)
        r=io.BytesIO()
        np.savez_compressed(r,n=buf.n,i=buf.i,**{key:getattr(buf,key)[:buf.n] for key in FIELDS})
        vid=uid()
        store.publish_files(mid,vid,path.read_bytes(),encode(k),r.getvalue())
    with store.db(True) as db:
        g=db.execute('SELECT state FROM games WHERE game_id=?',(gid,)).fetchone()
        if g['state']!='training':
            return
        current=db.execute('SELECT current FROM maps WHERE id=?',(mid,)).fetchone()[0]
        if current!=old['id']:
            db.execute("UPDATE games SET state='queued' WHERE game_id=?",(gid,))
            return
        db.executemany('INSERT OR IGNORE INTO transitions VALUES(?,?)',((mid,h) for h in digests))
        store.record_model(db,mid,vid,old['version']+1,buf.n,agent.updates,agent.episodes,mean,gid,old['id'])
        db.execute("UPDATE games SET state='trained',published=?,samples=? WHERE game_id=?",(vid,len(digests),gid))
        audit(db,'learner',gid,'published',vid)


@serialized
def train_one(store,steps=None):
    with store.db(True) as db:
        g=db.execute("SELECT * FROM games WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
        if not g:
            return False
        db.execute("UPDATE games SET state='training' WHERE game_id=?",(g['game_id'],))
    try:
        advance(store,dict(g),steps)
    except Exception as exc:
        LOG.exception('Training failed for %s',g['game_id'])
        with store.db(True) as db:
            evidence=json.loads(g['evidence'])+['Training failed: '+str(exc)[:220]]
            db.execute("UPDATE games SET state='held',evidence=? WHERE game_id=? AND state='training'",
                       (json.dumps(evidence),g['game_id']))
            audit(db,'learner',g['game_id'],'held',str(exc))
    return True


@serialized
def rollback(store,vid):
    """Restore a model and optimizer without discarding new knowledge or replay."""
    previous=store.model(vid)
    from .calibration import model_compatible
    require(model_compatible(store,previous),'Cannot restore weights from a different slot layout',409)
    mid=previous['map_id']
    current=store.current(mid)
    new=uid()
    store.publish_files(mid,new,store.artifact(previous,'models'),store.artifact(current,'knowledge'),
                        store.artifact(current,'replays'))
    with store.db(True) as db:
        require(db.execute('SELECT current FROM maps WHERE id=?',(mid,)).fetchone()[0]==current['id'],
                'New version published during restore. Refresh first.',409)
        store.record_model(db,mid,new,current['version']+1,current['samples'],previous['updates'],
                           previous['episodes'],None,'restore '+vid,current['id'])
        audit(db,'admin',mid,'restore',vid)
