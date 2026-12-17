"""Adapter for the trainer's btd6ai.gamezip.v1 and replace_changed_keys payloads."""
from .packets import EFFECT, require, number, valid_delta


def check_patch(patch,spec):
    fields=patch.get('keys')
    require(isinstance(fields,dict) and len(fields)<=64,'Invalid knowledge patch')
    for field,event in fields.items():
        if field not in EFFECT | {'open_exact','open_rec','upg_cost','place_cost'}:
            continue
        changes=event.get('set',{})
        require(isinstance(changes,dict) and len(changes)<=2048,'Bad changed keys')
        for key,pair in changes.items():
            if field in EFFECT or field.startswith('open_'):
                val,n=pair
                require(type(n) is int and 0<=n<=1000000 and number(val,-1e6,1e6),'Bad estimate or count')
                if field.startswith('open_'):
                    require(type(val) is int and 0<=val<=n,'Bad opener record')
                    valid_delta({'openings':[dict(field=field,key=key,success=True)]},spec)
                else:
                    valid_delta({'observations':[dict(field=field,key=key,value=val)]},spec)
            else:
                valid_delta({'prices':[dict(field=field,key=key,value=pair)]},spec)


def merge_patch(current,base,patch):
    """Rebase each update on the version used by this game. Never copy global counters."""
    for field,event in patch['keys'].items():
        if field not in EFFECT | {'open_exact','open_rec','upg_cost','place_cost'}:
            continue
        book=current.setdefault(field,{})
        for key,pair in event.get('set',{}).items():
            before=base.get(field,{}).get(key)
            if field in ('upg_cost','place_cost'):
                if book.get(key)==before:
                    book[key]=int(pair)
                continue
            old,count=before or (0,0)
            now,n=book.get(key,[0,0])
            added=pair[1]-count
            if field.startswith('open_'):
                wins=pair[0]-old
                require(0<=wins<=added<=32,'Opening patch is inconsistent with its base version')
                book[key]=[now+wins,n+added]
            else:
                if added==0 and count==1000 and pair[0]!=old:
                    added=1
                require(0<=added<=64,'Estimate count is inconsistent with its base version')
                if not added:
                    continue
                # For concurrent estimates recover the effective sample mean from
                # the trainer's smoothing rule and apply its weight to the current mean.
                alpha=.4 if field=='hero_eff' else .3
                def retained(initial):
                    r=1.
                    for j in range(added):
                        r*=1-max(alpha,1/(initial+j+1))
                    return r
                r=retained(count)
                v=(pair[0]-old*r)/(1-r)
                a=retained(n)
                book[key]=[round(a*now+(1-a)*v,4 if field=='hero_eff' else 3),min(1000,n+added)]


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
