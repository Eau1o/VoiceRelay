import ctypes as C
from ctypes import wintypes as W
from hashlib import file_digest
from functools import lru_cache
import logging
import mmap
import os
from pathlib import Path
import subprocess
from threading import Lock

import frida

from winapi import P, U, SIZE, bind, close, kernel, set_event

TYPELESS = 'Typeless'
CHATTERFLY = 'Chatterfly'
VOICE = 'Chatterfly voice'
ENGINES = (TYPELESS, CHATTERFLY)
START_ARGS = {TYPELESS: ['--system-startup-silent-launch'], CHATTERFLY: ['-daemon'], VOICE: []}
TARGETS = {
    TYPELESS: ('Typeless.exe', 'KeyboardHelper.dll', 0x180B0,
               '36eaf09b88232393f56783bf852de1c3c8d4685ef7c7850fef86e0c67c5d4285'),
    CHATTERFLY: ('ChatterflyCloud.exe', 'ChatterflyCloud.exe', 0x1398C0,
                 'fc6d8a27f4983551d188289a67a6ab14dbbb6a3be5352bac07e694b71939be04'),
    VOICE: ('voiceinput.exe', 'voiceinputcore.dll', 0x3318B0,
            'b4ea52d0fb25b83f83b1f7d2a52e0b2a71114941cfe763d38e69b98a1ee436ef'),
}


class ProcessEntry(C.Structure):
    _fields_ = [('size', U), ('usage', U), ('pid', U), ('heap', SIZE),
                ('module_id', U), ('threads', U), ('parent', U), ('priority', W.LONG),
                ('flags', U), ('name', W.WCHAR * 260)]


class ModuleEntry(C.Structure):
    _fields_ = [('size', U), ('module_id', U), ('pid', U), ('global_count', U),
                ('process_count', U), ('base', P), ('image_size', U), ('module', P),
                ('name', W.WCHAR * 256), ('path', W.WCHAR * 260)]


snapshot = bind(kernel, 'CreateToolhelp32Snapshot', P, U, U)
process_first = bind(kernel, 'Process32FirstW', W.BOOL, P, C.POINTER(ProcessEntry))
process_next = bind(kernel, 'Process32NextW', W.BOOL, P, C.POINTER(ProcessEntry))
module_first = bind(kernel, 'Module32FirstW', W.BOOL, P, C.POINTER(ModuleEntry))
module_next = bind(kernel, 'Module32NextW', W.BOOL, P, C.POINTER(ModuleEntry))
session_id = bind(kernel, 'ProcessIdToSessionId', W.BOOL, U, C.POINTER(U))
reset_event = bind(kernel, 'ResetEvent', W.BOOL, P)


def find_module(pid, name):
    handle = snapshot(24, pid)
    if handle in (None, C.c_void_p(-1).value):
        return None
    try:
        entry = ModuleEntry(C.sizeof(ModuleEntry))
        found = module_first(handle, C.byref(entry))
        while found:
            if entry.name.casefold() == name.casefold():
                return Path(entry.path)
            found = module_next(handle, C.byref(entry))
    finally:
        close(handle)
    return None


def running_processes():
    handle = snapshot(2, 0)
    if handle in (None, C.c_void_p(-1).value):
        raise C.WinError(C.get_last_error())
    try:
        processes = []
        entry = ProcessEntry(C.sizeof(ProcessEntry))
        found = process_first(handle, C.byref(entry))
        while found:
            processes.append((entry.name.casefold(), entry.pid))
            found = process_next(handle, C.byref(entry))
        return processes
    finally:
        close(handle)


def warm_engines(paths):
    running = {name for name, _pid in running_processes()}
    for engine in ENGINES:
        if TARGETS[engine][0].casefold() not in running:
            app = paths[engine]
            subprocess.Popen([str(app), *START_ARGS[engine]], cwd=app.parent,
                             creationflags=subprocess.CREATE_NO_WINDOW)


def hook_offset(target, path):
    _, _, offset, expected = TARGETS[target]
    with path.open('rb') as file:
        digest = file_digest(file, 'sha256').hexdigest()
    if digest == expected:
        return offset
    if target == TYPELESS and signed_update(path, digest):
        return None  # Resolve both addresses in the running module.
    raise ValueError(f'不支持此版本的键盘模块 {path}')


@lru_cache(maxsize=8)
def signed_update(path, digest):
    # Cache by file contents so retries don't start PowerShell every second.
    # Only use runtime discovery for signed updates from the known publisher.
    shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run(
        [str(shell), '-NoProfile', '-NonInteractive', '-Command',
         '$s = Get-AuthenticodeSignature -LiteralPath $env:VOICERELAY_DLL; '
         "if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Thumbprint -eq "
         "'6B4324D7CB886633FCC45E6A3572B238E9E73C43') { exit 0 }; exit 1"],
        env={**os.environ, 'PSModulePath': str(shell.parent / 'Modules'),
             'VOICERELAY_DLL': str(path)}, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW)
    return result.returncode == 0


class EngineGate:
    def __init__(self, engine, paths, ready):
        self.engine = engine
        voice_path = paths[CHATTERFLY].parent.parent / 'Components' / 'voice_input' / '1.0.0.4002'
        self.paths = {**paths, VOICE: voice_path / 'voiceinput.exe'}
        self.launches = {}
        self.can_launch = not C.WinDLL("shell32").IsUserAnAdmin()
        self.ready = ready
        self.name = f'Local\\VoiceRelaySelection_{os.getpid()}'
        self.mapping = mmap.mmap(-1, 4, tagname=self.name)
        self.selection = C.c_uint32.from_buffer(self.mapping)
        self.lock = Lock()
        self.links = {}
        self.device = frida.get_local_device()
        self.script = Path(__file__).with_suffix('.js').read_text(encoding='utf-8')
        self.session = U()
        if not session_id(os.getpid(), C.byref(self.session)):
            raise C.WinError(C.get_last_error())

    def select(self, engine, require_ready=True):
        with self.lock:
            ready = len(self.links) == len(TARGETS)
            if require_ready and not ready:
                return False
            self.engine = engine
            self.selection.value = ENGINES.index(engine) + 1 if ready else 0
            return True

    def detached(self, engine, session, reason):
        with self.lock:
            link = self.links.get(engine)
            if link and link[0] is session:
                self.selection.value = 0
                del self.links[engine]
                reset_event(self.ready)
        logging.info('engine_detached %s %s', engine, reason)

    def refresh(self, reported):
        with self.lock:
            missing = [target for target in TARGETS if target not in self.links]
        if not missing:
            return
        processes = running_processes()
        for target in missing:
            name, module, *_ = TARGETS[target]
            app = self.paths[target]
            existing = False
            candidates = []
            for process, pid in processes:
                if process != name.casefold():
                    continue
                candidate_session = U()
                if not session_id(pid, C.byref(candidate_session)) or candidate_session.value != self.session.value:
                    continue
                existing = True
                image = find_module(pid, name)
                if image == app:
                    candidates.append(pid)
                elif target == VOICE and image is None and pid not in reported:
                    logging.warning('chatterfly_voice_inaccessible pid=%d', pid)
                    reported.add(pid)

            if self.can_launch and not existing and target not in self.launches:
                try:
                    self.launches[target] = subprocess.Popen(
                        [str(app), *START_ARGS[target]], cwd=app.parent,
                        creationflags=subprocess.CREATE_NO_WINDOW)
                except OSError:
                    self.launches[target] = False
                    logging.exception('engine_start_failed %s', target)

            for pid in candidates:
                path = find_module(pid, module)
                if path is None:
                    continue
                identity = (target, pid, path)
                try:
                    self.attach(target, pid, module, path, hook_offset(target, path))
                except Exception as error:
                    if identity not in reported:
                        logging.warning('engine_unavailable %s %s', target, error)
                        reported.add(identity)
                    continue
                reported.discard(identity)
                self.launches.pop(target, None)
                break

    def attach(self, target, pid, module, path, rva):
        session = self.device.attach(pid)
        agent = None
        try:
            agent = session.create_script(self.script, name='VoiceRelay keyboard gate')
            agent.load()
            agent.exports_sync.configure(module, str(path), rva, self.name, 1 if target == TYPELESS else 2)
            session.on('detached', lambda reason, _crash: self.detached(target, session, reason))
            with self.lock:
                if session.is_detached:
                    raise frida.InvalidOperationError('engine already detached')
                self.links[target] = (session, agent)
                if len(self.links) == len(TARGETS):
                    self.selection.value = ENGINES.index(self.engine) + 1
                    set_event(self.ready)
            logging.info('engine_attached %s pid=%d', target, pid)
        except Exception:
            self.disconnect(session, agent)
            raise

    @staticmethod
    def disconnect(session, agent):
        if session.is_detached:
            return
        try:
            if agent:
                agent.exports_sync.reset()
        except Exception:
            logging.exception('keyboard_gate_reset_failed')
        finally:
            if not session.is_detached:
                try:
                    session.detach()
                except (frida.InvalidOperationError, frida.TransportError):
                    logging.info('keyboard_gate_already_detached')

    def monitor(self, stop):
        reported = set()
        try:
            while not stop.is_set():
                try:
                    self.refresh(reported)
                except OSError:
                    logging.exception('engine_refresh_failed')
                stop.wait(1)
        finally:
            self.close()

    def close(self):
        with self.lock:
            self.selection.value = 0
            links = list(self.links.values())
            self.links.clear()
            reset_event(self.ready)
        for session, agent in links:
            self.disconnect(session, agent)
        del self.selection
        self.mapping.close()
