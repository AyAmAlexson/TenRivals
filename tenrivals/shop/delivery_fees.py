"""Customer-facing Tbilisi delivery price.

Free from 30 GEL. Orders under 30 GEL are 10 GEL. Outside Tbilisi the courier
is quoted before payment, so this module does not price those orders.
"""

from decimal import Decimal

TBILISI_FREE_DELIVERY_FROM = Decimal('30.00')
TBILISI_SMALL_ORDER_DELIVERY = Decimal('10.00')


def tbilisi_delivery_fee(goods_gross: Decimal) -> Decimal:
    goods = Decimal(goods_gross or 0).quantize(Decimal('0.01'))
    if goods >= TBILISI_FREE_DELIVERY_FROM:
        return Decimal('0.00')
    return TBILISI_SMALL_ORDER_DELIVERY


def checkout_delivery(goods_gross: Decimal, city: str) -> tuple[Decimal, str, Decimal]:
    """Return (delivery fee charged now, note, amount the customer pays).

    Outside Tbilisi the fee stays 0 until staff quotes it. The payable total
    then is the goods total only.
    """
    goods = Decimal(goods_gross or 0).quantize(Decimal('0.01'))
    if city == 'TBILISI':
        fee = tbilisi_delivery_fee(goods)
        if fee == 0:
            note = (
                'Tbilisi delivery is free on orders from 30 GEL. '
                'Usually within 48 hours.'
            )
        else:
            note = (
                'Tbilisi delivery is 10 GEL on orders under 30 GEL. '
                'Usually within 48 hours.'
            )
        return fee, note, (goods + fee).quantize(Decimal('0.01'))
    return (
        Decimal('0.00'),
        'Delivery outside Tbilisi is quoted before you pay. '
        'In Tbilisi it is free from 30 GEL and 10 GEL below that.',
        goods,
    )
