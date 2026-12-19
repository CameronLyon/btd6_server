"""Wire validation. Uploaded members are read by name in memory, never extracted."""
import hashlib
import io
import json
import math
import re
import uuid
import zipfile
from datetime import datetime, timezone

import numpy as np

MIB = 1024 * 1024
FIELDS = ('s', 'a', 'r', 's2', 'm2', 'd', 'g')
EFFECT = {'type_eff', 'slot_eff', 'path_eff', 'build_eff', 'combo_eff', 'hero_eff'}
OUTCOMES = {'victory', 'defeat', 'aborted', 'interrupted', 'technical_failure', 'lost_tracking', 'timeout'}
MEMBERS = {'manifest.json', 'metadata.json', 'actions.jsonl', 'replay.npz', 'result.json',
           'towers.json', 'pops.jsonl', 'knowledge_delta.json', 'rewards.json', 'diagnostics.json'}


class Problem(Exception):
    def __init__(self, message, code=422):
        self.code = code
        super().__init__(message)


def require(condition, message, code=422):
    if not condition:
        raise Problem(message, code)


def utc():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def uid():
    return str(uuid.uuid4())


def identifier(value):
    try:
        require(str(uuid.UUID(str(value))) == value, 'Canonical UUID required')
    except ValueError:
        raise Problem('Invalid UUID') from None
    return value


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def number(x, low=-1e7, high=1e7):
    return type(x) in (int, float) and low <= x <= high and math.isfinite(x)


def decode(raw, kind=dict):
    try:
        obj = json.loads(raw)
        require(isinstance(obj, kind), 'Unexpected JSON structure')
        encode(obj)  # reject nonfinite floats
        return obj
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise Problem('Malformed JSON') from None


def unpack(data, names, maximum):
    result = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        require(len(archive.infolist()) <= len(names), 'Unexpected archive members')
        for member in archive.infolist():
            name = member.filename
            require(name in names and name not in result and member.orig_filename == name,
                    'Unrecognized or duplicate ZIP member')
            require(member.compress_type in (0, 8) and not member.flag_bits & 1, 'Unsupported ZIP encoding')
            maximum -= member.file_size
            require(maximum >= 0 and (name == 'replay.npz' or name.endswith('.npy')
                                     or member.file_size <= 8*MIB), 'Archive too large', 413)
            result[name] = archive.read(member)
    return result


def replay(raw, spec, legacy=False):
    """Validate declared NPY sizes before allocation and reject arbitrary object arrays."""
    limit = 50000 if legacy else 8192
    cols = FIELDS + ('n','i')
    obs, actions = spec['obs_dim'], spec['n_actions']
    raw_arrays = unpack(raw, {k+'.npy' for k in cols}, (limit * (8*obs+actions+24) + MIB))
    require(len(raw_arrays) == len(cols), 'Incomplete replay')
    out = {}
    for k in cols:
        stream = io.BytesIO(raw_arrays[k+'.npy'])
        require(np.lib.format.read_magic(stream) == (1,0), 'Expected NPY 1.0 numeric arrays')
        shape, order, dtype = np.lib.format.read_array_header_1_0(stream)
        require(dtype.kind in 'biuf' and dtype.itemsize <= 8 and
                len(shape) <= 2 and all(0 <= n <= limit for n in shape) and
                math.prod(shape)*dtype.itemsize == len(stream.getbuffer())-stream.tell(),
                'Invalid numeric array dimensions')
        arr = np.frombuffer(stream.getbuffer()[stream.tell():], dtype=dtype).reshape(shape, order='F' if order else 'C')
        require(np.isfinite(arr).all(), 'Nonfinite replay')
        out[k] = arr
    for k in ('n','i'):
        require(out[k].shape == () and out[k].dtype.kind in 'iu', 'Invalid replay counters')
    n, i = int(out.pop('n')), int(out.pop('i'))
    require(0 < n <= limit and 0 <= i <= n, 'Invalid replay length')
    for k,v in out.items():
        width = {'s':obs, 's2':obs, 'm2':actions}.get(k)
        require(v.shape == ((n,width) if width else (n,)), 'Replay dimension mismatch for '+k)
        if k == 'a':
            require(v.dtype.kind in 'iu' and v.min() >= 0 and v.max() < actions, 'Invalid action index')
        elif k in ('d','m2'):
            require(((v==0)|(v==1)).all(), 'Invalid mask or terminal flag')
        else:
            require((np.abs(v.astype('float64')) <= 1e6).all(), 'Out-of-range observations or returns')
        out[k] = np.ascontiguousarray(v, dtype={'a':'<i4','m2':bool}.get(k,'<f4'))
    require(np.isclose(out['g'][:,None], np.power(spec['gamma'], np.arange(1,spec['n_step']+1))).any(1).all(),
            'Incompatible effective discount')
    if legacy and 0 < i < n:
        out = {k:np.roll(v,-i,axis=0) for k,v in out.items()}
    return out


def digest_rows(rows):
    return [sha(b''.join(rows[k][j].tobytes() for k in FIELDS)) for j in range(len(rows['a']))]


def valid_delta(d, spec):
    allowed = {'observations': EFFECT, 'openings': {'open_rec','open_exact'},
               'prices': {'place_cost','upg_cost'}}
    require(d.keys() <= allowed.keys(), 'Send only incremental knowledge events')
    for group,events in d.items():
        require(isinstance(events,list) and len(events)<=4096, 'Bad knowledge event list')
        for e in events:
            field, key = e['field'], e['key']
            require(field in allowed[group] and isinstance(key,str) and
                    re.fullmatch(r'[a-zA-Z0-9_+|:.-]{1,512}',key), 'Invalid knowledge key')
            if field=='hero_eff':
                require(key.isdigit() and int(key)<len(spec['slots']), 'Invalid hero slot')
            elif group!='openings':
                require(key.split('|')[0] in spec['towers'], 'Unknown tower key')
                if field in {'slot_eff','combo_eff'}:
                    slot = key.split('|')[1]
                    require(slot.isdigit() and int(slot)<len(spec['slots']), 'Invalid knowledge slot')
            if group=='openings':
                require(type(e['success']) is bool,'Invalid opening')
            else:
                require(number(e['value'],1 if group=='prices' else -1e6,1e6),'Bad knowledge value')


def parse_packet(data, profiles, trainer, importing=False):
    try:
        return _parse(data, profiles, trainer, importing)
    except Problem:
        raise
    except Exception as exc:
        raise Problem('Invalid game archive or missing field ('+type(exc).__name__+')') from None


def _parse(data, profiles, trainer, importing):
    files = unpack(data, MEMBERS | ({'knowledge.json'} if importing else set()),64*MIB)
    manifest = decode(files.pop('manifest.json'))
    from .compat import check_patch, tower_list
    cursor=manifest.get('schema')=='btd6ai.gamezip.v1'
    m = decode(files['metadata.json'])
    require(m.get('calibration') is not True and m.get('calibration_job_id') is None,'Calibration is not training data',409)
    if cursor:
        require(all(manifest.get(k)==m.get(k) for k in ['game_id','map_id','model_id','device_id','hero','mode','fingerprint']),
                'Manifest and metadata differ')
        require(all(k not in manifest or manifest[k]==m.get(k) for k in ('sweep_revision','alignment_verified')),'Manifest sweep metadata differs')
        require(manifest['files']=={k:{'sha256':sha(v),'bytes':len(v)} for k,v in files.items()},
                'Member checksum or size mismatch')
    else:
        require(manifest['protocol_version']==1 and manifest['files']=={k:sha(v) for k,v in files.items()},
                'Protocol or member checksum mismatch')
    require(m['device_id']==trainer, 'Wrong trainer identity',403)
    require(m.get('trainer_id') in (None,'',trainer),'Wrong trainer identity',403)
    identifier(m['game_id'])
    require(m['map_id'] in profiles, 'Map not provisioned',409)
    spec = profiles[m['map_id']]['spec']
    require(m['fingerprint']==profiles[m['map_id']]['fingerprint'] and
            m['hero']==spec['hero'] and m['mode']==spec['mode'], 'Incompatible training profile',409)
    legacy = m.get('legacy') is True
    require(importing or not legacy,'Legacy data requires the import endpoint')
    if legacy:
        require(files.keys() <= {'metadata.json','knowledge.json','replay.npz'}, 'Unexpected legacy member')
        if 'knowledge.json' in files:
            decode(files['knowledge.json'])
        result={'outcome':'legacy','rounds_done':0,'total_reward':0}
        diag, delta, towers = {}, {}, []
    else:
        require('knowledge.json' not in files, 'Cumulative knowledge is legacy-only')
        identifier(m['model_id'])
        if cursor:
            if m.get('exploration') is None:
                m['exploration']=m.get('exploration_percent') or 0
            require(m.get('monkey_knowledge',False) is False and m.get('map_revision')==profiles[m['map_id']]['fingerprint_body']['map_revision'],
                    'Map revision or Monkey Knowledge mismatch',409)
        start,end = (datetime.fromisoformat(m[k].replace('Z','+00:00')) for k in ('started_at','ended_at'))
        require(start.tzinfo and end.tzinfo and end>=start and number(m['exploration'],0,100),'Invalid time or exploration')
        result = decode(files['result.json'])
        if cursor:
            summary=result.get('summary') or {}
            ledger=decode(files['rewards.json'],(dict,list))
            final=(ledger.get('final') or {}) if isinstance(ledger,dict) else {}
            result.setdefault('rounds_done',result.get('last_round',result.get('rounds',0)))
            result.setdefault('total_reward',summary.get('ret',summary.get('total_reward',final.get('total',result.get('reward',0)))))
            result['outcome']={'win':'victory','won':'victory','loss':'defeat','lost':'defeat',
                'crash':'technical_failure','tracking_loss':'lost_tracking','abort':'aborted','technical':'technical_failure','truncated':'interrupted'}.get(result['outcome'],result['outcome'])
            if (manifest.get('replay_partial') or result.get('partial')) and result['outcome'] in ('victory','defeat'):
                result['outcome']='interrupted'
        require(result['outcome'] in OUTCOMES and type(result['rounds_done']) is int and
                0<=result['rounds_done']<=profiles[m['map_id']].get('max_rounds',95) and number(result['total_reward']),
                'Invalid game result')
        diag, delta, towers = decode(files['diagnostics.json']), decode(files['knowledge_delta.json']), decode(files['towers.json'],(list,dict) if cursor else list)
        if cursor:
            towers=tower_list(towers)
        if delta.get('semantics')=='replace_changed_keys':
            check_patch(delta,spec)
        else:
            valid_delta(delta,spec)
        decode(files['rewards.json'],(dict,list))
        for line in files.get('pops.jsonl',b'').splitlines():
            if line.strip():
                decode(line)
        require(len(towers)<=1024,'Too many tower records')
        for t in towers:
            require(isinstance(t['tower_id'],(str,int)) and t['name'] in spec['towers'] and
                    type(t['slot']) is int and 0<=t['slot']<len(spec['slots']), 'Unknown tower or slot')
            for key in ('actual','intended'):
                pos=t.get(key)
                require(pos is None or (len(pos)==2 and all(number(x,0,1) for x in pos)), 'Invalid normalized location')
            require(t.get('pops') is None or number(t['pops'],0,1e12),'Invalid pops')
    flags = []
    complete = result['outcome'] in ('victory','defeat','legacy')
    if legacy:
        flags.append('Historical import: verify provenance before release')
    for k in ('ocr_failures','invalid_money_reads','placement_failures','repeated_frames'):
        v=diag.get(k,0)
        require(number(v,0,1e9),'Invalid diagnostic count')
        if v >= {'ocr_failures':6,'invalid_money_reads':3,'placement_failures':12,'repeated_frames':60}[k]:
            flags.append(f'{k} = {v}')
    if cursor:
        client_flags=diag.get('flags',[])
        require(isinstance(client_flags,list) and all(isinstance(flag,str) for flag in client_flags),'Invalid diagnostic flags')
        for key in ('invalid_action','impossible_balance','watchdog','repeated_observation_hash','low_ocr_confidence'):
            if key in client_flags:
                flags.append(key)
        if diag.get('ocr_low_readings',0)>=6:
            flags.append('Repeated low confidence OCR')
    if diag.get('tracking_lost'):
        flags.append('Tracking lost')
    rows=None
    if complete or (not cursor and 'replay.npz' in files):
        rows=replay(files['replay.npz'],spec,legacy)
        n=len(rows['a'])
        if not legacy:
            actions=[decode(l) for l in files['actions.jsonl'].splitlines() if l.strip()]
            require(len(actions)==n and all(a.get('step',a.get('i'))==j and a['action']==int(rows['a'][j])
                    for j,a in enumerate(actions)), 'Action log and finalized replay differ')
            if complete and not rows['d'][-1]:
                flags.append('No terminal transition')
            if n>=12:
                repeat=np.equal(rows['s'][1:],rows['s'][:-1]).all(1) & (rows['a'][1:]==rows['a'][:-1])
                if repeat.mean()>.85:
                    flags.append('Repeated observation and action on over 85% of steps')
            if ((~rows['m2'].any(1)) & (rows['d']==0)).any():
                flags.append('Empty nonterminal action mask')
            if np.max(np.abs(rows['r']))>10000:
                flags.append('Extreme return')
    return dict(meta=m,result=result,rows=rows,towers=towers,diag=diag,delta=delta,flags=flags,
                complete=complete,legacy=legacy,content=sha(encode(manifest['files'])))
