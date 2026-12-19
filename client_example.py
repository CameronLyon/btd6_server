"""Local-only trainer smoke client. Uses synthetic actions. Always use a disposable data directory."""
import hashlib
import io
import json
import os
import sys
import uuid
import zipfile
import urllib.request
from datetime import datetime, timezone

import numpy as np


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pack(members):
    files={name:val if isinstance(val,bytes) else json.dumps(val).encode() for name,val in members.items()}
    files['manifest.json']=json.dumps({'protocol_version':1,'files':{k:digest(v) for k,v in files.items()}}).encode()
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w',zipfile.ZIP_DEFLATED) as z:
        for key,data in files.items():
            z.writestr(key,data)
    return stream.getvalue()


def example(device,manifest,seed=42,n=32):
    rng=np.random.default_rng(seed)
    actions=manifest.get('n_actions',manifest.get('spec',{}).get('n_actions',1038))
    s=rng.random((n+1,392),dtype=np.float32)
    a=rng.integers(0,actions,n,dtype=np.int32)
    remaining=np.arange(n,0,-1)
    k=np.minimum(remaining,8)
    buf=io.BytesIO()
    np.savez_compressed(buf,s=s[:-1],a=a,r=rng.normal(size=n).astype(np.float32),
        s2=s[np.arange(n)+k],m2=np.ones((n,actions),bool),d=(remaining<=8).astype(np.float32),
        g=np.power(.98,k).astype(np.float32),n=n,i=n)
    now=datetime.now(timezone.utc).isoformat()
    meta=dict(game_id=str(uuid.uuid4()),device_id=device,model_id=manifest['id'],map_id=manifest['map_id'],
              fingerprint=manifest['fingerprint'],mode='test',hero='silas',started_at=now,ended_at=now,exploration=15)
    if 'sweep_revision' in manifest:meta.update(sweep_revision=manifest['sweep_revision'],alignment_verified=True)
    return {'metadata.json':meta,'result.json':dict(outcome='defeat',rounds_done=20,total_reward=-2.5),
        'replay.npz':buf.getvalue(),'actions.jsonl':b'\n'.join(json.dumps(dict(step=i,action=int(v))).encode()
        for i,v in enumerate(a)),'towers.json':[dict(tower_id=1,name='dart_monkey',slot=3,actual=[.08,.12])],
        'rewards.json':{},'diagnostics.json':{},'knowledge_delta.json':{'observations':[
        {'field':'type_eff','key':'dart_monkey','value':7.5},{'field':'slot_eff','key':'dart_monkey|3','value':7.5}]}}


def main():
    if sys.argv[1:]!=['--disposable']:
        sys.exit('Use --disposable with a local sandbox server on port 18765. Never use live data.')
    headers={'Authorization':'Bearer '+os.environ['BTD6_DEMO_TOKEN']}
    base='http://127.0.0.1:18765/api/v1'
    def request(path,payload=None):
        h=headers.copy()
        if isinstance(payload,dict):
            payload=json.dumps(payload).encode()
            h['Content-Type']='application/json'
        elif payload is not None:
            h['Content-Type']='application/zip'
            h['X-Content-SHA256']=digest(payload)
        req=urllib.request.Request(base+path,headers=h,data=payload)
        with urllib.request.urlopen(req,timeout=20) as r:
            return json.load(r) if r.headers.get_content_type()=='application/json' else r.read()
    device=str(uuid.uuid4())
    hello=dict(device_id=device,trainer_name='Local example',protocol_version=1)
    request('/trainers/register',hello)
    headers['X-Session-ID']=request('/trainers/connect',hello)['session_id']
    profile=request('/maps/skull_tweak')
    query='?map_id=skull_tweak&fingerprint='+profile['fingerprint']
    model=request('/models/manifest'+query)
    weights=request('/models/'+model['id']+query)
    assert digest(weights)==model['sha256']
    game=example(device,model)
    request('/games/start',game['metadata.json'])
    print(request('/games/upload',pack(game)))


if __name__=='__main__':
    main()
