from decimal import Decimal
import json

from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from django.urls import reverse
from .cart import (
    cart_add,
    cart_add_bundle,
    cart_apply_coupon,
    cart_clear,
    cart_remove,
    cart_remove_coupon,
    cart_set_qty,
    get_cart_summary,
    serialize_cart_summary,
)
from .models import (
    CommerceSettings,
    DiscountCode,
    Order,
    OrderItem,
    Product,
    ProductCategory,
    ProductionBundle,
    ProductionJob,
    ProductionStage,
    Shipment,
    StockMovement,
    TrackedUnit,
)
from .services import (
    book_order_to_finance,
    cancel_order_with_credit_note,
    create_production_jobs_for_order,
    fulfill_order,
    get_domain_customers,
    mark_order_paid,
    move_production_bundle,
    move_production_job,
    next_commerce_number,
    next_stage_for_job,
    parse_decimal,
    record_stock_movement,
    seed_default_stages,
    send_dunning_email,
    send_order_confirmation,
)


def resolve_public_shop_url() -> str:
    """Return canonical shop URL (site_kit home/shop when installed, else commerce_kit fallback)."""
    if apps.is_installed("site_kit"):
        try:
            from site_kit.views import resolve_site_shop_url
            return resolve_site_shop_url()
        except Exception:
            try:
                return reverse("site_kit:shop")
            except Exception:
                pass
    return reverse("commerce_kit:shop")


def _base_ctx(active_tab: str) -> dict:
    return {
        "cfg": CommerceSettings.get_solo(),
        "active_tab": active_tab,
        "has_finance_kit": apps.is_installed("finance_kit"),
        "public_shop_url": resolve_public_shop_url(),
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
        st = (request.POST.get("sourcing_type") or "in_house").strip()
        prod.sourcing_type = st if st in dict(Product.SOURCING_CHOICES) else "in_house"
        prod.is_made_to_order = bool(request.POST.get("is_made_to_order"))
        prod.requires_coding = bool(request.POST.get("requires_coding"))
        prod.is_set_product = bool(request.POST.get("is_set_product"))
        prod.track_units = bool(request.POST.get("track_units")) or prod.requires_coding
        prod.is_public = bool(request.POST.get("is_public"))
        if not pk:
            prod.stock_quantity = int(request.POST.get("stock_quantity") or 0)
        prod.save()
        if prod.is_set_product:
            raw_ids = [int(x) for x in request.POST.getlist("required_bundle_products") if str(x).isdigit()]
            raw_ids = [x for x in raw_ids if x != prod.id]
            prod.required_bundle_products.set(Product.objects.filter(id__in=raw_ids))
        else:
            prod.required_bundle_products.clear()
        messages.success(request, f"Produkt „{prod.title}“ gespeichert.")
        return redirect("commerce_kit:products")

    q = (request.GET.get("q") or "").strip()
    cat_filter = (request.GET.get("category") or "").strip()
    type_filter = (request.GET.get("type") or "").strip()
    sort_by = (request.GET.get("sort") or "title").strip()
    sort_dir = (request.GET.get("dir") or "asc").strip()

    all_products = list(Product.objects.select_related("category").prefetch_related("required_bundle_products").all())
    qs = Product.objects.select_related("category").prefetch_related("required_bundle_products")
    if apps.is_installed("apps.moodsticks") or apps.is_installed("moodsticks"):
        try:
            qs = qs.select_related("mood_profile").prefetch_related("mood_relations__mood")
        except Exception:
            pass
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(sku__icontains=q) | Q(description__icontains=q))
    if cat_filter.isdigit():
        qs = qs.filter(category_id=int(cat_filter))
    if type_filter == "set":
        qs = qs.filter(is_set_product=True)
    elif type_filter == "supplier":
        qs = qs.filter(sourcing_type="supplier")
    elif type_filter == "normal":
        qs = qs.filter(sourcing_type="in_house", is_set_product=False)

    sort_map = {"title": "title", "price": "price_gross", "stock": "stock_quantity"}
    order_field = sort_map.get(sort_by, "title")
    if sort_dir == "desc":
        order_field = f"-{order_field}"
    qs = qs.order_by(order_field, "id")

    ctx = _base_ctx("products")
    ctx.update({
        "products": list(qs),
        "all_products": all_products,
        "categories": ProductCategory.objects.all(),
        "sourcing_choices": Product.SOURCING_CHOICES,
        "q": q,
        "cat_filter": cat_filter,
        "type_filter": type_filter,
        "sort_by": sort_by,
        "sort_dir": sort_dir,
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
                role = request.POST.get("stage_role")
                if role not in dict(ProductionStage.ROLE_CHOICES):
                    role = "custom"
                ProductionStage.objects.create(
                    name=sname,
                    color_state=max(1, min(8, int(request.POST.get("color_state") or 1))),
                    position=pos,
                    stage_role=role,
                    is_done_stage=bool(request.POST.get("is_done_stage")) or role == "packing",
                )
                messages.success(request, f"Kanban-Spalte „{sname}“ angelegt.")
            return redirect("commerce_kit:production")
        if action == "delete_stage":
            st = get_object_or_404(ProductionStage, pk=request.POST.get("stage_id"))
            if st.jobs.exists():
                messages.error(request, f"Spalte „{st.name}“ enthält noch Aufträge und kann nicht gelöscht werden.")
            else:
                st.delete()
                messages.success(request, f"Kanban-Spalte „{st.name}“ gelöscht.")
            return redirect("commerce_kit:production")
        if action == "advance_job":
            job = get_object_or_404(ProductionJob.objects.select_related("product", "order", "stage"), pk=request.POST.get("job_id"))
            stage_id = request.POST.get("target_stage_id")
            target = get_object_or_404(ProductionStage, pk=stage_id)
            move_production_job(
                job,
                target,
                user=request.user,
                carrier=(request.POST.get("carrier") or "").strip(),
                tracking_number=(request.POST.get("tracking_number") or "").strip(),
            )
            messages.success(request, f"{job.job_number} → {target.name}.")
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

    show_archive = request.GET.get("archive") == "1"
    visible_stages = [st for st in stages if show_archive or st.stage_role != "delivered"]
    columns = []
    for idx, st in enumerate(stages):
        if st not in visible_stages:
            continue
        next_stage = stages[idx + 1] if idx + 1 < len(stages) else None
        jobs_qs = (
            ProductionJob.objects.filter(stage=st)
            .select_related("product", "order", "stage")
            .prefetch_related("order__shipments", "tracked_units")
        )
        if apps.is_installed("apps.moodsticks") or apps.is_installed("moodsticks"):
            try:
                jobs_qs = jobs_qs.select_related("product__mood_profile")
            except Exception:
                pass
        jobs = list(jobs_qs)
        for j in jobs:
            smart_next = next_stage_for_job(j, stages)
            j.smart_next_stage = smart_next
            if st.stage_role == "supplier_ordered" and smart_next:
                j.next_action_label = "Eingetroffen (Lager)"
            elif smart_next and smart_next.stage_role == "nfc_coded":
                j.next_action_label = "NFC codieren"
            elif smart_next:
                j.next_action_label = smart_next.name
            else:
                j.next_action_label = ""
        columns.append({"stage": st, "jobs": jobs, "next_stage": next_stage})

    archived_count = ProductionJob.objects.filter(stage__stage_role="delivered").count()
    bundles = list(
        ProductionBundle.objects.select_related("order", "set_product")
        .prefetch_related("jobs__product", "jobs__stage")
    )

    ctx = _base_ctx("production")
    ctx.update({
        "columns": columns,
        "bundles": bundles,
        "all_stages": stages,
        "show_archive": show_archive,
        "archived_count": archived_count,
        "stage_role_choices": ProductionStage.ROLE_CHOICES,
        "products": Product.objects.filter(is_active=True),
        "open_orders": Order.objects.exclude(status__in=("completed", "cancelled"))[:60],
        "priority_choices": ProductionJob.PRIORITY_CHOICES,
    })
    return render(request, "commerce_kit/production_kanban.html", ctx)


@login_required
@require_POST
def production_bundle_move_view(request, bundle_id):
    bundle = get_object_or_404(ProductionBundle.objects.prefetch_related("jobs"), pk=bundle_id)
    stage = get_object_or_404(ProductionStage, pk=request.POST.get("target_stage_id"))
    move_production_bundle(
        bundle,
        stage,
        user=request.user,
        carrier=(request.POST.get("carrier") or "").strip(),
        tracking_number=(request.POST.get("tracking_number") or "").strip(),
    )
    messages.success(request, f"Bundle „{bundle.label}“ → {stage.name}.")
    return redirect("commerce_kit:production")


@login_required
@require_POST
def production_move_view(request):
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except Exception:
        payload = request.POST
    job = get_object_or_404(ProductionJob.objects.select_related("product", "order"), pk=payload.get("job_id"))
    stage = get_object_or_404(ProductionStage, pk=payload.get("stage_id"))
    raw_ids = payload.get("ordered_ids") or []
    ordered_ids = [int(x) for x in raw_ids if str(x).isdigit()] if isinstance(raw_ids, list) else None
    move_production_job(
        job,
        stage,
        user=request.user,
        carrier=(payload.get("carrier") or "").strip(),
        tracking_number=(payload.get("tracking_number") or "").strip(),
        ordered_ids=ordered_ids,
    )
    return JsonResponse({
        "ok": True,
        "job_id": job.id,
        "stage_id": stage.id,
        "stage_role": stage.stage_role,
        "stock_booked": job.stock_booked,
        "order_status": job.order.status if job.order_id and job.order else "",
    })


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
        if cfg.enable_production:
            fulfill_order(order, user=request.user)
        messages.success(request, f"Auftrag {order.order_number} angelegt.")
        return redirect("commerce_kit:orders")

    q = (request.GET.get("q") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    payment_filter = (request.GET.get("payment") or "all").strip()
    sort_by = (request.GET.get("sort") or "date").strip()
    sort_dir = (request.GET.get("dir") or "desc").strip()

    today = timezone.localdate()
    open_qs = Order.objects.exclude(status="cancelled").filter(is_paid=False)
    open_amount = open_qs.aggregate(s=Sum("total_gross"))["s"] or Decimal("0.00")
    overdue_count = open_qs.filter(due_date__lt=today).count()

    oqs = Order.objects.prefetch_related("items", "shipments")
    if q:
        oqs = oqs.filter(
            Q(order_number__icontains=q)
            | Q(customer_name__icontains=q)
            | Q(customer_email__icontains=q)
        )
    if status_filter and status_filter in dict(Order.STATUS_CHOICES):
        oqs = oqs.filter(status=status_filter)
    if payment_filter == "paid":
        oqs = oqs.filter(is_paid=True)
    elif payment_filter == "open":
        oqs = oqs.exclude(status="cancelled").filter(is_paid=False)
    elif payment_filter == "overdue":
        oqs = oqs.exclude(status="cancelled").filter(is_paid=False, due_date__lt=today)

    order_sort_map = {"date": "created_at", "total": "total_gross", "number": "order_number"}
    ofield = order_sort_map.get(sort_by, "created_at")
    if sort_dir == "desc":
        ofield = f"-{ofield}"
    oqs = oqs.order_by(ofield, "-id")

    ctx = _base_ctx("orders")
    ctx.update({
        "orders": list(oqs[:120]),
        "products": Product.objects.filter(is_active=True),
        "customers": get_domain_customers(),
        "status_choices": Order.STATUS_CHOICES,
        "q": q,
        "status_filter": status_filter,
        "payment_filter": payment_filter,
        "sort_by": sort_by,
        "sort_dir": sort_dir,
        "open_amount": open_amount,
        "open_count": open_qs.count(),
        "overdue_count": overdue_count,
    })
    return render(request, "commerce_kit/orders.html", ctx)


@login_required
def analytics_view(request):
    now = timezone.localtime()
    cur_year = now.year
    prev_year = cur_year - 1

    valid_orders = Order.objects.exclude(status="cancelled")
    total_revenue = valid_orders.aggregate(s=Sum("total_gross"))["s"] or Decimal("0.00")
    total_orders = valid_orders.count()

    month_labels = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]
    rev_cur = [0.0] * 12
    rev_prev = [0.0] * 12
    for dt, amt in valid_orders.filter(created_at__year__in=(cur_year, prev_year)).values_list("created_at", "total_gross"):
        if not dt:
            continue
        local_dt = timezone.localtime(dt) if timezone.is_aware(dt) else dt
        idx = max(0, min(11, local_dt.month - 1))
        if local_dt.year == cur_year:
            rev_cur[idx] += float(amt or 0)
        elif local_dt.year == prev_year:
            rev_prev[idx] += float(amt or 0)
    rev_cur = [round(v, 2) for v in rev_cur]
    rev_prev = [round(v, 2) for v in rev_prev]

    status_labels_map = dict(Order.STATUS_CHOICES)
    status_counts = list(Order.objects.values("status").annotate(c=Count("id")).order_by("-c"))
    status_chart_labels = [status_labels_map.get(row["status"], row["status"]) for row in status_counts]
    status_chart_values = [row["c"] for row in status_counts]

    bestsellers = list(
        OrderItem.objects.exclude(order__status="cancelled")
        .values("product_title")
        .annotate(qty_sum=Sum("quantity"))
        .order_by("-qty_sum")[:5]
    )
    bestseller_labels = [row["product_title"] for row in bestsellers]
    bestseller_values = [int(row["qty_sum"] or 0) for row in bestsellers]

    has_community = apps.is_installed("community_kit")
    community_members = 0
    community_posts_total = 0
    community_posts_month = 0
    if has_community:
        try:
            from community_kit.models import CommunityPost, CommunityProfile
            community_members = CommunityProfile.objects.count()
            community_posts_total = CommunityPost.objects.filter(is_published=True).count()
            community_posts_month = CommunityPost.objects.filter(
                is_published=True,
                created_at__year=cur_year,
                created_at__month=now.month,
            ).count()
        except Exception:
            has_community = False

    avg_order_value = (total_revenue / total_orders).quantize(Decimal("0.01")) if total_orders else Decimal("0.00")
    total_units_sold = int(OrderItem.objects.exclude(order__status="cancelled").aggregate(q=Sum("quantity"))["q"] or 0)
    active_products = Product.objects.filter(is_active=True).count()

    ctx = _base_ctx("analytics")
    ctx.update({
        "total_revenue": total_revenue,
        "total_orders": total_orders,
        "has_community": has_community,
        "community_members": community_members,
        "community_posts_total": community_posts_total,
        "community_posts_month": community_posts_month,
        "avg_order_value": avg_order_value,
        "total_units_sold": total_units_sold,
        "active_products": active_products,
        "cur_year": cur_year,
        "prev_year": prev_year,
        "chart_data_json": json.dumps({
            "months": month_labels,
            "cur_year": cur_year,
            "prev_year": prev_year,
            "rev_cur": rev_cur,
            "rev_prev": rev_prev,
            "status_labels": status_chart_labels,
            "status_values": status_chart_values,
            "bestseller_labels": bestseller_labels,
            "bestseller_values": bestseller_values,
            "currency": CommerceSettings.get_solo().currency_symbol or "€",
        }),
    })
    return render(request, "commerce_kit/analytics.html", ctx)


@login_required
@require_POST
def order_to_finance_view(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if book_order_to_finance(order, user=request.user):
        messages.success(request, f"Auftrag {order.order_number} ins Finanzjournal übernommen.")
    else:
        messages.info(request, "Auftrag bereits gebucht oder finance_kit nicht aktiv.")
    return redirect("commerce_kit:orders")


@login_required
@require_POST
def order_to_production_view(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related("items__product"), pk=pk)
    created_jobs, created_bundles = create_production_jobs_for_order(order)
    if created_jobs or created_bundles:
        msg = f"{created_jobs} Fertigungsauftrag/-aufträge für {order.order_number} im Kanban angelegt."
        if created_bundles:
            msg += f" ({created_bundles} Set-Bundle(s) verknüpft.)"
        messages.success(request, msg)
    else:
        messages.info(request, f"Für {order.order_number} existieren bereits Fertigungsaufträge.")
    return redirect("commerce_kit:production")


@login_required
@require_POST
def order_toggle_paid_view(request, pk):
    order = get_object_or_404(Order, pk=pk)
    new_paid = not order.is_paid
    mark_order_paid(
        order,
        user=request.user,
        is_paid=new_paid,
        payment_reference=(request.POST.get("payment_reference") or "").strip(),
        auto_book=True,
    )
    if new_paid:
        extra = " & ins Finanzjournal verbucht" if order.finance_booked else ""
        messages.success(request, f"Auftrag {order.order_number} als bezahlt markiert{extra}.")
    else:
        messages.info(request, f"Auftrag {order.order_number} wieder als offen markiert.")
    return redirect("commerce_kit:orders")


@login_required
def order_delivery_note_view(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related("items__product", "shipments"), pk=pk)
    shipment = order.shipments.order_by("-created_at").first()
    units = list(TrackedUnit.objects.filter(order_ref=order.order_number).select_related("product"))
    units_by_product: dict[int, list[str]] = {}
    for u in units:
        units_by_product.setdefault(u.product_id, []).append(u.serial_code)
    items = list(order.items.all())
    for it in items:
        it.serial_codes = units_by_product.get(it.product_id, []) if it.product_id else []
    ctx = _base_ctx("orders")
    ctx.update({
        "order": order,
        "items": items,
        "shipment": shipment,
    })
    return render(request, "commerce_kit/delivery_note.html", ctx)


@login_required
def order_dunning_view(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related("items", "shipments"), pk=pk)
    if request.method == "POST":
        raw_lvl = request.POST.get("level")
        level = int(raw_lvl) if raw_lvl and raw_lvl.isdigit() else None
        fee = max(Decimal("0.00"), parse_decimal(request.POST.get("dunning_fee"), Decimal("0.00")))
        sent = send_dunning_email(order, level=level, fee=fee)
        msg = f"{order.dunning_label} für {order.order_number} erstellt"
        msg += " und per E-Mail versendet." if sent else " (keine Kunden-E-Mail hinterlegt)."
        messages.success(request, msg)
        return redirect("commerce_kit:order_dunning", pk=order.pk)

    next_level = min(3, order.dunning_level + 1)
    default_fee = Decimal("0.00") if next_level == 1 else (Decimal("5.00") if next_level == 2 else Decimal("10.00"))
    iban = ""
    bic = ""
    if apps.is_installed("finance_kit"):
        try:
            from finance_kit.models import FinanceSettings
            fcfg = FinanceSettings.get_solo()
            iban = fcfg.iban or ""
            bic = fcfg.bic or ""
        except Exception:
            pass
    ctx = _base_ctx("orders")
    ctx.update({
        "order": order,
        "next_level": next_level,
        "default_fee": default_fee,
        "iban": iban,
        "bic": bic,
    })
    return render(request, "commerce_kit/dunning.html", ctx)


@login_required
def order_credit_note_view(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related("items", "shipments"), pk=pk)
    if request.method == "POST":
        restock = request.POST.get("restock") != "0"
        cancel_order_with_credit_note(order, user=request.user, restock=restock)
        messages.success(request, f"Storno & Gutschrift {order.credit_note_number} erstellt.")
        return redirect("commerce_kit:order_credit_note", pk=order.pk)

    cfg = CommerceSettings.get_solo()
    vat_rate = cfg.default_vat_rate or Decimal("19.00")
    factor = Decimal("1.00") + (vat_rate / Decimal("100.00"))
    net_total = (order.total_gross / factor).quantize(Decimal("0.01")) if factor else order.total_gross
    vat_amount = (order.total_gross - net_total).quantize(Decimal("0.01"))
    ctx = _base_ctx("orders")
    ctx.update({
        "order": order,
        "vat_rate": vat_rate,
        "net_total": net_total,
        "vat_amount": vat_amount,
    })
    return render(request, "commerce_kit/credit_note.html", ctx)


@login_required
def order_invoice_view(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related("items", "shipments"), pk=pk)
    cfg = CommerceSettings.get_solo()
    vat_rate = cfg.default_vat_rate or Decimal("19.00")
    factor = Decimal("1.00") + (vat_rate / Decimal("100.00"))
    net_total = (order.total_gross / factor).quantize(Decimal("0.01")) if factor else order.total_gross
    vat_amount = (order.total_gross - net_total).quantize(Decimal("0.01"))
    ctx = _base_ctx("orders")
    ctx.update({
        "order": order,
        "vat_rate": vat_rate,
        "net_total": net_total,
        "vat_amount": vat_amount,
    })
    return render(request, "commerce_kit/invoice.html", ctx)


@login_required
def order_shipping_label_view(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related("items", "shipments"), pk=pk)
    shipment = order.shipments.order_by("-created_at").first()
    ctx = _base_ctx("orders")
    ctx.update({
        "order": order,
        "shipment": shipment,
    })
    return render(request, "commerce_kit/shipping_label.html", ctx)


def public_shop_view(request):
    cfg = CommerceSettings.get_solo()
    if not cfg.enable_shop:
        return HttpResponse("Shop ist derzeit deaktiviert.", status=404)
    if request.method == "GET" and apps.is_installed("site_kit") and request.GET.get("fallback") != "1":
        return redirect(resolve_public_shop_url())
    if request.method == "POST":
        raw_next = (request.POST.get("next") or "").strip()
        redirect_target = (
            raw_next
            if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure())
            else None
        )
        prod = get_object_or_404(Product, pk=request.POST.get("product_id"), is_public=True, is_active=True)
        qty = max(1, min(99, int(request.POST.get("quantity") or 1)))
        cname = (request.POST.get("customer_name") or "").strip()[:160]
        cemail = (request.POST.get("customer_email") or "").strip()
        if not cname or not cemail:
            messages.error(request, "Bitte Name und E-Mail angeben.")
            return redirect(redirect_target) if redirect_target else redirect("commerce_kit:shop")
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
        if cfg.enable_production or cfg.enable_inventory or cfg.enable_unit_tracking:
            fulfill_order(order)
        send_order_confirmation(order)
        messages.success(request, f"Vielen Dank! Ihre Bestellung {order.order_number} ist eingegangen.")
        return redirect(redirect_target) if redirect_target else redirect("commerce_kit:shop")

    products = Product.objects.filter(is_public=True, is_active=True).select_related("category")
    return render(request, "commerce_kit/shop.html", {"cfg": cfg, "products": products})


def _wants_json(request) -> bool:
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
    )


def cart_summary_view(request):
    return JsonResponse({"ok": True, "cart": serialize_cart_summary(get_cart_summary(request))})


@require_POST
def cart_add_view(request, product_id):
    product = get_object_or_404(
        Product.objects.prefetch_related("required_bundle_products"),
        pk=product_id,
        is_public=True,
        is_active=True,
    )
    if product.is_set_product:
        cfg = CommerceSettings.get_solo()
        members = list(product.required_bundle_products.filter(is_public=True, is_active=True))
        if members:
            bundle_items = []
            members_total = Decimal("0.00")
            for p in members:
                members_total += p.price_gross
                c_hex = ""
                try:
                    if hasattr(p, "mood_profile") and p.mood_profile:
                        c_hex = p.mood_profile.color_hex or ""
                except Exception:
                    c_hex = ""
                bundle_items.append({
                    "id": p.id,
                    "title": p.title,
                    "price": f"{p.price_gross:.2f}",
                    "color_hex": c_hex,
                })
            main_color = ""
            try:
                if hasattr(product, "mood_profile") and product.mood_profile:
                    main_color = product.mood_profile.color_hex or ""
            except Exception:
                main_color = ""
            bundle_total = (product.price_gross + members_total).quantize(Decimal("0.01"))
            return JsonResponse({
                "ok": True,
                "is_bundle": True,
                "set_product_id": product.id,
                "set_product_title": product.title,
                "set_product_price": f"{product.price_gross:.2f}",
                "set_product_color": main_color,
                "bundle_items": bundle_items,
                "bundle_total": f"{bundle_total:.2f}",
                "currency": cfg.currency_symbol or "€",
                "add_bundle_url": reverse("commerce_kit:cart_add_bundle", args=[product.id]),
            })
    try:
        qty = max(1, min(99, int(request.POST.get("quantity") or 1)))
    except (TypeError, ValueError):
        qty = 1
    summary = cart_add(request, product_id, qty=qty)
    if _wants_json(request):
        return JsonResponse({"ok": True, "cart": serialize_cart_summary(summary)})
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect("commerce_kit:shop")


@require_POST
def cart_add_bundle_view(request, product_id):
    get_object_or_404(Product, pk=product_id, is_public=True, is_active=True)
    try:
        qty = max(1, min(99, int(request.POST.get("quantity") or 1)))
    except (TypeError, ValueError):
        qty = 1
    summary = cart_add_bundle(request, product_id, qty=qty)
    if _wants_json(request):
        return JsonResponse({"ok": True, "cart": serialize_cart_summary(summary)})
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect("commerce_kit:shop")


@require_POST
def cart_update_view(request, product_id):
    try:
        qty = int(request.POST.get("quantity") or 0)
    except (TypeError, ValueError):
        qty = 0
    summary = cart_set_qty(request, product_id, qty)
    if _wants_json(request):
        return JsonResponse({"ok": True, "cart": serialize_cart_summary(summary)})
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect("commerce_kit:shop")


@require_POST
def cart_remove_view(request, product_id):
    summary = cart_remove(request, product_id)
    if _wants_json(request):
        return JsonResponse({"ok": True, "cart": serialize_cart_summary(summary)})
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect("commerce_kit:shop")


@require_POST
def cart_apply_coupon_view(request):
    code = (request.POST.get("code") or "").strip()
    ok, msg, summary = cart_apply_coupon(request, code)
    if _wants_json(request):
        return JsonResponse({"ok": ok, "message": msg, "cart": serialize_cart_summary(summary)}, status=200 if ok else 400)
    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, msg)
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect("commerce_kit:shop")


@require_POST
def cart_remove_coupon_view(request):
    summary = cart_remove_coupon(request)
    if _wants_json(request):
        return JsonResponse({"ok": True, "cart": serialize_cart_summary(summary)})
    messages.info(request, "Rabattcode entfernt.")
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect("commerce_kit:shop")


@require_POST
def checkout_submit_view(request):
    cfg = CommerceSettings.get_solo()
    if not cfg.enable_shop:
        return HttpResponse("Shop ist derzeit deaktiviert.", status=404)
    raw_next = (request.POST.get("next") or "").strip()
    next_ok = (
        raw_next
        if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure())
        else ""
    )
    summary = get_cart_summary(request)
    if not summary["items"]:
        messages.error(request, "Ihr Warenkorb ist leer.")
        return redirect(next_ok or "commerce_kit:shop")
    if summary.get("bundle_errors"):
        for err in summary["bundle_errors"]:
            messages.error(request, err)
        return redirect(next_ok or "commerce_kit:shop")

    cname = (request.POST.get("customer_name") or "").strip()[:160]
    cemail = (request.POST.get("customer_email") or "").strip()
    addr = (request.POST.get("shipping_address") or "").strip()
    notes = (request.POST.get("notes") or "").strip()
    if not cname or not cemail:
        messages.error(request, "Bitte Name und E-Mail angeben.")
        return redirect(next_ok or "commerce_kit:shop")

    applied_code = ""
    applied_amount = Decimal("0.00")
    if summary.get("discount_code") and summary.get("discount_amount", Decimal("0.00")) > Decimal("0.00"):
        coupon = DiscountCode.objects.filter(code=summary["discount_code"]).first()
        if coupon and coupon.is_valid_for(summary["subtotal"]):
            applied_code = coupon.code
            applied_amount = coupon.calculate_discount(summary["subtotal"])

    order = Order.objects.create(
        order_number=next_commerce_number("SHOP", Order, "order_number"),
        customer_name=cname,
        customer_email=cemail,
        shipping_address=addr,
        shipping_cost=summary["shipping_cost"],
        discount_code=applied_code,
        discount_amount=applied_amount,
        notes=notes,
    )
    if applied_code:
        DiscountCode.objects.filter(code=applied_code).update(used_count=F("used_count") + 1)
    for it in summary["items"]:
        OrderItem.objects.create(
            order=order,
            product=it["product"],
            product_title=it["title"],
            sku=it["sku"],
            quantity=it["qty"],
            unit_price=it["unit_price"],
        )
    order.recalculate_total()
    if cfg.enable_production or cfg.enable_inventory or cfg.enable_unit_tracking:
        fulfill_order(order)
    send_order_confirmation(order)
    cart_clear(request)
    messages.success(request, f"Vielen Dank! Ihre Bestellung {order.order_number} ist eingegangen.")
    if next_ok:
        sep = "&" if "?" in next_ok else "?"
        return redirect(f"{next_ok}{sep}done={order.order_number}")
    return redirect("commerce_kit:shop")


def _parse_optional_dt(raw: str):
    val = (raw or "").strip()
    if not val:
        return None
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(val)
        return timezone.make_aware(dt) if timezone.is_naive(dt) else dt
    except (ValueError, TypeError):
        return None


@login_required
def discounts_view(request):
    if not request.user.is_staff:
        messages.error(request, "Nur Administratoren dürfen Rabattaktionen verwalten.")
        return redirect("commerce_kit:dashboard")
    if request.method == "POST":
        action = (request.POST.get("action") or "save").strip()
        if action == "toggle":
            dc = get_object_or_404(DiscountCode, pk=request.POST.get("id"))
            dc.is_active = not dc.is_active
            dc.save(update_fields=["is_active"])
            messages.success(request, f"Rabattcode {dc.code} {'aktiviert' if dc.is_active else 'deaktiviert'}.")
            return redirect("commerce_kit:discounts")
        if action == "delete":
            dc = get_object_or_404(DiscountCode, pk=request.POST.get("id"))
            code = dc.code
            dc.delete()
            messages.success(request, f"Rabattcode {code} gelöscht.")
            return redirect("commerce_kit:discounts")
        pk = (request.POST.get("id") or "").strip()
        dc = get_object_or_404(DiscountCode, pk=pk) if pk.isdigit() else DiscountCode()
        code = (request.POST.get("code") or "").strip().upper()
        if not code:
            messages.error(request, "Bitte einen Code angeben.")
            return redirect("commerce_kit:discounts")
        dc.code = code
        dc.title = (request.POST.get("title") or "").strip()[:140]
        dc.discount_type = "fixed" if request.POST.get("discount_type") == "fixed" else "percent"
        dc.value = max(Decimal("0.00"), parse_decimal(request.POST.get("value"), Decimal("0.00")))
        dc.min_order_amount = max(Decimal("0.00"), parse_decimal(request.POST.get("min_order_amount"), Decimal("0.00")))
        dc.valid_from = _parse_optional_dt(request.POST.get("valid_from", ""))
        dc.valid_until = _parse_optional_dt(request.POST.get("valid_until", ""))
        raw_max = (request.POST.get("max_uses") or "").strip()
        dc.max_uses = int(raw_max) if raw_max.isdigit() else None
        dc.is_active = bool(request.POST.get("is_active"))
        dc.save()
        messages.success(request, f"Rabattcode „{dc.code}“ gespeichert.")
        return redirect("commerce_kit:discounts")

    ctx = _base_ctx("discounts")
    discounts = list(DiscountCode.objects.all())
    ctx.update({
        "discounts": discounts,
        "active_count": sum(1 for d in discounts if d.is_active),
        "total_redemptions": sum(d.used_count for d in discounts),
    })
    return render(request, "commerce_kit/discounts.html", ctx)


@login_required
@require_POST
def product_toggle_public_view(request, pk):
    if not request.user.is_staff:
        return HttpResponse("Nur für Mitarbeiter.", status=403)
    prod = get_object_or_404(Product, pk=pk)
    prod.is_public = not prod.is_public
    prod.save(update_fields=["is_public"])
    state_txt = "im Shop freigegeben" if prod.is_public else "im Shop versteckt"
    messages.success(request, f"„{prod.title}“ ist jetzt {state_txt}.")
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect(resolve_public_shop_url())


@login_required
@require_POST
def product_quick_stock_view(request, pk):
    if not request.user.is_staff:
        return HttpResponse("Nur für Mitarbeiter.", status=403)
    prod = get_object_or_404(Product, pk=pk)
    try:
        delta = int(request.POST.get("delta") or 0)
    except (TypeError, ValueError):
        delta = 0
    if delta != 0:
        record_stock_movement(
            product=prod,
            movement_type="in" if delta > 0 else "out",
            quantity=delta,
            note="Schnellbuchung aus Mitarbeiter-Shop-Modus",
            user=request.user,
        )
        messages.success(request, f"Lagerbestand für „{prod.title}“ aktualisiert ({prod.stock_quantity} Stk.).")
    raw_next = (request.POST.get("next") or "").strip()
    if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(raw_next)
    return redirect(resolve_public_shop_url())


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
        cfg.sender_name = (request.POST.get("sender_name") or "").strip()[:160]
        cfg.sender_tagline = (request.POST.get("sender_tagline") or "").strip()[:180]
        cfg.sender_address = (request.POST.get("sender_address") or "").strip()
        cfg.sender_email = (request.POST.get("sender_email") or "").strip()
        cfg.sender_phone = (request.POST.get("sender_phone") or "").strip()[:60]
        cfg.managing_director = (request.POST.get("managing_director") or "").strip()[:120]
        cfg.commercial_register = (request.POST.get("commercial_register") or "").strip()[:120]
        cfg.tax_id = (request.POST.get("tax_id") or "").strip()[:64]
        cfg.invoice_footer_note = (request.POST.get("invoice_footer_note") or "").strip()
        cfg.save()
        messages.success(request, "Commerce-Einstellungen gespeichert.")
        raw_next = (request.POST.get("next") or "").strip()
        if raw_next and url_has_allowed_host_and_scheme(raw_next, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            return redirect(raw_next)
        return redirect("commerce_kit:settings")
    return render(request, "commerce_kit/settings.html", _base_ctx("settings"))
