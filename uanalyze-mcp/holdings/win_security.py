"""Windows 本機機密安全補強：純標準庫 ctypes advapi32（零外部套件依賴）。

Adapted from:
- mars-tw/anti-gambling-trader-tw (core/data_api/credentials.py, core/data_api/manager.py; commit fc6d6f4) under MIT License.
- mars-tw/jev-trading-command-center (scanner/remote_acl.py; commit 2c00294) under MIT License.
See repo root THIRD_PARTY_NOTICES.md for full license texts.

功能：
1. 受保護 DACL（SE_DACL_PROTECTED）：切斷繼承、僅授予目前使用者 SID 與 LOCAL_SYSTEM，設定後立即讀回驗證。
   （Windows 互動環境已實測通過；S4U 非互動排程讀寫相容性待實機驗證。）
2. Windows Credential Manager（CredWriteW / CredReadW / CredDeleteW）：鎖定 `UAnalyze/secret/` 命名空間前綴，
   失敗或非互動無法解鎖時安全回傳 None，絕不印出密文、不中斷既有排程。
3. 發佈前輸出密文子字串防洩掃描（find_secret_leaks）：只回報洩漏鍵名，絕不印出值。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from pathlib import Path
from typing import Any, Mapping

CRED_PREFIX = "UAnalyze/secret/"

_ADVAPI32: Any = None
_KERNEL32: Any = None


def _advapi32():
    """取得模組私有 advapi32 WinDLL（use_last_error=True，避免污染全域 ctypes.windll）。"""
    global _ADVAPI32
    if _ADVAPI32 is None:
        _ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
    return _ADVAPI32


def _kernel32():
    """取得模組私有 kernel32 WinDLL（use_last_error=True）。"""
    global _KERNEL32
    if _KERNEL32 is None:
        _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return _KERNEL32

# Windows API constants
_TOKEN_QUERY = 0x0008
_TokenUser = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SE_FILE_OBJECT = 1
_ACL_REVISION = 2
_FILE_ALL_ACCESS = 0x001F01FF
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168
_SE_DACL_PROTECTED = 0x1000
_ACL_SIZE_INFORMATION = 2


def is_windows() -> bool:
    return sys.platform == "win32"


def _normalize_target(key: str) -> str:
    k = str(key or "").strip()
    if not k or any(ch in k for ch in ("\r", "\n", "\x00", "\\")):
        raise ValueError(f"不合法的憑證鍵名：{key!r}")
    return k if k.startswith(CRED_PREFIX) else f"{CRED_PREFIX}{k}"


# ── 一、純 ctypes Windows Credential Manager ────────────────────────────────

if sys.platform == "win32":
    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wt.DWORD),
            ("Type", wt.DWORD),
            ("TargetName", wt.LPWSTR),
            ("Comment", wt.LPWSTR),
            ("LastWritten", wt.FILETIME),
            ("CredentialBlobSize", wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wt.DWORD),
            ("AttributeCount", wt.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wt.LPWSTR),
            ("UserName", wt.LPWSTR),
        ]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]

    class _TOKEN_USER(ctypes.Structure):
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

    class _ACL_SIZE_INFO(ctypes.Structure):
        _fields_ = [
            ("AceCount", wt.DWORD),
            ("AclBytesInUse", wt.DWORD),
            ("AclBytesFree", wt.DWORD),
        ]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wt.WORD),
        ]

    class _ACCESS_ALLOWED_ACE(ctypes.Structure):
        _fields_ = [
            ("Header", _ACE_HEADER),
            ("Mask", wt.DWORD),
            ("SidStart", wt.DWORD),
        ]


def win_cred_write(key: str, secret: str) -> bool:
    """寫入專屬前綴 UAnalyze/secret/<key> 至 Windows Credential Manager（不印出值）。"""
    target = _normalize_target(key)
    if not is_windows():
        return False
    raw = str(secret).encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = "UAnalyze local credential"
    cred.CredentialBlobSize = len(raw)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = os.environ.get("USERNAME") or "user"

    adv = _advapi32()
    adv.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wt.DWORD]
    adv.CredWriteW.restype = wt.BOOL
    return bool(adv.CredWriteW(ctypes.byref(cred), 0))


def win_cred_read(key: str) -> str | None:
    """從 Windows Credential Manager 讀取 UAnalyze/secret/<key>；不存在或非互動鎖定時回傳 None。"""
    if not is_windows():
        return None
    try:
        target = _normalize_target(key)
    except ValueError:
        return None
    adv = _advapi32()
    adv.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
    adv.CredReadW.restype = wt.BOOL
    adv.CredFree.argtypes = [ctypes.c_void_p]
    adv.CredFree.restype = None

    pcred = ctypes.POINTER(_CREDENTIALW)()
    ok = adv.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
    if not ok or not pcred:
        return None
    try:
        c = pcred.contents
        size = int(c.CredentialBlobSize)
        if size <= 0 or not c.CredentialBlob:
            return ""
        raw = ctypes.string_at(c.CredentialBlob, size)
        return raw.decode("utf-16-le", errors="strict")
    except Exception:
        return None
    finally:
        adv.CredFree(pcred)


def win_cred_delete(key: str) -> bool:
    """刪除 UAnalyze/secret/<key> 憑證；不存在時回傳 False。"""
    if not is_windows():
        return False
    target = _normalize_target(key)
    adv = _advapi32()
    adv.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
    adv.CredDeleteW.restype = wt.BOOL
    return bool(adv.CredDeleteW(target, _CRED_TYPE_GENERIC, 0))


def win_cred_write_pair(service: str, username: str, password: str) -> bool:
    """寫入 (username, password) 至 Windows Credential Manager（UAnalyze/secret/<service>），由系統 DPAPI 加密保護。"""
    target = _normalize_target(service)
    if not is_windows():
        return False
    uname = str(username or "").strip()
    pwd = str(password or "")
    if not uname or any(ch in uname for ch in ("\r", "\n", "\x00")):
        raise ValueError("帳號不可為空或含控制字元")
    if not pwd or "\x00" in pwd:
        raise ValueError("密碼不可為空或含空字元")
    raw = pwd.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = _CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = f"UAnalyze account credential ({service})"
    cred.CredentialBlobSize = len(raw)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = uname

    adv = _advapi32()
    adv.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wt.DWORD]
    adv.CredWriteW.restype = wt.BOOL
    return bool(adv.CredWriteW(ctypes.byref(cred), 0))


def win_cred_read_pair(service: str) -> tuple[str, str] | None:
    """從 Windows Credential Manager 讀取 (username, password)；不存在、欄位缺漏或無法解鎖時回傳 None（絕不印出密文）。"""
    if not is_windows():
        return None
    try:
        target = _normalize_target(service)
    except ValueError:
        return None
    adv = _advapi32()
    adv.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
    adv.CredReadW.restype = wt.BOOL
    adv.CredFree.argtypes = [ctypes.c_void_p]
    adv.CredFree.restype = None

    pcred = ctypes.POINTER(_CREDENTIALW)()
    ok = adv.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
    if not ok or not pcred:
        return None
    try:
        c = pcred.contents
        uname = str(c.UserName or "").strip()
        size = int(c.CredentialBlobSize)
        if not uname or size <= 0 or not c.CredentialBlob:
            return None
        raw = ctypes.string_at(c.CredentialBlob, size)
        pwd = raw.decode("utf-16-le", errors="strict")
        if not pwd:
            return None
        return (uname, pwd)
    except Exception:
        return None
    finally:
        adv.CredFree(pcred)


def win_cred_delete_pair(service: str) -> bool:
    """刪除 UAnalyze/secret/<service> 帳號密碼憑證。"""
    return win_cred_delete(service)


# ── 二、純 ctypes Win32 SE_DACL_PROTECTED 受保護檔案權限 ────────────────────

def _get_current_user_sid_bytes() -> bytes:
    k32 = _kernel32()
    adv = _advapi32()
    k32.GetCurrentProcess.restype = wt.HANDLE
    adv.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    adv.OpenProcessToken.restype = wt.BOOL
    adv.GetTokenInformation.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    adv.GetTokenInformation.restype = wt.BOOL
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = wt.DWORD
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.CloseHandle.restype = wt.BOOL

    htok = wt.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(htok)):
        raise OSError(f"OpenProcessToken 失敗：{ctypes.get_last_error()}")
    try:
        needed = wt.DWORD(0)
        adv.GetTokenInformation(htok, _TokenUser, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(htok, _TokenUser, buf, needed.value, ctypes.byref(needed)):
            raise OSError(f"GetTokenInformation 失敗：{ctypes.get_last_error()}")
        tu = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
        sid_len = adv.GetLengthSid(tu.User.Sid)
        return ctypes.string_at(tu.User.Sid, sid_len)
    finally:
        k32.CloseHandle(htok)


def _get_system_sid_bytes() -> bytes:
    adv = _advapi32()
    k32 = _kernel32()
    adv.ConvertStringSidToSidW.argtypes = [wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.ConvertStringSidToSidW.restype = wt.BOOL
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = wt.DWORD
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p

    psid = ctypes.c_void_p()
    if not adv.ConvertStringSidToSidW("SY", ctypes.byref(psid)):
        raise OSError(f"ConvertStringSidToSidW('SY') 失敗：{ctypes.get_last_error()}")
    try:
        sid_len = adv.GetLengthSid(psid)
        return ctypes.string_at(psid, sid_len)
    finally:
        k32.LocalFree(psid)


def verify_protected_owner_dacl(path: Path | str) -> dict[str, Any]:
    """讀回驗證檔案是否已套用 SE_DACL_PROTECTED 且僅授權目前使用者 SID＋LOCAL_SYSTEM。"""
    p = Path(path)
    if not p.exists():
        return {"ok": False, "reason": "檔案不存在", "platform": sys.platform}
    if not is_windows():
        mode = p.stat().st_mode & 0o777
        ok = (mode & 0o077) == 0
        return {"ok": ok, "mode_octal": oct(mode), "platform": sys.platform}

    adv = _advapi32()
    k32 = _kernel32()
    adv.GetNamedSecurityInfoW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.GetNamedSecurityInfoW.restype = wt.DWORD
    adv.GetSecurityDescriptorControl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.WORD), ctypes.POINTER(wt.DWORD)]
    adv.GetSecurityDescriptorControl.restype = wt.BOOL
    adv.GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, wt.DWORD]
    adv.GetAclInformation.restype = wt.BOOL
    adv.GetAce.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    adv.GetAce.restype = wt.BOOL
    adv.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    adv.EqualSid.restype = wt.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p

    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    rc = adv.GetNamedSecurityInfoW(
        str(p.resolve()), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd),
    )
    if rc != 0:
        return {"ok": False, "reason": f"GetNamedSecurityInfoW 錯誤碼 {rc}", "platform": "win32"}
    try:
        if not p_dacl.value:
            return {"ok": False, "reason": "偵測到 NULL DACL（人人可存取）", "platform": "win32"}
        ctrl = wt.WORD(0)
        rev = wt.DWORD(0)
        if not adv.GetSecurityDescriptorControl(p_sd, ctypes.byref(ctrl), ctypes.byref(rev)):
            return {"ok": False, "reason": "GetSecurityDescriptorControl 失敗", "platform": "win32"}
        protected = bool(ctrl.value & _SE_DACL_PROTECTED)

        info = _ACL_SIZE_INFO()
        if not adv.GetAclInformation(p_dacl, ctypes.byref(info), ctypes.sizeof(info), _ACL_SIZE_INFORMATION):
            return {"ok": False, "reason": "GetAclInformation 失敗", "platform": "win32"}

        user_sid = ctypes.create_string_buffer(_get_current_user_sid_bytes())
        sys_sid = ctypes.create_string_buffer(_get_system_sid_bytes())
        allowed_matched = 0
        extra_aces = 0
        for idx in range(info.AceCount):
            p_ace = ctypes.c_void_p()
            if not adv.GetAce(p_dacl, idx, ctypes.byref(p_ace)):
                extra_aces += 1
                continue
            ace = ctypes.cast(p_ace, ctypes.POINTER(_ACCESS_ALLOWED_ACE)).contents
            if ace.Header.AceType != 0:  # ACCESS_ALLOWED_ACE_TYPE
                extra_aces += 1
                continue
            sid_ptr = ctypes.c_void_p(p_ace.value + _ACCESS_ALLOWED_ACE.SidStart.offset)
            if adv.EqualSid(sid_ptr, user_sid) or adv.EqualSid(sid_ptr, sys_sid):
                allowed_matched += 1
            else:
                extra_aces += 1

        ok = protected and extra_aces == 0 and allowed_matched >= 1 and info.AceCount <= 2
        return {
            "ok": ok,
            "protected": protected,
            "ace_count": int(info.AceCount),
            "allowed_matched": allowed_matched,
            "extra_aces": extra_aces,
            "platform": "win32",
        }
    finally:
        if p_sd.value:
            k32.LocalFree(p_sd)


def set_protected_owner_dacl(path: Path | str) -> dict[str, Any]:
    """對本機敏感檔套用 SE_DACL_PROTECTED（僅目前使用者＋LOCAL_SYSTEM）並立即讀回驗證。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到目標檔案：{p}")
    if p.is_symlink():
        raise ValueError(f"安全阻擋：拒絕針對符號連結設定權限（{p}）")
    if not is_windows():
        os.chmod(p, 0o600)
        return verify_protected_owner_dacl(p)

    adv = _advapi32()
    adv.InitializeAcl.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD]
    adv.InitializeAcl.restype = wt.BOOL
    adv.AddAccessAllowedAceEx.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    adv.AddAccessAllowedAceEx.restype = wt.BOOL
    adv.SetNamedSecurityInfoW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    adv.SetNamedSecurityInfoW.restype = wt.DWORD

    user_sid_b = _get_current_user_sid_bytes()
    sys_sid_b = _get_system_sid_bytes()
    user_sid = ctypes.create_string_buffer(user_sid_b)
    sys_sid = ctypes.create_string_buffer(sys_sid_b)

    # ACL header (8 bytes) + 2 ACEs (each header+mask ~12 + sid len) + alignment padding
    acl_size = 64 + len(user_sid_b) + len(sys_sid_b) + 64
    acl_buf = ctypes.create_string_buffer(acl_size)
    if not adv.InitializeAcl(acl_buf, acl_size, _ACL_REVISION):
        raise OSError(f"InitializeAcl 失敗：{ctypes.get_last_error()}")
    if not adv.AddAccessAllowedAceEx(acl_buf, _ACL_REVISION, 0, _FILE_ALL_ACCESS, user_sid):
        raise OSError(f"AddAccessAllowedAceEx(user) 失敗：{ctypes.get_last_error()}")
    if not adv.AddAccessAllowedAceEx(acl_buf, _ACL_REVISION, 0, _FILE_ALL_ACCESS, sys_sid):
        raise OSError(f"AddAccessAllowedAceEx(SYSTEM) 失敗：{ctypes.get_last_error()}")

    rc = adv.SetNamedSecurityInfoW(
        str(p.resolve()),
        _SE_FILE_OBJECT,
        _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl_buf, None,
    )
    if rc != 0:
        raise OSError(f"SetNamedSecurityInfoW 失敗：錯誤碼 {rc}")

    ver = verify_protected_owner_dacl(p)
    if not ver.get("ok"):
        raise OSError(f"套用 SE_DACL_PROTECTED 後讀回驗證失敗：{ver}")
    return ver


# ── 三、發佈前輸出密文子字串防洩掃描 ───────────────────────────────────────

def find_secret_leaks(
    text: str,
    secrets: Mapping[str, str | None],
    *,
    min_len: int = 8,
) -> list[str]:
    """掃描輸出文本是否意外夾帶任何本機密文字串；僅回報洩漏的鍵名，絕不回傳密文本身。"""
    if not text or not secrets:
        return []
    leaked: list[str] = []
    for k, v in secrets.items():
        if not v:
            continue
        sv = str(v).strip()
        if len(sv) < min_len:
            continue
        if sv in text:
            leaked.append(str(k))
    return sorted(set(leaked))
