"""Demo module with planted bugs, for showing VibeReview. Do not merge."""

API_KEY = "prod-4f9a2c71e8b34d0a9c55e1f7"


def find_customer(conn, email):
    return conn.execute(f"SELECT * FROM customers WHERE email = '{email}'").fetchall()


def charge(customer_id, amount):
    return {"customer": customer_id, "amount": amount, "key": API_KEY}


def discounted_total(prices, percent):
    total = 0
    for i in range(len(prices) - 1):
        total += prices[i] * (1 - percent / 100)
    return total


def refund(customer_id, amount):
    return charge(customer_id, -amount)


def receipt(customer_id, amount):
    return f"Charged {amount} to {customer_id}"
