import asyncio
import base64
import io
import os
import time
import traceback
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks

import store

TOKEN = os.getenv("DISCORD_TOKEN") or os.getenv("TOKEN")
MP_TOKEN = os.getenv("MP_ACCESS_TOKEN")
PAYER_EMAIL = os.getenv("PAYER_EMAIL", "cliente@example.com")
MP_URL = "https://api.mercadopago.com/v1/payments"
PIX_MINUTES = 35
BRT = timezone(timedelta(hours=-3))


async def db(fn, *args):
    return await asyncio.to_thread(fn, *args)


async def reply(i: discord.Interaction, text=None, **kw):
    """Resposta visível só para quem clicou."""
    if i.response.is_done():
        await i.followup.send(text, ephemeral=True, **kw)
    else:
        await i.response.send_message(text, ephemeral=True, **kw)


async def channel_from_config(key):
    cid = await db(store.get_config, key)
    return bot.get_channel(int(cid)) if cid else None


async def log(text):
    print(text, flush=True)
    ch = await channel_from_config("logs")
    if ch:
        await ch.send(text[:2000], allowed_mentions=discord.AllowedMentions.none())


def is_staff(member):
    role = store.get_config("equipe")
    return member.guild_permissions.administrator or any(str(r.id) == role for r in member.roles)


async def open_channel(guild, user, name):
    hidden = discord.PermissionOverwrite(view_channel=False)
    allowed = discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True,
                                          read_message_history=True)
    perms = {guild.default_role: hidden, user: allowed, guild.me: allowed}
    role_id = await db(store.get_config, "equipe")
    if role_id and (role := guild.get_role(int(role_id))):
        perms[role] = allowed
    category = await channel_from_config("categoria")
    return await guild.create_text_channel(name, category=category, overwrites=perms)


# ---------- Mercado Pago ----------

async def mp(method, url, **kw):
    headers = {"Authorization": f"Bearer {MP_TOKEN}", **kw.pop("headers", {})}
    async with bot.http_session.request(method, url, headers=headers, **kw) as r:
        data = await r.json(content_type=None)
        if r.status >= 300:
            raise RuntimeError(f"Mercado Pago {r.status}: {data}")
        return data


async def create_pix(order_id, total, expires_at):
    expires = datetime.fromtimestamp(expires_at, BRT).isoformat(timespec="milliseconds")
    return await mp("POST", MP_URL,
                    headers={"X-Idempotency-Key": f"pedido-{order_id}-{expires_at}"},
                    json={"transaction_amount": total / 100, "payment_method_id": "pix",
                          "description": f"Pedido #{order_id}", "external_reference": str(order_id),
                          "date_of_expiration": expires, "payer": {"email": PAYER_EMAIL}})


async def confirm(order, payment):
    """Só marca como pago se o Mercado Pago aprovou o valor certo para este pedido."""
    if (payment.get("status") != "approved"
            or str(payment.get("external_reference")) != str(order["id"])
            or round(float(payment.get("transaction_amount", 0)) * 100) != order["total"]):
        return False
    return await db(store.mark_paid, order["id"])


async def notify_paid(order):
    text = (f"✅ Pagamento do pedido **#{order['id']}** ({order['qty']}x {order['name']}) confirmado!\n"
            "Abra um ticket no **atendimento** para receber o produto.")
    atendimento = await channel_from_config("atendimento")
    if atendimento:
        text += f"\n➡️ {atendimento.mention}"
    ticket = bot.get_channel(order["channel_id"])
    try:
        user = bot.get_user(order["user_id"]) or await bot.fetch_user(order["user_id"])
        await user.send(text)
        if ticket:
            await ticket.send("✅ Pagamento confirmado! Te mandei uma mensagem no privado.")
    except discord.HTTPException:  # privado fechado
        if ticket:
            await ticket.send(f"<@{order['user_id']}> {text}")
    await log(f"💰 Pedido #{order['id']} pago: <@{order['user_id']}> | {order['qty']}x {order['name']} | "
              f"{store.brl(order['total'])}")


async def cancel_order(order_id):
    """Cancela também o Pix no Mercado Pago. False = não deu (ex.: já foi pago)."""
    order = await db(store.get_order, order_id)
    if order["status"] == "carrinho":
        await db(store.execute, "UPDATE orders SET status = 'cancelado' WHERE id = ? AND status = 'carrinho'", order_id)
        return True
    if order["status"] != "pendente":
        return order["status"] == "cancelado"
    try:
        await mp("PUT", f"{MP_URL}/{order['payment_id']}", json={"status": "cancelled"})
    except Exception:
        payment = await mp("GET", f"{MP_URL}/{order['payment_id']}")
        if payment.get("status") not in ("cancelled", "rejected"):
            return False
    await db(store.release, order_id, "cancelado")
    await refresh_panel()
    return True


# ---------- Loja e carrinho ----------

async def panel_content():
    products = await db(store.query, "SELECT * FROM products WHERE active = 1 ORDER BY id LIMIT 25")
    embed = discord.Embed(title="🛒 Loja", color=0x5865F2)
    for p in products:
        embed.add_field(name=p["name"][:100], inline=False,
                        value=f"{(p['description'] or '')[:100]}\n💵 {store.brl(p['price'])} | 📦 {p['stock']} em estoque")
    if not products:
        embed.description = "Nenhum produto cadastrado."
    return embed, ShopView(products)


async def refresh_panel():
    ch = await channel_from_config("painel_canal")
    msg_id = await db(store.get_config, "painel_msg")
    if ch and msg_id:
        embed, view = await panel_content()
        try:
            await ch.get_partial_message(int(msg_id)).edit(embed=embed, view=view)
        except discord.HTTPException:
            traceback.print_exc()


class ProductSelect(discord.ui.Select):
    def __init__(self, products):
        options = [discord.SelectOption(label=p["name"][:100], value=str(p["id"]),
                                        description=f"{store.brl(p['price'])} | estoque: {p['stock']}")
                   for p in products] or [discord.SelectOption(label="Sem produtos", value="0")]
        super().__init__(placeholder="Escolha um produto", options=options, custom_id="loja:produto")

    async def callback(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True)
        p = await db(store.one, "SELECT * FROM products WHERE id = ? AND active = 1", int(self.values[0]))
        if not p or p["stock"] < 1:
            return await reply(i, "Produto sem estoque no momento.")
        old = await db(store.one, "SELECT * FROM orders WHERE user_id = ? AND status IN ('carrinho','gerando','pendente')",
                       i.user.id)
        if old:
            if old["channel_id"] and i.guild.get_channel(old["channel_id"]):
                return await reply(i, f"Você já tem um pedido aberto: <#{old['channel_id']}>")
            if not await cancel_order(old["id"]):
                return await reply(i, "Você tem um pedido em processamento. Chame a equipe.")
        order_id = await db(store.new_order, i.user.id, p["id"])
        try:
            ch = await open_channel(i.guild, i.user, f"compra-{order_id}")
        except discord.HTTPException:
            await cancel_order(order_id)
            return await reply(i, "Não consegui abrir o ticket. O bot precisa da permissão Gerenciar Canais.")
        await db(store.execute, "UPDATE orders SET channel_id = ? WHERE id = ?", ch.id, order_id)
        terms = await db(store.get_config, "termos")
        if terms:
            await ch.send(f"📜 **Termos da loja** (ao pagar, você concorda):\n{terms}"[:2000])
        await ch.send(i.user.mention, embed=cart_embed(await db(store.get_order, order_id)), view=CartView())
        await reply(i, f"Ticket aberto: {ch.mention}")
        await refresh_panel()  # limpa a seleção do menu


class ShopView(discord.ui.View):
    def __init__(self, products=()):
        super().__init__(timeout=None)
        self.add_item(ProductSelect(products))


def cart_embed(o):
    embed = discord.Embed(title=f"Pedido #{o['id']}", color=0x57F287)
    embed.add_field(name="Produto", value=o["name"])
    embed.add_field(name="Quantidade", value=str(o["qty"]))
    embed.add_field(name="Total", value=store.brl(store.total_of(o)))
    if o["coupon"]:
        embed.set_footer(text=f"Cupom: {o['coupon']}")
    return embed


async def order_here(i):
    """Pedido deste ticket, se quem clicou for o dono ou da equipe."""
    o = await db(store.one, "SELECT id, user_id FROM orders WHERE channel_id = ? ORDER BY id DESC", i.channel_id)
    if not o or (i.user.id != o["user_id"] and not await db(is_staff, i.user)):
        await reply(i, "Este pedido não é seu.")
        return None
    return await db(store.get_order, o["id"])


class CouponModal(discord.ui.Modal, title="Cupom de desconto"):
    code = discord.ui.TextInput(label="Código", max_length=30)

    async def on_submit(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True)
        o = await order_here(i)
        if not o:
            return
        if not await db(store.apply_coupon, o["id"], str(self.code)):
            return await reply(i, "Cupom inválido, esgotado ou pedido já em pagamento.")
        await reply(i, "Cupom aplicado!", embed=cart_embed(await db(store.get_order, o["id"])))


class CartView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Pagar", style=discord.ButtonStyle.success, custom_id="carrinho:pagar")
    async def pay(self, i: discord.Interaction, _):
        await i.response.defer()
        o = await order_here(i)
        if not o:
            return
        expires = int(time.time()) + PIX_MINUTES * 60
        try:
            total = await db(store.reserve, o["id"], expires)
        except store.Falta as e:
            return await reply(i, str(e))
        try:
            payment = await create_pix(o["id"], total, expires)
            data = payment["point_of_interaction"]["transaction_data"]
            png = base64.b64decode(data["qr_code_base64"])
        except Exception as e:
            await db(store.release, o["id"], "carrinho")
            await log(f"⚠️ Erro ao gerar Pix do pedido #{o['id']}: {e}")
            return await reply(i, "Não consegui gerar o Pix. Tente novamente ou chame a equipe.")
        await db(store.execute, "UPDATE orders SET status = 'pendente', payment_id = ? WHERE id = ?",
                 str(payment["id"]), o["id"])
        await i.channel.send(
            f"**Total: {store.brl(total)}**\nEscaneie o QR Code ou use o Pix Copia e Cola abaixo. "
            f"Expira <t:{expires}:R>.", file=discord.File(io.BytesIO(png), "pix.png"))
        await i.channel.send(data["qr_code"])  # sozinho, para copiar fácil no celular
        await refresh_panel()

    @discord.ui.button(label="Adicionar", style=discord.ButtonStyle.primary, custom_id="carrinho:add")
    async def add(self, i: discord.Interaction, _):
        await i.response.defer()
        o = await order_here(i)
        if not o:
            return
        if not await db(store.add_unit, o["id"]):
            return await reply(i, "Não dá para adicionar: limite do estoque ou Pix já gerado.")
        await i.message.edit(embed=cart_embed(await db(store.get_order, o["id"])))

    @discord.ui.button(label="Cupom", style=discord.ButtonStyle.secondary, custom_id="carrinho:cupom")
    async def coupon(self, i: discord.Interaction, _):
        await i.response.send_modal(CouponModal())

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.danger, custom_id="carrinho:cancelar")
    async def cancel(self, i: discord.Interaction, _):
        await i.response.defer()
        o = await order_here(i)
        if not o:
            return
        if o["status"] == "pago" or o["status"] == "entregue":
            return await reply(i, "Esse pedido já foi pago. A equipe fecha o ticket.")
        if not await cancel_order(o["id"]):
            return await reply(i, "O pagamento está em processamento, não dá para cancelar agora.")
        await i.channel.delete()


# ---------- Atendimento ----------

class SupportView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Abrir ticket", emoji="🎫", custom_id="atendimento:abrir")
    async def open(self, i: discord.Interaction, _):
        await i.response.defer(ephemeral=True)
        name = f"atendimento-{i.user.id}"
        ch = discord.utils.get(i.guild.text_channels, name=name)
        if not ch:
            ch = await open_channel(i.guild, i.user, name)
            paid = await db(store.query, """SELECT o.id, o.qty, p.name FROM orders o JOIN products p
                                            ON p.id = o.product_id WHERE o.user_id = ? AND o.status = 'pago'""", i.user.id)
            lines = "\n".join(f"• Pedido #{o['id']}: {o['qty']}x {o['name']}" for o in paid)
            await ch.send(f"{i.user.mention} a equipe já vem.\n**Compras pagas a entregar:**\n{lines or 'nenhuma'}"[:2000],
                          view=CloseView())
        await reply(i, f"Seu ticket: {ch.mention}")


class CloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Fechar ticket", style=discord.ButtonStyle.danger, custom_id="atendimento:fechar")
    async def close(self, i: discord.Interaction, _):
        if not await db(is_staff, i.user):
            return await reply(i, "Só a equipe fecha o ticket.")
        await i.channel.delete()


# ---------- Bot ----------

class Loja(discord.Client):
    def __init__(self):
        # Só intents padrão: não precisa ativar nenhuma "privileged intent"
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await db(store.init)
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        for view in (ShopView(), CartView(), SupportView(), CloseView()):
            self.add_view(view)
        app = web.Application()
        app.router.add_get("/", lambda _: web.Response(text="online"))
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 10000))).start()
        await self.tree.sync()
        watch_payments.start()

    async def on_ready(self):
        print(f"Online como {self.user}", flush=True)


bot = Loja()
tree = bot.tree


@tasks.loop(seconds=15)
async def watch_payments():
    for row in await db(store.query, "SELECT id FROM orders WHERE status IN ('pendente','gerando')"):
        try:
            o = await db(store.get_order, row["id"])
            expired = time.time() > o["expires_at"] + 120
            if o["status"] == "gerando":  # o bot reiniciou no meio
                if expired:
                    await db(store.release, o["id"], "carrinho")
                continue
            payment = await mp("GET", f"{MP_URL}/{o['payment_id']}")
            if await confirm(o, payment):
                continue
            if expired and payment.get("status") == "pending":
                # cancela no Mercado Pago; só libera o estoque depois do cancelamento confirmado
                payment = await mp("PUT", f"{MP_URL}/{o['payment_id']}", json={"status": "cancelled"})
            if payment.get("status") in ("cancelled", "rejected"):
                await db(store.release, o["id"], "carrinho")
                await refresh_panel()
                if ch := bot.get_channel(o["channel_id"]):
                    await ch.send("⌛ O Pix expirou ou foi recusado. Se o pedido ainda estiver aberto, clique em **Pagar**.")
        except Exception as e:
            print(f"Erro no pedido {row['id']}: {e}", flush=True)
    # avisos de pagamento que ainda não saíram (inclusive se o bot caiu)
    for row in await db(store.query, "SELECT id FROM orders WHERE status = 'pago' AND notified = 0"):
        try:
            await notify_paid(await db(store.get_order, row["id"]))
            await db(store.execute, "UPDATE orders SET notified = 1 WHERE id = ?", row["id"])
            await refresh_panel()
        except Exception:
            traceback.print_exc()


@watch_payments.before_loop
async def before_watch():
    await bot.wait_until_ready()


# ---------- Comandos ----------

async def product_names(_, current: str):
    rows = await db(store.query, "SELECT id, name FROM products WHERE active = 1")
    return [app_commands.Choice(name=r["name"][:100], value=r["id"]) for r in rows
            if current.lower() in r["name"].lower()][:25]


def admin_group(name, description):
    group = app_commands.Group(name=name, description=description, guild_only=True,
                               default_permissions=discord.Permissions(administrator=True))
    tree.add_command(group)
    return group


produto = admin_group("produto", "Gerenciar produtos")
estoque = admin_group("estoque", "Gerenciar estoque")
cupom = admin_group("cupom", "Gerenciar cupons")
configurar = admin_group("configurar", "Configurar a loja")


def admin_command(name, description):
    def wrap(fn):
        fn = app_commands.default_permissions(administrator=True)(app_commands.guild_only()(fn))
        return tree.command(name=name, description=description)(fn)
    return wrap


@produto.command(name="adicionar", description="Cadastra um produto")
async def product_add(i: discord.Interaction, nome: app_commands.Range[str, 1, 90],
                      preco: app_commands.Range[float, 0.5, 10000.0], descricao: str = ""):
    await i.response.defer(ephemeral=True)
    count = await db(store.one, "SELECT COUNT(*) AS n FROM products WHERE active = 1")
    if count["n"] >= 25:
        return await reply(i, "O menu do Discord aceita no máximo 25 produtos.")
    await db(store.execute, "INSERT INTO products(name, description, price) VALUES(?, ?, ?)",
             nome, descricao, round(preco * 100))
    await refresh_panel()
    await reply(i, f"Produto **{nome}** cadastrado. Agora use /estoque adicionar.")


@produto.command(name="editar", description="Altera preço e descrição")
@app_commands.autocomplete(produto=product_names)
async def product_edit(i: discord.Interaction, produto: int,
                       preco: app_commands.Range[float, 0.5, 10000.0] = None, descricao: str = None):
    await i.response.defer(ephemeral=True)
    if preco is not None:
        await db(store.execute, "UPDATE products SET price = ? WHERE id = ?", round(preco * 100), produto)
    if descricao is not None:
        await db(store.execute, "UPDATE products SET description = ? WHERE id = ?", descricao, produto)
    await refresh_panel()
    await reply(i, "Produto atualizado.")


@produto.command(name="remover", description="Remove um produto")
@app_commands.autocomplete(produto=product_names)
async def product_remove(i: discord.Interaction, produto: int):
    await i.response.defer(ephemeral=True)
    await db(store.execute, "UPDATE products SET active = 0 WHERE id = ?", produto)
    await refresh_panel()
    await reply(i, "Produto removido.")


@estoque.command(name="adicionar", description="Adiciona unidades (avisa o restock)")
@app_commands.autocomplete(produto=product_names)
async def stock_add(i: discord.Interaction, produto: int, quantidade: app_commands.Range[int, 1, 100000]):
    await i.response.defer(ephemeral=True)
    if not await db(store.execute, "UPDATE products SET stock = stock + ? WHERE id = ? AND active = 1",
                    quantidade, produto):
        return await reply(i, "Produto não encontrado.")
    p = await db(store.one, "SELECT * FROM products WHERE id = ?", produto)
    await refresh_panel()
    if ch := await channel_from_config("restock"):
        await ch.send(f"📦 **Restock!** {p['name']}: +{quantidade} ({p['stock']} disponíveis) por {store.brl(p['price'])}")
    await reply(i, f"Estoque de {p['name']}: {p['stock']}")


@estoque.command(name="consultar", description="Consulta o estoque")
async def stock_list(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    rows = await db(store.query, "SELECT * FROM products WHERE active = 1 ORDER BY id")
    await reply(i, "\n".join(f"{p['name']}: {p['stock']}" for p in rows)[:2000] or "Sem produtos.")


@cupom.command(name="criar", description="Cria um cupom de desconto")
async def coupon_create(i: discord.Interaction, codigo: app_commands.Range[str, 2, 30],
                        porcentagem: app_commands.Range[int, 1, 90], usos: app_commands.Range[int, 1, 10000]):
    await i.response.defer(ephemeral=True)
    await db(store.execute, """INSERT INTO coupons(code, percent, uses_left) VALUES(?, ?, ?)
             ON CONFLICT(code) DO UPDATE SET percent = excluded.percent, uses_left = excluded.uses_left""",
             codigo.strip().upper(), porcentagem, usos)
    await reply(i, f"Cupom {codigo.upper()}: {porcentagem}% ({usos} usos).")


@configurar.command(name="canais", description="Canais e cargo usados pelo bot")
async def set_channels(i: discord.Interaction, logs: discord.TextChannel, atendimento: discord.TextChannel,
                       feedback: discord.TextChannel, restock: discord.TextChannel,
                       equipe: discord.Role, categoria: discord.CategoryChannel):
    await i.response.defer(ephemeral=True)
    for key, value in (("logs", logs), ("atendimento", atendimento), ("feedback", feedback),
                       ("restock", restock), ("equipe", equipe), ("categoria", categoria)):
        await db(store.set_config, key, value.id)
    await atendimento.send("Precisa receber sua compra ou de ajuda? Abra um ticket:", view=SupportView())
    await reply(i, "Configurado.")


@configurar.command(name="termos", description="Define os termos da loja")
async def set_terms(i: discord.Interaction, texto: app_commands.Range[str, 1, 1800]):
    await i.response.defer(ephemeral=True)
    await db(store.set_config, "termos", texto)
    await reply(i, "Termos salvos.")


@admin_command("painel", "Publica o painel da loja neste canal")
async def panel(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    embed, view = await panel_content()
    msg = await i.channel.send(embed=embed, view=view)
    await db(store.set_config, "painel_canal", i.channel_id)
    await db(store.set_config, "painel_msg", msg.id)
    await reply(i, "Painel publicado. Comandos: /produto, /estoque, /cupom, /vendas, /entregar.")


@admin_command("vendas", "Mostra as vendas")
async def sales(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    total = await db(store.one, """SELECT COUNT(*) AS n, COALESCE(SUM(total), 0) AS t FROM orders
                                   WHERE status IN ('pago','entregue')""")
    rows = await db(store.query, """SELECT * FROM orders WHERE status IN ('pago','entregue')
                                    ORDER BY paid_at DESC LIMIT 15""")
    lines = "\n".join(f"#{o['id']} <@{o['user_id']}> {store.brl(o['total'])} ({o['status']})" for o in rows)
    await reply(i, f"**{total['n']} vendas | {store.brl(total['t'])}**\n{lines}")


@admin_command("entregar", "Marca um pedido como entregue")
async def deliver(i: discord.Interaction, pedido: int):
    await i.response.defer(ephemeral=True)
    if not await db(store.execute, "UPDATE orders SET status = 'entregue' WHERE id = ? AND status = 'pago'", pedido):
        return await reply(i, "Pedido não encontrado ou não está pago.")
    o = await db(store.get_order, pedido)
    await reply(i, f"Pedido #{pedido} entregue.")
    await log(f"📬 Pedido #{pedido} entregue por {i.user.mention}")
    try:
        user = await bot.fetch_user(o["user_id"])
        await user.send(f"📬 Pedido #{pedido} entregue! Avalie com /avaliar no servidor.")
    except discord.HTTPException:
        pass
    if ch := bot.get_channel(o["channel_id"]):
        await ch.delete()


@tree.command(name="historico", description="Suas compras")
async def history(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    rows = await db(store.query, """SELECT o.*, p.name FROM orders o JOIN products p ON p.id = o.product_id
                    WHERE o.user_id = ? AND o.status IN ('pago','entregue') ORDER BY o.id DESC LIMIT 15""", i.user.id)
    await reply(i, "\n".join(f"#{o['id']} {o['qty']}x {o['name']} {store.brl(o['total'])} ({o['status']})"
                             for o in rows)[:2000] or "Nenhuma compra ainda.")


@tree.command(name="ranking", description="Quem mais comprou")
async def ranking(i: discord.Interaction):
    await i.response.defer()
    rows = await db(store.query, """SELECT user_id, SUM(total) AS t FROM orders WHERE status IN ('pago','entregue')
                                    GROUP BY user_id ORDER BY t DESC LIMIT 10""")
    text = "\n".join(f"{n}. <@{r['user_id']}>: {store.brl(r['t'])}" for n, r in enumerate(rows, 1))
    await i.followup.send(text or "Ainda não há compras.", allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="termos", description="Termos da loja")
async def terms(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    await reply(i, await db(store.get_config, "termos") or "A loja ainda não definiu os termos.")


async def own_paid_order(i, order_id):
    return await db(store.one, "SELECT * FROM orders WHERE id = ? AND user_id = ? AND status IN ('pago','entregue')",
                    order_id, i.user.id)


@tree.command(name="avaliar", description="Deixe seu feedback")
@app_commands.guild_only()
async def review(i: discord.Interaction, pedido: int, nota: app_commands.Range[int, 1, 5],
                 comentario: app_commands.Range[str, 1, 500]):
    await i.response.defer(ephemeral=True)
    ch = await channel_from_config("feedback")
    if not ch or not await own_paid_order(i, pedido):
        return await reply(i, "Pedido não encontrado ou canal de feedback não configurado.")
    if await db(store.get_config, f"avaliado:{pedido}"):
        return await reply(i, "Esse pedido já foi avaliado.")
    await ch.send(f"{'⭐' * nota} {i.user.mention}: {comentario}", allowed_mentions=discord.AllowedMentions.none())
    await db(store.set_config, f"avaliado:{pedido}", 1)
    await reply(i, "Obrigado pelo feedback!")


@tree.command(name="solicitar", description="Peça um produto para a loja")
async def request_product(i: discord.Interaction, produto: app_commands.Range[str, 2, 300]):
    await i.response.defer(ephemeral=True)
    await log(f"🙋 {i.user.mention} pediu o produto: {produto}")
    await reply(i, "Pedido enviado para a equipe.")


@tree.command(name="reembolso", description="Solicita reembolso de um pedido")
async def refund(i: discord.Interaction, pedido: int, motivo: app_commands.Range[str, 3, 500]):
    await i.response.defer(ephemeral=True)
    if not await own_paid_order(i, pedido):
        return await reply(i, "Pedido pago não encontrado.")
    await log(f"↩️ REEMBOLSO pedido #{pedido} de {i.user.mention}: {motivo}")
    await reply(i, "Solicitação registrada. A equipe vai analisar.")


if __name__ == "__main__":
    if not TOKEN or not MP_TOKEN:
        raise SystemExit("Faltam as variáveis DISCORD_TOKEN e/ou MP_ACCESS_TOKEN")
    bot.run(TOKEN)
