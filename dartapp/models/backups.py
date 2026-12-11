"""SQLite backup helpers used before schema changes and by operators."""

import os
import sqlite3
import tempfile
import time


BACKUP_RETENTION = 14
BACKUP_PREFIX = "dartapp-"


def create_database_backup(source_path, backup_dir=None, retention=BACKUP_RETENTION):
    source_path = os.path.abspath(source_path)
    if not os.path.isfile(source_path):
        raise FileNotFoundError(f"Database file does not exist: {source_path}")

    backup_dir = (
        backup_dir
        or os.environ.get("DARTAPP_BACKUP_DIR")
        or os.path.realpath(source_path) + ".backups"
    )
    os.makedirs(backup_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    stamp += f"-{time.time_ns() % 1_000_000_000:09d}"
    destination = os.path.join(backup_dir, f"{BACKUP_PREFIX}{stamp}.sqlite3")
    temporary_fd, temporary_path = tempfile.mkstemp(
        prefix=".dartapp-backup-", suffix=".tmp", dir=backup_dir
    )
    os.close(temporary_fd)

    try:
        source = sqlite3.connect(source_path, timeout=30.0)
        backup = None
        try:
            backup = sqlite3.connect(temporary_path, timeout=30.0)
            source.backup(backup)
        finally:
            if backup is not None:
                backup.close()
            source.close()
        os.replace(temporary_path, destination)
    finally:
        if os.path.exists(temporary_path):
            os.remove(temporary_path)

    backups = []
    with os.scandir(backup_dir) as entries:
        for entry in entries:
            if entry.is_file() and entry.name.startswith(BACKUP_PREFIX) and entry.name.endswith(".sqlite3"):
                backups.append(entry.path)
    backups.sort(key=os.path.getmtime, reverse=True)
    for old_backup in backups[max(0, retention):]:
        os.remove(old_backup)

    return destination


if __name__ == "__main__":
    from .database import DB_PATH

    print(create_database_backup(DB_PATH))
