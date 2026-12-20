#!/usr/bin/env python3
"""Run the 9Router Quota Guard harness over OpenSSH."""

import argparse
import getpass
import os
import shlex
import subprocess as sp
import sys
import tarfile
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SECRET_VARS = ('QG_SSH_PASSWORD', 'QG_SUDO_PASSWORD')


def remote(args, ssh_password, sudo_password):
    ssh = ['ssh', '-T', '-o', 'StrictHostKeyChecking=accept-new', '-o', 'UpdateHostKeys=no',
           '-o', 'ConnectTimeout=12', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
           '-o', 'NumberOfPasswordPrompts=1', '-p', str(args.port), '-l', args.user]
    if args.identity:
        ssh += ['-i', args.identity]
    env = {key: value for key, value in os.environ.items() if key not in SECRET_VARS}
    if ssh_password is not None:
        ssh += ['-o', 'PreferredAuthentications=password,keyboard-interactive', '-o', 'PubkeyAuthentication=no']
        env.update(SSH_ASKPASS=str(Path(__file__).resolve()), SSH_ASKPASS_REQUIRE='force', QG_ASKPASS=ssh_password)
    else:
        ssh += ['-o', 'BatchMode=yes']
    ssh += ['--', args.host]

    def run(command, data=None, capture=False):
        return sp.run(ssh+[command], input=data, env=env, stdout=sp.PIPE if capture else None,
                      stdin=sp.DEVNULL if data is None else None, check=True)

    result = run('id -u',capture=True)
    root = result.stdout.decode().strip() == '0'
    sudo = []
    sudo_data = None
    if not root:
        try:
            run('sudo -n true 2>/dev/null',capture=True)
            sudo = ['sudo','-n','--']
        except sp.CalledProcessError:
            if sudo_password is None:
                sudo_password = ssh_password
            if sudo_password is None:
                raise RuntimeError('Supply the sudo password via --ask-sudo-password or QG_SUDO_PASSWORD.')
            sudo = ['sudo','-S','-p','','--']
            sudo_data = (sudo_password+'\n').encode()

    stage = run('mktemp -d /var/tmp/9router-quota-protection.XXXXXXXX',capture=True).stdout.decode().strip()
    stage_quote = shlex.quote(stage)
    try:
        with tempfile.TemporaryFile() as archive:
            with tarfile.open(fileobj=archive,mode='w:gz') as bundle:
                for path in sorted((ROOT/'src').iterdir()):
                    if path.is_file() and path.suffix in ('.py','.js','.css'):
                        bundle.add(path,arcname=path.name)
            archive.seek(0)
            run(f'tar -xzf - -C {stage_quote}',archive.read())
        command = sudo + ['python3','-B',f'{stage}/host.py',args.command]
        for field in ('container','site','origin','version','digest'):
            value = getattr(args,field)
            if value is not None:
                command += ['--'+field,value]
        run(shlex.join(command),sudo_data)
    finally:
        try:
            run(f'find {stage_quote} -depth -delete')
        except sp.CalledProcessError:
            print(f'Remove the remote staging directory if it remains: {stage}',file=sys.stderr)


def main():
    if 'QG_ASKPASS' in os.environ:
        if len(sys.argv) == 2 and 'password' in sys.argv[1].lower():
            print(os.environ['QG_ASKPASS'])
            return
        raise SystemExit(1)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['deploy','install','check','inspect','verify-upgrade','upgrade'])
    parser.add_argument('--host',required=True)
    parser.add_argument('--user',required=True)
    parser.add_argument('--port',type=int,default=22)
    parser.add_argument('--identity')
    parser.add_argument('--ask-password',action='store_true')
    parser.add_argument('--ask-sudo-password',action='store_true')
    for key in ('container','site','origin','version','digest'):
        parser.add_argument('--'+key)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not args.host or not args.user:
        parser.error('Invalid SSH host, user or port.')
    ssh_password = os.environ.get('QG_SSH_PASSWORD')
    if ssh_password is None and args.ask_password:
        ssh_password = getpass.getpass('SSH password: ')
    sudo_password = os.environ.get('QG_SUDO_PASSWORD')
    if sudo_password is None and args.ask_sudo_password:
        sudo_password = getpass.getpass('Sudo password: ')
    try:
        remote(args, ssh_password, sudo_password)
    except (RuntimeError,OSError) as exc:
        sys.exit(f'Quota Guard: {exc}')
    except sp.CalledProcessError as exc:
        sys.exit(exc.returncode)


if __name__ == '__main__':
    main()
