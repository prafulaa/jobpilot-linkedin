"""Atomic replacement of small local text files."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def write_text_atomically(path: Path, content: str):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                            delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)
