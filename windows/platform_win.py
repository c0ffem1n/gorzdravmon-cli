"""Native Windows storage, file locking, and console input for Gorzdrav."""
import contextlib
import errno
import json
import msvcrt
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

import ntsecuritycon
import win32api
import win32con
import win32crypt
import win32security

# CRYPTPROTECT_UI_FORBIDDEN: use current-user DPAPI; never machine-wide.
DPAPI_FLAGS = 1


def user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def check_private(path):
    path = Path(path)
    entry = path.lstat()
    if entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise RuntimeError("Каталог или файл данных не должен быть ссылкой или точкой перенаправления")
    if not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode)):
        raise RuntimeError("Недопустимый тип файла личных данных")
    sd = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
                                           win32security.DACL_SECURITY_INFORMATION)
    dacl = sd.GetSecurityDescriptorDacl()
    sid = user_sid()
    if dacl is None or dacl.GetAceCount() == 0:
        raise RuntimeError("Нет защищённого списка доступа к файлу личных данных")
    for pos in range(dacl.GetAceCount()):
        ace = dacl.GetAce(pos)
        # ACCESS_ALLOWED_ACE_TYPE is 0. Deny unknown ACE types and other SIDs.
        if len(ace) != 3 or ace[0][0] != 0 or ace[2] != sid:
            raise RuntimeError("Доступ к каталогу или файлу данных должен быть ограничен текущим пользователем")


def check_if_exists(path):
    path = Path(path)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    check_private(path)


def secure_directory(path):
    path = Path(path)
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError:
        if not path.is_dir():
            raise RuntimeError("Путь к личным данным не является каталогом")
    else:
        # Restrict the newly created directory before any data is written.
        acl = win32security.ACL()
        # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE: child files inherit.
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, 3,
                                  ntsecuritycon.FILE_ALL_ACCESS, user_sid())
        win32security.SetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, acl, None)
    check_private(path)


def write_encrypted(path, data):
    path = Path(path)
    check_if_exists(path)
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    encrypted = win32crypt.CryptProtectData(raw, "Gorzdrav CLI", None, None, None, DPAPI_FLAGS)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            check_private(temp)
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        check_private(path)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def read_encrypted(path):
    path = Path(path)
    check_private(path)
    _, raw = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, DPAPI_FLAGS)
    return json.loads(raw.decode("utf-8"))


@contextlib.contextmanager
def lock_file(path):
    path = Path(path)
    check_if_exists(path)
    with path.open("a+b") as handle:
        check_private(path)
        # Windows releases the byte-range lock when the handle is closed.
        yield handle


def acquire_lock(handle):
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise BlockingIOError("Booking lock is held") from exc
        raise


def read_line_until(deadline):
    """Read a terminal command without blocking the next schedule check."""
    if not sys.stdin.isatty():
        time.sleep(max(0, deadline - time.monotonic()))
        return None
    chars = []
    while time.monotonic() < deadline:
        if not msvcrt.kbhit():
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            continue
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            msvcrt.getwch()
            continue
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch == "\x1a":
            return ""
        if ch in ("\r", "\n"):
            print(flush=True)
            return "".join(chars) + "\n"
        if ch == "\b":
            if chars:
                chars.pop()
                print("\b \b", end="", flush=True)
        elif ch.isprintable():
            chars.append(ch)
            print(ch, end="", flush=True)
    if chars:
        print(flush=True)
    return None
