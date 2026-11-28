"""Count local Codex turns using read-only Windows runtime metadata."""
import ctypes
import os
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path


THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


@lru_cache(maxsize=1)
def windows_files():
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    api.ReadFile.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    return api


def holds_writer_lock(path):
    """Probe a lock file by reading; never acquire or change its lock."""
    from ctypes import wintypes

    api = windows_files()
    handle = api.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error in (2, 3):
            return False
        if error in (32, 33):
            return True
        raise ctypes.WinError(error)
    try:
        byte, amount = ctypes.create_string_buffer(1), wintypes.DWORD()
        if api.ReadFile(handle, byte, 1, ctypes.byref(amount), None):
            return False
        error = ctypes.get_last_error()
        if error == 33:
            return True
        if error == 38:
            return False
        raise ctypes.WinError(error)
    finally:
        api.CloseHandle(handle)


def active_agents(home, lock_probe=holds_writer_lock):
    """Return the main and descendant counts, or None when unavailable."""
    if os.name != "nt" and lock_probe is holds_writer_lock:
        return None
    home = Path(home).resolve()
    history = (home / "thread_history_1.sqlite").as_uri() + "?mode=ro"
    state = (home / "state_5.sqlite").as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(history, uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("ATTACH DATABASE ? AS state", (state,))
            children = db.execute("""
                SELECT DISTINCT edge.child_thread_id,
                    (SELECT turn.status FROM thread_turns AS turn
                     WHERE turn.thread_id=edge.child_thread_id
                     ORDER BY turn.rollout_ordinal DESC LIMIT 1)
                FROM state.thread_spawn_edges AS edge
                JOIN state.threads AS child ON child.id=edge.child_thread_id
                WHERE edge.status='open' AND child.archived=0
            """).fetchall()
            mains = db.execute("""
                SELECT DISTINCT turn.thread_id
                FROM thread_turns AS turn
                JOIN state.threads AS thread ON thread.id=turn.thread_id
                WHERE turn.status='inProgress' AND thread.archived=0
                  AND lower(thread.source) NOT LIKE '%subagent%'
                  AND NOT EXISTS (SELECT 1 FROM state.thread_spawn_edges AS edge
                                  WHERE edge.child_thread_id=turn.thread_id)
                  AND NOT EXISTS (SELECT 1 FROM thread_turns AS later
                                  WHERE later.thread_id=turn.thread_id
                                    AND later.rollout_ordinal>turn.rollout_ordinal)
            """).fetchall()
        main_count = 0
        for (ident,) in mains:
            if not THREAD_ID.fullmatch(ident):
                return None
            main_count += lock_probe(home / "thread-writer-locks" / (ident + ".lock"))
        child_count = 0
        for ident, status in children:
            if status not in (None, "inProgress"):
                continue
            if not THREAD_ID.fullmatch(ident):
                return None
            if lock_probe(home / "thread-writer-locks" / (ident + ".lock")):
                if status is None:
                    return None
                child_count += 1
        return main_count, child_count
    except (sqlite3.Error, OSError):
        return None
