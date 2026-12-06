from fastapi import HTTPException, Request


async def read_event(request: Request, limit: int = 32 * 1024) -> bytes:
    try:
        declared = int(request.headers.get("content-length", "0"))
    except ValueError:
        raise HTTPException(400, "Некорректный размер события.") from None
    if declared < 0:
        raise HTTPException(400, "Некорректный размер события.")
    if declared > limit:
        raise HTTPException(413, "Событие слишком велико.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Событие слишком велико.")
        body.extend(chunk)
    return bytes(body)
