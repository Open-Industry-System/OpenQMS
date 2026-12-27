"""Create private Docker Compose settings once, without replacing local secrets."""
import os
import secrets
from pathlib import Path

KEYS = ("POSTGRES_PASSWORD", "NEO4J_PASSWORD", "REDIS_PASSWORD", "SECRET_KEY")


def main() -> None:
    target = Path(".env")
    settings = "".join(f"OPENQMS_DEV_{key}={secrets.token_hex(32)}\n" for key in KEYS)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("Existing .env left unchanged. See docs/deployment.md for upgrades.") from None
    with os.fdopen(fd, "w", encoding="ascii") as file:
        file.write(settings)
    print("Created .env for local Compose. Keep it private and reuse it with these volumes.")


if __name__ == "__main__":
    main()
