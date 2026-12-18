import billing
from db import query


def checkout(user, cart):
    total = sum(item.price for item in cart)
    return billing.charge(user, total, "INR")


def find_user(email):
    return query("SELECT * FROM users WHERE email = %s", (email,))
