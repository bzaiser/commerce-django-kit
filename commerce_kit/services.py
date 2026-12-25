from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from .models import (
    CommerceSettings,
    Order,
    Product,
    ProductionJob,
    ProductionStage,
    Shipment,
    StockMovement,
)

DEFAULT_PRODUCTION_STAGES = [
    ("Warteschlange", "warteschlange", 1, 10, "queue", False),
    ("In Fertigung", "in-fertigung", 3, 20, "production", False),
    ("Qualitätsprüfung", "qualitaetspruefung", 5, 30, "qa", False),
    ("Verpackt / Versandbereit", "verpackt", 4, 40, "packing", True),
    ("Versendet", "versendet", 2, 50, "shipped", False),
    ("Geliefert / Archiv", "geliefert", 6, 60, "delivered", False),
]


def parse_decimal(raw, default=Decimal("0.00")) -> Decimal:
    try:
        s = str(raw or "").strip().replace(",", ".")
        return Decimal(s) if s else default
    except (InvalidOperation, ValueError):
        return default


def next_commerce_number(prefix: str, model_cls, field_name: str) -> str:
    year = timezone.localdate().year
    base = f"{prefix}-{year}-"
    idx = model_cls.objects.filter(**{f"{field_name}__startswith": base}).count() + 1
    cand = f"{base}{idx:04d}"
    while model_cls.objects.filter(**{field_name: cand}).exists():
        idx += 1
        cand = f"{base}{idx:04d}"
    return cand


def seed_default_stages() -> list[ProductionStage]:
    if ProductionStage.objects.exists():
        # Ensure shipping/delivery stages exist if DB only has legacy 4-stage seed
        existing_roles = set(ProductionStage.objects.values_list("stage_role", flat=True))
        if existing_roles <= {"custom"}:
            slug_role_map = {
                "warteschlange": "queue",
                "in-fertigung": "production",
                "qualitaetspruefung": "qa",
                "fertig": "packing",
                "verpackt": "packing",
                "versendet": "shipped",
                "geliefert": "delivered",
            }
            for st in ProductionStage.objects.all():
                role = slug_role_map.get(st.slug)
                if not role and st.is_done_stage:
                    role = "packing"
                if role:
                    st.stage_role = role
                    st.save(update_fields=["stage_role"])
            existing_roles = set(ProductionStage.objects.values_list("stage_role", flat=True))
        if "shipped" not in existing_roles:
            max_pos = ProductionStage.objects.order_by("-position").values_list("position", flat=True).first() or 40
            ProductionStage.objects.get_or_create(
                slug="versendet",
                defaults={"name": "Versendet", "color_state": 2, "position": max_pos + 10, "stage_role": "shipped", "is_done_stage": False},
            )
            ProductionStage.objects.get_or_create(
                slug="geliefert",
                defaults={"name": "Geliefert / Archiv", "color_state": 6, "position": max_pos + 20, "stage_role": "delivered", "is_done_stage": False},
            )
        return list(ProductionStage.objects.all())
    stages = []
    for name, slug, cs, pos, role, is_done in DEFAULT_PRODUCTION_STAGES:
        st, _ = ProductionStage.objects.get_or_create(
            slug=slug,
            defaults={
                "name": name,
                "color_state": cs,
                "position": pos,
                "stage_role": role,
                "is_done_stage": is_done,
            },
        )
        stages.append(st)
    return stages


def _notify_staff(topic: str, title: str, message: str, level: str = "info", link: str = "/commerce/"):
    try:
        from django.contrib.auth import get_user_model
        from notify_kit.services import send_notification
    except Exception:
        return
    User = get_user_model()
    for u in User.objects.filter(is_active=True, is_staff=True):
        try:
            send_notification(user=u, title=title[:140], message=message[:500], level=level, link=link, topic=topic)
        except Exception:
            pass


def record_stock_movement(
    product: Product,
    movement_type: str,
    quantity: int,
    note: str = "",
    reference: str = "",
    user=None,
) -> StockMovement:
    delta = int(quantity)
    if movement_type in ("out", "production_out", "reserve") and delta > 0:
        delta = -delta
    elif movement_type in ("in", "production_in") and delta < 0:
        delta = abs(delta)

    with transaction.atomic():
        mv = StockMovement.objects.create(
            product=product,
            movement_type=movement_type,
            quantity=delta,
            note=note[:220],
            reference=reference[:80],
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )
        product.stock_quantity = (product.stock_quantity or 0) + delta
        product.save(update_fields=["stock_quantity"])

    if product.is_low_stock and delta < 0:
        _notify_staff(
            topic="commerce.low_stock",
            title=f"Mindestbestand unterschritten: {product.title}",
            message=f"Aktueller Bestand: {product.stock_quantity} (Mindestbestand: {product.min_stock}).",
            level="warning",
            link="/commerce/inventory/",
        )
    return mv


def move_production_job(
    job: ProductionJob,
    target_stage: ProductionStage,
    user=None,
    carrier: str = "",
    tracking_number: str = "",
    ordered_ids: list[int] | None = None,
) -> ProductionJob:
    job.stage = target_stage
    role = target_stage.stage_role
    is_finished_production = target_stage.is_done_stage or role in ("packing", "shipped", "delivered")

    if is_finished_production and not job.completed_at:
        job.completed_at = timezone.now()
        if not job.stock_booked:
            record_stock_movement(
                product=job.product,
                movement_type="production_in",
                quantity=job.quantity,
                note=f"Fertigung abgeschlossen ({job.job_number})",
                reference=f"prod_job:{job.id}",
                user=user,
            )
            job.stock_booked = True

    if job.order_id and job.order:
        if role == "production" and job.order.status in ("new", "paid"):
            job.order.status = "in_production"
            job.order.save(update_fields=["status"])
        elif (role == "packing" or (target_stage.is_done_stage and role not in ("shipped", "delivered"))) and job.order.status in ("new", "paid", "in_production"):
            job.order.status = "ready_to_ship"
            job.order.save(update_fields=["status"])
        elif role == "shipped":
            shipment = job.order.shipments.order_by("-created_at").first()
            if shipment:
                if carrier:
                    shipment.carrier = carrier[:80]
                if tracking_number:
                    shipment.tracking_number = tracking_number[:120]
                shipment.status = "shipped"
                if not shipment.shipped_at:
                    shipment.shipped_at = timezone.now()
                shipment.save(update_fields=["carrier", "tracking_number", "status", "shipped_at"])
            else:
                Shipment.objects.create(
                    order=job.order,
                    carrier=(carrier or "DHL").strip()[:80],
                    tracking_number=(tracking_number or "").strip()[:120],
                    status="shipped",
                    shipped_at=timezone.now(),
                    notes=f"Versendet aus Kanban ({job.job_number})",
                )
            if job.order.status != "completed":
                job.order.status = "shipped"
                job.order.save(update_fields=["status"])
        elif role == "delivered":
            shipment = job.order.shipments.order_by("-created_at").first()
            if shipment and shipment.status != "delivered":
                shipment.status = "delivered"
                shipment.save(update_fields=["status"])
            job.order.status = "completed"
            job.order.save(update_fields=["status"])

    job.save(update_fields=["stage", "completed_at", "stock_booked"])

    if ordered_ids:
        for idx, jid in enumerate(ordered_ids, start=1):
            ProductionJob.objects.filter(pk=jid, stage=target_stage).update(position=idx * 10)
    return job


def book_order_to_finance(order: Order, user=None) -> bool:
    """Create a GoBD-compliant LedgerEntry in finance_kit (if installed) for a paid order."""
    if order.finance_booked or not apps.is_installed("finance_kit"):
        return False
    try:
        from finance_kit.models import LedgerEntry
        from finance_kit.services import next_doc_number
    except Exception:
        return False
    if order.total_gross <= Decimal("0.00"):
        return False
    _, created = LedgerEntry.objects.get_or_create(
        source_ref=f"commerce_order:{order.id}:income",
        defaults={
            "date": timezone.localdate(),
            "entry_type": "income",
            "sphere": "wirtschaftlich",
            "amount": order.total_gross,
            "description": f"Bestellung {order.order_number}: {order.customer_name}"[:220],
            "category_name": "Verkauf / Shop",
            "receipt_number": next_doc_number("BEL", LedgerEntry, "receipt_number"),
            "person_ref": order.customer_ref[:64],
            "person_name": order.customer_name[:140],
            "project_ref": f"commerce_order:{order.id}",
            "project_label": f"Auftrag {order.order_number}"[:140],
            "created_by": user if getattr(user, "is_authenticated", False) else None,
        },
    )
    order.finance_booked = True
    order.save(update_fields=["finance_booked"])
    return created


def send_order_confirmation(order: Order) -> bool:
    """Send HTML order confirmation email to customer (if email set) and notify staff via notify_kit."""
    cfg = CommerceSettings.get_solo()
    items = list(order.items.all())
    currency = cfg.currency_symbol or "€"

    _notify_staff(
        topic="commerce.new_order",
        title=f"Neue Bestellung {order.order_number}",
        message=f"{order.customer_name} · {order.total_gross} {currency} ({len(items)} Positionen)",
        level="info",
        link="/commerce/orders/",
    )

    recipient = (order.customer_email or "").strip()
    if not recipient:
        return False
    try:
        from django.conf import settings
        from django.core.mail import EmailMultiAlternatives
        from django.template.loader import render_to_string

        subject = f"Bestellbestätigung {order.order_number}"
        lines = [
            f"Vielen Dank für deine Bestellung {order.order_number}!",
            "",
            *[f"- {it.quantity}x {it.product_title} ({it.unit_price} {currency})" for it in items],
            "",
            f"Gesamtbetrag: {order.total_gross} {currency}",
        ]
        html_body = render_to_string(
            "commerce_kit/email/order_confirmation.html",
            {"order": order, "items": items, "currency": currency, "cfg": cfg},
        )
        msg = EmailMultiAlternatives(
            subject=subject,
            body="\n".join(lines),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
            to=[recipient],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=True)
        return True
    except Exception:
        return False


def get_domain_customers() -> list[dict]:
    if not apps.is_installed("domain_kit"):
        return []
    try:
        from domain_kit.models import Person
        items = []
        for p in Person.objects.prefetch_related("addresses").order_by("last_name", "first_name")[:200]:
            addr = p.addresses.first()
            addr_txt = f"{addr.street}\n{addr.postal_code} {addr.city}".strip() if addr else ""
            items.append({
                "ref": f"person:{p.id}",
                "name": p.full_name,
                "email": (addr.email if addr and addr.email else getattr(p, "email", "")) or "",
                "address": addr_txt,
            })
        return items
    except Exception:
        return []
