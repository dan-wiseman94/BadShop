"""Terminal evidence for verify.py. The harness, not the sidecar, decides the result."""
from __future__ import annotations

import hashlib
import json
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from dev_context import changed_paths, git, snapshot

# Names are produced by run_checks and smoke_desktop, never taken from a report.
STAGES = frozenset('''frontend-dependencies core-lint workflow-tests core-tests frontend-tests
                    frontend-build rust-format rust-tests browser-tests native-libraries desktop-build
                    native-desktop launcher-desktop python-focused component-focused browser-focused'''.split())
DESKTOP = {stage: tuple(stage.removesuffix('-desktop') + ext
                        for ext in ('.log', '.png', '.ready.json', '.metrics.json'))
           for stage in ('native-desktop', 'launcher-desktop')}
EXPORT_FILES = ({name + '.log' for name in STAGES} | {'tests.json', 'tests.xml'}
                | set().union(*DESKTOP.values()))



def system() -> str:
    if sys.platform == 'linux':
        return 'linux-wsl' if 'microsoft' in platform.release().lower() else 'linux'
    return {'win32': 'windows', 'darwin': 'macos'}[sys.platform]


def atomic_json(path: Path, data: dict) -> str:
    raw = (json.dumps(data, indent=2) + '\n').encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(raw)
            out.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return hashlib.sha256(raw).hexdigest()


def check_path(path: Path) -> None:
    if '..' in path.parts:
        raise ValueError('Unsafe evidence path')
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Linked evidence path')
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise ValueError('Shared evidence file')


def regular(path: Path) -> None:
    check_path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('Not a regular evidence file')


def digest(path: Path) -> str:
    regular(path)
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def begin(root, args, checks) -> dict:
    selectors = [f'{kind}:{test}' for kind in ('python', 'component', 'browser')
                 for test in getattr(args, kind + '_test')]
    if args.test_name:
        selectors.append('name:' + args.test_name)
    marker = dict(schema='mc-running-v1', producer='badshop', runId=uuid.uuid4().hex,
                  startedAt=time.time_ns() // 1_000_000, platform=system(), root=str(root),
                  revision=checks.source['revision'], scope=args.mode, selectors=selectors)
    atomic_json(checks.output / 'summary.running.json', marker)
    (checks.output / 'summary.receipt.json').unlink(missing_ok=True)
    return marker


def finish(marker: dict, checks, code: int, args) -> None:
    output = checks.output
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', marker['revision']):
        raise ValueError('Missing Git revision')
    if not checks.results or digest(output / 'summary.json') != checks.summary_digest:
        raise ValueError('Summary missing or changed before sealing')
    files = {}
    selection = {}
    for check in checks.results:
        name = check['name']
        if 'log' in check:
            log = output / f'{name}.log'
            if name not in STAGES or check['log'] != str(log):
                raise ValueError('Unexpected check log')
            files[log.name] = digest(log)
        elif name in STAGES and check['status'] != 'blocked':
            raise ValueError('Missing check log')
        if check['status'] == 'passed':
            for evidence in DESKTOP.get(name, ()):
                files[evidence] = digest(output / evidence)
        if name == 'test-selection':
            selection = check
            report = output / ('tests.xml' if marker['scope'] == 'python' else 'tests.json')
            if code == 0 or report.exists():
                files[report.name] = digest(report)
    try:
        end = snapshot(Path(marker['root']))['fingerprint']
    except (OSError, subprocess.SubprocessError):
        end = None
    receipt = dict(marker, schema='mc-proof-v1', finishedAt=time.time_ns() // 1_000_000,
                   startFingerprint=checks.source['fingerprint'], endFingerprint=end,
                   inputs=checks.source.get('changes', {}), exitCode=code, files=files,
                   executed=selection.get('executed'), skipped=selection.get('skipped'),
                   reportSha256=checks.summary_digest)
    if args.mc_export:
        try:
            verify_transfer(receipt, args.mc_pair)
        except (OSError, ValueError) as exc:
            print(f'WSL export refused: {exc}', file=sys.stderr)
    sidecar = output / 'summary.receipt.json'
    seal = atomic_json(sidecar, receipt)
    (output / 'summary.running.json').unlink()
    if 'pairing' in receipt:
        try:
            export(args.mc_export, output, receipt, seal)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f'WSL export refused ({type(exc).__name__}); local receipt retained', file=sys.stderr)


def manifest(path: Path) -> dict:
    regular(path)
    if path.stat().st_size > 4_000_000:
        raise ValueError('Oversized transfer manifest')
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError('Invalid transfer manifest')
    return data


def verify_transfer(receipt: dict, pair: str) -> None:
    root = Path(receipt['root'])
    evidence = root / 'artifacts/verification'
    sync = manifest(evidence / 'wsl-sync.json')
    omitted = sync.get('omitted_untracked')
    if not isinstance(omitted, list) or not all(isinstance(p, str) for p in omitted):
        raise ValueError('Invalid omitted paths')
    receipt['omitted'] = omitted
    ready = manifest(evidence / 'wsl-ready.json')
    source = dict(revision=receipt['revision'], changes=receipt['inputs'], fingerprint=receipt['startFingerprint'])
    expected = dict(revision=source['revision'], files=source['changes'], omitted_untracked=[])
    if (receipt['platform'] != 'linux-wsl' or not source['fingerprint']
            or source['fingerprint'] != receipt['endFingerprint'] or ready.get('worktree') != str(root)
            or any(m.get(k) != v for m in (ready, sync) for k, v in expected.items())
            or sync.get('source') != source):
        raise ValueError('Mismatch or omitted inputs; prepare this exact checkout again')
    for relative in source['changes']:
        check_path(root / relative)
    receipt['pairing'] = pair


def windows_path(path: Path) -> str:
    check_path(path)
    return subprocess.check_output(['wslpath', '-w', str(path)], encoding='utf-8', timeout=10).rstrip('\r\n')


def windows_python(target: str) -> list[str]:
    if not re.match(r'^[A-Za-z]:\\', target):
        raise ValueError('Expected a mounted Windows drive, not a Linux or network path')
    return ['py.exe', '-3']


def export(target: Path, output: Path, receipt: dict, seal: str) -> None:
    # Native Git can resolve Windows linked-worktree pointers; native stat sees
    # junctions on DrvFS and Windows rename never replaces an existing directory.
    helper = 'import sys;sys.path.insert(0,sys.argv[1]);import proof_receipt;proof_receipt.receive()'
    native = windows_path(target)
    command = [*windows_python(native), '-I', '-B', '-c', helper, windows_path(Path(__file__).parent),
               native, windows_path(output)]
    subprocess.run(command, input=json.dumps([receipt, seal]).encode(), check=True, timeout=120)


# Refuse common credential material even in an otherwise eligible log or test
# report. Never redact and then claim that the copied bytes are the originals.
SENSITIVE = re.compile(
    rb'(?i)bearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk-|gh[pousr]_)[A-Za-z0-9_-]{16,}'
    rb'|(?:api[_-]?key|password|access[_-]?token|secret)["\s]*[:=]\s*"?[^\s",}]{4,}'
)


def check_content(path: Path) -> None:
    regular(path)
    with path.open('rb') as stream:
        overlap = b''
        while block := stream.read(256 * 1024):
            if SENSITIVE.search(overlap + block):
                raise ValueError('Possible credentials in evidence')
            overlap = block[-256:]


def receive() -> None:
    target, output = map(Path, sys.argv[2:])
    receipt, seal = json.load(sys.stdin)
    if not re.fullmatch('[0-9a-f]{32}', receipt['runId']) or not receipt['files'].keys() <= EXPORT_FILES:
        raise ValueError('Unexpected export file')
    destination = target / 'artifacts/verification'
    check_path(destination)
    check_path(target / '.git')
    if not (target / '.git').exists():
        raise ValueError('Not a Git worktree')
    regular(target / 'scripts/verify.py')
    if Path(git(target, 'rev-parse', '--show-toplevel')) != target:
        raise ValueError('Not the selected worktree')
    for relative in changed_paths(target):
        check_path(target / relative)
    if snapshot(target)['fingerprint'] != receipt['startFingerprint']:
        raise ValueError('Windows source differs')
    files = {**receipt['files'], 'summary.json': receipt['reportSha256'], 'summary.receipt.json': seal}
    for name in files:
        check_content(output / name)
    destination.mkdir(parents=True, exist_ok=True)
    final = destination / ('mc-wsl-' + receipt['runId'])
    if final.exists() or final.is_symlink():
        raise FileExistsError('Never overwrite another proof')
    stage = Path(tempfile.mkdtemp(dir=destination.parent, prefix='.mc-wsl-'))
    try:
        for name, expected in files.items():
            regular(output / name)
            with (output / name).open('rb') as source, (stage / name).open('xb') as copy:
                shutil.copyfileobj(source, copy)
            if digest(stage / name) != expected:
                raise ValueError('Changed evidence')
        stage.rename(final)
    except BaseException:
        shutil.rmtree(stage)
        raise
    print(f'Exported WSL evidence: {final}')
