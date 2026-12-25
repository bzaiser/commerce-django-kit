from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from .models import (
    CommerceSettings,
    Order,
    Product,
    ProductionBundle,
    ProductionJob,
    ProductionStage,
    Shipment,
    StockMovement,
    TrackedUnit,
)
from .signals import fulfillment_units_created

DEFAULT_PRODUCTION_STAGES = [
    ("Beim Lieferanten bestellt", "beim-lieferanten-bestellt", 7, 5, "supplier_ordered", False),
    ("Bestellt", "warteschlange", 1, 10, "queue", False),
    ("Produziert", "in-fertigung", 3, 20, "production", False),
    ("NFC Codiert", "nfc-codiert", 5, 25, "nfc_coded", False),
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
        if "supplier_ordered" not in existing_roles:
            ProductionStage.objects.get_or_create(
                slug="beim-lieferanten-bestellt",
                defaults={"name": "Beim Lieferanten bestellt", "color_state": 7, "position": 5, "stage_role": "supplier_ordered", "is_done_stage": False},
            )
        if "nfc_coded" not in existing_roles:
            ProductionStage.objects.get_or_create(
                slug="nfc-codiert",
                defaults={"name": "NFC Codiert", "color_state": 5, "position": 25, "stage_role": "nfc_coded", "is_done_stage": False},
            )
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


def product_needs_coding(product: Product) -> bool:
    if getattr(product, "requires_coding", False):
        return True
    try:
        mp = getattr(product, "mood_profile", None)
        if mp and getattr(mp, "requires_nfc", False):
            return True
    except Exception:
        pass
    return False


def next_stage_for_job(job: ProductionJob, stages: list[ProductionStage]) -> ProductionStage | None:
    """Return the logical next stage for a job, skipping NFC coding for non-coded products."""
    try:
        idx = next(i for i, st in enumerate(stages) if st.id == job.stage_id)
    except StopIteration:
        return None
    needs_coding = product_needs_coding(job.product)
    current_role = job.stage.stage_role if job.stage_id else ""

    # Supplier goods arriving go directly to packing (or nfc_coded/production if coded)
    if current_role == "supplier_ordered":
        target_role = "production" if needs_coding else "packing"
        for st in stages[idx + 1:]:
            if st.stage_role == target_role:
                return st

    for cand in stages[idx + 1:]:
        if cand.stage_role == "nfc_coded" and not needs_coding:
            continue
        if cand.stage_role == "supplier_ordered":
            continue
        return cand
    return None


def move_production_job(
    job: ProductionJob,
    target_stage: ProductionStage,
    user=None,
    carrier: str = "",
    tracking_number: str = "",
    ordered_ids: list[int] | None = None,
) -> ProductionJob:
    prev_role = job.stage.stage_role if job.stage_id else ""
    job.stage = target_stage
    role = target_stage.stage_role
    is_finished_production = target_stage.is_done_stage or role in ("packing", "shipped", "delivered")

    # Supplier arrival books incoming stock once for supplier products
    if prev_role == "supplier_ordered" and role != "supplier_ordered" and job.product.sourcing_type == "supplier":
        sup_ref = f"supplier_in:{job.id}"
        if not job.stock_booked and not StockMovement.objects.filter(reference=sup_ref).exists():
            record_stock_movement(
                product=job.product,
                movement_type="in",
                quantity=job.quantity,
                note=f"Lieferantenware eingetroffen ({job.job_number})",
                reference=sup_ref,
                user=user,
            )
            job.stock_booked = True

    if is_finished_production and not job.completed_at:
        job.completed_at = timezone.now()
        if not job.stock_booked and job.product.sourcing_type != "supplier":
            record_stock_movement(
                product=job.product,
                movement_type="production_in",
                quantity=job.quantity,
                note=f"Fertigung abgeschlossen ({job.job_number})",
                reference=f"prod_job:{job.id}",
                user=user,
            )
            job.stock_booked = True

    # Sync linked TrackedUnits status
    unit_status_map = {
        "supplier_ordered": "planned",
        "queue": "planned",
        "production": "in_production",
        "nfc_coded": "in_production",
        "qa": "in_production",
        "packing": "reserved" if job.order_id else "in_stock",
        "shipped": "shipped",
        "delivered": "sold",
    }
    target_unit_status = unit_status_map.get(role)
    if target_unit_status:
        job.tracked_units.update(status=target_unit_status)

    if job.order_id and job.order:
        if role in ("production", "nfc_coded", "qa") and job.order.status in ("new", "paid"):
            job.order.status = "in_production"
            job.order.save(update_fields=["status"])
        elif (role == "packing" or (target_stage.is_done_stage and role not in ("shipped", "delivered"))) and job.order.status in ("new", "paid", "in_production"):
            job.order.status = "ready_to_ship"
            job.order.save(update_fields=["status"])
        elif role == "shipped":
            shipment = job.order.shipments.order_by("-created_at").first()
            newly_shipped = False
            if shipment:
                if carrier:
                    shipment.carrier = carrier[:80]
                if tracking_number:
                    shipment.tracking_number = tracking_number[:120]
                if shipment.status != "shipped":
                    newly_shipped = True
                shipment.status = "shipped"
                if not shipment.shipped_at:
                    shipment.shipped_at = timezone.now()
                shipment.save(update_fields=["carrier", "tracking_number", "status", "shipped_at"])
            else:
                shipment = Shipment.objects.create(
                    order=job.order,
                    carrier=(carrier or "DHL").strip()[:80],
                    tracking_number=(tracking_number or "").strip()[:120],
                    status="shipped",
                    shipped_at=timezone.now(),
                    notes=f"Versendet aus Kanban ({job.job_number})",
                )
                newly_shipped = True
            if job.order.status != "completed":
                job.order.status = "shipped"
                job.order.save(update_fields=["status"])
            if newly_shipped:
                send_shipping_notification(job.order, shipment)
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


def move_production_bundle(
    bundle: ProductionBundle,
    target_stage: ProductionStage,
    user=None,
    carrier: str = "",
    tracking_number: str = "",
) -> ProductionBundle:
    """Move all jobs belonging to a ProductionBundle to the target stage."""
    for job in bundle.jobs.select_related("product", "order", "stage").all():
        move_production_job(
            job,
            target_stage,
            user=user,
            carrier=carrier,
            tracking_number=tracking_number,
        )
    return bundle


def fulfill_order(order: Order, user=None) -> dict:
    """End-to-end fulfillment: book stock deduction, spawn ProductionJobs, TrackedUnits & ProductionBundles."""
    stages = seed_default_stages()
    by_role = {st.stage_role: st for st in stages}
    first_stage = by_role.get("queue") or stages[0]
    supplier_stage = by_role.get("supplier_ordered") or first_stage
    production_stage = by_role.get("production") or first_stage
    packing_stage = by_role.get("packing") or first_stage

    jobs_by_product: dict[int, ProductionJob] = {}
    created_jobs: list[ProductionJob] = []
    created_units: list[TrackedUnit] = []
    created_bundles: list[ProductionBundle] = []

    order_items = list(order.items.select_related("product").prefetch_related("product__required_bundle_products"))

    for item in order_items:
        prod = item.product
        if not prod:
            continue

        # 1. Book stock deduction once per order + product
        stock_ref = f"order:{order.order_number}"
        prev_stock = prod.stock_quantity
        if not StockMovement.objects.filter(product=prod, reference=stock_ref, movement_type="out").exists():
            record_stock_movement(
                product=prod,
                movement_type="out",
                quantity=-item.quantity,
                note=f"Bestellung {order.order_number} ({order.customer_name})",
                reference=stock_ref,
                user=user,
            )

        # 2. Pick intelligent initial Kanban stage
        existing = ProductionJob.objects.filter(order=order, product_id=prod.id).first()
        if existing:
            jobs_by_product[prod.id] = existing
            job = existing
        else:
            needs_coding = product_needs_coding(prod)
            if prod.sourcing_type == "supplier" and prev_stock < item.quantity:
                init_stage = supplier_stage
            elif prod.sourcing_type == "in_house" and (prod.is_made_to_order or prev_stock < item.quantity):
                init_stage = first_stage
            elif needs_coding:
                init_stage = production_stage
            else:
                init_stage = packing_stage

            job = ProductionJob.objects.create(
                job_number=next_commerce_number("PROD", ProductionJob, "job_number"),
                product=prod,
                stage=init_stage,
                order=order,
                quantity=item.quantity,
                priority="normal",
                notes=f"Aus Auftrag {order.order_number}",
            )
            jobs_by_product[prod.id] = job
            created_jobs.append(job)

        # 3. Spawn individual TrackedUnits when unit tracking or coding is active
        if prod.track_units or product_needs_coding(prod):
            existing_unit_count = TrackedUnit.objects.filter(production_job=job).count()
            missing = max(0, item.quantity - existing_unit_count)
            unit_init_status = "reserved" if job.stage.stage_role == "packing" else (
                "in_production" if job.stage.stage_role in ("production", "nfc_coded") else "planned"
            )
            for _ in range(missing):
                u = TrackedUnit.objects.create(
                    product=prod,
                    serial_code=next_commerce_number("UNIT", TrackedUnit, "serial_code"),
                    status=unit_init_status,
                    order_ref=order.order_number,
                    assigned_email=(order.customer_email or "").strip(),
                    production_job=job,
                    notes=f"Auftrag {order.order_number}",
                )
                created_units.append(u)

    # 4. Group set products + required companion products into ProductionBundles
    for item in order_items:
        prod = item.product
        if not prod or not prod.is_set_product:
            continue
        main_job = jobs_by_product.get(prod.id)
        if not main_job:
            continue
        bundle, created = ProductionBundle.objects.get_or_create(
            order=order,
            set_product=prod,
            defaults={"label": f"{prod.title} – Set ({order.order_number})"},
        )
        bundle_jobs = [main_job]
        for req in prod.required_bundle_products.all():
            if req.id in jobs_by_product:
                bundle_jobs.append(jobs_by_product[req.id])
        bundle.jobs.add(*bundle_jobs)
        if created:
            created_bundles.append(bundle)

    if created_jobs and order.status in ("new", "paid"):
        if all(j.stage.stage_role == "packing" for j in created_jobs):
            order.status = "ready_to_ship"
        else:
            order.status = "in_production"
        order.save(update_fields=["status"])

    if created_units or created_jobs or created_bundles:
        fulfillment_units_created.send(
            sender=Order,
            order=order,
            units=created_units,
            jobs=created_jobs,
            bundles=created_bundles,
        )

    return {
        "created_jobs": len(created_jobs),
        "created_units": len(created_units),
        "created_bundles": len(created_bundles),
    }


def create_production_jobs_for_order(order: Order) -> tuple[int, int]:
    res = fulfill_order(order)
    return res["created_jobs"], res["created_bundles"]


def send_shipping_notification(order: Order, shipment: Shipment) -> bool:
    recipient = (order.customer_email or "").strip()
    if not recipient:
        return False
    try:
        from django.conf import settings
        from django.core.mail import send_mail

        cfg = CommerceSettings.get_solo()
        subject = f"Deine Bestellung {order.order_number} wurde versendet!"
        tracking_line = f"Sendungsnummer ({shipment.carrier}): {shipment.tracking_number}" if shipment.tracking_number else f"Versanddienstleister: {shipment.carrier}"
        body = (
            f"Hallo {order.customer_name},\n\n"
            f"gute Nachrichten! Deine Bestellung {order.order_number} ist auf dem Weg zu dir.\n"
            f"{tracking_line}\n\n"
            f"Viele Grüße,\n{cfg.sender_name or cfg.shop_title}"
        )
        send_mail(
            subject=subject,
            message=body,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
            recipient_list=[recipient],
            fail_silently=True,
        )
        return True
    except Exception:
        return False


def book_order_to_finance(order: Order, user=None) -> bool:
    """Create a GoBD-compliant LedgerEntry in finance_kit (if installed) for a paid order."""
    if order.finance_booked or not apps.is_installed("finance_kit"):
        return False
    try:
        from finance_kit.models import FinanceSettings, LedgerEntry
        from finance_kit.services import next_doc_number
    except Exception:
        return False
    if order.total_gross <= Decimal("0.00"):
        return False
    cfg = CommerceSettings.get_solo()
    fcfg = FinanceSettings.get_solo()
    tax_rate = Decimal("0.00") if fcfg.small_business_rule else (cfg.default_vat_rate or Decimal("19.00"))
    _, created = LedgerEntry.objects.get_or_create(
        source_ref=f"commerce_order:{order.id}:income",
        defaults={
            "date": timezone.localdate(),
            "entry_type": "income",
            "sphere": "wirtschaftlich",
            "amount": order.total_gross,
            "tax_rate": tax_rate,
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


def mark_order_paid(order: Order, user=None, is_paid: bool = True, payment_reference: str = "", auto_book: bool = True) -> Order:
    """Mark order paid or unpaid; optionally auto-book income into finance_kit."""
    order.is_paid = bool(is_paid)
    if order.is_paid:
        if not order.paid_at:
            order.paid_at = timezone.now()
        if payment_reference:
            order.payment_reference = payment_reference[:120]
        if order.status == "new":
            order.status = "paid"
    else:
        order.paid_at = None
        if order.status == "paid":
            order.status = "new"
    order.save(update_fields=["is_paid", "paid_at", "payment_reference", "status"])
    if order.is_paid and auto_book and apps.is_installed("finance_kit") and not order.finance_booked:
        book_order_to_finance(order, user=user)
    return order


def send_dunning_email(order: Order, level: int | None = None, fee: Decimal = Decimal("0.00")) -> bool:
    """Increase dunning level, store fee & timestamp, and email dunning reminder to customer."""
    next_lvl = max(1, min(3, int(level) if level is not None else (order.dunning_level + 1)))
    order.dunning_level = next_lvl
    order.last_dunning_at = timezone.now()
    if fee and fee > Decimal("0.00"):
        order.dunning_fee = max(order.dunning_fee or Decimal("0.00"), fee)
    order.save(update_fields=["dunning_level", "last_dunning_at", "dunning_fee"])

    recipient = (order.customer_email or "").strip()
    if not recipient:
        return False
    try:
        from django.conf import settings
        from django.core.mail import send_mail

        cfg = CommerceSettings.get_solo()
        cur = cfg.currency_symbol or "€"
        title = order.dunning_label
        subject = f"{title} zu Rechnung RE-{order.order_number}"
        fee_line = f"inkl. Mahngebühr: {order.dunning_fee:.2f} {cur}\n" if order.dunning_fee > 0 else ""
        body = (
            f"Guten Tag {order.customer_name},\n\n"
            f"zu Ihrer Bestellung {order.order_number} (Rechnung RE-{order.order_number}) konnten wir bisher leider keinen Zahlungseingang feststellen.\n"
            f"Offener Betrag: {order.total_with_dunning:.2f} {cur}\n"
            f"{fee_line}"
            f"Bitte überweisen Sie den offenen Betrag innerhalb von 7 Tagen.\n\n"
            f"Sollte sich Ihre Zahlung mit diesem Schreiben gekreuzt haben, betrachten Sie diese Nachricht bitte als gegenstandslos.\n\n"
            f"Mit freundlichen Grüßen\n{cfg.sender_name or cfg.shop_title}"
        )
        send_mail(
            subject=subject,
            message=body,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
            recipient_list=[recipient],
            fail_silently=True,
        )
        return True
    except Exception:
        return False


def cancel_order_with_credit_note(order: Order, user=None, restock: bool = True) -> Order:
    """Cancel an order, assign credit note number (GS-...), optionally restock & GoBD-cancel in finance_kit."""
    if not order.credit_note_number:
        order.credit_note_number = f"GS-{order.order_number}"[:40]
    order.status = "cancelled"
    order.save(update_fields=["status", "credit_note_number"])

    if restock:
        for item in order.items.select_related("product").all():
            if not item.product_id:
                continue
            ref = f"credit_note:{order.order_number}"
            if not StockMovement.objects.filter(product=item.product, reference=ref, movement_type="in").exists():
                record_stock_movement(
                    product=item.product,
                    movement_type="in",
                    quantity=item.quantity,
                    note=f"Retoure / Gutschrift {order.credit_note_number}",
                    reference=ref,
                    user=user,
                )

    if order.finance_booked and apps.is_installed("finance_kit"):
        try:
            from finance_kit.models import LedgerEntry
            from finance_kit.services import cancel_ledger_entry

            entry = LedgerEntry.objects.filter(source_ref=f"commerce_order:{order.id}:income", is_cancelled=False).first()
            if entry:
                cancel_ledger_entry(entry, user=user)
        except Exception:
            pass
    return order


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
