import json
import os
import tempfile
from pathlib import Path


def save(path, records):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="overrides-", suffix=".tmp", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write((json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
