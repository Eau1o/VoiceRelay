"""Build an isolated VoiceRelay package and install it with explicit administrator consent."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
from shutil import copy2, copytree
import subprocess
from tempfile import mkdtemp
import time
from uuid import uuid4
import winreg
import xml.etree.ElementTree as ET
from zipfile import ZipFile

TASK = 'VoiceRelay'
PYTHON_HASH = '615861fb801e8b04c847598db4e1e46e4b046295017caa37cb5486dde72b5865'
APP_FILES = ('main.py', 'winapi.py', 'engine_gate.py', 'engine_gate.js', 'feedback.py',
             'overrides.py', 'store.py', 'config.json')
SYSTEM = Path(os.environ['SystemRoot']) / 'System32'
TASK_NS = 'http://schemas.microsoft.com/windows/2004/02/mit/task'


def stage(archive):
    with archive.open('rb') as file:
        if file_digest(file, 'sha256').hexdigest() != PYTHON_HASH:
            raise ValueError('Python 3.12.9 x64 embeddable archive hash mismatch')
    project = Path(__file__).resolve().parent
    package = Path(mkdtemp(prefix='VoiceRelay-admin-'))
    runtime = package / 'runtime'
    with ZipFile(archive) as files:
        files.extractall(runtime)
    (runtime / 'python312._pth').write_text('python312.zip\n.\napp\ndeps\n', encoding='ascii')
    app = runtime / 'app'
    app.mkdir()
    for name in APP_FILES:
        copy2(project / name, app)
    copytree(project / '.venv/Lib/site-packages/frida', runtime / 'deps/frida',
             ignore=lambda _path, names: [name for name in names if name == '__pycache__'])
    copy2(__file__, package / 'install_admin.py')
    (package / 'project.json').write_text(json.dumps(str(project)), encoding='utf-8')
    subprocess.run([str(runtime / 'python.exe'), '-I', '-B', '-c',
                    'import main, engine_gate; assert engine_gate.frida.__version__ == "17.27.6"'],
                   cwd=runtime, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    print(package)


def task_file(path, runtime):
    raw = subprocess.check_output([str(SYSTEM / 'whoami.exe'), '/user', '/fo', 'csv', '/nh'])
    sid = re.search(rb'S-\d-\d+(?:-\d+)+', raw).group().decode('ascii')
    ET.register_namespace('', TASK_NS)
    task = ET.Element(f'{{{TASK_NS}}}Task', version='1.2')

    def child(node, tag, value=None, **attributes):
        result = ET.SubElement(node, f'{{{TASK_NS}}}{tag}', attributes)
        result.text = value
        return result

    child(child(task, 'RegistrationInfo'), 'Description', 'Start VoiceRelay at Windows login.')
    logon = child(child(task, 'Triggers'), 'LogonTrigger')
    child(logon, 'Enabled', 'true')
    child(logon, 'UserId', sid)
    principal = child(child(task, 'Principals'), 'Principal', id='User')
    child(principal, 'UserId', sid)
    child(principal, 'LogonType', 'InteractiveToken')
    child(principal, 'RunLevel', 'HighestAvailable')
    settings = child(task, 'Settings')
    child(settings, 'MultipleInstancesPolicy', 'IgnoreNew')
    child(settings, 'DisallowStartIfOnBatteries', 'false')
    child(settings, 'StopIfGoingOnBatteries', 'false')
    child(settings, 'StartWhenAvailable', 'true')
    child(settings, 'ExecutionTimeLimit', 'PT0S')
    command = child(child(task, 'Actions', Context='User'), 'Exec')
    child(command, 'Command', str(runtime / 'pythonw.exe'))
    child(command, 'Arguments', subprocess.list2cmdline(['-I', '-B', str(runtime / 'app/main.py')]))
    child(command, 'WorkingDirectory', str(runtime))
    ET.ElementTree(task).write(path, encoding='utf-16', xml_declaration=True)


def scheduler(*args, check=True):
    return subprocess.run([str(SYSTEM / 'schtasks.exe'), *args], check=check,
                          capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def no_reparse(path):
    if path.lstat().st_file_attributes & 0x400:
        raise ValueError(f'Reparse point in installation paths: {path}')


def apply():
    import main
    from overrides import save

    if not main.is_admin():
        raise PermissionError('Administrator approval is required.')
    package = Path(__file__).resolve().parent
    project = Path(json.loads((package / 'project.json').read_text(encoding='utf-8')))
    source = package / 'runtime'
    for path in [source, *source.rglob('*')]:
        no_reparse(path)
    target = main.INSTALLED
    target.mkdir(exist_ok=True)
    no_reparse(target)
    releases = target / 'releases'
    releases.mkdir(exist_ok=True)
    no_reparse(releases)
    runtime = releases / uuid4().hex
    copytree(source, runtime)

    with (target / 'install.log').open('a', encoding='utf-8', buffering=1) as log:
        print(f'{runtime}', file=log)
        current = scheduler('/Query', '/TN', TASK, '/XML', check=False)
        if not current.returncode:
            previous = runtime / 'previous-task.xml'
            # schtasks can emit OEM bytes despite declaring UTF-16 in the XML.
            raw = current.stdout
            if raw.startswith(b'<?xml') and b'UTF-16' in raw[:80]:
                raw = raw.decode('oem').encode('utf-16')
            previous.write_bytes(raw)
            command = ET.parse(previous).findtext(f'.//{{{TASK_NS}}}Exec/{{{TASK_NS}}}Command')
            if not command or not Path(command).resolve().is_relative_to(releases):
                raise RuntimeError('An unrelated Windows task is already named VoiceRelay.')
        else:
            previous = None

        definition = runtime / 'task.xml'
        task_file(definition, runtime)
        main.stop_running()
        state = target / 'engine-state.json'
        if not state.exists():
            week = main.routing_week()
            engine = main.load_engine(project / 'engine-state.json', week)
            save(state, {'engine': engine, 'week': week})
        try:
            scheduler('/Create', '/TN', TASK, '/XML', str(definition), '/F')
            # IgnoreNew can drop the first Run while the old process is exiting.
            for _ in range(3):
                scheduler('/Run', '/TN', TASK)
                deadline = time.monotonic() + 10
                while not main.engines_ready() and time.monotonic() < deadline:
                    time.sleep(.15)
                if main.engines_ready():
                    break
            if not main.engines_ready():
                raise RuntimeError('VoiceRelay task did not connect to all three listeners.')

            command = subprocess.list2cmdline(
                [str(runtime / 'pythonw.exe'), '-I', '-B', str(runtime / 'app/main.py'), '--warm-engines'])
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, main.RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, main.RUN_VALUE, 0, winreg.REG_SZ, command)
            print('Task active. All three keyboard hooks ready.', file=log)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
            print(repr(error), file=log)
            if isinstance(error, subprocess.CalledProcessError):
                print(error.stdout, error.stderr, file=log)
            scheduler('/End', '/TN', TASK, check=False)
            if previous is not None:
                scheduler('/Create', '/TN', TASK, '/XML', str(previous), '/F')
                scheduler('/Run', '/TN', TASK)
            else:
                scheduler('/Delete', '/TN', TASK, '/F', check=False)
                runner = project / '.venv/Scripts/pythonw.exe'
                subprocess.Popen([str(runner), '-B', str(project / 'main.py')],
                                 cwd=project, creationflags=subprocess.CREATE_NO_WINDOW)
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--stage', type=Path, metavar='PYTHON_ZIP')
    actions.add_argument('--apply', action='store_true')
    arguments = parser.parse_args()
    if arguments.apply:
        apply()
    else:
        stage(arguments.stage)
