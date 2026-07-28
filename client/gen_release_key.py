"""One-off generator for the release signing key (project plan, stage 8Д.2).

Run once, ever:
    uv run python gen_release_key.py

Writes an Ed25519 private key to %USERPROFILE%\\.kddesk\\release_key.pem
(override with KDDESK_RELEASE_KEY) and prints the matching public key in
the form ``client/app/update_keys.py`` expects.

Refuses to overwrite an existing key. Overwriting means every copy of
KDDesk already installed anywhere stops trusting anything you sign from
then on - there is no recovery for that short of visiting each machine, so
it is not something that should be possible to do by pressing Up-Enter in
a shell.
"""

import base64
import os
import stat
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from release_tools import release_key_path

_BANNER_WIDTH = 72


def _banner(lines: list[str]) -> str:
    border = "!" * _BANNER_WIDTH
    body = "\n".join(f"!! {line}".ljust(_BANNER_WIDTH - 2) + " !!" for line in lines)
    return f"\n{border}\n{body}\n{border}\n"


def _restrict_permissions(path: Path) -> None:
    """Owner-only access.

    chmod covers POSIX; on Windows it is close to a no-op, so also strip
    inheritance and re-grant only the current user via icacls. Best effort -
    a key that exists with loose ACLs is still better than an aborted run
    that leaves the developer without a key at all, so failures here warn
    rather than raise.
    """
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    if sys.platform != "win32":
        return
    user = os.environ.get("USERNAME")
    if not user:
        print("ПРЕДУПРЕЖДЕНИЕ: не удалось определить %USERNAME%, ACL не сужены.")
        return
    result = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"ПРЕДУПРЕЖДЕНИЕ: icacls не отработал ({result.returncode}), проверь права вручную.")


def main() -> int:
    path = release_key_path()
    if path.exists():
        print(
            f"ОШИБКА: ключ уже существует: {path}\n"
            "Перезапись означала бы потерю возможности обновлять все уже\n"
            "установленные копии KDDesk. Если ключ действительно нужно\n"
            "заменить - см. README, раздел про ротацию ключа: это делается\n"
            "через выпуск версии, доверяющей обоим ключам, а не удалением\n"
            "этого файла.",
            file=sys.stderr,
        )
        return 1

    path.parent.mkdir(parents=True, exist_ok=True)
    private_key = Ed25519PrivateKey.generate()
    path.write_bytes(private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    _restrict_permissions(path)

    public_raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    public_b64 = base64.b64encode(public_raw).decode("ascii")

    print(f"Приватный ключ записан: {path}")
    print()
    print("Публичный ключ (base64):")
    print(f"  {public_b64}")
    print()
    print("Вставь его в client/app/update_keys.py:")
    print()
    print("    TRUSTED_RELEASE_PUBLIC_KEYS: tuple[str, ...] = (")
    print(f'        "{public_b64}",')
    print("    )")
    print(
        _banner(
            [
                "СОХРАНИ РЕЗЕРВНУЮ КОПИЮ ПРИВАТНОГО КЛЮЧА ПРЯМО СЕЙЧАС",
                "",
                "Этот файл НИКОГДА не попадает ни в git, ни на VPS.",
                "",
                "Если он потеряется, все уже установленные копии KDDesk",
                "больше никогда не обновятся автоматически: они доверяют",
                "только этому ключу, а подписать новый манифест будет нечем.",
                "Каждую машину придётся обновлять руками.",
                "",
                "Скопируй его на носитель ОТДЕЛЬНО от рабочей машины.",
            ]
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
