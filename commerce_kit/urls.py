from django.urls import path

from . import views

app_name = "commerce_kit"

urlpatterns = [
    path("", views.dashboard_view, name="dashboard"),
    path("products/", views.products_view, name="products"),
    path("products/<int:pk>/toggle-public/", views.product_toggle_public_view, name="product_toggle_public"),
    path("products/<int:pk>/quick-stock/", views.product_quick_stock_view, name="product_quick_stock"),
    path("inventory/", views.inventory_view, name="inventory"),
    path("units/", views.units_view, name="units"),
    path("production/", views.production_kanban_view, name="production"),
    path("production/move/", views.production_move_view, name="production_move"),
    path("production/bundle/<int:bundle_id>/move/", views.production_bundle_move_view, name="production_bundle_move"),
    path("orders/", views.orders_view, name="orders"),
    path("analytics/", views.analytics_view, name="analytics"),
    path("discounts/", views.discounts_view, name="discounts"),
    path("orders/<int:pk>/finance/", views.order_to_finance_view, name="order_to_finance"),
    path("orders/<int:pk>/toggle-paid/", views.order_toggle_paid_view, name="order_toggle_paid"),
    path("orders/<int:pk>/invoice/", views.order_invoice_view, name="order_invoice"),
    path("orders/<int:pk>/delivery-note/", views.order_delivery_note_view, name="order_delivery_note"),
    path("orders/<int:pk>/dunning/", views.order_dunning_view, name="order_dunning"),
    path("orders/<int:pk>/credit-note/", views.order_credit_note_view, name="order_credit_note"),
    path("orders/<int:pk>/label/", views.order_shipping_label_view, name="order_label"),
    path("orders/<int:pk>/to-production/", views.order_to_production_view, name="order_to_production"),
    path("shop/", views.public_shop_view, name="shop"),
    path("cart/summary/", views.cart_summary_view, name="cart_summary"),
    path("cart/add/<int:product_id>/", views.cart_add_view, name="cart_add"),
    path("cart/add-bundle/<int:product_id>/", views.cart_add_bundle_view, name="cart_add_bundle"),
    path("cart/update/<int:product_id>/", views.cart_update_view, name="cart_update"),
    path("cart/remove/<int:product_id>/", views.cart_remove_view, name="cart_remove"),
    path("cart/coupon/", views.cart_apply_coupon_view, name="cart_apply_coupon"),
    path("cart/coupon/remove/", views.cart_remove_coupon_view, name="cart_remove_coupon"),
    path("checkout/", views.checkout_submit_view, name="checkout_submit"),
    path("settings/", views.settings_view, name="settings"),
]
