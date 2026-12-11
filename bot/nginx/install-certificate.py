"""Install a TLS pair in the NGINX volume without exposing a partially updated pair."""

import fcntl
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile


def install(source, directory, reload_nginx):
    files = {'fullchain.pem': 0o644, 'privkey.pem': 0o600}
    slots = ('.ytdlp-cert-a', '.ytdlp-cert-b')
    current = directory / '.ytdlp-current'

    with (directory / '.ytdlp-install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            work = Path(staging)

            def point(link, target):
                temporary = work / 'link'
                temporary.symlink_to(target)
                temporary.replace(link)

            for name, mode in files.items():
                shutil.copyfile(source / name, work / name)
                (work / name).chmod(mode)
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
                work / 'fullchain.pem', work / 'privkey.pem', password=b'')

            # The public chain stays readable through its original path on the host.
            for slot in slots:
                generation = directory / slot
                generation.mkdir(exist_ok=True)
                if generation.is_symlink():
                    raise ValueError('Unexpected symlink for a certificate directory')
                generation.chmod(0o755)

            # Existing volumes store two ordinary files. Keep their contents available
            # while converting the public paths to aliases for the same generation.
            if not current.is_symlink():
                legacy = directory / slots[0]
                for name, mode in files.items():
                    if (directory / name).is_file():
                        shutil.copyfile(directory / name, legacy / name)
                        (legacy / name).chmod(mode)
                point(current, legacy.name)
            previous = os.readlink(current)
            if previous not in slots:
                raise ValueError('Unexpected certificate directory')
            for name in files:
                alias = directory / name
                target = current.name + '/' + name
                if not alias.is_symlink() or os.readlink(alias) != target:
                    point(alias, target)

            candidate = directory / (slots[1] if previous == slots[0] else slots[0])
            for name in files:
                (work / name).replace(candidate / name)
            try:
                point(current, candidate.name)
                subprocess.run(['nginx', '-t'], check=True)
                if reload_nginx:
                    subprocess.run(['nginx', '-s', 'reload'], check=True)
            except BaseException:
                point(current, previous)
                raise


if __name__ == '__main__':
    os.umask(0o077)
    install(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:] == ['--reload'])
