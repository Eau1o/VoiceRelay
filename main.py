import argparse
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from queue import SimpleQueue
import sys
from threading import Event, Thread
import time
import winreg

import feedback
import overrides
from store import week_start
from winapi import (HOOKPROC, P, U, SIZE, bind, close, create_event, dispatch_message,
                    get_message, install, kernel, module, next_hook, post, set_event,
                    thread_id, unhook, user, wait)

ROOT = Path(__file__).resolve().parent


def program_files():
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'Software\Microsoft\Windows\CurrentVersion',
                        0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        return Path(winreg.QueryValueEx(key, 'ProgramFilesDir')[0])


INSTALLED = program_files() / 'VoiceRelay'
if ROOT.is_relative_to(INSTALLED) or (INSTALLED / 'engine-state.json').is_file():
    DATA = INSTALLED
else:
    DATA = ROOT
STATE = DATA / 'engine-state.json'
NAME = r'Local\PersonalDualVoiceRouter_v1'
RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
RUN_VALUE = 'PersonalDualVoiceRouter'
READY = NAME + '_ready_three_hooks'
TYPELESS = 'Typeless'
CHATTERFLY = 'Chatterfly'
MIC = r'Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone\NonPackaged'
open_event = bind(kernel, 'OpenEventW', P, U, W.BOOL, W.LPCWSTR)
mutex = bind(kernel, 'CreateMutexW', P, P, W.BOOL, W.LPCWSTR)
open_mutex = bind(kernel, 'OpenMutexW', P, U, W.BOOL, W.LPCWSTR)
release_mutex = bind(kernel, 'ReleaseMutex', W.BOOL, P)
key_state = bind(user, 'GetAsyncKeyState', C.c_short, C.c_int)
set_timer = bind(user, 'SetTimer', SIZE, P, SIZE, U, P)
kill_timer = bind(user, 'KillTimer', W.BOOL, P, SIZE)
is_admin = bind(C.WinDLL('shell32'), 'IsUserAnAdmin', W.BOOL)


def routing_week(now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return week_start(now).date().isoformat()


def load_engine(path, week):
    try:
        state = json.loads(path.read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, ValueError):
        return TYPELESS
    if isinstance(state, dict) and state.get('week') == week and state.get('engine') in (TYPELESS, CHATTERFLY):
        return state['engine']
    return TYPELESS


class Key(C.Structure):
    _fields_ = [('vk', U), ('scan', U), ('flags', U), ('time', U), ('extra', SIZE)]


class Service:
    def __init__(self, stop_handle, ready, paths):
        from engine_gate import EngineGate

        self.stop_handle = stop_handle
        self.stop = Event()
        self.week = routing_week()
        self.engine = load_engine(STATE, self.week)
        self.gate = EngineGate(self.engine, paths, ready)
        self.feedback = SimpleQueue()
        self.minus_down = False
        self.minus_taken = False
        self.callback = HOOKPROC(self.keyboard)
        component = paths[CHATTERFLY].parent.parent / 'Components' / 'voice_input'
        self.mics = {
            TYPELESS: [paths[TYPELESS]],
            CHATTERFLY: [paths[CHATTERFLY], *component.glob('*/voiceinput.exe')],
        }

    def recording(self):
        for path in self.mics[self.engine]:
            name = str(path).replace('\\', '#')
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f'{MIC}\\{name}') as entry:
                    start = winreg.QueryValueEx(entry, 'LastUsedTimeStart')[0]
                    end = winreg.QueryValueEx(entry, 'LastUsedTimeStop')[0]
                    if start > end:
                        return True
            except OSError:
                continue
        return False

    def select(self, engine, week, origin, started=None):
        if not self.gate.select(engine, require_ready=(origin == 'manual')):
            self.feedback.put(('denied', None, None))
            return
        elapsed = None if started is None else (time.perf_counter_ns() - started) / 1_000_000
        self.engine = engine
        self.week = week
        self.feedback.put((origin, {'engine': engine, 'week': week}, elapsed))

    def weekly_reset(self):
        week = routing_week()
        if week > self.week and not self.recording():
            self.select(TYPELESS, week, 'weekly')

    def keyboard(self, code, message, address):
        if code == 0:
            key = Key.from_address(address)
            if key.vk == 0x6D and not key.flags & 0x10:
                down = message in (0x100, 0x104)
                if down and not self.minus_down:
                    started = time.perf_counter_ns()
                    self.minus_down = True
                    self.minus_taken = bool(key_state(0xA3) & 0x8000) and not any(
                        key_state(k) & 0x8000 for k in (0xA0, 0xA1))
                    if self.minus_taken:
                        self.weekly_reset()
                        if key_state(0xA5) & 0x8000 or self.recording():
                            self.feedback.put(('denied', None, None))
                        else:
                            engine = CHATTERFLY if self.engine == TYPELESS else TYPELESS
                            self.select(engine, self.week, 'manual', started)
                taken = self.minus_taken
                if not down:
                    self.minus_down = self.minus_taken = False
                if taken:
                    return 1
        return next_hook(None, code, message, address)

    def report(self):
        while job := self.feedback.get():
            origin, state, elapsed = job
            if not state:
                feedback.play('denied')
                continue
            try:
                overrides.save(STATE, state)
            except OSError:
                logging.exception('engine_preference_save_failed')
            logging.info('engine_selected %s %s switch_ms=%s', state['engine'], origin,
                         f'{elapsed:.3f}' if elapsed is not None else '-')
            feedback.play('TYPELESS' if state['engine'] == TYPELESS else 'CHATTERFLY')

    def run(self):
        tid = thread_id()
        # Create the thread message queue before waiting for shutdown on another thread.
        timer = set_timer(None, 0, 125, None)
        if not timer:
            self.gate.close()
            raise C.WinError(C.get_last_error())
        hook = install(13, self.callback, module(None), 0)
        if not hook:
            kill_timer(None, timer)
            self.gate.close()
            raise C.WinError(C.get_last_error())

        def shutdown():
            wait(self.stop_handle, 0xFFFFFFFF)
            post(tid, 0x12, 0, 0)

        workers = [
            Thread(target=self.gate.monitor, args=(self.stop,), name='engine connections'),
            Thread(target=self.report, name='engine preference'),
            Thread(target=shutdown, name='shutdown'),
        ]
        for worker in workers:
            worker.start()
        try:
            logging.info('router_ready engine=%s week=%s', self.engine, self.week)
            msg = W.MSG()
            while True:
                received = get_message(C.byref(msg), None, 0, 0)
                if received == -1:
                    raise C.WinError(C.get_last_error())
                if received == 0:
                    break
                if msg.message == 0x113:
                    self.weekly_reset()
                else:
                    dispatch_message(C.byref(msg))
        finally:
            unhook(hook)
            kill_timer(None, timer)
            self.stop.set()
            set_event(self.stop_handle)
            self.feedback.put(None)
            for worker in workers:
                worker.join()


def stop_running():
    handle = open_event(2, False, NAME + '_stop')
    if not handle:
        if C.get_last_error() == 5:
            raise PermissionError('管理员运行的 VoiceRelay 需要由管理员账户停止。')
        return
    owner = open_mutex(0x100000, False, NAME)
    try:
        set_event(handle)
        if owner:
            result = wait(owner, 15000)
            if result not in (0, 128):
                raise RuntimeError('等待 VoiceRelay 退出超时')
            release_mutex(owner)
    finally:
        if owner:
            close(owner)
        close(handle)


def remove_old_startup():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        try:
            winreg.DeleteValue(key, RUN_VALUE)
        except FileNotFoundError:
            pass


def engines_ready():
    handle = open_event(0x100000, False, READY)
    if not handle:
        return False
    try:
        return wait(handle, 0) == 0
    finally:
        close(handle)


def load_paths():
    return {name: Path(path) for name, path in json.loads(
        (ROOT / 'config.json').read_text(encoding='utf-8-sig')).items()}


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    for option in ('status', 'stop', 'uninstall', 'replace', 'warm-engines'):
        modes.add_argument('--' + option, action='store_true')
    args = parser.parse_args()

    if args.stop or args.uninstall:
        stop_running()
        if args.uninstall:
            remove_old_startup()
        print('VoiceRelay 已退出。')
        return
    if args.status:
        instance = open_mutex(0x100000, False, NAME)
        print('VoiceRelay 正在运行' if instance else 'VoiceRelay 未运行')
        if instance:
            close(instance)
            print('双引擎已就绪' if engines_ready() else '正在连接语音引擎')
        print('本周默认引擎', load_engine(STATE, routing_week()))
        return
    if args.warm_engines:
        from engine_gate import warm_engines

        if is_admin():
            parser.error('请用普通权限启动语音引擎。')
        warm_engines(load_paths())
        return
    if args.replace:
        if not is_admin():
            parser.error('请在管理员 PowerShell 中启动 VoiceRelay。')
        stop_running()
    paths = load_paths()
    instance = mutex(None, True, NAME)
    if not instance:
        raise C.WinError(C.get_last_error())
    if C.get_last_error() == 183:
        close(instance)
        print('VoiceRelay 已运行。')
        return
    stop_handle = create_event(None, True, False, NAME + '_stop')
    ready = create_event(None, True, False, READY)
    try:
        if not stop_handle or not ready:
            raise C.WinError(C.get_last_error())
        (DATA / 'logs').mkdir(exist_ok=True)
        logging.basicConfig(filename=DATA / 'logs/router.log', encoding='utf-8',
                            format='%(asctime)s %(message)s', level=logging.INFO)
        handler_type = C.WINFUNCTYPE(W.BOOL, U)
        handler = handler_type(lambda _event: bool(set_event(stop_handle)))
        control = bind(kernel, 'SetConsoleCtrlHandler', W.BOOL, handler_type, W.BOOL)
        control(handler, True)
        try:
            Service(stop_handle, ready, paths).run()
        finally:
            control(handler, False)
    finally:
        if ready:
            close(ready)
        if stop_handle:
            close(stop_handle)
        release_mutex(instance)
        close(instance)


if __name__ == '__main__':
    main()
