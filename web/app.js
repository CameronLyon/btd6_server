'use strict';
const $=s=>document.getElementById(s);
let key=sessionStorage.getItem('serverKey')||'', data, map, tab='Overview', toastTimer, busy=false;
let calPreview=null,calDraft={map_id:'',trainer:'',prepared:false,proximity:35,coverage:30,dispersion:25,clearance:10};
let sweepData=null,mapLoading=false,sweepTerrain=true,sweepSlots=true;
const icons={
 Overview:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
 Trainers:'M3 4h18v13H3zM12 17v4M8 21h8M6 11h3l2-4 3 7 2-3h2',
 Maps:'M3 5l6-2 6 2 6-2v16l-6 2-6-2-6 2zM9 3v16M15 5v16',
 Games:'M4 5h16v15H4zM4 10h16M9 10v10M7 3v4M17 3v4',
 Knowledge:'M4 19V9l6-4 5 2 5-3v12l-5 3-5-2-6 2zM10 5v12M15 7v12',
 Models:'M12 2 2 7l10 5 10-5zM2 12l10 5 10-5M2 17l10 5 10-5',
 Irregularities:'M12 3 2 21h20zM12 9v5M12 17v.2',
 Activity:'M3 12a9 9 0 1 0 2-6L3 9M3 4v5h5M12 7v5l4 2'
};
function h(x){return String(x??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
const pretty=x=>h(x).replaceAll('_',' ').replace(/\b\w/g,c=>c.toUpperCase());
const fmt=x=>x==null?'—':Number(x).toLocaleString(undefined,{maximumFractionDigits:2});
const short=x=>'<code title="'+h(x)+'">'+h(x?.slice(0,8))+'</code>';
const time=x=>new Date(x).toLocaleString(undefined,{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'});
const pill=(x,kind='')=>'<span class="pill '+kind+'">'+h(x)+'</span>';
const btn=(act,label,id='',extra='',disabled=false)=>'<button data-act="'+act+'" data-id="'+h(id)+'" class="'+extra+'" '+(disabled?'disabled':'')+'>'+h(label)+'</button>';
const empty=(a,b)=>'<div class="empty"><strong>'+a+'</strong>'+b+'</div>';
const head=(a,b='',extra='')=>'<div class="head"><div><h2>'+a+'</h2><div class="sub">'+b+'</div></div>'+extra+'</div>';
const card=(title,desc,body,extra='')=>'<article class="full">'+head(title,desc,extra)+body+'</article>';
const stat=(a,b,c)=>'<article class="stat"><span>'+a+'</span><strong>'+b+'</strong><small>'+c+'</small></article>';
function table(cols,rows){
 if(!rows.length)return empty('No records yet','New entries will appear here automatically.');
 return '<div class="scroll"><table><thead><tr>'+cols.map(x=>'<th>'+x+'</th>').join('')+'</tr></thead><tbody>'+
 rows.map(r=>'<tr>'+r.map(v=>'<td'+(String(v).length>70&&!String(v).includes('<')?' class="wrap"':'')+'>'+v+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
}
async function api(path,body){
 const res=await fetch('/admin/'+path,{method:body?'POST':'GET',headers:{Authorization:'Bearer '+key,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
 const obj=await res.json();
 if(res.status===401||res.status===403)signout();
 if(!res.ok)throw Error(obj.error||'Server unavailable');
 return obj;
}
function notify(text){
 $('toast').hidden=false;$('toast').textContent=text;clearTimeout(toastTimer);
 toastTimer=setTimeout(()=>$('toast').hidden=true,4500);
}
function chart(scores){
 const values=scores.map(x=>Number(x.total)).filter(Number.isFinite);
 if(!values.length)return empty('Waiting for scores','Complete a game to start the chart.');
 const low=Math.floor(Math.min(...values,0)/10)*10, high=Math.ceil(Math.max(...values,1)/10)*10;
 const x=i=>48+i*528/Math.max(values.length-1,1),y=v=>205-(v-low)*178/(high-low);
 const path=values.map((v,i)=>x(i)+','+y(v)).join(' ');
 const grid=Array.from({length:5},(_,i)=>low+(high-low)*i/4).map(v=>
 '<text x="37" y="'+(y(v)+4)+'" text-anchor="end">'+fmt(v)+'</text><path stroke="#dce7e5" d="M48 '+y(v)+'H576"/>').join('');
 return '<svg viewBox="0 0 600 242" class="chart" role="img" aria-label="Total reward from oldest to newest game" fill="#587176" font-size="12">'+
 '<defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="#30b18b" stop-opacity=".28"/><stop offset="1" stop-color="#30b18b" stop-opacity=".02"/></linearGradient></defs>'+
 grid+'<polygon points="48,205 '+path+' 576,205" fill="url(#area)"/><polyline points="'+path+'" fill="none" stroke="#097a64" stroke-width="2.7" stroke-linejoin="round"/>'+
 values.map((v,i)=>'<circle cx="'+x(i)+'" cy="'+y(v)+'" r="'+(i===values.length-1?5:3.25)+'" fill="#087964" stroke="white"><title>Game '+(i+1)+' · '+fmt(v)+'</title></circle>').join('')+
 '<text x="48" y="231">Oldest</text><text x="576" y="231" text-anchor="end">Latest</text></svg>';
}
const ranking=obj=>Object.entries(obj||{}).sort((a,b)=>b[1]-a[1]);
function bars(){
 const list=ranking(map.placements).slice(0,6);
 if(!list.length)return empty('No placement counts yet','Newly trained games will populate this chart.');
 return '<div class="bars">'+list.map(([name,n])=>'<div><div class="row"><span>'+pretty(name)+'</span><small>'+fmt(n)+' placements</small></div><div class="rail"><svg><rect width="'+Math.min(100,100*n/list[0][1])+'%" height="6"/></svg></div></div>').join('')+'</div>';
}
function requests(){
 return data.requests.length?card('Connection requests','Verify the device ID on the trainer before approval. Restart the trainer after approval.',table(['Name','Device ID','Requested','Decision'],data.requests.map(x=>[h(x.name),h(x.device_id),time(x.requested),btn('approve','Approve',x.device_id)+' '+btn('deny','Deny',x.device_id,'red')]))):'';
}
function trainerList(){
 if(!data.trainers.length)return empty('No trainers connected','Start a trainer to request approval or use Add trainer to issue a token.');
 return table(['Trainer','Connection','Map','Round','Exploration','Pending','Last seen'],data.trainers.map(t=>[
  h(t.name),pill(t.online?'Online':'Offline',t.online?'on':''),pretty(t.status.map_id),fmt(t.status.round),fmt(t.status.exploration)+'%',fmt(t.status.pending_uploads),t.seen?time(t.seen*1000):'—']));
}
function overview(){
 const m=map.model, all=data.totals.find(x=>x.map_id===map.map_id), online=data.trainers.filter(t=>t.online).length;
 return '<div class="stats">'+stat('Active model','v'+m.version,fmt(m.updates)+' optimizer updates')+
 stat('Replay samples',fmt(m.samples),'Active training buffer')+
 stat('Trainers online',online+' / '+data.trainers.length,'Across all maps')+
 stat('Win rate',all?fmt(100*all.wins/all.games)+'%':'—',fmt(all?.games||0)+' server games')+'</div>'+
 '<div class="split"><article>'+head('Reward history','Last '+map.scores.length+' scores, including imported history',pill('Per game','on'))+chart(map.scores)+'</article>'+
 '<article>'+head('Most used towers','Recorded placements in trained games since this update')+bars()+'</article></div>'+
 requests()+card('Trainer status','Live across all maps',trainerList(),btn('goto','Manage trainers','Trainers'));
}
function trainer(t){
 const s=t.status,paused=s.paused||s.status==='paused',lock=s.kill_latched||s.status==='killed';
 const command=data.commands.find(x=>x.trainer_id===t.id);
 const row=(a,b)=>'<div><small>'+a+'</small><strong>'+b+'</strong></div>';
 return '<article>'+head(h(t.name),short(t.id)+' · '+pretty(s.map_id),pill(t.online?(s.status||'Connected'):'Offline',t.online?'on':''))+
 '<div class="detail">'+row('Round',fmt(s.round))+row('Money','$'+fmt(s.money))+row('Lives',fmt(s.lives))+row('Exploration',fmt(s.exploration)+'%')+
 row('Uploads',fmt(s.pending_uploads))+row('Model',short(s.model_id))+'</div><p>'+h(s.task||'Waiting for telemetry')+'</p>'+
 (t.online?'':'<p>Remote stop unavailable. Use F10 on the device.</p>')+
 '<div class="actions">'+btn(paused?'resume':'stop',paused?'Resume':'Stop',t.id,'',!t.online||lock)+btn('skip_round','Skip Round',t.id,'',!t.can_skip_round)+
 btn(lock?'clear_kill':'kill_switch',lock?'Kill Switch Off':'Kill Switch',t.id,lock?'':'red',!t.online)+btn('sync','Sync with Server',t.id,'',!t.online)+btn('exploration','Exploration',t.id,'',!t.online)+'</div>'+
 (command?'<p>Last request · '+pretty(command.action)+' · '+h(command.status)+' '+h(command.reason)+'</p>':'')+
 '<div class="actions">'+btn(t.held?'unhold':'hold',t.held?'Unhold data':'Hold new data',t.id)+btn('revoke','Revoke token',t.id,'red')+'</div></article>';
}

function calWeights(){return Object.fromEntries(['proximity','coverage','dispersion','clearance'].map(k=>[k,Number(calDraft[k])]))}
function rememberCal(e){const k=e.target.dataset?.cal;if(k)calDraft[k]=e.target.type==='checkbox'?e.target.checked:e.target.value}
function mapEditing(){return tab==='Maps'&&document.activeElement?.matches('#content input,#content select')}
function selectedCalTrainer(){return data.trainers.find(t=>!t.held&&t.online&&(!calDraft.trainer||t.id===calDraft.trainer))}
function calibrationPanel(){
 const eligible=data.trainers.filter(t=>!t.held&&t.online),d=calDraft;
 const selected=selectedCalTrainer();if(!d.trainer)d.trainer=selected?.id||'';
 const weights=['proximity','coverage','dispersion','clearance'].map(k=>'<label>'+pretty(k)+' <input type="number" min="0" max="100" step="1" data-cal="'+k+'" value="'+h(d[k])+'" class="weight-input"></label>').join(' ');
 const legacy=(data.legacy_sweeps||[]);
 const conflicts=legacy.length?'<div class="legacy-notice"><strong>Unfinished terrain-only assignments from the previous version</strong><p>Dismiss these to free their map or trainer for full calibration. Published map data is unchanged.</p>'+legacy.map(j=>'<div class="actions">'+h(j.map_id)+' · '+h(data.trainers.find(t=>t.id===j.device_id)?.name||'Operator')+' · '+pretty(j.status)+' '+btn('legacy_dismiss','Dismiss old '+(j.status==='submitted'?'proposal':'assignment'),j.id,'red')+'</div>').join('')+'</div>':'';
 const form='<p>On the assigned trainer, open the correct empty custom challenge with infinite lives/cash and the slow purple or blue Bloon wave. The operator must start the scan on that PC.</p>'+
   '<div class="actions"><label>Map ID <input data-cal="map_id" placeholder="'+h(map.map_id)+'" value="'+h(d.map_id)+'" aria-label="Map ID (leave blank for selected map)"></label><label>Trainer <select data-cal="trainer">'+(d.trainer&&!selected?'<option selected disabled>Previously selected trainer unavailable</option>':'')+(eligible.length?eligible.map(t=>'<option value="'+h(t.id)+'" '+(d.trainer===t.id?'selected':'')+'>'+h(t.name)+(t.status.game_id?' (playing)':t.status.kill_latched||t.status.paused?' (held)':' (idle)')+'</option>').join(''):'<option>No online trainers</option>')+'</select></label></div><small>Leave Map ID blank to calibrate the selected map, or enter a new map slug.</small>'+
   '<div class="cal-weights"><strong>New-slot placement weights</strong><div class="actions">'+weights+'</div><small>Proximity to track, track coverage, spacing, and room for towers. Existing valid slots retain their IDs.</small></div>'+
   '<div class="actions"><label><input type="checkbox" data-cal="prepared" '+(d.prepared?'checked':'')+'> Correct challenge is prepared</label>'+btn('calibration_request','Assign full calibration','','primary',!selected)+'</div>'+conflicts;
 const rows=(data.calibrations||[]).map(j=>{
   const t=data.trainers.find(t=>t.id===j.device_id),s=t?.status||{},active=['assigned','scanning'].includes(j.status);
   const reported=s.calibration_job_id===j.id;
   const details=j.decision||(active&&reported?(s.calibration_detail||s.calibration_phase||s.task):null)||(j.status==='assigned'?'Waiting for operator to press Scan':j.status==='scanning'?'Scanning; waiting for telemetry':j.status==='submitted'?'Ready for review':j.reason);
   return [h(j.map_id),h(t?.name||j.device_id),pill(pretty(j.status),j.status==='published'?'on':j.status==='submitted'?'hold':''),h(details),
     (j.has_proposal?btn('calibration_preview','Preview',j.id):'')+(j.status==='submitted'?btn('calibration_reject','Reject',j.id,'red'):active?btn('calibration_cancel','Cancel',j.id,'red'):'')];
 });
 return card('Full map calibration','64 slots · Terrain, track, and Dartling aim',form)+
   card('Calibrations','Assignments and submissions across all maps',table(['Map','Trainer','Status','Details',''],rows));
}
function mapsView(){
 const p=calPreview,g=p?.geometry,latest=(data.calibrations||[]).find(j=>j.id===p?.id);
 if(latest&&p)p.status=latest.status;
 const review=p?.track_review;
 const evidence=review?'<p>Reported wave end: <strong>'+pretty(review.round_end)+'</strong> · Bloon color: <strong>'+pretty(review.bloon_color)+'</strong> · '+fmt(review.usable_frames)+' usable frames</p>':'';
 const overlaps=review?.slot_track_overlaps||[];
 const warning=overlaps.length?'<div class="legacy-notice"><strong>Review track near existing slots</strong><p>Slot IDs '+h(overlaps.join(', '))+' overlap the detected track lattice. Verify the centerline and terrain before publishing. No learned slots have been moved.</p></div>':'';
 const proposal=g?card('Calibration preview: '+h(p.map_id),
   '64 slots · orange track · green land · blue water · red Dartling target',
   '<canvas id="calCanvas" class="map-canvas" width="960" height="600"></canvas><p>'+fmt(g.scan.track_frames)+' analyzed frames · '+fmt(g.scan.path_cells)+' track cells · '+g.scan.canonical_slots.length+' proposed slots</p>'+evidence+warning,
   '<div class="actions">'+btn('calibration_close','Back to published map')+
   (p.status==='submitted'?btn('calibration_regenerate','Regenerate using weights above',p.id)+btn('calibration_approve','Publish 64-slot configuration',p.id,'primary'):'')+'</div>'):'';
 return calibrationPanel()+(proposal||terrainView());
}
function paintCalibration(){
 const canvas=$('calCanvas'),p=calPreview,g=p?.geometry;if(!canvas||!g)return;
 const img=new Image();img.onload=()=>{
   if(!canvas.isConnected)return;
   canvas.width=img.naturalWidth;canvas.height=img.naturalHeight;
   const c=canvas.getContext('2d'),s=g.scan,fx=canvas.width/g.canonical.frame.w,fy=canvas.height/g.canonical.frame.h;
   c.drawImage(img,0,0);const [left,top]=g.field,dx=s.step_x*fx,dy=s.step_y*fy;
   for(let r=0;r<s.land_grid.length;r++)for(let col=0;col<s.land_grid[r].length;col++){
     const color=s.track_grid[r][col]==='1'?'rgba(255,150,35,.85)':s.land_grid[r][col]==='1'?'rgba(60,220,105,.32)':s.water_grid[r][col]==='1'?'rgba(45,150,255,.42)':null;
     if(color){c.fillStyle=color;c.fillRect(left*fx+col*dx-dx/2,top*fy+r*dy-dy/2,dx,dy)}
   }
   for(const slot of s.canonical_slots){const x=slot.xy[0]*fx,y=slot.xy[1]*fy;c.fillStyle=slot.large?'#674399':'#123d48';c.beginPath();c.arc(x,y,8,0,Math.PI*2);c.fill();c.strokeStyle=slot.id<32?'#fff':'#ffdf93';c.stroke();c.fillStyle='#fff';c.font='bold 9px Segoe UI';c.textAlign='center';c.textBaseline='middle';c.fillText(slot.id,x,y)}
   const aim=s.dartling_spot;c.strokeStyle='#ff3030';c.lineWidth=3;c.beginPath();c.moveTo(aim[0]*fx-8,aim[1]*fy);c.lineTo(aim[0]*fx+8,aim[1]*fy);c.moveTo(aim[0]*fx,aim[1]*fy-8);c.lineTo(aim[0]*fx,aim[1]*fy+8);c.stroke();
 };img.src=p.reference_image;
}

function terrainView(){
 const d=sweepData;
 if(!d||d.map_id!==map.map_id)return card('Published map','Loading terrain and reference image.','');
 const stats=d.stats,scan=d.scan;
 const preview='<div class="map-tools"><div class="actions">'+btn('map_terrain',sweepTerrain?'Hide terrain':'Show terrain')+btn('map_slots',sweepSlots?'Hide slots':'Show slots')+'</div>'+
   '<div class="map-legend"><span><i class="land"></i>Land</span><span><i class="water"></i>Water</span><span><i class="blocked"></i>Unplaceable / unverified</span><span><i class="slot"></i>Canonical slot</span><span><i class="track"></i>Track</span><span><i class="aim"></i>Dartling aim</span></div></div>'+
   '<canvas id="mapCanvas" class="map-canvas" width="960" height="600" aria-label="Published map reference, numbered slots and track"></canvas>'+
   '<div class="map-counts"><span><b>'+fmt(stats.land)+'</b> land</span><span><b>'+fmt(stats.water)+'</b> water</span><span><b>'+fmt(stats.unplaceable)+'</b> other</span><span><b>'+d.slots.length+'</b> fixed slots</span></div>'+
   (!scan.track_grid?'<p>Track not calibrated yet. Assign a full calibration to generate the 64-slot layout and Dartling aim.</p>':'');
 const align=data.trainers.filter(t=>t.status.map_id===d.map_id).map(t=>{
   const s=t.status,reports=s.sweep_revision!=null,match=reports&&Number(s.sweep_revision)===d.sweep_revision&&Number(s.map_revision)===d.map_revision;
   return [h(t.name),pill(t.online?'Online':'Offline',t.online?'on':''),reports?fmt(s.sweep_revision):'Not reported',pill(match&&s.alignment_status==='verified'?'Verified (trainer report)':reports&&!match?'Revision differs':(s.alignment_status||'Not verified'),match&&s.alignment_status==='verified'?'on':'hold'),fmt(s.alignment_rms),fmt(s.disabled_slots)];
 });
 return card('Published map: '+pretty(d.map_id),'Layout revision '+d.map_revision+' · Terrain revision '+d.sweep_revision,preview)+
   '<article class="full"><details><summary>Trainer screen alignment</summary>'+table(['Trainer','Link','Terrain revision','Alignment','RMS px','Disabled slots'],align)+'</details>'+
   '<details><summary>Published calibration history</summary>'+table(['Revision','Published','Decision','Geometry hash'],[...d.history].reverse().map(r=>['v'+r.revision,r.created?time(r.created):'-',h(r.reason),short(r.sha256)]))+'</details></article>';
}
function paintMap(){
 paintCalibration();
 const canvas=$('mapCanvas'),d=sweepData;if(!canvas||!d)return;
 const scan=d.scan;
 const img=new Image();
 img.onload=()=>{
   if(!canvas.isConnected)return;
   canvas.width=img.naturalWidth;canvas.height=img.naturalHeight;
   const c=canvas.getContext('2d');c.drawImage(img,0,0);
   const sx=canvas.width/d.reference_screen.w, sy=canvas.height/d.reference_screen.h;
   const [left,top]=d.field, dx=scan.step_x*sx,dy=scan.step_y*sy;
   if(sweepTerrain){
     for(let y=0;y<scan.land_grid.length;y++)for(let x=0;x<scan.land_grid[y].length;x++){
       c.fillStyle=scan.land_grid[y][x]==='1'?'rgba(70,220,105,.37)':scan.water_grid[y][x]==='1'?'rgba(45,150,255,.45)':'rgba(160,43,53,.14)';
       c.fillRect(left*sx+x*dx-dx/2,top*sy+y*dy-dy/2,dx,dy);
     }
   }
   if(scan.track_grid)for(let y=0;y<scan.track_grid.length;y++)for(let x=0;x<scan.track_grid[y].length;x++)if(scan.track_grid[y][x]==='1'){c.fillStyle='rgba(255,147,45,.85)';c.fillRect(left*sx+x*dx-dx/2,top*sy+y*dy-dy/2,dx,dy)}
   if(scan.dartling_spot){c.fillStyle='#ff3f3f';c.beginPath();c.arc(scan.dartling_spot[0]*sx,scan.dartling_spot[1]*sy,7,0,Math.PI*2);c.fill()}
   if(sweepSlots)for(const slot of d.slots){
     const x=slot.xy[0]*sx,y=slot.xy[1]*sy,r=slot.large?11:9;
     c.beginPath();c.arc(x,y,r,0,Math.PI*2);c.fillStyle=slot.large?'#203b27':'#122d38';c.fill();c.lineWidth=1.5;
     c.strokeStyle=slot.large?'#f7e29a':'#fff';c.stroke();c.font='bold 10px Segoe UI';c.textAlign='center';c.textBaseline='middle';c.fillStyle='#fff';c.fillText(slot.id,x,y);
   }
 };
 img.src=d.reference_image;
}
async function loadMap(){
 if(tab!=='Maps'||!map||mapLoading)return;
 const mid=map.map_id;mapLoading=true;
 try{const result=await api('maps/'+encodeURIComponent(mid)+'/sweeps');
   if(tab!=='Maps'||map.map_id!==mid)return;
   sweepData=result;
   if(!mapEditing()&&!$('dialog').open){$('content').innerHTML=mapsView();paintMap();}
 }catch(err){notify('Map data: '+err.message)}
 finally{mapLoading=false}
}
function view(){
 const games=data.games.filter(g=>g.map_id===map.map_id);
 switch(tab){
 case 'Overview':return overview();
 case 'Trainers':return requests()+(data.trainers.length?'<div class="cards">'+data.trainers.map(trainer).join('')+'</div>':trainerList());
 case 'Maps':return mapsView();
 case 'Games':return card('Game archive','Latest 150 submissions across the server, filtered by map',table(
 ['Received','Trainer','Outcome','Rounds','Reward','Samples','Sweep','State','Game ID'],games.map(g=>[time(g.created),h(g.name),pretty(g.outcome),fmt(g.rounds_done),fmt(g.reward),fmt(g.samples),g.sweep_revision?'v'+fmt(g.sweep_revision):'Unreported',pill(g.state,g.state==='held'?'hold':''),short(g.game_id)])));
 case 'Knowledge':return '<div class="split"><article>'+head('Tower usage','Recorded placements in trained games; not a performance score')+
 table(['Tower','Placements'],ranking(map.placements).map(([name,n])=>[pretty(name),fmt(n)]))+'</article><article>'+head('Placement history','Recorded usage by slot since this update')+
 table(['Slot','Terrain','Placements'],map.slots.map(slot=>[slot.id,h(slot.kind),fmt(Object.entries(map.placement_slots||{}).filter(([k])=>k.endsWith('|'+slot.id)).reduce((sum,[k,n])=>sum+n,0))]))+'</article></div>';
 case 'Models':return card('Published checkpoints','Restoring creates a new version with the selected weights and optimizer. Current knowledge and replay stay in use.',table(
 ['Version','Published','Samples','Updates','Mean loss','Model ID',''],data.models.filter(m=>m.map_id===map.map_id).map(m=>['v'+m.version,time(m.created),fmt(m.samples),fmt(m.updates),m.loss?.toFixed(4)??'—',short(m.id),m.id===map.model.id?pill('Active','on'):m.compatible===false?pill('Previous schema/layout','hold'):btn('rollback','Restore',m.id)])),btn('backup','Back up all maps'));
 case 'Irregularities':return card('Held for review','Across all maps. Held data cannot update weights or shared knowledge.',data.held.length?table(['Trainer','Map','Game','Reason','Review'],data.held.map(g=>
 [h(g.name),pretty(g.map_id),short(g.game_id),h(g.evidence.join(' · ')),btn('release','Release',g.game_id)+' '+btn('reject','Reject',g.game_id,'red')])):empty('Review queue is clear','Flagged games will appear here before training.'))+
 card('Trainer holds','A hold blocks queued, in-progress and future submissions from publication. Unholding does not release individual games.',table(['Device','Identity','Held games','Status',''],data.trainers.map(t=>[h(t.name),short(t.id),data.held.filter(g=>g.trainer_id===t.id).length,pill(t.held?'Held':'Accepting',t.held?'hold':'on'),btn(t.held?'unhold':'hold',t.held?'Unhold':'Hold data',t.id)])))+
 card('Historical files','Raw files have no verified game ancestry. Knowledge snapshots are retained for inspection only.',table(['Received','Map','Kind','File hash','Device',''],data.history.map(v=>[time(v.created),pretty(v.map_id),pretty(v.kind),short(v.hash),short(v.device_id),v.kind==='replay'?btn('historical','Verify layout',v.map_id+':'+v.hash):'Archive only'])))+
 card('Invalid packets','Malformed uploads are refused before entering the queue.',table(['Received','Trainer ID','Reason'],data.audit.filter(a=>a.action==='invalid packet').map(a=>[time(a.created),short(a.actor),h(a.reason)])));
 case 'Activity':return card('Audit log','Last 50 server events across all maps',table(['Time','Actor','Subject','Event','Details'],data.audit.map(a=>[time(a.created),short(a.actor),short(a.subject),pretty(a.action),h(a.reason)])));
 }
}
function draw(){
 map=data.maps.find(x=>x.map_id===$('map').value)||data.maps[0];
 if($('map').options.length!==data.maps.length)$('map').innerHTML=data.maps.map(x=>'<option value="'+h(x.map_id)+'">'+pretty(x.map_id)+'</option>').join('');
 $('title').textContent=tab;
 $('eyebrow').textContent=['Activity','Trainers','Irregularities'].includes(tab)?'Server   /   All maps':map.map_id.replaceAll('_',' ')+'   /   '+map.mode+'   /   '+map.hero;
 $('nav').innerHTML=Object.entries(icons).map(([s,d])=>'<button class="'+(tab===s?'active':'')+'" data-act="goto" data-id="'+s+'"><svg viewBox="0 0 24 24"><path d="'+d+'"/></svg>'+s+(s==='Irregularities'&&data.held.length?'<b>'+data.held.length+'</b>':'')+'</button>').join('');
 $('feed').textContent='Discord · '+(!data.discord.enabled?'Disabled':data.discord.connected?'Connected':'Disconnected');
 $('content').innerHTML=view();if(tab==='Maps')paintMap();
}
async function refresh(){
 if(!key||busy)return;
 busy=true;
 try{
 const result=await api('state');if(!key)return;data=result;
 $('login').hidden=true;$('shell').hidden=false;$('warning').hidden=true;
 $('connection').innerHTML='<span class="dot on"></span>Server online';
 if(!$('dialog').open&&!document.querySelector('button:active')&&!mapEditing()){draw();if(tab==='Maps')await loadMap();}
 }catch(e){$('warning').hidden=false;$('warning').textContent='Status unavailable. Display may be stale. '+e.message;
 $('connection').textContent='Server unavailable';$('loginError').textContent=e.message}
 finally{busy=false}
}
function signout(){sessionStorage.removeItem('serverKey');key='';data=null;sweepData=null;calPreview=null;$('gate').reset();$('shell').hidden=true;$('login').hidden=false;$('content').innerHTML='';$('dialog').close()}
$('gate').onsubmit=async e=>{e.preventDefault();key=$('token').value.trim();await refresh();if(data)sessionStorage.setItem('serverKey',key)};
$('logout').onclick=signout;$('map').onchange=()=>{calPreview=null;calDraft.map_id='';calDraft.prepared=false;draw();loadMap()};
document.addEventListener('change',e=>{rememberCal(e);if(e.target.dataset?.cal==='trainer')draw()});
document.addEventListener('input',rememberCal);
function ask(title,prompt,field,action,secret=false){
 const d=$('dialog'),input=$('field');
 $('caption').textContent=title;$('prompt').textContent=prompt;$('reason').textContent='';
 input.hidden=!field;input.required=!!field;input.value=secret?field:'';input.readOnly=secret;
 input.placeholder=secret?'':field||'';$('confirm').textContent=secret?'Done':'Confirm';$('cancel').hidden=secret;
 $('form').onsubmit=async e=>{e.preventDefault();$('confirm').disabled=true;
 try{const next=action?await action(input.value):null;d.close();if(next)next();else refresh()}
 catch(err){$('reason').textContent=err.message}finally{$('confirm').disabled=false}};
 d.showModal();if(secret)input.select();
}
$('cancel').onclick=()=>$('dialog').close();
$('dialog').onclose=()=>{if(!$('dialog').open)$('field').value=''};
$('invite').onclick=()=>ask('Add trainer','Issue one token per device. It binds on first use.','Device label',async label=>{
 const r=await api('provision',{label});return ()=>ask('Trainer token','Copy this token now. It will not be shown again. Keep it private.',r.token,null,true)});
document.addEventListener('click',async e=>{
 const el=e.target.closest('button[data-act]');if(!el)return;
 const {act,id}=el.dataset;
 if(act==='goto'){tab=id;draw();if(tab==='Maps')loadMap();window.scrollTo(0,0);return}
 const submit=async (route,body)=>{const r=await api(route,body);notify(r.command_id?'Requested. Await trainer confirmation.':r.backup?'Backup saved · '+r.backup:'Request complete')};
 if(act.startsWith('calibration_')){
   try{
     if(act==='calibration_request'){
       const d=calDraft,mid=(d.map_id.trim()||map.map_id),trainer=selectedCalTrainer();
       if(!d.prepared)throw Error('Confirm the correct empty challenge is prepared.');
       if(!trainer)throw Error('Choose an online trainer.');
       el.disabled=true;
       try{await api(act,{map_id:mid,id:trainer.id,prepared:true,weights:calWeights()});
         calDraft.prepared=false;calPreview=null;notify('Calibration assigned. Open the prepared challenge and press Scan on the trainer.');await refresh();
       }finally{el.disabled=false}return;
     }
     if(act==='calibration_close'){calPreview=null;draw();loadMap();return}
     if(act==='calibration_preview'){calPreview=await api('calibrations/'+id);Object.assign(calDraft,calPreview.weights);draw();return}
     if(act==='calibration_regenerate'){calPreview=await api(act,{id,weights:calWeights()});notify('Proposal regenerated from stored calibration.');draw();return}
     if(['calibration_approve','calibration_reject','calibration_cancel'].includes(act)){
       ask({calibration_approve:'Publish calibration',calibration_reject:'Reject calibration',calibration_cancel:'Cancel calibration'}[act],
         act==='calibration_approve'?'Publish the reviewed 64-slot configuration? Finish all normal games and queued training first. Existing compatible slot IDs are preserved.':'Existing published geometry stays unchanged.',
         null,async()=>{await api(act,{id});calPreview=null;sweepData=null;notify('Calibration decision recorded.');});return;
     }
   }catch(err){notify(err.message)}return
 }
 if(act==='map_terrain'||act==='map_slots'){if(act==='map_terrain')sweepTerrain=!sweepTerrain;else sweepSlots=!sweepSlots;draw();return}
 if(act==='legacy_dismiss'){
   const j=(data.legacy_sweeps||[]).find(x=>x.id===id);if(!j)return;
   ask('Dismiss legacy sweep','Cancel this old assignment or reject its unpublished proposal? Published geometry stays unchanged.',null,
     async()=>{await api(j.status==='submitted'?'sweep_reject':'sweep_cancel',{id,reason:'Operator dismissed obsolete terrain-only sweep'});notify('Legacy sweep dismissed.');});return;
 }
 if(act==='historical'){
 const [mid,digest]=id.split(':');const m=data.maps.find(x=>x.map_id===mid);
 ask('Verify historical buffer','Only proceed if you verified '+mid+' / '+m.mode+' / '+m.hero+', all 32 slots, tower order and scoring. This creates a held import for separate review.','How did you verify compatibility?',reason=>submit(act,{map_id:mid,sha256:digest,reason}));return}
 if(['approve','deny'].includes(act)){
 ask(pretty(act)+' connection','Verify this device identity before proceeding. '+id,null,()=>submit(act,{id}));return}
 if(['hold','unhold','reject','release'].includes(act)){
 ask(pretty(act)+' data','Record the reason for this decision. Target '+id.slice(0,8)+'.','Reason',reason=>submit(act,{id,reason}));return}
 if(['backup','rollback','revoke'].includes(act)){
 ask({rollback:'Restore checkpoint',backup:'Back up all maps',revoke:'Revoke trainer token'}[act],
 {rollback:'Publish the selected weights as the newest version?',backup:'Copy the database and all archived files to the server backup directory?',revoke:'Disconnect this trainer and invalidate its credential?'}[act],null,()=>submit(act,{id}));return}
 if(act==='clear_kill'){ask('Kill Switch Off','Request that the trainer clear its kill latch. Automation stays paused until you press Resume.',null,()=>submit('command',{id,action:act}));return}
 if(act==='exploration'){ask('Exploration','Enter a percentage from 0 through 100.','Percent',v=>submit('command',{id,action:act,percent:Number(v)}));return}
 try{await submit('command',{id,action:act});refresh()}catch(err){notify(err.message)}
});
refresh();setInterval(refresh,5000);
