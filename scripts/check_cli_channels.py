"""구독 CLI 3종을 실제 공식 채널에서 임시 폴더에 설치해 보는 수동 검사 (Windows 전용, 약 1.1 GB).

채널 형식이 바뀌었는지, 받은 실행 파일이 실행되고 최소 버전 이상인지, 로그인 상태를 읽을 수 있는지,
같은 릴리스를 다시 설치하면 받지 않는지 확인한다. 로그인돼 있지 않으면 번역기의 플래그로 한 번 불러
플래그 오류 없이 로그인 단계까지 가는지, 브라우저 로그인을 시작하고 취소하면 CLI가 남지 않는지도 본다
(로그인돼 있으면 사용량을 쓰거나 로그인을 지우므로 하지 않는다).
하나라도 어긋나면 0이 아닌 코드로 끝난다.
    .venv\\Scripts\\python scripts\\check_cli_channels.py [codex claude antigravity]
"""
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Timer

from my_video_manager.cli_install import CliInstallError, ManagedClis
from my_video_manager.cli_login import run_login
from my_video_manager.cli_releases import CliReleaseHttp
from my_video_manager.subscription_cli import (
    SUBSCRIPTION_CLIS, ResolvedCli, detect_login, detect_version, support_state,
)
from my_video_manager.translation import ContextLine, TranslationError
from my_video_manager.translation_cli import SubscriptionCLITranslator


class CountingHttp(CliReleaseHttp):
    def __init__(self):
        super().__init__()
        self.downloads = 0

    def download(self, *args, **kwargs):
        self.downloads += 1
        return super().download(*args, **kwargs)


def check(cli: str, data: Path, http: CountingHttp) -> list[str]:
    problems = []
    managed = ManagedClis(data, http=http)
    shown = -1

    def progress(done, total):
        nonlocal shown
        percent = done * 100 // total
        if percent >= shown + 10:
            shown = percent
            print(f'  {cli}: {percent}%', flush=True)

    try:
        installed = managed.install(cli, progress=progress)
    except CliInstallError as error:
        return [f'{cli}: 설치 실패 {error.kind}: {error}']
    resolved = ResolvedCli(cli, 'managed', installed.executable)
    version = detect_version(resolved)
    support = support_state(cli, version)
    login = detect_login(resolved)
    print(f'{cli}: 채널 {installed.version}, --version {version}, {support}, 로그인 {login}')
    if version != installed.version:
        problems.append(f'{cli}: --version {version}이 채널 버전 {installed.version}과 다름')
    if support != 'supported':
        problems.append(f'{cli}: 지원 상태 {support}')
    if login == 'unknown':
        problems.append(f'{cli}: 로그인 상태를 읽지 못함')
    elif login == 'logged_out':
        translator = SubscriptionCLITranslator(data, commands={cli: (str(installed.executable),)}, timeout=60)
        try:
            translator.translate([ContextLine('1', 'hello')], 'en', cli=cli)
            problems.append(f'{cli}: 로그인 없이 번역이 끝남')
        except TranslationError as error:
            print(f'{cli}: 로그인 없는 번역 → {error.kind}: {str(error)[:300]}')
            # agy는 로그인을 기다리다 시간이 끝난다. 모르는 플래그라면 기다리지 않고 바로 끝난다.
            if error.kind != ('timeout' if cli == 'antigravity' else 'authentication'):
                problems.append(f'{cli}: 예상하지 못한 {error.kind}')
        problems += check_login(cli, resolved)
    before = http.downloads
    managed.install(cli)
    if http.downloads != before:
        problems.append(f'{cli}: 같은 릴리스를 다시 받음')
    return problems


def check_login(cli: str, resolved: ResolvedCli) -> list[str]:
    cancellation, urls = Event(), []

    def opened(url):
        urls.append(url)
        # 주소를 출력한 뒤 브라우저까지 띄울 시간을 준다.
        Timer(5, cancellation.set).start()

    outcome = run_login(resolved, cancellation, on_url=opened, timeout=60)
    print(f'{cli}: 로그인 시작 → {outcome}, 주소 {[url.split("?")[0] for url in urls]}')
    problems = [] if outcome == 'cancelled' else [f'{cli}: 로그인 취소가 {outcome}로 끝남']
    image = SUBSCRIPTION_CLIS[cli].executable + '.exe'
    running = subprocess.run(('tasklist', '/FI', f'IMAGENAME eq {image}'), capture_output=True, text=True,
                             errors='replace', creationflags=subprocess.CREATE_NO_WINDOW).stdout
    if image in running:
        problems.append(f'{cli}: 취소한 뒤 {image}가 남음')
    return problems


def main(names: list[str]) -> int:
    if sys.platform != 'win32':
        print('Windows에서만 실행한다. 세 채널 모두 Windows x64 실행 파일만 받는다.')
        return 2
    http = CountingHttp()
    problems = []
    with tempfile.TemporaryDirectory(prefix='cli-channels-') as data:
        for cli in names or SUBSCRIPTION_CLIS:
            problems += check(cli, Path(data), http)
    for problem in problems:
        print('실패:', problem)
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
