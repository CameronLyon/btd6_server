"""Adapter for the trainer's btd6ai.gamezip.v1 and replace_changed_keys payloads."""
from .packets import require, valid_delta
from .reward_only import PRICES


def check_patch(patch,spec):
    """Old clients can still upload replays; only technical price changes matter."""
    fields=patch.get('keys')
    require(isinstance(fields,dict) and len(fields)<=64,'Invalid knowledge patch')
    for field,event in fields.items():
        if field not in PRICES:
            continue
        changes=event.get('set',{})
        require(isinstance(changes,dict) and len(changes)<=2048,'Bad changed keys')
        for key,value in changes.items():
            valid_delta({'prices':[dict(field=field,key=key,value=value)]},spec)


def merge_patch(current,base,patch):
    """Compare only price changes to their original server snapshot."""
    for field,event in patch['keys'].items():
        if field not in PRICES:
            continue
        book=current.setdefault(field,{})
        for key,value in event.get('set',{}).items():
            if book.get(key)==base.get(field,{}).get(key):
                book[key]=int(value)


def tower_list(records):
    if isinstance(records,dict):
        records=records.get('events',records.get('towers',[]))
    result=[]
    for i,t in enumerate(records):
        if t.get('event')=='placed':
            result.append({'name':t['tower'],'slot':t['slot'],'tower_id':i})
        elif 'tower_id' in t and 'name' in t:
            result.append(t)
    return result
