"""Windows console lifecycle for the exact process started by scripts/neo4j.ps1."""
import argparse
import ctypes
import json
import os
import subprocess
from ctypes import wintypes
from pathlib import Path

CONTROL = Path(__file__).resolve().parents[1] / "runtime/neo4j-server/console-process.json"


def kernel():
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    lib.GetProcessTimes.restype = wintypes.BOOL
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    lib.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, wintypes.BOOL]
    lib.SetConsoleCtrlHandler.restype = wintypes.BOOL
    lib.AttachConsole.argtypes = [wintypes.DWORD]
    lib.AttachConsole.restype = wintypes.BOOL
    lib.FreeConsole.restype = wintypes.BOOL
    lib.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]
    lib.GenerateConsoleCtrlEvent.restype = wintypes.BOOL
    lib.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    lib.WaitForSingleObject.restype = wintypes.DWORD
    return lib


def process(lib, pid):
    handle = lib.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        raise RuntimeError("Recorded console process is unavailable; no signal was sent")
    times = [wintypes.FILETIME() for _ in range(4)]
    if not lib.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
        lib.CloseHandle(handle)
        raise ctypes.WinError(ctypes.get_last_error())
    created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return handle, created


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "remember", "stop", "running"])
    parser.add_argument("--pid", type=int)
    parser.add_argument("--java-home")
    parser.add_argument('--control-dir',type=Path)
    parser.add_argument('--server-home',type=Path)
    args = parser.parse_args()
    if args.control_dir:
        allowed=Path(__file__).resolve().parents[1]/'runtime'
        chosen=args.control_dir.resolve()
        if not chosen.is_relative_to(allowed.resolve()):raise ValueError('Control directory must stay within project runtime')
        chosen.mkdir(parents=True,exist_ok=True)
        CONTROL=chosen/'console-process.json'
    lib = kernel()
    if args.action == "start":
        server = args.server_home.resolve() if args.server_home else CONTROL.parent / "neo4j-community-5.26.34"
        environment = dict(os.environ, JAVA_HOME=args.java_home)
        command = subprocess.check_output([str(server / "bin/neo4j.bat"), "console", "--dry-run"],
                                         env=environment, text=True, encoding="utf-8").strip()
        if "org.neo4j.server.CommunityEntryPoint" not in command or str(server) not in command:
            raise RuntimeError("Unexpected Neo4j generated startup command")
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        # Background command hosts may set the inheritable IGNORE_CTRL_C flag.
        # Clear it in this disposable launcher before creating the JVM console.
        if not lib.SetConsoleCtrlHandler(None, False):
            raise ctypes.WinError(ctypes.get_last_error())
        with (CONTROL.parent / "console.log").open("ab") as out, (CONTROL.parent / "console-error.log").open("ab") as err:
            child = subprocess.Popen(command, cwd=server, env=environment, stdout=out, stderr=err,
                                     creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup)
        args.action, args.pid = "remember", child.pid
    metadata = {"pid": args.pid} if args.action == "remember" else json.loads(CONTROL.read_text())
    handle, created = process(lib, metadata["pid"])
    try:
        if args.action == "remember":
            CONTROL.write_text(json.dumps({"pid": args.pid, "created": created}), encoding="utf-8")
        else:
            if metadata["created"] != created:
                raise RuntimeError("PID was reused; no signal was sent")
            if args.action == "running":
                raise SystemExit(0 if lib.WaitForSingleObject(handle, 0) == 258 else 1)
            lib.FreeConsole()
            if not lib.AttachConsole(metadata["pid"]):
                raise ctypes.WinError(ctypes.get_last_error())
            if not lib.SetConsoleCtrlHandler(None, True):
                raise ctypes.WinError(ctypes.get_last_error())
            if not lib.GenerateConsoleCtrlEvent(0, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if lib.WaitForSingleObject(handle, 45000) != 0:
                raise RuntimeError("JVM has not stopped within 45 seconds; inspect logs; no forced termination was attempted")
    finally:
        lib.CloseHandle(handle)
