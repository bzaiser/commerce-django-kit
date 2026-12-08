from django.urls import path

from . import views

app_name = "commerce_kit"

urlpatterns = [
    path("", views.dashboard_view, name="dashboard"),
    path("products/", views.products_view, name="products"),
    path("inventory/", views.inventory_view, name="inventory"),
    path("units/", views.units_view, name="units"),
    path("production/", views.production_kanban_view, name="production"),
    path("production/move/", views.production_move_view, name="production_move"),
    path("orders/", views.orders_view, name="orders"),
    path("orders/<int:pk>/finance/", views.order_to_finance_view, name="order_to_finance"),
    path("orders/<int:pk>/invoice/", views.order_invoice_view, name="order_invoice"),
    path("orders/<int:pk>/label/", views.order_shipping_label_view, name="order_label"),
    path("orders/<int:pk>/to-production/", views.order_to_production_view, name="order_to_production"),
    path("shop/", views.public_shop_view, name="shop"),
    path("settings/", views.settings_view, name="settings"),
]
