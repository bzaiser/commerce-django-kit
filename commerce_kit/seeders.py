from decimal import Decimal

from .models import (
    CommerceSettings,
    Order,
    OrderItem,
    Product,
    ProductCategory,
    ProductionJob,
    TrackedUnit,
)
from .services import next_commerce_number, seed_default_stages


def seed_commerce_demo(count: int = 5):
    CommerceSettings.get_solo()
    stages = seed_default_stages()
    cat, _ = ProductCategory.objects.get_or_create(name="Standard-Serie", defaults={"color_state": 1, "icon": "bi-box-seam"})
    if Product.objects.exists():
        return 0
    created = 0
    for idx in range(1, max(2, count) + 1):
        p = Product.objects.create(
            category=cat,
            title=f"Produkt #{idx}",
            sku=f"SKU-{idx:03d}",
            price_gross=Decimal("29.90") + Decimal(idx * 5),
            cost_price=Decimal("12.00"),
            stock_quantity=10 + idx,
            min_stock=5,
            track_units=(idx <= 2),
        )
        created += 1
        if idx <= 2:
            TrackedUnit.objects.create(product=p, serial_code=f"MS2-{idx:03d}-001", status="in_stock", batch_code="BATCH-01")
            ProductionJob.objects.create(
                job_number=next_commerce_number("PROD", ProductionJob, "job_number"),
                product=p,
                stage=stages[min(idx - 1, len(stages) - 1)],
                quantity=5,
            )
    first_prod = Product.objects.first()
    if first_prod and not Order.objects.exists():
        o = Order.objects.create(order_number=next_commerce_number("ORD", Order, "order_number"), customer_name="Demo Kunde", customer_email="demo@example.org")
        OrderItem.objects.create(order=o, product=first_prod, product_title=first_prod.title, sku=first_prod.sku, quantity=2, unit_price=first_prod.price_gross)
        o.recalculate_total()
    return created


try:
    from seed_kit.registry import register_seeder
    register_seeder("commerce_kit", seed_commerce_demo, order=55)
except Exception:
    pass
