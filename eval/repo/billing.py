import gateway


def charge(user, amount, currency):
    return gateway.pay(user.id, amount, currency)
