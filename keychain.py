"""Store application credentials in the signed-in user's macOS Keychain."""
import ctypes as C
import uuid

SEC = C.CDLL("/System/Library/Frameworks/Security.framework/Security")
SERVICE = b"local.ssn.desk"
U32 = C.c_uint32
PTR = C.c_void_p

SEC.SecKeychainAddGenericPassword.argtypes = [
    PTR, U32, C.c_char_p, U32, C.c_char_p, U32, C.c_char_p, PTR,
]
SEC.SecKeychainFindGenericPassword.argtypes = [
    PTR, U32, C.c_char_p, U32, C.c_char_p, C.POINTER(U32), C.POINTER(PTR), PTR,
]
SEC.SecKeychainItemFreeContent.argtypes = [PTR, PTR]


def check(status):
    if status:
        raise RuntimeError(f"无法访问 macOS 登录钥匙串（{status}），请检查钥匙串后重试。")


def save(purpose, value):
    reference = f"{purpose}-{uuid.uuid4().hex}"
    account, secret = reference.encode(), value.encode()
    check(SEC.SecKeychainAddGenericPassword(
        None, len(SERVICE), SERVICE, len(account), account, len(secret), secret, None
    ))
    return reference


def read(reference):
    if not reference:
        return ""
    account = reference.encode()
    size, buffer = U32(), PTR()
    check(SEC.SecKeychainFindGenericPassword(
        None, len(SERVICE), SERVICE, len(account), account,
        C.byref(size), C.byref(buffer), None,
    ))
    try:
        return C.string_at(buffer, size.value).decode()
    finally:
        SEC.SecKeychainItemFreeContent(None, buffer)
