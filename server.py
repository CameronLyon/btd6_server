"""BTD6AI server. Run python server.py for local use or --tailscale for a private listener."""
import argparse
import ipaddress
import logging
import os
import secrets
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

for key in ('OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','OMP_NUM_THREADS'):
    os.environ[key]='1'

from aiohttp import web
from central.api import build
from central.storage import Store, write
from central.packets import Problem

DEFAULT=Path(os.environ.get('LOCALAPPDATA',Path.home()/'.local/share'))/'BTD6Server'


def tail_ip():
    binary=shutil.which('tailscale') or str(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Tailscale/tailscale.exe')
    try:
        ip=subprocess.check_output([binary,'ip','-4'],text=True,timeout=8).strip().splitlines()[0]
        if ipaddress.ip_address(ip) in ipaddress.ip_network('100.64.0.0/10'):
            return ip
    except (OSError,IndexError,ValueError,subprocess.SubprocessError):
        pass
    raise Problem('No connected Tailscale IPv4 address. Sign into Tailscale or launch local mode.')


@contextmanager
def exclusive(home):
    with (home/'server.lock').open('a+b') as lock:
        try:
            if os.name=='nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            raise Problem('Another server is already using this data directory.') from None
        yield


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data',type=Path,default=DEFAULT)
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--tailscale',action='store_true',help='Listen on localhost and the Tailscale IPv4 address')
    parser.add_argument('--discord',action='store_true',help='Enable the operator feed using environment variables')
    parser.add_argument('--issue',metavar='LABEL',help='Issue a device token and exit')
    parser.add_argument('--backup',action='store_true',help='Create a consistent data snapshot and exit')
    parser.add_argument('--expand-observations',metavar='MAP_ID',help='Offline opt-in migration to 1144 inputs, after trainer update')
    args=parser.parse_args()
    home=args.data.resolve()
    home.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s')
    if args.issue or args.backup:
        store=Store(home)
        print(store.provision(args.issue) if args.issue else store.backup())
        return
    with exclusive(home):
        store=Store(home)
        from central.raw_observations import clean_active, expand
        if args.expand_observations:
            print('Raw-observation checkpoint:',expand(store,args.expand_observations)['id'])
            return
        clean_active(store)
        keyfile=home/'admin.key'
        if not keyfile.exists():
            write(keyfile,secrets.token_urlsafe(36).encode())
            if os.name!='nt':
                keyfile.chmod(0o600)
        key=keyfile.read_text().strip()
        if len(key)<32 or not key.isascii():
            raise Problem('Invalid administrator key file')
        hosts=['127.0.0.1']
        if args.tailscale:
            hosts.append(tail_ip())
        discord=None
        if args.discord:
            discord=dict(token=os.getenv('BTD6_DISCORD_TOKEN',''),channel_id=os.getenv('BTD6_CHANNEL_ID',''),
                         operator_ids=[s.strip() for s in os.getenv('BTD6_OPERATOR_IDS','').split(',')])
            if not (discord['token'] and discord['channel_id'].isdigit() and all(s.isdigit() for s in discord['operator_ids'])):
                raise Problem('Provide BTD6_DISCORD_TOKEN, BTD6_CHANNEL_ID and comma-separated BTD6_OPERATOR_IDS')
        print('BTD6AI  |  Central training server')
        print('Data:',home)
        for mid in store.profiles:
            m=store.current(mid)
            print(f"{mid}: v{m['version']}   {m['samples']:,} samples   {m['updates']:,} updates")
        print('Dashboard:',f'http://127.0.0.1:{args.port}/')
        if args.tailscale:
            print('Trainer server:',f'http://{hosts[-1]}:{args.port}')
        print('Open the local admin key file and paste its contents into the dashboard:')
        print(keyfile)
        print('Keep this key private. Issue a different trainer token to each computer.')
        print('Press Ctrl+C to finish the active update and exit.',flush=True)
        web.run_app(build(store,key,discord_config=discord),host=hosts,port=args.port,access_log=None)


if __name__=='__main__':
    try:
        main()
    except (Problem,OSError) as exc:
        sys.exit(str(exc))
