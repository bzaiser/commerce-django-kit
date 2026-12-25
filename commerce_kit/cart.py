from __future__ import annotations

from decimal import Decimal

from .models import CommerceSettings, DiscountCode, Product

SESSION_CART_KEY = "commerce_cart"
SESSION_COUPON_KEY = "commerce_coupon"


def _raw_cart(request) -> dict[str, int]:
    raw = request.session.get(SESSION_CART_KEY)
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, int] = {}
    for k, v in raw.items():
        try:
            pid = str(int(k))
            qty = int(v)
            if qty > 0:
                cleaned[pid] = min(99, qty)
        except (TypeError, ValueError):
            continue
    return cleaned


def _save_cart(request, cart: dict[str, int]) -> None:
    request.session[SESSION_CART_KEY] = cart
    request.session.modified = True


def cart_add(request, product_id: int, qty: int = 1) -> dict:
    cart = _raw_cart(request)
    key = str(int(product_id))
    cart[key] = min(99, cart.get(key, 0) + max(1, int(qty)))
    _save_cart(request, cart)
    return get_cart_summary(request)


def cart_add_bundle(request, product_id: int, qty: int = 1) -> dict:
    """Add a set product together with all active, public required bundle products."""
    prod = (
        Product.objects.prefetch_related("required_bundle_products")
        .filter(pk=int(product_id), is_public=True, is_active=True)
        .first()
    )
    if not prod:
        return get_cart_summary(request)
    inc = max(1, int(qty))
    cart = _raw_cart(request)
    main_key = str(prod.id)
    cart[main_key] = min(99, cart.get(main_key, 0) + inc)
    for member in prod.required_bundle_products.filter(is_public=True, is_active=True):
        mkey = str(member.id)
        if mkey != main_key:
            cart[mkey] = min(99, cart.get(mkey, 0) + inc)
    _save_cart(request, cart)
    return get_cart_summary(request)


def validate_cart_bundles(cart: dict[str, int], products_by_id: dict[int, Product] | None = None) -> list[str]:
    """Return error messages for any incomplete set-product bundle in the cart."""
    if not cart:
        return []
    if products_by_id is None:
        pids = [int(k) for k in cart.keys()]
        products_by_id = {
            p.id: p
            for p in Product.objects.filter(id__in=pids, is_public=True, is_active=True).prefetch_related("required_bundle_products")
        }
    errors: list[str] = []
    for pid_str in cart.keys():
        prod = products_by_id.get(int(pid_str))
        if not prod or not prod.is_set_product:
            continue
        for req in prod.required_bundle_products.all():
            if not req.is_active or not req.is_public:
                continue
            if str(req.id) not in cart:
                errors.append(f"„{prod.title}“ ist nur als Set erhältlich und benötigt „{req.title}“ im Warenkorb.")
    return errors


def cart_set_qty(request, product_id: int, qty: int) -> dict:
    cart = _raw_cart(request)
    key = str(int(product_id))
    q = int(qty)
    if q <= 0:
        cart.pop(key, None)
    else:
        cart[key] = min(99, q)
    _save_cart(request, cart)
    return get_cart_summary(request)


def cart_remove(request, product_id: int) -> dict:
    return cart_set_qty(request, product_id, 0)


def cart_clear(request) -> None:
    _save_cart(request, {})
    request.session.pop(SESSION_COUPON_KEY, None)
    request.session.modified = True


def cart_apply_coupon(request, code: str) -> tuple[bool, str, dict]:
    norm = (code or "").strip().upper()
    if not norm:
        return False, "Bitte einen Rabattcode eingeben.", get_cart_summary(request)
    coupon = DiscountCode.objects.filter(code=norm).first()
    if not coupon:
        return False, f"Rabattcode „{norm}“ wurde nicht gefunden.", get_cart_summary(request)
    base_summary = get_cart_summary(request)
    ok, err = coupon.check_validity(base_summary["subtotal"])
    if not ok:
        return False, err, base_summary
    request.session[SESSION_COUPON_KEY] = coupon.code
    request.session.modified = True
    return True, f"Rabattcode „{coupon.code}“ wurde angewendet.", get_cart_summary(request)


def cart_remove_coupon(request) -> dict:
    request.session.pop(SESSION_COUPON_KEY, None)
    request.session.modified = True
    return get_cart_summary(request)


def get_cart_summary(request) -> dict:
    cfg = CommerceSettings.get_solo()
    cart = _raw_cart(request)
    pids = [int(k) for k in cart.keys()]
    products_by_id = {
        p.id: p
        for p in Product.objects.filter(id__in=pids, is_public=True, is_active=True)
        .select_related("category")
        .prefetch_related("required_bundle_products")
    }

    items = []
    subtotal = Decimal("0.00")
    total_items = 0
    for pid_str, qty in cart.items():
        prod = products_by_id.get(int(pid_str))
        if not prod:
            continue
        line_total = (prod.price_gross * qty).quantize(Decimal("0.01"))
        subtotal += line_total
        total_items += qty
        color_hex = ""
        try:
            if hasattr(prod, "mood_profile") and prod.mood_profile:
                color_hex = prod.mood_profile.color_hex or ""
        except Exception:
            color_hex = ""
        items.append({
            "product": prod,
            "product_id": prod.id,
            "title": prod.title,
            "sku": prod.sku,
            "qty": qty,
            "unit_price": prod.price_gross,
            "line_total": line_total,
            "color_hex": color_hex,
            "is_set_product": bool(prod.is_set_product),
            "required_ids": [r.id for r in prod.required_bundle_products.all()] if prod.is_set_product else [],
        })

    bundle_errors = validate_cart_bundles(cart, products_by_id=products_by_id)

    if not items or not cfg.enable_shipping:
        shipping_cost = Decimal("0.00")
    elif cfg.free_shipping_from and subtotal >= cfg.free_shipping_from:
        shipping_cost = Decimal("0.00")
    else:
        shipping_cost = cfg.default_shipping_cost

    free_remaining = Decimal("0.00")
    if items and cfg.enable_shipping and cfg.free_shipping_from and subtotal < cfg.free_shipping_from:
        free_remaining = (cfg.free_shipping_from - subtotal).quantize(Decimal("0.01"))

    discount_code = ""
    discount_amount = Decimal("0.00")
    discount_error = ""
    active_coupon_code = (request.session.get(SESSION_COUPON_KEY) or "").strip().upper()
    if active_coupon_code and items:
        coupon = DiscountCode.objects.filter(code=active_coupon_code).first()
        if coupon:
            ok, err = coupon.check_validity(subtotal)
            if ok:
                discount_code = coupon.code
                discount_amount = coupon.calculate_discount(subtotal)
            else:
                discount_error = err
        else:
            discount_error = f"Rabattcode „{active_coupon_code}“ ist nicht mehr gültig."

    total_gross = max(Decimal("0.00"), (subtotal + shipping_cost - discount_amount).quantize(Decimal("0.01")))
    return {
        "items": items,
        "total_items": total_items,
        "subtotal": subtotal,
        "shipping_cost": shipping_cost,
        "free_shipping_from": cfg.free_shipping_from,
        "free_shipping_remaining": free_remaining,
        "discount_code": discount_code,
        "discount_amount": discount_amount,
        "discount_error": discount_error,
        "bundle_errors": bundle_errors,
        "total_gross": total_gross,
        "currency": cfg.currency_symbol or "€",
        "enable_shipping": cfg.enable_shipping,
    }


def serialize_cart_summary(summary: dict) -> dict:
    return {
        "total_items": summary["total_items"],
        "subtotal": f"{summary['subtotal']:.2f}",
        "shipping_cost": f"{summary['shipping_cost']:.2f}",
        "free_shipping_remaining": f"{summary['free_shipping_remaining']:.2f}",
        "discount_code": summary["discount_code"],
        "discount_amount": f"{summary['discount_amount']:.2f}",
        "discount_error": summary["discount_error"],
        "bundle_errors": summary.get("bundle_errors", []),
        "total_gross": f"{summary['total_gross']:.2f}",
        "currency": summary["currency"],
        "enable_shipping": summary["enable_shipping"],
        "items": [
            {
                "product_id": it["product_id"],
                "title": it["title"],
                "sku": it["sku"],
                "qty": it["qty"],
                "unit_price": f"{it['unit_price']:.2f}",
                "line_total": f"{it['line_total']:.2f}",
                "color_hex": it["color_hex"],
                "is_set_product": it.get("is_set_product", False),
            }
            for it in summary["items"]
        ],
    }
