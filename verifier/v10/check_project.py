from __future__ import annotations
import os, subprocess, sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
checks=[]
def ok(name, cond, detail=""):
    checks.append((name,bool(cond),detail)); print(f"{'PASS' if cond else 'FAIL'} {name}{': '+detail if detail else ''}")

# version/runtime static checks
ok('version_pyproject', 'version = "0.6.0"' in (ROOT/'pipeline/pyproject.toml').read_text())
ok('version_python', '__version__ = "0.6.0"' in (ROOT/'pipeline/yt2zh/__init__.py').read_text())
ok('version_xcode', 'MARKETING_VERSION: "0.6.0"' in (ROOT/'app/project.yml').read_text())
runtime=(ROOT/'pipeline/yt2zh/runtime.py').read_text()
ok('dynamic_memory_runtime', all(x in runtime for x in ['MemorySnapshot','estimate_model_gb','assess_memory','YT2ZH_RUNTIME_MAX_MEMORY_FRACTION','usage_hint']))
ok('contract_v4', (ROOT/'docs/API_CONTRACT_V4.md').exists())
ok('handoff', '当前版本：**0.6.0**' in (ROOT/'AGENTS.md').read_text())

# collect count
env=dict(os.environ, PYTHONPATH='.', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
p=subprocess.run([sys.executable,'-m','pytest','--collect-only','-q'],cwd=ROOT/'pipeline',env=env,text=True,capture_output=True,timeout=40)
out=p.stdout+p.stderr
ok('pytest_collect_240', p.returncode==0 and '240 tests collected' in out, out.strip().splitlines()[-1] if out.strip() else '')

# python compile
p=subprocess.run([sys.executable,'-m','compileall','-q',str(ROOT/'pipeline/yt2zh')])
ok('python_compileall',p.returncode==0)

# swift parse when compiler exists
swift='swiftc'
files=list((ROOT/'app/yt2zh').rglob('*.swift'))
failed=[]
for f in files:
    p=subprocess.run([swift,'-frontend','-parse',str(f)],capture_output=True,text=True)
    if p.returncode: failed.append(f.name)
ok('swift_parse_all',not failed,','.join(failed))

# shell syntax
failed=[]
for f in (ROOT/'app/scripts').glob('*.sh'):
    p=subprocess.run(['bash','-n',str(f)])
    if p.returncode: failed.append(f.name)
ok('bash_scripts',not failed,','.join(failed))

print('\nRESULT:', 'ALL PASS' if all(x[1] for x in checks) else 'FAILED')
raise SystemExit(0 if all(x[1] for x in checks) else 1)
