from aiohttp import web
import asyncio

async def handle(request):
    return web.Response(text="YVOID está online!")

async def start_server():
    app = web.Application()
    app.router.add_get("/", handle)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(__import__("os").environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
