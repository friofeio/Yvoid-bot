"""Banco de dados e regras de estoque/pedidos (sem nada de Discord aqui)."""
import os
import sqlite3
import time

URL = os.getenv("DATABASE_URL")  # Postgres; sem isso usa um arquivo SQLite


def tx(fn):
    """Executa fn(run) dentro de uma transação. run(sql, *args) -> (linhas, qtd_afetada)."""
    if URL:
        import psycopg
        from psycopg.rows import dict_row
        con = psycopg.connect(URL, row_factory=dict_row)
    else:
        con = sqlite3.connect(os.getenv("SQLITE_PATH", "loja.db"), timeout=10)
        con.row_factory = sqlite3.Row

    def run(sql, *args):
        cur = con.execute(sql.replace("?", "%s") if URL else sql, args)
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        return rows, cur.rowcount

    try:
        with con:  # commit se der certo, rollback se der erro
            return fn(run)
    finally:
        con.close()


def query(sql, *args):
    return tx(lambda run: run(sql, *args)[0])


def one(sql, *args):
    rows = query(sql, *args)
    return rows[0] if rows else None


def execute(sql, *args):
    return tx(lambda run: run(sql, *args)[1])


def init():
    pk = "SERIAL PRIMARY KEY" if URL else "INTEGER PRIMARY KEY AUTOINCREMENT"
    for sql in (
        f"""CREATE TABLE IF NOT EXISTS products(id {pk}, name TEXT NOT NULL, description TEXT,
            price INTEGER NOT NULL, stock INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1)""",
        f"""CREATE TABLE IF NOT EXISTS orders(id {pk}, user_id BIGINT NOT NULL, channel_id BIGINT,
            product_id INTEGER NOT NULL, qty INTEGER NOT NULL DEFAULT 1, coupon TEXT, total INTEGER,
            status TEXT NOT NULL DEFAULT 'carrinho', payment_id TEXT, expires_at BIGINT, paid_at BIGINT,
            notified INTEGER NOT NULL DEFAULT 0)""",
        "CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, percent INTEGER NOT NULL, uses_left INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT)",
    ):
        execute(sql)


def set_config(key, value):
    execute("INSERT INTO config(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            key, str(value))


def get_config(key):
    row = one("SELECT value FROM config WHERE key = ?", key)
    return row["value"] if row else None


def brl(cents):
    return f"R$ {cents / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def new_order(user_id, product_id):
    return tx(lambda run: run("INSERT INTO orders(user_id, product_id) VALUES(?, ?) RETURNING id",
                              user_id, product_id)[0][0]["id"])


def get_order(order_id):
    return one("""SELECT o.*, p.name, p.price, p.stock FROM orders o
                  JOIN products p ON p.id = o.product_id WHERE o.id = ?""", order_id)


def add_unit(order_id):
    return execute("""UPDATE orders SET qty = qty + 1 WHERE id = ? AND status = 'carrinho'
                      AND qty < (SELECT stock FROM products WHERE products.id = orders.product_id)""", order_id) == 1


def apply_coupon(order_id, code):
    code = code.strip().upper()
    if not one("SELECT 1 AS ok FROM coupons WHERE code = ? AND uses_left > 0", code):
        return False
    return execute("UPDATE orders SET coupon = ? WHERE id = ? AND status = 'carrinho'", code, order_id) == 1


def total_of(order):
    total = order["price"] * order["qty"]
    if order["coupon"]:
        c = one("SELECT percent FROM coupons WHERE code = ?", order["coupon"])
        if c:
            total = total * (100 - c["percent"]) // 100
    return max(total, 1)


class Falta(Exception):
    pass


def reserve(order_id, expires_at):
    """Trava o pedido, baixa o estoque e usa o cupom. Retorna o total em centavos."""
    order = get_order(order_id)
    total = total_of(order)

    def work(run):
        # o qty no WHERE impede cobrar um valor antigo se clicarem em Adicionar ao mesmo tempo
        if run("""UPDATE orders SET status = 'gerando', total = ?, expires_at = ?
                  WHERE id = ? AND status = 'carrinho' AND qty = ?""",
               total, expires_at, order_id, order["qty"])[1] != 1:
            raise Falta("Este pedido mudou ou já está em pagamento. Tente de novo.")
        if run("UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ? AND active = 1",
               order["qty"], order["product_id"], order["qty"])[1] != 1:
            raise Falta("Estoque insuficiente.")
        if order["coupon"] and run("UPDATE coupons SET uses_left = uses_left - 1 WHERE code = ? AND uses_left > 0",
                                   order["coupon"])[1] != 1:
            raise Falta("Esse cupom acabou.")

    tx(work)
    return total


def release(order_id, new_status):
    """Desfaz a reserva (devolve estoque e cupom). new_status: 'carrinho' ou 'cancelado'."""
    def work(run):
        rows = run("SELECT * FROM orders WHERE id = ?", order_id)[0]
        if not rows or rows[0]["status"] not in ("gerando", "pendente"):
            return False
        o = rows[0]
        if run("UPDATE orders SET status = ?, payment_id = NULL WHERE id = ? AND status = ?",
               new_status, order_id, o["status"])[1] != 1:
            return False
        run("UPDATE products SET stock = stock + ? WHERE id = ?", o["qty"], o["product_id"])
        if o["coupon"]:
            run("UPDATE coupons SET uses_left = uses_left + 1 WHERE code = ?", o["coupon"])
        return True

    return tx(work)


def mark_paid(order_id):
    return execute("UPDATE orders SET status = 'pago', paid_at = ? WHERE id = ? AND status = 'pendente'",
                   int(time.time()), order_id) == 1
