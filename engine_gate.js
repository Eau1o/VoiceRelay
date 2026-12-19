let target, replacement, originalSlot, viewSlot, guard, engineId, unmap, acquire, release, nativeSymbols;

// x64: lea rdx, callback; mov ecx, WH_KEYBOARD_LL; call [import]; mov [handle], rax.
function typelessHook(module) {
    const slots = module.enumerateImports().filter(i =>
        /^SetWindowsHookEx[AW]$/.test(i.name) && i.module.toLowerCase() === "user32.dll");
    const pattern = "48 8d 15 ?? ?? ?? ?? b9 0d 00 00 00 ff 15 ?? ?? ?? ?? 48 89 05 ?? ?? ?? ??";
    const matches = module.enumerateRanges("r-x").flatMap(r =>
        Memory.scanSync(r.base, r.size, pattern)).filter(({address}) =>
        slots.some(i => i.slot && i.slot.equals(address.add(18).add(address.add(14).readS32()))));
    if (matches.length !== 1) throw new Error("Cannot identify unique Typeless keyboard hook");
    const start = matches[0].address;
    const callback = start.add(7).add(start.add(3).readS32());
    const handle = start.add(25).add(start.add(21).readS32());
    const inside = (address, protection) => module.enumerateRanges(protection).some(r =>
        address.compare(r.base) >= 0 && address.add(8).compare(r.base.add(r.size)) <= 0);
    if (!inside(callback, "r-x") || !inside(handle, "rw-"))
        throw new Error("Unexpected Typeless hook layout");
    return [callback, handle];
}

rpc.exports = {
    configure(moduleName, modulePath, rva, mappingName, engine) {
        const module = Process.getModuleByName(moduleName);
        const normalize = path => path.replaceAll("/", "\\").toLowerCase();
        const voiceHelper = moduleName === "voiceinputcore.dll";
        if (Process.arch !== (voiceHelper ? "ia32" : "x64") || normalize(module.path) !== normalize(modulePath)) {
            throw new Error("Unexpected keyboard module: " + module.path);
        }

        // The Windows hook must exist before VoiceRelay can hand keys to it.
        const ownerOffset = voiceHelper ? 0x906684 : 0x132a6a8;
        const owner = engine === 2 ? module.base.add(ownerOffset).readPointer() : module.base;
        const [callback, handleSlot] = rva === null ? typelessHook(module) :
            [module.base.add(rva), owner.add(engine === 2 ? 8 : 0x583a0)];
        if (owner.isNull() || handleSlot.readPointer().isNull()) {
            throw new Error("Keyboard hook is still starting");
        }

        const kernel = Process.getModuleByName("kernel32.dll");
        const abi = voiceHelper ? "stdcall" : "default";
        const fn = (name, result, args) => new NativeFunction(kernel.getExportByName(name), result, args, abi);
        const pointerTo = address => {
            const slot = Memory.alloc(Process.pointerSize);
            slot.writePointer(address);
            return slot;
        };
        const open = fn("OpenFileMappingW", "pointer", ["uint", "int", "pointer"]);
        const map = fn("MapViewOfFile", "pointer", ["pointer", "uint", "uint", "uint", "size_t"]);
        const close = fn("CloseHandle", "int", ["pointer"]);
        unmap = fn("UnmapViewOfFile", "int", ["pointer"]);
        acquire = fn("AcquireSRWLockExclusive", "void", ["pointer"]);
        release = fn("ReleaseSRWLockExclusive", "void", ["pointer"]);

        const handle = open(4, 0, Memory.allocUtf16String(mappingName));
        if (handle.isNull()) throw new Error("Cannot open VoiceRelay selection");
        const view = map(handle, 4, 0, 0, 4);
        close(handle);
        if (view.isNull()) throw new Error("Cannot map VoiceRelay selection");

        originalSlot = Memory.alloc(Process.pointerSize);
        viewSlot = Memory.alloc(Process.pointerSize);
        guard = Memory.alloc(Process.pointerSize);
        engineId = Memory.alloc(4);
        viewSlot.writePointer(view);
        engineId.writeU32(engine);

        // Leave the apps' other keys and internal hook checks alone.
        nativeSymbols = {
            original: originalSlot,
            next_hook: pointerTo(Process.getModuleByName("user32.dll").getExportByName("CallNextHookEx")),
            selection: viewSlot,
            engine: engineId,
            guard,
            lock_shared: pointerTo(kernel.getExportByName("AcquireSRWLockShared")),
            unlock_shared: pointerTo(kernel.getExportByName("ReleaseSRWLockShared"))
        };
        replacement = new CModule(`
            #define WINAPI ${voiceHelper ? "__attribute__((stdcall))" : ""}
            typedef void *Result;
            typedef struct { unsigned int vk, scan, flags, time; void *extra; } Key;
            typedef Result (WINAPI *Hook)(int, void *, Key *);
            typedef Result (WINAPI *Next)(void *, int, void *, Key *);
            typedef void (WINAPI *Lock)(void *);
            extern Hook original;
            extern Next next_hook;
            extern volatile unsigned int *selection;
            extern const unsigned int engine;
            extern void *guard;
            extern Lock lock_shared;
            extern Lock unlock_shared;

            Result WINAPI on_key(int code, void *message, Key *key) {
                if (code == 0 && key &&
                    (key->vk == 0xa5 || (key->vk == 0x12 && (key->flags & 1)))) {
                    lock_shared(&guard);
                    unsigned int selected = selection ? *selection : 0;
                    unlock_shared(&guard);
                    if (selected && selected != engine)
                        return next_hook((void *)0, code, message, key);
                }
                if (original) return original(code, message, key);
                return next_hook((void *)0, code, message, key);
            }
        `, nativeSymbols);
        const entry = voiceHelper ? replacement["_on_key@12"] : replacement.on_key;
        originalSlot.writePointer(Interceptor.replaceFast(callback, entry));
        target = callback;
        Interceptor.flush();
    },

    reset() {
        if (target) {
            Interceptor.revert(target);
            Interceptor.flush();
            target = null;
        }
        if (viewSlot) {
            acquire(guard);
            try {
                const view = viewSlot.readPointer();
                viewSlot.writePointer(ptr(0));
                if (!view.isNull()) unmap(view);
            } finally {
                release(guard);
            }
        }
    }
};
