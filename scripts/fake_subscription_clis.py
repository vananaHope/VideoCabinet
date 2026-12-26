"""`drive_app.py`가 켠 앱에서 구독 CLI의 공식 배포처와 실행 파일을 대신한다. 실제 서버와 계정에는 닿지 않는다.

받은 파일은 Windows 실행 파일 자리에 놓인 파이썬 스크립트다. 상태는 `<데이터 폴더>/../cli/`의 파일로 조종한다.

    latest           배포처의 최신 버전. 처음에는 3.0.0이다
    offline          있으면 배포처에 연결되지 않는다
    approve          만들면 기다리던 로그인이 끝난다
    hold             있는 동안 번역 응답이 오지 않는다
    <cli>-signed-in  있으면 로그인된 상태다
    bin/             앱의 PATH 맨 앞. 시스템 CLI는 아래 명령으로 만들고, 파일을 지우면 없어진다
        python scripts/fake_subscription_clis.py <cli 폴더> codex 2.9.0

이 컴퓨터에 설치된 진짜 CLI는 앱이 찾지 못하게 PATH에서 뺀다.
"""
import os
from pathlib import Path
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''#!{python}
import json, sys, time
from pathlib import Path
cli, version, folder = {cli!r}, {version!r}, Path({folder!r})
signed_in, arguments = folder / (cli + '-signed-in'), sys.argv[1:]
if arguments == ['--version']:
    print(version)
elif arguments == {status!r}:
    print(json.dumps(dict(loggedIn=signed_in.exists())), 'Logged in' if signed_in.exists() else 'Not logged in, not signed in')
    sys.exit(0 if signed_in.exists() else 1)
elif arguments == {login!r}:
    signed_in.unlink(missing_ok=True)
    print('Visit https://auth.example/authorize?state=fake', flush=True)
    while not (folder / 'approve').exists():
        time.sleep(0.05)
    (folder / 'approve').unlink()
    signed_in.touch()
elif cli == 'codex' and 'exec' in arguments:
    if not signed_in.exists():
        sys.exit('Not logged in')
    prompt = sys.stdin.read()
    while (folder / 'hold').exists():
        time.sleep(0.05)
    targets = json.JSONDecoder().raw_decode(prompt.split('SUBTITLE_DATA_JSON:\\n')[1])[0]['targets']
    answer = dict(lines=[dict(id=line['id'], text=f'CLI {{version}} ' + line['text']) for line in targets], glossary=[])
    Path(arguments[arguments.index('--output-last-message') + 1]).write_text(json.dumps(answer), encoding='utf-8')
else:
    sys.exit('fake CLI: ' + repr(arguments))
'''
# 진행률을 볼 수 있게 스크립트 뒤를 주석으로 채우고 천천히 보낸다.
SIZE, CHUNK, CHUNK_SECONDS = 6 * 1024 * 1024, 128 * 1024, 0.06


def program(folder: Path, cli: str, version: str) -> bytes:
    from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS
    spec = SUBSCRIPTION_CLIS[cli]
    return PROGRAM.format(python=sys.executable, cli=cli, version=version, folder=str(folder),
                          status=list(spec.login_status_arguments), login=list(spec.login_arguments)).encode()


def add_system(folder: Path, cli: str, version: str):
    from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS
    executable = folder / 'bin' / SUBSCRIPTION_CLIS[cli].executable
    executable.write_bytes(program(folder, cli, version))
    executable.chmod(0o755)


def install(folder: Path):
    """앱을 켜기 전에 부른다."""
    sys.path.append(str(ROOT / 'tests'))
    from cli_channel_fakes import FakeChannel
    from my_video_manager import cli_install, cli_update_check
    from my_video_manager.subscription_cli import SUBSCRIPTION_CLIS
    from my_video_manager.update_http import UpdateCheckError

    (folder / 'bin').mkdir(parents=True, exist_ok=True)
    names = [spec.executable for spec in SUBSCRIPTION_CLIS.values()]
    os.environ['PATH'] = os.pathsep.join([str(folder / 'bin'), *(
        path for path in os.environ['PATH'].split(os.pathsep) if not any(shutil.which(name, path=path) for name in names))])
    if not (folder / 'latest').exists():
        (folder / 'latest').write_text('3.0.0')

    class Channel(FakeChannel):
        def __init__(self):
            super().__init__(chunk=CHUNK)

        def get(self, url, **options):
            if (folder / 'offline').exists():
                raise UpdateCheckError('network')
            version = (folder / 'latest').read_text().strip()
            for cli in SUBSCRIPTION_CLIS:
                self.publish(cli, version, program(folder, cli, version).ljust(SIZE, b'#'))
            return super().get(url, **options)

        def download(self, url, *, size, write, cancellation=None):
            def slowly(chunk):
                time.sleep(CHUNK_SECONDS)
                write(chunk)
            super().download(url, size=size, write=slowly, cancellation=cancellation)

    class ManagedClis(cli_install.ManagedClis):
        """Windows의 .exe와 달리 Linux에서는 실행 권한이 있어야 돈다."""

        def _download(self, *arguments):
            name = super()._download(*arguments)
            for executable in (self.root / arguments[0] / name).glob('*.exe'):
                executable.chmod(0o755)
            return name

    channel = Channel()
    cli_install.CliReleaseHttp = cli_update_check.CliReleaseHttp = lambda: channel
    from my_video_manager import cli_manager
    cli_manager.ManagedClis = ManagedClis


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT / 'src'))
    add_system(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
