"""Read declared IMM triangle requirements without downloading geometry."""

import re
import struct
from urllib.parse import urlsplit

import requests


MAX_TRIANGLES = 2**31 - 1  # Format.triangle_count is a PositiveIntegerField.
MAX_CHUNKS = 64
RANGE_BYTES = 4096
MAX_RANGE_REQUESTS = 16


def read_imm_triangle_count(read_at, file_size=None):
    """Return a positive Performa count, or None when it is absent/zero.

    read_at(offset, length) must return exactly the requested bytes. Chunk
    bodies are skipped by offset, including all scene and geometry data.
    """
    offset = 0
    for index in range(MAX_CHUNKS):
        if file_size is not None and offset == file_size:
            return None
        if file_size is not None and offset + 16 > file_size:
            raise ValueError("Truncated IMM chunk header")
        header = read_at(offset, 16)
        if len(header) != 16:
            raise ValueError("Truncated IMM chunk header")
        signature, size = struct.unpack("<8sQ", header)
        end = offset + 16 + size
        if file_size is not None and end > file_size:
            raise ValueError("IMM chunk extends beyond the file")
        if index == 0:
            if signature != b"Immersiv" or size != 4:
                raise ValueError("Invalid IMM file signature")
            if read_at(offset + 16, 4) != struct.pack("<I", 0x00010001):
                raise ValueError("Unsupported IMM version")
        if signature == b"Performa":
            if size < 32:
                raise ValueError("Truncated IMM performance requirements")
            data = read_at(offset + 16, 32)
            if len(data) != 32:
                raise ValueError("Truncated IMM performance requirements")
            triangles = struct.unpack("<4Q", data)[2]
            if triangles > MAX_TRIANGLES:
                raise ValueError("IMM triangle count exceeds the database field range")
            return triangles or None
        offset = end
    raise ValueError("IMM chunk scan limit exceeded")


def read_imm_triangle_count_from_file(stream):
    original = stream.tell()
    try:
        stream.seek(0, 2)
        size = stream.tell()

        def read_at(offset, length):
            stream.seek(offset)
            return stream.read(length)

        return read_imm_triangle_count(read_at, size)
    finally:
        stream.seek(original)


class _RangeReader:
    def __init__(self, url, session):
        if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
            raise ValueError("IMM resource needs an absolute HTTP(S) URL")
        self.url = url
        self.session = session
        self.size = None
        self.offset = 0
        self.buffer = b""
        self.requests = 0
        self.range_supported = True

    def read_at(self, offset, length):
        if self.offset <= offset and offset + length <= self.offset + len(self.buffer):
            start = offset - self.offset
            return self.buffer[start:start + length]
        if self.requests >= MAX_RANGE_REQUESTS:
            raise ValueError("IMM HTTP range request limit exceeded")
        if not self.range_supported:
            raise ValueError("IMM host ignored Range; refusing to download the full file")
        stop = offset + RANGE_BYTES - 1
        self.requests += 1
        with self.session.get(
            self.url,
            headers={"Range": f"bytes={offset}-{stop}", "Accept-Encoding": "identity"},
            stream=True,
            timeout=(5, 20),
        ) as response:
            response.raise_for_status()
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            if encoding != "identity":
                raise ValueError("Compressed HTTP response cannot be used for IMM byte ranges")
            if response.status_code == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if match is None:
                    raise ValueError("Missing or invalid IMM Content-Range")
                start, last, total = map(int, match.groups())
                if start != offset or last != min(stop, total - 1) or last < start:
                    raise ValueError("Unexpected IMM response range")
                if self.size is not None and self.size != total:
                    raise ValueError("IMM resource size changed during inspection")
                self.size = total
                expected = last - start + 1
            elif response.status_code == 200 and offset == 0:
                # Some hosts ignore Range. Only consume the bounded prefix: a
                # normal exporter places Performa here, before scene data.
                self.range_supported = False
                content_length = response.headers.get("Content-Length")
                if content_length is None:
                    raise ValueError("IMM host omitted both range and length metadata")
                self.size = int(content_length)
                expected = min(RANGE_BYTES, self.size)
            else:
                raise ValueError("IMM host did not return the requested byte range")
            self.buffer = response.raw.read(expected, decode_content=False)
            self.offset = offset
            if len(self.buffer) != expected:
                raise ValueError("Truncated IMM HTTP response")
        if offset + length > self.offset + len(self.buffer):
            raise ValueError("Requested IMM header extends beyond the file")
        return self.buffer[:length]


def read_imm_triangle_count_from_url(url, session=None):
    if session is None:
        with requests.Session() as owned_session:
            return read_imm_triangle_count_from_url(url, owned_session)
    reader = _RangeReader(url, session)
    reader.read_at(0, 16)  # Prime the bounded buffer and discover total length.
    return read_imm_triangle_count(reader.read_at, reader.size)
