"""A channel for a web browser: the same picture, with the sound as AAC.

Players on a TV like AC-3 sound, which most browsers can't play. Only the browser's own copy is converted.
"""
import asyncio

from fastapi.responses import Response

FFMPEG = [
    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts+discardcorrupt",
    "-analyzeduration", "1500000", "-f", "mpegts", "-i", "pipe:0",
    "-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "160k",
    "-muxdelay", "0", "-flush_packets", "1", "-f", "mpegts", "pipe:1",
]


class BrowserResponse(Response):
    """Runs another streaming response into FFmpeg, and sends what comes out.

    The other response still does its own cleanup, so the provider's connection is freed when the browser leaves.
    """

    def __init__(self, source: Response):
        super().__init__(media_type="video/mp2t", headers={"Cache-Control": "no-store"})
        del self.headers["content-length"]
        self._source = source

    async def __call__(self, scope, receive, send) -> None:
        process = sending = None

        async def feed(message):
            nonlocal process, sending
            if message["type"] == "http.response.start":
                process = await asyncio.create_subprocess_exec(
                    *FFMPEG, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                sending = asyncio.create_task(self._send(process.stdout, send))
            elif body := message.get("body"):
                if sending.done():
                    raise BrokenPipeError("the browser left, or FFmpeg stopped")
                process.stdin.write(body)
                await process.stdin.drain()
            elif not message.get("more_body"):
                process.stdin.close()       # the channel ended: let FFmpeg finish
                await sending

        try:
            await self._source(scope, receive, feed)
        except Exception as exc:
            # Starlette wraps a broken pipe in its own ClientDisconnect.
            if not isinstance(exc.__context__ or exc, OSError):
                raise
        finally:
            if sending:
                sending.cancel()
            if process:
                if process.returncode is None:
                    process.kill()
                await process.wait()
            if sending:
                await asyncio.gather(sending, return_exceptions=True)

    async def _send(self, output, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
        while data := await output.read(65536):
            await send({"type": "http.response.body", "body": data, "more_body": True})
        await send({"type": "http.response.body", "body": b""})
