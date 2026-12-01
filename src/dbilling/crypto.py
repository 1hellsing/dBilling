"""Шифрування секретів у БД (паролі роутерів).

Ключ виводиться з DBL_SECRET_KEY. Якщо змінити DBL_SECRET_KEY, збережені паролі
перестануть розшифровуватись — їх треба буде ввести заново.
"""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


class SecretDecryptError(Exception):
    pass


class SecretBox:
    def __init__(self, secret_key: str) -> None:
        digest = hashlib.sha256(b"dbilling/router-secrets/v1:" + secret_key.encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except (InvalidToken, ValueError) as exc:
            raise SecretDecryptError(
                "секрет не розшифровується (змінився DBL_SECRET_KEY?) — введіть пароль заново"
            ) from exc
