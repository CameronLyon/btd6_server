"""Opt-in, offline migration to reward-only tower telemetry (append-only inputs)."""
import copy
import tempfile
from pathlib import Path

import numpy as np

from .packets import encode, decode, sha, uid, require, replay, digest_rows
from .storage import serialized, audit, write, validate_model
from .learner import DQNAgent
from .reward_only import clean

LEGACY_DIM = 392
RAW_DIM = 1144  # 184 global + 64*13 unchanged tower records + 64*2 age telemetry
RAW_SCHEMA = '7+5T+T_target+9_threat+64*13+64*2_age_v2'
AGE_AT = 184 + 64*13


def raw_profile(cfg):
    new = copy.deepcopy(cfg)
    fields = dict(obs_dim=RAW_DIM, obs_schema=RAW_SCHEMA, board_slots=64,
                  tower_feats=13, preprocessing='legacy-screen-normalized-v1+reward-only-raw-v2')
    new['spec'].update(fields)
    new['fingerprint_body'].update(fields)
    new['spec_sha256'] = sha(encode(new['spec']))
    new['fingerprint'] = sha(encode(new['fingerprint_body']))
    return new


def widen_state(x):
    result = np.zeros((len(x), RAW_DIM), np.float32)
    result[:, :LEGACY_DIM] = x
    # New ages were never measured. -1 = missing, as opposed to a known zero.
    result[:, AGE_AT:] = -1
    return result


@serialized
def clean_active(store):
    """Publish a clean knowledge snapshot with identical weights/replay when needed."""
    for mid in store.profiles:
        old = store.current(mid)
        before = decode(store.artifact(old, 'knowledge'))
        after = clean(before)
        if after == before:
            continue
        vid = uid()
        store.publish_files(mid, vid, store.artifact(old, 'models'), encode(after), store.artifact(old, 'replays'))
        with store.db(True) as db:
            require(db.execute('SELECT current FROM maps WHERE id=?',(mid,)).fetchone()[0]==old['id'],'Model changed',409)
            store.record_model(db,mid,vid,old['version']+1,old['samples'],old['updates'],
                               old['episodes'],old['loss'],'reward-only knowledge cleanup',old['id'])
            audit(db,'server',mid,'retired effectiveness knowledge',vid)


@serialized
def expand(store, mid):
    """Call only while server is stopped and exclusive data lock held."""
    require(mid in store.profiles, 'Unknown map',404)
    cfg = store.profiles[mid]
    if cfg['spec']['obs_dim'] == RAW_DIM:
        return store.current(mid)
    require(cfg['spec']['obs_dim']==LEGACY_DIM, 'Unsupported starting observation schema')
    old = store.current(mid)
    with store.db() as db:
        require(not db.execute("SELECT 1 FROM games WHERE map_id=? AND state IN ('queued','training')",(mid,)).fetchone(),
                'Finish queued games first',409)
        require(not db.execute("SELECT 1 FROM calibration_jobs WHERE map_id=? AND status IN ('assigned','scanning','submitted')",(mid,)).fetchone(),
                'Finish or cancel active calibration first',409)
    newcfg = raw_profile(cfg)
    with tempfile.TemporaryDirectory(dir=store.home) as td:
        td=Path(td)
        write(td/'old.npz',store.artifact(old,'models'))
        src=validate_model(td/'old.npz',cfg)
        dst=DQNAgent(RAW_DIM,cfg['spec']['n_actions'],cfg['agent'],np.random.default_rng(67))
        for a,b in ((src.net,dst.net),(src.target,dst.target)):
            b.W[0].fill(0)
            b.W[0][:LEGACY_DIM]=a.W[0]
            for i in range(1,len(a.W)):
                b.W[i][:]=a.W[i]
            for x,y in zip(a.b,b.b):
                y[:]=x
        # Retain old optimizer history; zero moments for added inputs.
        for a,b in ((src.opt.m,dst.opt.m),(src.opt.v,dst.opt.v)):
            b[0].fill(0)
            b[0][:LEGACY_DIM]=a[0]
            for x,y in zip(a[1:],b[1:]):
                y[:]=x
        dst.opt.t=src.opt.t
        dst.episodes, dst.updates, dst.env_steps, dst.eps_origin = src.episodes, src.updates, src.env_steps, src.eps_origin
        raw=store.artifact(old,'replays')
        rows={}
        if old['samples']:
            rows=replay(raw,cfg['spec'],True)
            rows['s']=widen_state(rows['s'])
            rows['s2']=widen_state(rows['s2'])
            n=len(rows['a'])
            require(n<=dst.replay.cap,'Replay exceeds capacity')
            dst.replay.n=n;dst.replay.i=n%dst.replay.cap
            for key,value in rows.items():
                getattr(dst.replay,key)[:n]=value
        dst.save(str(td/'model.npz'),str(td/'replay.npz'))
        validate_model(td/'model.npz',newcfg)
        model=(td/'model.npz').read_bytes()
        replays=(td/'replay.npz').read_bytes()
    knowledge=encode(clean(decode(store.artifact(old,'knowledge'))))
    vid=uid();version=old['version']+1
    store.publish_files(mid,vid,model,knowledge,replays)
    with store.db(True) as db:
        require(db.execute('SELECT current FROM maps WHERE id=?',(mid,)).fetchone()[0]==old['id'],'Model changed',409)
        prev=db.execute('SELECT first_sweep_revision FROM layout_profiles WHERE map_id=?',(mid,)).fetchone()
        first_sweep=prev[0] if prev else 1
        db.execute('INSERT OR IGNORE INTO layout_history VALUES(?,?,?)',(mid,cfg['fingerprint'],encode(cfg)))
        db.execute('INSERT OR IGNORE INTO archived_layout_games SELECT game_id FROM games WHERE map_id=? AND state=\'held\'',(mid,))
        db.execute('INSERT INTO layout_profiles VALUES(?,?,?,?) ON CONFLICT(map_id) DO UPDATE SET profile=excluded.profile,first_model_version=excluded.first_model_version,first_sweep_revision=excluded.first_sweep_revision',
                   (mid,encode(newcfg),version,first_sweep))
        db.execute('UPDATE maps SET fingerprint=? WHERE id=?',(newcfg['fingerprint'],mid))
        store.record_model(db,mid,vid,version,dst.replay.n,dst.updates,dst.episodes,old['loss'],'reward-only raw observation v2',old['id'])
        if rows:
            db.executemany('INSERT OR IGNORE INTO transitions VALUES(?,?)',((mid,h) for h in digest_rows(rows)))
        db.execute('UPDATE sessions SET pinned=NULL WHERE map_id=?',(mid,))
        audit(db,'admin',mid,'raw observation v2 published',vid)
    store.profiles[mid]=newcfg
    return store.current(mid)

