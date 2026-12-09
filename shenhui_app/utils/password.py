"""口令哈希工具：新口令使用 Argon2id，兼容校验旧 Werkzeug 哈希。"""
from argon2 import PasswordHasher
from werkzeug.security import check_password_hash


_password_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
)


def hash_password(password):
    """使用 Argon2id 生成口令哈希。"""
    return _password_hasher.hash(password)


def verify_password(stored_hash, password):
    """校验口令并报告是否需要升级哈希。

    返回 ``(ok, needs_rehash)``。非法、空或占位哈希均按校验失败处理，
    不向调用方抛出解析异常。
    """
    if not isinstance(stored_hash, str) or not stored_hash:
        return False, False

    if stored_hash.startswith("$argon2"):
        try:
            _password_hasher.verify(stored_hash, password)
            return True, _password_hasher.check_needs_rehash(stored_hash)
        except Exception:
            return False, False

    try:
        if check_password_hash(stored_hash, password):
            return True, True
    except Exception:
        pass
    return False, False
