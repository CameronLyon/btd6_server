"""Optional, opt-in operator feed. No slash commands and no message-content intent."""
import asyncio
import logging
import time

import discord

from .operator import online, public_trainer, send
from .packets import Problem, utc

LOG=logging.getLogger('discord-feed')


def safe(value):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)[:90]))


def report(store,config,interaction,trainer,session,action,percent=None):
    if interaction.channel_id!=int(config['channel_id']) or str(interaction.user.id) not in config['operator_ids']:
        return 'This control is restricted to approved operators.'
    try:
        send(store,trainer,action,str(interaction.user.id),percent,expected=session)
        return 'Requested. Check the trainer message for confirmation.'
    except Problem as exc:
        return str(exc)


class Explore(discord.ui.Modal,title='Set exploration'):
    percent=discord.ui.TextInput(label='Exploration percent · 0 to 100',max_length=6)

    def __init__(self,store,cfg,trainer,session):
        super().__init__(timeout=60)
        self.args=store,cfg,trainer,session

    async def on_submit(self,interaction):
        store,cfg,trainer,session=self.args
        try:
            value=float(self.percent.value)
        except ValueError:
            value=-1
        text=report(store,cfg,interaction,trainer,session,'exploration',value)
        await interaction.response.send_message(text,ephemeral=True)


def controls(store,config,t):
    view=discord.ui.View(timeout=None)
    p=public_trainer(t)
    status=p['status']
    paused=status.get('paused') or status.get('status')=='paused'
    locked=status.get('kill_latched') or status.get('status')=='killed'
    def add(action,label,style,disabled=False):
        button=discord.ui.Button(label=label,style=style,disabled=bool(disabled or not p['online']),
            custom_id=f"{t['id']}:{action}:{(t['session'] or '')[:8]}")
        async def click(interaction):
            if (str(interaction.user.id) not in config['operator_ids'] or
                    interaction.channel_id!=int(config['channel_id']) or
                    not interaction.message or str(interaction.message.id)!=t['discord_message']):
                await interaction.response.send_message('Check permissions or use the current trainer message.',ephemeral=True)
                return
            if action=='exploration':
                await interaction.response.send_modal(Explore(store,config,t['id'],t['session']))
                return
            message=report(store,config,interaction,t['id'],t['session'],action)
            await interaction.response.send_message(message,ephemeral=True)
        button.callback=click
        view.add_item(button)
    add('resume' if paused else 'stop','Resume' if paused else 'Stop',discord.ButtonStyle.primary,locked)
    add('skip_round','Skip Round',discord.ButtonStyle.secondary,not p['can_skip_round'])
    add('clear_kill' if locked else 'kill_switch','Kill Switch Off' if locked else 'Kill Switch',
        discord.ButtonStyle.secondary if locked else discord.ButtonStyle.danger)
    add('sync','Sync with Server',discord.ButtonStyle.secondary)
    add('exploration','Exploration',discord.ButtonStyle.secondary)
    return view


def render(t,last):
    p=public_trainer(t)
    s=p['status']
    name=safe(p['name'])
    state=safe(s.get('status','connected')) if p['online'] else 'Offline · remote stop unavailable'
    embed=discord.Embed(title=name+'  /  '+state,colour=0x00866A if p['online'] else 0x778899)
    for key in ['map_id','round','money','lives','exploration','pending_uploads']:
        embed.add_field(name=key.replace('_id','').replace('_',' ').title(),
                        value=safe(s.get(key,'—'))+('%' if key=='exploration' else ''))
    embed.add_field(name='Task',value=safe(s.get('task','Waiting')),inline=False)
    if last:
        status=last['status']
        if status in ('pending','received') and last['expires_at']<utc():
            status='Timed out'
        embed.add_field(name='Last control',value=safe(last['action']+' · '+status+' '+last['reason']),inline=False)
    embed.set_footer(text=f"Device {p['id'][:8]}   /   Local F10 always takes priority")
    return embed


async def serve(store,config,state):
    client=discord.Client(intents=discord.Intents.none(),allowed_mentions=discord.AllowedMentions.none())
    async def refresh():
        await client.wait_until_ready()
        channel=await client.fetch_channel(int(config['channel_id']))
        cache={}
        while True:
            await client.wait_until_ready()
            state['connected']=True
            with store.db() as db:
                trainers=list(db.execute('SELECT * FROM trainers'))
                last={t['id']:db.execute('SELECT * FROM commands WHERE trainer_id=? ORDER BY rowid DESC LIMIT 1',
                                         (t['id'],)).fetchone() for t in trainers}
            for t in trainers:
                try:
                    embed=render(t,last[t['id']])
                    signature=(embed.to_dict(),t['session'])
                    if cache.get(t['id'])==signature:
                        continue
                    view=controls(store,config,t)
                    if t['discord_message']:
                        try:
                            await channel.get_partial_message(int(t['discord_message'])).edit(embed=embed,view=view)
                        except discord.NotFound:
                            with store.db(True) as db:
                                db.execute('UPDATE trainers SET discord_message=NULL WHERE id=?',(t['id'],))
                            continue
                    else:
                        message=await channel.send(embed=embed,view=view)
                        with store.db(True) as db:
                            db.execute('UPDATE trainers SET discord_message=? WHERE id=?',(str(message.id),t['id']))
                        continue
                    cache[t['id']]=signature
                except discord.HTTPException:
                    LOG.exception('Check channel and bot permissions')
                    state['connected']=False
            await asyncio.sleep(6)
    try:
        async with client:
            login=asyncio.create_task(client.start(config['token']))
            ui=asyncio.create_task(refresh())
            try:
                done,_=await asyncio.wait({login,ui},return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                ui.cancel()
                login.cancel()
                await asyncio.gather(login,ui,return_exceptions=True)
    except Exception:
        LOG.exception('Discord disabled after feed error. Server remains available.')
    finally:
        state['connected']=False
