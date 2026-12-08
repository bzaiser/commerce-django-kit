from django.apps import AppConfig


class CommerceKitConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "commerce_kit"
    verbose_name = "Commerce, Lager, Produktion & Shop Kit"

    def ready(self):
        try:
            from notify_kit.registry import register_notification_topic
        except Exception:
            return
        register_notification_topic(
            key="commerce.order_new",
            label="Neue Bestellung / Auftrag",
            description="Informiert Mitarbeiter über neu eingegangene Shop- oder Kundenbestellungen.",
            icon="bi-bag-check",
            default_enabled=True,
            staff_only=True,
        )
        register_notification_topic(
            key="commerce.low_stock",
            label="Mindestbestand unterschritten",
            description="Warnt, wenn der Lagerbestand eines Produkts den Mindestbestand unterschreitet.",
            icon="bi-box-seam",
            default_enabled=True,
            staff_only=True,
        )
