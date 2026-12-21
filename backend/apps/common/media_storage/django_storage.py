from django.core.files import File
from django.core.files.storage import Storage

from .r2 import R2MediaStorage


class R2StorageFile(File):
    """Django File wrapper that retains object size for streamed reads."""

    def __init__(self, file, name, size):
        super().__init__(file, name=name)
        self._object_size = size

    @property
    def size(self):
        return self._object_size


class R2DjangoStorage(Storage):
    """Django Storage adapter available for a later STORAGES switch."""

    def __init__(self, *, backend=None, **settings):
        super().__init__(**settings)
        self.backend = backend or R2MediaStorage()

    def _open(self, name, mode="rb"):
        if mode not in {"r", "rb"}:
            raise ValueError("R2 storage supports read-only open modes.")
        reader = self.backend.open_file(name)
        return R2StorageFile(reader.stream, name=name, size=reader.size)

    def _save(self, name, content):
        fileobj = getattr(content, "file", content)
        return self.backend.upload_file(
            name,
            fileobj,
            content_type=getattr(content, "content_type", None),
        )

    def delete(self, name):
        self.backend.delete(name)

    def exists(self, name):
        return self.backend.exists(name)

    def size(self, name):
        return self.backend.get_metadata(name).size

    def url(self, name):
        return self.backend.public_url(name)
