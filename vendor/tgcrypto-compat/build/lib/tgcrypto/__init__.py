"""Совместимость ``tgcrypto`` на базе ``cryptg``.

``opentele`` (и некоторые клиенты Telethon) импортируют ``tgcrypto`` и
используют только ``ige256_encrypt`` / ``ige256_decrypt``. У ``tgcrypto``
нет готовых колёс под свежие версии Python, а ``cryptg`` даёт те же
операции. Этот пакет ставится как обычный ``tgcrypto``, поэтому pip не
пытается собирать C-исходники через gcc.
"""

from cryptg import decrypt_ige, encrypt_ige

__version__ = "1.0.5"

__all__ = ["ige256_encrypt", "ige256_decrypt"]


def ige256_encrypt(data, key, iv):
    return encrypt_ige(bytes(data), bytes(key), bytes(iv))


def ige256_decrypt(data, key, iv):
    return decrypt_ige(bytes(data), bytes(key), bytes(iv))
