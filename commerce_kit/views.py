from decimal import Decimal
import json

from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import (
    CommerceSettings,
    Order,
    OrderItem,
    Product,
    ProductCategory,
    ProductionJob,
    ProductionStage,
    Shipment,
    StockMovement,
    TrackedUnit,
)
from .services import (
    book_order_to_finance,
    get_domain_customers,
    move_production_job,
    next_commerce_number,
    parse_decimal,
    record_stock_movement,
    seed_default_stages,
)


def _base_ctx(active_tab: str) -> dict:
    return {
        "cfg": CommerceSettings.get_solo(),
        "active_tab": active_tab,
        "has_finance_kit": apps.is_installed("finance_kit"),
    }


@login_required
def dashboard_view(request):
    seed_default_stages()
    products = Product.objects.filter(is_active=True)
    low_stock_products = [p for p in products if p.is_low_stock]
    open_orders = Order.objects.exclude(status__in=("completed", "cancelled"))
    active_jobs = ProductionJob.objects.filter(completed_at__isnull=True).select_related("product", "stage")
    ready_ship = Order.objects.filter(status="ready_to_ship").count()
    units_in_stock = TrackedUnit.objects.filter(status="in_stock").count()

    ctx = _base_ctx("dashboard")
    ctx.update({
        "product_count": products.count(),
        "low_stock_count": len(low_stock_products),
        "low_stock_products": low_stock_products[:8],
        "open_orders_count": open_orders.count(),
        "active_jobs_count": active_jobs.count(),
        "ready_ship_count": ready_ship,
        "units_in_stock": units_in_stock,
        "recent_orders": Order.objects.all()[:6],
        "recent_jobs": active_jobs[:6],
    })
    return render(request, "commerce_kit/dashboard.html", ctx)


@login_required
def products_view(request):
    if request.method == "POST":
        action = request.POST.get("action") or "save"
        if action == "create_category":
            cname = (request.POST.get("name") or "").strip()[:100]
            if cname:
                ProductCategory.objects.get_or_create(name=cname)
                messages.success(request, f"Kategorie „{cname}“ angelegt.")
            return redirect("commerce_kit:products")
        if action == "delete":
            Product.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Produkt gelöscht.")
            return redirect("commerce_kit:products")

        pk = (request.POST.get("pk") or "").strip()
        prod = get_object_or_404(Product, pk=pk) if pk.isdigit() else Product()
        prod.title = (request.POST.get("title") or "").strip()[:160] or "Produkt"
        prod.sku = (request.POST.get("sku") or "").strip()[:64]
        cat_id = (request.POST.get("category") or "").strip()
        prod.category = ProductCategory.objects.filter(pk=int(cat_id)).first() if cat_id.isdigit() else None
        prod.description = (request.POST.get("description") or "").strip()
        prod.price_gross = parse_decimal(request.POST.get("price_gross"))
        raw_cost = (request.POST.get("cost_price") or "").strip()
        prod.cost_price = parse_decimal(raw_cost) if raw_cost else None
        prod.vat_rate = parse_decimal(request.POST.get("vat_rate"), CommerceSettings.get_solo().default_vat_rate)
        prod.min_stock = max(0, int(request.POST.get("min_stock") or 0))
        prod.storage_location = (request.POST.get("storage_location") or "").strip()[:80]
        prod.is_made_to_order = bool(request.POST.get("is_made_to_order"))
        prod.track_units = bool(request.POST.get("track_units"))
        prod.is_public = bool(request.POST.get("is_public"))
        if not pk:
            prod.stock_quantity = int(request.POST.get("stock_quantity") or 0)
        prod.save()
        messages.success(request, f"Produkt „{prod.title}“ gespeichert.")
        return redirect("commerce_kit:products")

    ctx = _base_ctx("products")
    ctx.update({
        "products": Product.objects.select_related("category").all(),
        "categories": ProductCategory.objects.all(),
    })
    return render(request, "commerce_kit/products.html", ctx)


@login_required
def inventory_view(request):
    if request.method == "POST":
        pid = (request.POST.get("product_id") or "").strip()
        prod = get_object_or_404(Product, pk=pid)
        mtype = request.POST.get("movement_type") if request.POST.get("movement_type") in dict(StockMovement.MOVEMENT_CHOICES) else "in"
        try:
            qty = int(request.POST.get("quantity") or 0)
        except ValueError:
            qty = 0
        if qty == 0:
            messages.error(request, "Menge muss ungleich 0 sein.")
            return redirect("commerce_kit:inventory")
        record_stock_movement(
            product=prod,
            movement_type=mtype,
            quantity=qty,
            note=(request.POST.get("note") or "").strip(),
            user=request.user,
        )
        messages.success(request, f"Lagerbewegung für „{prod.title}“ gebucht (Bestand: {prod.stock_quantity}).")
        return redirect("commerce_kit:inventory")

    ctx = _base_ctx("inventory")
    ctx.update({
        "products": Product.objects.select_related("category").filter(is_active=True),
        "movements": StockMovement.objects.select_related("product", "created_by")[:60],
        "movement_choices": StockMovement.MOVEMENT_CHOICES,
    })
    return render(request, "commerce_kit/inventory.html", ctx)


@login_required
def units_view(request):
    if request.method == "POST":
        action = request.POST.get("action") or "create"
        if action == "status":
            unit = get_object_or_404(TrackedUnit, pk=request.POST.get("pk"))
            st = request.POST.get("status")
            if st in dict(TrackedUnit.STATUS_CHOICES):
                unit.status = st
                unit.save(update_fields=["status"])
                messages.success(request, f"Einzelstück {unit.serial_code} → {unit.get_status_display()}.")
            return redirect("commerce_kit:units")
        prod = get_object_or_404(Product, pk=request.POST.get("product_id"))
        code = (request.POST.get("serial_code") or "").strip()[:120]
        if not code:
            code = next_commerce_number("UNIT", TrackedUnit, "serial_code")
        TrackedUnit.objects.create(
            product=prod,
            serial_code=code,
            status=request.POST.get("status") if request.POST.get("status") in dict(TrackedUnit.STATUS_CHOICES) else "in_stock",
            batch_code=(request.POST.get("batch_code") or "").strip()[:64],
            notes=(request.POST.get("notes") or "").strip()[:240],
        )
        messages.success(request, f"Einzelstück „{code}“ angelegt.")
        return redirect("commerce_kit:units")

    prod_filter = (request.GET.get("product") or "").strip()
    qs = TrackedUnit.objects.select_related("product")
    if prod_filter.isdigit():
        qs = qs.filter(product_id=int(prod_filter))
    ctx = _base_ctx("units")
    ctx.update({
        "units": qs[:120],
        "products": Product.objects.filter(is_active=True),
        "status_choices": TrackedUnit.STATUS_CHOICES,
        "product_filter": prod_filter,
    })
    return render(request, "commerce_kit/units.html", ctx)


@login_required
def production_kanban_view(request):
    stages = seed_default_stages()
    if request.method == "POST":
        action = request.POST.get("action") or "create_job"
        if action == "create_stage":
            sname = (request.POST.get("name") or "").strip()[:80]
            if sname:
                pos = (ProductionStage.objects.order_by("-position").values_list("position", flat=True).first() or 0) + 10
                ProductionStage.objects.create(
                    name=sname,
                    color_state=max(1, min(8, int(request.POST.get("color_state") or 1))),
                    position=pos,
                    is_done_stage=bool(request.POST.get("is_done_stage")),
                )
                messages.success(request, f"Kanban-Spalte „{sname}“ angelegt.")
            return redirect("commerce_kit:production")

        prod = get_object_or_404(Product, pk=request.POST.get("product_id"))
        stage_id = request.POST.get("stage_id")
        stage = ProductionStage.objects.filter(pk=stage_id).first() if stage_id else stages[0]
        order_id = (request.POST.get("order_id") or "").strip()
        order = Order.objects.filter(pk=int(order_id)).first() if order_id.isdigit() else None
        ProductionJob.objects.create(
            job_number=next_commerce_number("PROD", ProductionJob, "job_number"),
            product=prod,
            stage=stage or stages[0],
            order=order,
            quantity=max(1, int(request.POST.get("quantity") or 1)),
            priority=request.POST.get("priority") if request.POST.get("priority") in dict(ProductionJob.PRIORITY_CHOICES) else "normal",
            due_date=request.POST.get("due_date") or None,
            notes=(request.POST.get("notes") or "").strip(),
        )
        messages.success(request, f"Fertigungsauftrag für „{prod.title}“ angelegt.")
        return redirect("commerce_kit:production")

    columns = []
    for st in stages:
        jobs = list(ProductionJob.objects.filter(stage=st).select_related("product", "order"))
        columns.append({"stage": st, "jobs": jobs})

    ctx = _base_ctx("production")
    ctx.update({
        "columns": columns,
        "products": Product.objects.filter(is_active=True),
        "open_orders": Order.objects.exclude(status__in=("completed", "cancelled"))[:60],
        "priority_choices": ProductionJob.PRIORITY_CHOICES,
    })
    return render(request, "commerce_kit/production_kanban.html", ctx)


@login_required
@require_POST
def production_move_view(request):
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except Exception:
        payload = request.POST
    job = get_object_or_404(ProductionJob.objects.select_related("product", "order"), pk=payload.get("job_id"))
    stage = get_object_or_404(ProductionStage, pk=payload.get("stage_id"))
    move_production_job(job, stage, user=request.user)
    return JsonResponse({"ok": True, "job_id": job.id, "stage_id": stage.id, "stock_booked": job.stock_booked})


@login_required
def orders_view(request):
    if request.method == "POST":
        action = request.POST.get("action") or "create"
        if action == "status":
            order = get_object_or_404(Order, pk=request.POST.get("pk"))
            st = request.POST.get("status")
            if st in dict(Order.STATUS_CHOICES):
                order.status = st
                if st == "paid":
                    order.is_paid = True
                order.save(update_fields=["status", "is_paid"])
                messages.success(request, f"Auftrag {order.order_number} → {order.get_status_display()}.")
            return redirect("commerce_kit:orders")
        if action == "shipment":
            order = get_object_or_404(Order, pk=request.POST.get("pk"))
            Shipment.objects.create(
                order=order,
                carrier=(request.POST.get("carrier") or "DHL").strip()[:80],
                tracking_number=(request.POST.get("tracking_number") or "").strip()[:120],
                status="shipped",
                shipped_at=timezone.now(),
            )
            order.status = "shipped"
            order.save(update_fields=["status"])
            messages.success(request, f"Sendung für {order.order_number} erfasst.")
            return redirect("commerce_kit:orders")

        prod = get_object_or_404(Product, pk=request.POST.get("product_id"))
        qty = max(1, int(request.POST.get("quantity") or 1))
        cfg = CommerceSettings.get_solo()
        order = Order.objects.create(
            order_number=next_commerce_number("ORD", Order, "order_number"),
            customer_ref=(request.POST.get("customer_ref") or "").strip()[:64],
            customer_name=(request.POST.get("customer_name") or "Kunde").strip()[:160],
            customer_email=(request.POST.get("customer_email") or "").strip(),
            shipping_address=(request.POST.get("shipping_address") or "").strip(),
            shipping_cost=cfg.default_shipping_cost if cfg.enable_shipping else Decimal("0.00"),
            notes=(request.POST.get("notes") or "").strip(),
        )
        OrderItem.objects.create(
            order=order,
            product=prod,
            product_title=prod.title,
            sku=prod.sku,
            quantity=qty,
            unit_price=prod.price_gross,
        )
        if cfg.free_shipping_from and (prod.price_gross * qty) >= cfg.free_shipping_from:
            order.shipping_cost = Decimal("0.00")
            order.save(update_fields=["shipping_cost"])
        order.recalculate_total()
        messages.success(request, f"Auftrag {order.order_number} angelegt.")
        return redirect("commerce_kit:orders")

    ctx = _base_ctx("orders")
    ctx.update({
        "orders": Order.objects.prefetch_related("items", "shipments")[:80],
        "products": Product.objects.filter(is_active=True),
        "customers": get_domain_customers(),
        "status_choices": Order.STATUS_CHOICES,
    })
    return render(request, "commerce_kit/orders.html", ctx)


@login_required
@require_POST
def order_to_finance_view(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if book_order_to_finance(order, user=request.user):
        messages.success(request, f"Auftrag {order.order_number} ins Finanzjournal übernommen.")
    else:
        messages.info(request, "Auftrag bereits gebucht oder finance_kit nicht aktiv.")
    return redirect("commerce_kit:orders")


def public_shop_view(request):
    cfg = CommerceSettings.get_solo()
    if not cfg.enable_shop:
        return HttpResponse("Shop ist derzeit deaktiviert.", status=404)
    if request.method == "POST":
        prod = get_object_or_404(Product, pk=request.POST.get("product_id"), is_public=True, is_active=True)
        qty = max(1, min(99, int(request.POST.get("quantity") or 1)))
        cname = (request.POST.get("customer_name") or "").strip()[:160]
        cemail = (request.POST.get("customer_email") or "").strip()
        if not cname or not cemail:
            messages.error(request, "Bitte Name und E-Mail angeben.")
            return redirect("commerce_kit:shop")
        sub = prod.price_gross * qty
        ship = Decimal("0.00") if (cfg.free_shipping_from and sub >= cfg.free_shipping_from) else cfg.default_shipping_cost
        order = Order.objects.create(
            order_number=next_commerce_number("SHOP", Order, "order_number"),
            customer_name=cname,
            customer_email=cemail,
            shipping_address=(request.POST.get("shipping_address") or "").strip(),
            shipping_cost=ship if cfg.enable_shipping else Decimal("0.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=prod,
            product_title=prod.title,
            sku=prod.sku,
            quantity=qty,
            unit_price=prod.price_gross,
        )
        order.recalculate_total()
        messages.success(request, f"Vielen Dank! Ihre Bestellung {order.order_number} ist eingegangen.")
        return redirect("commerce_kit:shop")

    products = Product.objects.filter(is_public=True, is_active=True).select_related("category")
    return render(request, "commerce_kit/shop.html", {"cfg": cfg, "products": products})


@login_required
def settings_view(request):
    cfg = CommerceSettings.get_solo()
    if request.method == "POST":
        cfg.shop_title = (request.POST.get("shop_title") or cfg.shop_title).strip()[:140]
        cfg.currency_symbol = (request.POST.get("currency_symbol") or "€").strip()[:8]
        cfg.default_vat_rate = parse_decimal(request.POST.get("default_vat_rate"), Decimal("19.00"))
        cfg.default_shipping_cost = parse_decimal(request.POST.get("default_shipping_cost"), Decimal("4.90"))
        raw_free = (request.POST.get("free_shipping_from") or "").strip()
        cfg.free_shipping_from = parse_decimal(raw_free) if raw_free else None
        cfg.enable_inventory = bool(request.POST.get("enable_inventory"))
        cfg.enable_unit_tracking = bool(request.POST.get("enable_unit_tracking"))
        cfg.enable_orders = bool(request.POST.get("enable_orders"))
        cfg.enable_production = bool(request.POST.get("enable_production"))
        cfg.enable_shipping = bool(request.POST.get("enable_shipping"))
        cfg.enable_shop = bool(request.POST.get("enable_shop"))
        cfg.save()
        messages.success(request, "Commerce-Einstellungen gespeichert.")
        return redirect("commerce_kit:settings")
    return render(request, "commerce_kit/settings.html", _base_ctx("settings"))
