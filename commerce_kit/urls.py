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
    path("shop/", views.public_shop_view, name="shop"),
    path("settings/", views.settings_view, name="settings"),
]
