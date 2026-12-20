from demo.payments import charge, discounted_total


def checkout(customer, cart):
    total = discounted_total([item["price"] for item in cart], 10)
    return charge(customer["id"], total, "INR")
