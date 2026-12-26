import shutil, subprocess, sys, time
from pathlib import Path
from threading import Event, Timer
from my_video_manager.cli_login import run_login
from my_video_manager.subscription_cli import ResolvedCli
F = subprocess.CREATE_NO_WINDOW
def count(name): return subprocess.run(['tasklist', '/FI', f'IMAGENAME eq {name}'], capture_output=True, text=True, errors='replace', creationflags=F).stdout.count(name)
subprocess.run('npm i -g @openai/codex @anthropic-ai/claude-code', shell=True, check=True, creationflags=F)
bad = 0
for cli in ('codex', 'claude'):
    subprocess.run('taskkill /F /IM msedge.exe', shell=True, capture_output=True, creationflags=F)
    c = Event(); urls = []
    def opened(u): urls.append(u.split('?')[0]); Timer(8, c.set).start()
    names = ('node.exe', f'{cli}.exe', 'msedge.exe'); before = [count(n) for n in names]
    during = []
    Timer(9 if cli == 'codex' else 5, lambda: during.extend(count(n) for n in names)).start()
    out = run_login(ResolvedCli(cli, 'system', Path(shutil.which(cli))), c, on_url=opened, timeout=60)
    time.sleep(2); after = [count(n) for n in names]
    ok = out == 'cancelled' and after[:2] == before[:2] and after[2] > 0
    bad += not ok
    print('NPM', cli, shutil.which(cli), out, urls, names, before, during, after, 'OK' if ok else 'FAIL', flush=True)
sys.exit(bad)
