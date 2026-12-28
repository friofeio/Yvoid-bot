import discord
from discord.ext import commands
from aiohttp import web
import os
import asyncio

TOKEN = os.getenv("DISCORD_TOKEN")

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    print(f"YVOID conectado como {bot.user}")

@bot.command()
async def ping(ctx):
    await ctx.send("YVOID está online!")

async def handle(request):
    return web.Response(text="YVOID está online!")

async def start_web():
    app = web.Application()
    app.router.add_get("/", handle)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

async def main():
    if not TOKEN:
        raise RuntimeError("A variável DISCORD_TOKEN não foi configurada.")

    await start_web()
    async with bot:
        await bot.start(TOKEN)

asyncio.run(main()) 
