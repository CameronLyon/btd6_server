"""SQLite controls publication. An incomplete file set never becomes a visible version."""
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
from functools import wraps
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from .packets import (Problem, require, encode, decode, sha, replay, digest_rows, uid, utc,
                      parse_packet, identifier)
from .learner import DQNAgent

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = """
CREATE TABLE IF NOT EXISTS credentials (
 hash TEXT PRIMARY KEY, label TEXT NOT NULL, owner TEXT UNIQUE, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS applicants (
 device_id TEXT PRIMARY KEY, name TEXT, hash TEXT UNIQUE, requested TEXT);
CREATE TABLE IF NOT EXISTS sessions (
 id TEXT PRIMARY KEY, map_id TEXT, pinned TEXT, cursor INTEGER);
CREATE TABLE IF NOT EXISTS history_files (
 map_id TEXT, kind TEXT, hash TEXT, device_id TEXT, created TEXT, PRIMARY KEY(map_id,kind,hash));
CREATE TABLE IF NOT EXISTS trainers (
 id TEXT PRIMARY KEY, name TEXT, session TEXT, joined TEXT, seen REAL DEFAULT 0,
 connected INTEGER DEFAULT 0, held INTEGER DEFAULT 0, status TEXT DEFAULT '{}',
 discord_message TEXT, registration TEXT);
CREATE TABLE IF NOT EXISTS maps (
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, current TEXT);
CREATE TABLE IF NOT EXISTS models (
 id TEXT PRIMARY KEY, map_id TEXT, version INTEGER, sha256 TEXT, knowledge_sha256 TEXT,
 samples INTEGER, updates INTEGER, episodes INTEGER, loss REAL, source TEXT, created TEXT,
 parent TEXT, replay_sha256 TEXT, UNIQUE(map_id,version));
CREATE TABLE IF NOT EXISTS games (
 game_id TEXT PRIMARY KEY, trainer_id TEXT, map_id TEXT, model_id TEXT, sha256 TEXT,
 content TEXT, replay_hash TEXT, state TEXT, evidence TEXT, outcome TEXT, rounds_done INTEGER,
 reward REAL, samples INTEGER, created TEXT, published TEXT, diagnostics TEXT, legacy INTEGER);
CREATE INDEX IF NOT EXISTS by_state ON games(state, created);
CREATE INDEX IF NOT EXISTS by_replay ON games(map_id,replay_hash);
CREATE TABLE IF NOT EXISTS starts (
 game_id TEXT PRIMARY KEY, trainer_id TEXT, map_id TEXT, model_id TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS commands (
 command_id TEXT PRIMARY KEY, trainer_id TEXT, session_id TEXT, operator_id TEXT, action TEXT,
 params TEXT, issued_at TEXT, expires_at TEXT, status TEXT, reason TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS audit (
 created TEXT, actor TEXT, subject TEXT, action TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS transitions (
 map_id TEXT, digest TEXT, PRIMARY KEY(map_id,digest)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sweep_jobs (
 id TEXT PRIMARY KEY, map_id TEXT NOT NULL, device_id TEXT, base_revision INTEGER NOT NULL,
 status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, reason TEXT NOT NULL,
 candidate BLOB, sha256 TEXT, payload_sha256 TEXT, source TEXT, changed_cells INTEGER,
 decision TEXT, published_revision INTEGER);
CREATE INDEX IF NOT EXISTS sweep_device ON sweep_jobs(device_id,status);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_sweep ON sweep_jobs(map_id)
 WHERE status IN ('assigned','scanning','submitted');
CREATE TABLE IF NOT EXISTS sweep_revisions (
 map_id TEXT NOT NULL, revision INTEGER NOT NULL, geometry BLOB NOT NULL, sha256 TEXT NOT NULL,
 job_id TEXT NOT NULL, created TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(map_id,revision));
CREATE TABLE IF NOT EXISTS sweep_game_meta (
 game_id TEXT PRIMARY KEY, sweep_revision INTEGER, alignment_verified INTEGER);
"""


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.'+uid()+'.part')
    try:
        with tmp.open('xb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def audit(db, actor, subject, action, reason=''):
    db.execute('INSERT INTO audit VALUES(?,?,?,?,?)',(utc(),actor,subject,action,reason[:500]))


def validate_model(path, cfg):
    spec=cfg['spec']
    agent = DQNAgent(spec['obs_dim'],spec['n_actions'],cfg['agent'],np.random.default_rng(1))
    agent.load(str(path))
    with np.load(path, allow_pickle=False) as z:
        for group,params in [('net',agent.net.params()),('tgt',agent.target.params()),('m',agent.opt.m),('v',agent.opt.v)]:
            for i,p in enumerate(params):
                v=z[group+str(i)]
                require(p.shape==v.shape and np.isfinite(v).all(), 'Invalid checkpoint')
    require(np.isfinite(agent.net.forward(np.zeros((1,spec['obs_dim']),np.float32))).all(),'Invalid forward pass')
    return agent


def serialized(fn):
    @wraps(fn)
    def wrapped(store,*args,**kwargs):
        with store.layout_lock:
            return fn(store,*args,**kwargs)
    return wrapped


class Store:
    def __init__(self, path, profiles=None):
        self.home = Path(path).resolve()
        self.home.mkdir(parents=True,exist_ok=True)
        self.dbpath=self.home/'central.sqlite3'
        self.profiles={}
        self.layout_lock=threading.RLock()
        self.profile_dir=Path(profiles or ROOT/'profiles')
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
            from .calibration import SCHEMA as CALIBRATION_SCHEMA
            db.executescript(CALIBRATION_SCHEMA)
        for folder in sorted(self.profile_dir.glob('*/profile.json')):
            self.install(folder.parent)
        with self.db() as db:
            for row in db.execute('SELECT lp.*,m.fingerprint FROM layout_profiles lp JOIN maps m ON m.id=lp.map_id'):
                cfg=decode(row['profile'])
                spec=cfg['spec'];body=cfg['fingerprint_body']
                nslots=len(spec['slots'])
                require(cfg['fingerprint']==row['fingerprint']==sha(encode(body)) and
                        cfg['spec_sha256']==sha(encode(spec)) and nslots in (32,64) and
                        spec['n_actions']==142+28*nslots and spec['obs_dim'] in (392,1144) and
                        body['obs_dim']==spec['obs_dim'],'Invalid persisted layout',503)
                self.profiles[row['map_id']]=cfg
        require(self.profiles,'No profiles installed')

    @contextmanager
    def db(self, write_tx=False):
        db=sqlite3.connect(self.dbpath,timeout=15)
        db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            if write_tx:
                db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def folder(self,mid):
        require(isinstance(mid,str) and mid in self.profiles,'Map not provisioned',404)
        return self.home/'maps'/mid

    def install(self,source):
        cfg=decode((source/'profile.json').read_bytes())
        spec=cfg['spec']
        mid=spec['map_id']
        require(re.fullmatch('[a-z0-9_]{1,60}',mid) and source.name==mid,'Invalid map folder')
        body=cfg['fingerprint_body']
        require(cfg['spec_sha256']==sha(encode(spec)) and cfg['fingerprint']==sha(encode(body))
                and all(body[k]==spec[k] for k in ('map_id','mode','hero','towers','gamma','n_step','obs_dim','n_actions','hidden'))
                and body['slots']==[[round(s['u'],6),round(s['v'],6)] for s in spec['slots']],
                'Profile fingerprint mismatch')
        require(len(spec['towers'])==28 and len(spec['slots'])==32 and spec['obs_dim']==392 and
                spec['n_actions']==1038 and spec['hidden']==[128,128] and
                [s['id'] for s in spec['slots']]==list(range(32)), 'Incompatible PR1 profile')
        self.profiles[mid]=cfg
        dest=self.folder(mid)
        with self.db(True) as db:
            installed=db.execute('SELECT * FROM maps WHERE id=?',(mid,)).fetchone()
            if installed and db.execute('SELECT 1 FROM layout_profiles WHERE map_id=?',(mid,)).fetchone():
                return  # active layout is loaded from SQLite after the immutable seed
            if installed:
                require(installed['fingerprint']==cfg['fingerprint'],'Existing map has different fingerprint')
                root=dest/'geometry'
            else:
                root=source
            geom=(root/'geometry.json').read_bytes()
            reference=(root/'reference.jpg').read_bytes()
            require(spec['geometry_sha256']==sha(geom) and decode(geom)['reference_sha256']==sha(reference),
                    'Geometry or reference image changed')
            if installed:
                return
            for name in ['geometry','games','placements','models','knowledge','replays']:
                (dest/name).mkdir(exist_ok=True,parents=True)
            write(dest/'geometry/geometry.json',geom)
            write(dest/'geometry/reference.jpg',reference)
            write(dest/'geometry/profile.json',encode(cfg))
            write(dest/'placements/slots.json',encode(spec['slots']))
            vid=uid()
            model=source/'model.npz'
            agent=validate_model(model,cfg)
            from .reward_only import clean
            knowledge=clean(decode((source/'knowledge.json').read_bytes()))
            require(knowledge.get('hero_trained')==spec['hero'],'Seed hero mismatch')
            rows=replay((source/'replay.npz').read_bytes(),spec,True)
            self.publish_files(mid,vid,model.read_bytes(),encode(knowledge),(source/'replay.npz').read_bytes())
            db.execute('INSERT INTO maps VALUES(?,?,?)',(mid,cfg['fingerprint'],vid))
            self.record_model(db,mid,vid,1,len(rows['a']),agent.updates,agent.episodes,None,'seed',None)
            db.executemany('INSERT OR IGNORE INTO transitions VALUES(?,?)',((mid,h) for h in digest_rows(rows)))

    def publish_files(self,mid,vid,model,k,r):
        dest=self.folder(mid)
        write(dest/'models'/(vid+'.npz'),model)
        write(dest/'knowledge'/(vid+'.json'),k)
        write(dest/'replays'/(vid+'.npz'),r)

    def record_model(self,db,mid,vid,version,n,updates,episodes,loss,source,parent):
        root=self.folder(mid)
        digests=[sha((root/d/(vid+suffix)).read_bytes()) for d,suffix in
                 [('models','.npz'),('knowledge','.json'),('replays','.npz')]]
        db.execute('INSERT INTO models VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (vid,mid,version,*digests[:2],n,updates,episodes,loss,source,utc(),parent,digests[2]))
        db.execute('UPDATE maps SET current=? WHERE id=?',(vid,mid))

    def provision(self,label):
        token=secrets.token_urlsafe(32)
        with self.db(True) as db:
            db.execute('INSERT INTO credentials(hash,label) VALUES(?,?)',(sha(token.encode()),label[:80]))
        return token

    def current(self,mid):
        with self.db() as db:
            row=db.execute('SELECT models.* FROM maps JOIN models ON models.id=maps.current WHERE maps.id=?',(mid,)).fetchone()
        require(row,'Unknown map',404)
        return dict(row)

    def model(self,vid):
        with self.db() as db:
            row=db.execute('SELECT * FROM models WHERE id=?',(identifier(vid),)).fetchone()
        require(row,'Model not published',404)
        return dict(row)

    def artifact(self,m,kind):
        suffix,col={'models':('.npz','sha256'),'knowledge':('.json','knowledge_sha256'),
                    'replays':('.npz','replay_sha256')}[kind]
        data=(self.folder(m['map_id'])/kind/(m['id']+suffix)).read_bytes()
        require(sha(data)==m[col], 'Stored artifact checksum failed',503)
        return data

    def verify_game(self,row):
        ref=self.folder(row['map_id'])/'games'/(row['game_id']+'.zip')
        require(ref.is_file() and sha(ref.read_bytes())==row['sha256'],'Archive needs recovery',503)

    @staticmethod
    def receipt(row, *, duplicate=False, newly_queued=False):
        state=row['state']
        review={'held':'held','rejected':'rejected','archived':'rejected'}.get(state,'accepted')
        reason='; '.join(json.loads(row['evidence']))
        if state=='archived':
            reason=reason or 'Non-gameplay outcome archived without training'
        elif state=='duplicate':
            reason=reason or 'Replay transitions already known'
        return {**{k:row[k] for k in ['game_id','sha256','map_id','state','published']},'durable':True,
                'stored':True,'duplicate':duplicate,'review_state':review,
                'training':'queued' if newly_queued and state=='queued' else 'not_promised','reason':reason}

    @serialized
    def ingest(self,data,trainer,importing=False,expected_game=None,expected_map=None):
        digest=sha(data)
        # A lost receipt remains recoverable even after layout migration.
        with self.db() as db:
            known=db.execute('SELECT * FROM games WHERE trainer_id=? AND sha256=?',(trainer,digest)).fetchone()
        if known:
            require(expected_game in (None,known['game_id']) and expected_map in (None,known['map_id']),'Upload headers do not match archive',409)
            self.verify_game(known)
            return self.receipt(known,duplicate=True),200
        with self.db() as db:
            require(not db.execute("SELECT 1 FROM calibration_jobs WHERE device_id=? AND status='scanning'",(trainer,)).fetchone(),'Calibration in progress; defer gameplay uploads',409)
        historical=False
        try:
            p=parse_packet(data,self.profiles,trainer,importing)
        except Problem as exc:
            if exc.code!=409: raise
            from .packets import unpack, MEMBERS, MIB
            files=unpack(data,MEMBERS | ({'knowledge.json'} if importing else set()),64*MIB)
            m=decode(files['metadata.json'])
            with self.db() as db:
                old=db.execute('SELECT profile FROM layout_history WHERE map_id=? AND fingerprint=?',(m.get('map_id'),m.get('fingerprint'))).fetchone()
            if not old: raise
            p=parse_packet(data,{m['map_id']:decode(old['profile'])},trainer,importing)
            historical=True
        m=p['meta']
        mid,gid,vid=m['map_id'],m['game_id'],m.get('model_id')
        require(expected_game in (None,gid) and expected_map in (None,mid),'Upload headers do not match archive',409)
        model=vid if vid is None else identifier(vid)
        ref=self.folder(mid)/'games'/(gid+'.zip')
        flags=p['flags']
        result=p['result']
        rows=p['rows']
        samples=len(rows['a']) if rows else 0
        r_hash=sha(encode(digest_rows(rows))) if rows else None
        with self.db(True) as db:
            old=db.execute('SELECT * FROM games WHERE game_id=?',(gid,)).fetchone()
            if old:
                require(old['trainer_id']==trainer and old['sha256']==digest,'Conflicting game ID',409)
                require(ref.exists() and sha(ref.read_bytes())==digest,'Archive needs recovery',503)
                return self.receipt(old,duplicate=True),200
            if not p['legacy']:
                from .sweeps import game_flags
                flags.extend(game_flags(db,mid,m))
                source=db.execute('SELECT * FROM models WHERE map_id=? AND id=?',(mid,vid)).fetchone()
                from .calibration import model_compatible
                if source and not historical:
                    require(model_compatible(self,dict(source)),'Model layout mismatch',409)
                require(source and (not m.get('model_sha256') or source['sha256']==m['model_sha256']),
                        'Unknown model for map or wrong model hash',409)
                start=db.execute('SELECT * FROM starts WHERE game_id=?',(gid,)).fetchone()
                if start:
                    require((start['trainer_id'],start['map_id'],start['model_id'])==(trainer,mid,vid),
                            'Game identity changed after start',409)
            held=db.execute('SELECT held FROM trainers WHERE id=?',(trainer,)).fetchone()
            require(held,'Device not registered',403)
            if held['held']:
                flags.append('Trainer on hold')
            if r_hash and db.execute("SELECT 1 FROM games WHERE map_id=? AND replay_hash=? AND state IN ('queued','training','trained','held')",(mid,r_hash)).fetchone():
                flags.append('Identical replay under another game ID')
            if historical:
                flags.append('Archived: previous model schema or slot layout; never trained directly')
            state='archived' if historical else (('held' if flags else 'queued') if p['complete'] else 'archived')
            write(ref,data)
            db.execute('INSERT INTO games VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (gid,trainer,mid,model,digest,p['content'],r_hash,state,json.dumps(flags),
                        result['outcome'],result['rounds_done'],result['total_reward'],samples,utc(),
                        None,json.dumps(p['diag'])[:2500],int(p['legacy'])))
            if historical:
                db.execute('INSERT OR IGNORE INTO archived_layout_games VALUES(?)',(gid,))
            if not p['legacy']:
                rev=m.get('sweep_revision')
                verified=m.get('alignment_verified')
                db.execute('INSERT INTO sweep_game_meta VALUES(?,?,?)',
                           (gid,rev if type(rev) is int and 0<rev<=999999999 else None,
                            int(verified) if type(verified) is bool else None))
            audit(db,trainer,gid,state,', '.join(flags))
            return self.receipt(db.execute('SELECT * FROM games WHERE game_id=?',(gid,)).fetchone(),newly_queued=True),201

    def recover(self):
        with self.db(True) as db:
            db.execute("UPDATE games SET state='queued' WHERE state='training'")
            db.execute("UPDATE trainers SET connected=0,session=NULL")
            db.execute('DELETE FROM sessions')
            db.execute("UPDATE commands SET status='expired' WHERE status IN ('pending','received')")

    @serialized
    def review(self,action,target,reason):
        require(isinstance(reason,str) and 2<=len(reason.strip())<=500,'Enter a review reason')
        identifier(target)
        with self.db(True) as db:
            if action in ('hold','unhold'):
                require(db.execute('UPDATE trainers SET held=? WHERE id=?',(int(action=='hold'),target)).rowcount,'No trainer',404)
                if action=='hold':
                    db.execute("""UPDATE games SET state='held',evidence='["Trainer on hold"]'
                                  WHERE trainer_id=? AND state IN ('queued','training')""",(target,))
            elif action in ('release','reject'):
                g=db.execute('SELECT * FROM games WHERE game_id=?',(target,)).fetchone()
                require(g and g['state']=='held','Game is not on hold',409)
                if action=='release':
                    require(not db.execute('SELECT 1 FROM archived_layout_games WHERE game_id=?',(target,)).fetchone(),'Previous-schema/layout packet cannot be released for training',409)
                    require(not db.execute('SELECT held FROM trainers WHERE id=?',(g['trainer_id'],)).fetchone()[0],
                            'Unhold the trainer before releasing this packet',409)
                    require(not db.execute("""SELECT 1 FROM games WHERE map_id=? AND replay_hash=? AND
                        game_id!=? AND state IN ('queued','training','trained')""",(g['map_id'],g['replay_hash'],target)).fetchone(),
                        'Replay already in use',409)
                db.execute('UPDATE games SET state=? WHERE game_id=?',('queued' if action=='release' else 'rejected',target))
            else:
                raise Problem('Unknown review operation')
            audit(db,'admin',target,action,reason)

    @serialized
    def backup(self):
        """Snapshot the SQLite pointers, then copy their immutable objects."""
        dest=self.home/'backups'/uid()
        dest.mkdir(parents=True)
        with self.db() as db, sqlite3.connect(dest/'central.sqlite3') as snap:
            db.backup(snap)
            for (mid,) in snap.execute('SELECT id FROM maps'):
                for sub in ('geometry','placements','historical'):
                    if (self.folder(mid)/sub).exists():
                        shutil.copytree(self.folder(mid)/sub,dest/'maps'/mid/sub)
                for sub,table,col,ext in [('games','games','game_id','.zip'),('models','models','id','.npz'),
                                         ('knowledge','models','id','.json'),('replays','models','id','.npz')]:
                    path=dest/'maps'/mid/sub
                    path.mkdir(exist_ok=True)
                    for (key,) in snap.execute(f'SELECT {col} FROM {table} WHERE map_id=?',(mid,)):
                        shutil.copyfile(self.folder(mid)/sub/(key+ext),path/(key+ext))
        snap.close()
        write(dest/'COMPLETE',utc().encode())
        return dest
