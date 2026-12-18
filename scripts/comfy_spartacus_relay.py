import asyncio

REMOTE_HOST = "192.168.0.30"
REMOTE_PORT = 8288
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 18888


async def forward(reader, writer):
    try:
        while True:
            data = await reader.read(1024 * 1024)
            if not data:
                writer.write_eof()
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


async def handle(local_reader, local_writer):
    try:
        remote_reader, remote_writer = await asyncio.open_connection(REMOTE_HOST, REMOTE_PORT)
    except OSError:
        local_writer.close()
        return
    await asyncio.gather(
        forward(local_reader, remote_writer),
        forward(remote_reader, local_writer),
    )


async def main():
    server = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)
    async with server:
        await server.serve_forever()


asyncio.run(main())
