"""Serve private files after the page route has checked access."""

import re

from fastapi.responses import Response

from illo.db import one
from illo.tasks.pages import outside, render

HEADERS = {
    **render.HEADERS,
    "Content-Security-Policy": "default-src 'none'",
    "Cache-Control": "private, no-store",
    "Content-Disposition": "inline",
    "Accept-Ranges": "bytes",
}
RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.IGNORECASE)


def _number(value):
    # Every file is smaller than a ten-digit byte offset.
    return int(value) if len(value) <= 10 else 10**10


def _range(request):
    match = RANGE.fullmatch(",".join(request.headers.getlist("range")).strip())
    if not match or not any(match.groups()):
        return None
    first, last = ((value.lstrip("0") or "0") if value else "" for value in match.groups())
    if first and last and (len(first), first) > (len(last), last):
        return None
    return _number(first) if first else None, _number(last) if last else None


def _bounds(requested, size):
    start, end = requested
    if start is None:
        return max(0, size - end), size - 1
    return start, min(end, size - 1) if end is not None else size - 1


def _unsatisfiable(size):
    return Response(status_code=416, headers={**HEADERS, "Content-Range": f"bytes */{size}"})


def _partial(data, media_type, size, start, end):
    return Response(data, status_code=206, media_type=media_type,
                    headers={**HEADERS, "Content-Range": f"bytes {start}-{end}/{size}"})


def mirror_response(request, data, media_type):
    requested = _range(request)
    if requested is None:
        return Response(data, media_type=media_type, headers=HEADERS)
    start, end = _bounds(requested, len(data))
    if start > end:
        return _unsatisfiable(len(data))
    return _partial(data[start:end + 1], media_type, len(data), start, end)


def _item_index(request):
    raw = request.query_params.get("item")
    if raw is None or raw == "":
        return 0
    if not re.fullmatch(r"[0-9]{1,2}", raw):
        return None
    value = int(raw)
    return value if 0 <= value < 12 else None


async def file_response(conn, request, position, **owner):
    if not 0 <= position <= 2**31 - 1:
        return None
    item_index = _item_index(request)
    if item_index is None:
        return None
    part = int(request.query_params.get("part") == "poster")
    requested = _range(request)
    if requested is None:
        file = await outside.read(conn, position, part=part, item_index=item_index, **owner)
        if file:
            return Response(file["data"], media_type=file["media_type"], headers=HEADERS)
        return None
    info = await outside.file_info(conn, position, part=part, item_index=item_index, **owner)
    return await _stored_range(conn, requested, info, outside.FILE_SOURCE + ' WHERE f.id=%s', outside.FILE_DATA)


async def media_response(conn, request, media_id):
    source = ' FROM media_uploads WHERE id=%s'
    requested = _range(request)
    if requested is None:
        file = await one(conn, 'SELECT data,media_type' + source, (media_id,))
        if file:
            return Response(file["data"], media_type=file["media_type"], headers=HEADERS)
        return None
    info = await one(conn, 'SELECT id,media_type,octet_length(data) AS size' + source, (media_id,))
    return await _stored_range(conn, requested, info, source, 'data')


async def _stored_range(conn, requested, info, source, data_expression):
    if not info:
        return None
    size = info["size"]
    start, end = _bounds(requested, size)
    if start > end:
        return _unsatisfiable(size)
    file = await one(conn, f"SELECT substring({data_expression} FROM %s FOR %s) AS data" + source,
                     (start + 1, end - start + 1, info["id"]))
    if file:
        return _partial(file["data"], info["media_type"], size, start, end)
