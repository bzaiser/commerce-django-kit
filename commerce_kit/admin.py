from django.contrib import admin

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

admin.site.register(CommerceSettings)
admin.site.register(DiscountCode)
admin.site.register(ProductCategory)
admin.site.register(Product)
admin.site.register(StockMovement)
admin.site.register(TrackedUnit)
admin.site.register(Order)
admin.site.register(OrderItem)
admin.site.register(ProductionStage)
admin.site.register(ProductionJob)
admin.site.register(ProductionBundle)
admin.site.register(Shipment)
