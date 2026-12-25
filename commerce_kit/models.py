from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


class CommerceSettings(models.Model):
    shop_title = models.CharField(max_length=140, default="Shop & Produkte")
    currency_symbol = models.CharField(max_length=8, default="€")
    default_vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("19.00"))
    default_shipping_cost = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("4.90"))
    free_shipping_from = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, default=Decimal("50.00"))

    # Modular feature toggles (industry-neutral)
    enable_inventory = models.BooleanField(default=True)
    enable_unit_tracking = models.BooleanField(default=True)
    enable_orders = models.BooleanField(default=True)
    enable_production = models.BooleanField(default=True)
    enable_shipping = models.BooleanField(default=True)
    enable_shop = models.BooleanField(default=True)

    # Sender / invoice details
    sender_name = models.CharField(max_length=160, blank=True, default="")
    sender_tagline = models.CharField(max_length=180, blank=True, default="")
    sender_address = models.TextField(blank=True, default="")
    sender_email = models.EmailField(blank=True, default="")
    sender_phone = models.CharField(max_length=60, blank=True, default="")
    managing_director = models.CharField(max_length=120, blank=True, default="")
    commercial_register = models.CharField(max_length=120, blank=True, default="")
    tax_id = models.CharField(max_length=64, blank=True, default="")
    invoice_footer_note = models.TextField(blank=True, default="")

    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return self.shop_title


class ProductCategory(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    color_state = models.PositiveSmallIntegerField(default=1)
    icon = models.CharField(max_length=40, blank=True, default="bi-box-seam")
    position = models.PositiveIntegerField(default=10, db_index=True)

    class Meta:
        ordering = ["position", "name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name) or "kategorie"
            cand, idx = base, 2
            while ProductCategory.objects.filter(slug=cand).exclude(pk=self.pk).exists():
                cand = f"{base}-{idx}"
                idx += 1
            self.slug = cand
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Product(models.Model):
    category = models.ForeignKey(
        ProductCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="products",
    )
    title = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, unique=True, blank=True)
    sku = models.CharField(max_length=64, blank=True, default="", db_index=True)
    description = models.TextField(blank=True, default="")
    image = models.FileField(upload_to="commerce_kit/products/%Y/%m/", blank=True, null=True)
    media_asset = models.ForeignKey(
        "design_studio.MediaAsset",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    price_gross = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    cost_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("19.00"))
    stock_quantity = models.IntegerField(default=0)
    min_stock = models.PositiveIntegerField(default=0)
    SOURCING_CHOICES = [
        ("in_house", "Eigenfertigung"),
        ("supplier", "Lieferant / Zusatzprodukt"),
    ]

    storage_location = models.CharField(max_length=80, blank=True, default="")
    supplier_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    sourcing_type = models.CharField(max_length=20, choices=SOURCING_CHOICES, default="in_house", db_index=True)
    is_made_to_order = models.BooleanField(default=False)
    requires_coding = models.BooleanField(
        default=False,
        verbose_name="Codierung erforderlich (NFC/QR)",
        help_text="Aktivieren, wenn dieses Produkt im Fertigungs-Workflow codiert (z. B. NFC-Tag) werden muss.",
    )
    is_set_product = models.BooleanField(
        default=False,
        verbose_name="Set-Produkt",
        help_text="Wenn aktiv, ist dieses Produkt nur gemeinsam mit den Pflicht-Begleitprodukten bestellbar.",
    )
    required_bundle_products = models.ManyToManyField(
        "self",
        blank=True,
        symmetrical=False,
        related_name="bundle_of",
        verbose_name="Pflicht-Begleitprodukte",
        help_text="Diese Produkte werden beim Hinzufügen zum Warenkorb automatisch mitbestellt.",
    )
    track_units = models.BooleanField(default=False)
    is_public = models.BooleanField(default=True, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    position = models.PositiveIntegerField(default=10, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "title", "id"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title) or "produkt"
            cand, idx = base, 2
            while Product.objects.filter(slug=cand).exclude(pk=self.pk).exists():
                cand = f"{base}-{idx}"
                idx += 1
            self.slug = cand
        super().save(*args, **kwargs)

    @property
    def resolved_image_url(self) -> str:
        if self.media_asset_id:
            try:
                if self.media_asset and self.media_asset.url:
                    return self.media_asset.url
            except Exception:
                pass
        if self.image:
            try:
                return self.image.url
            except Exception:
                pass
        return ""

    @property
    def is_low_stock(self) -> bool:
        return self.min_stock > 0 and self.stock_quantity <= self.min_stock

    def __str__(self):
        return f"{self.title} ({self.sku})" if self.sku else self.title


class StockMovement(models.Model):
    MOVEMENT_CHOICES = [
        ("in", "Wareneingang"),
        ("out", "Warenausgang"),
        ("production_in", "Fertigung Zugang"),
        ("production_out", "Fertigung Verbrauch"),
        ("reserve", "Reservierung"),
        ("adjust", "Inventur / Korrektur"),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="stock_movements")
    movement_type = models.CharField(max_length=20, choices=MOVEMENT_CHOICES, default="in", db_index=True)
    quantity = models.IntegerField(help_text="Positiv = Zugang, Negativ = Abgang")
    note = models.CharField(max_length=220, blank=True, default="")
    reference = models.CharField(max_length=80, blank=True, default="", db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="commerce_stock_movements",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.product.title}: {self.quantity:+d}"


class TrackedUnit(models.Model):
    """Optional per-unit tracking (serial number, NFC UID, QR code, unique piece)."""

    STATUS_CHOICES = [
        ("planned", "Geplant"),
        ("in_production", "In Fertigung"),
        ("in_stock", "Auf Lager"),
        ("reserved", "Reserviert"),
        ("sold", "Verkauft"),
        ("shipped", "Versendet"),
        ("defective", "Defekt / Ausschuss"),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="tracked_units")
    serial_code = models.CharField(max_length=120, unique=True, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="in_stock", db_index=True)
    batch_code = models.CharField(max_length=64, blank=True, default="", db_index=True)
    order_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    assigned_email = models.EmailField(blank=True, default="", db_index=True)
    production_job = models.ForeignKey(
        "ProductionJob",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tracked_units",
    )
    custom_data_json = models.JSONField(default=dict, blank=True)
    notes = models.CharField(max_length=240, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.serial_code} ({self.product.title})"


class Order(models.Model):
    STATUS_CHOICES = [
        ("new", "Neu"),
        ("paid", "Bezahlt"),
        ("in_production", "In Produktion"),
        ("ready_to_ship", "Versandbereit"),
        ("shipped", "Versendet"),
        ("completed", "Abgeschlossen"),
        ("cancelled", "Storniert"),
    ]

    order_number = models.CharField(max_length=40, unique=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="new", db_index=True)
    customer_ref = models.CharField(max_length=64, blank=True, default="", db_index=True)
    customer_name = models.CharField(max_length=160)
    customer_email = models.EmailField(blank=True, default="")
    shipping_address = models.TextField(blank=True, default="")
    billing_address = models.TextField(blank=True, default="")
    shipping_cost = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    discount_code = models.CharField(max_length=40, blank=True, default="")
    discount_amount = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    total_gross = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    payment_method = models.CharField(max_length=40, blank=True, default="Rechnung / Vorkasse")
    due_date = models.DateField(null=True, blank=True, db_index=True)
    is_paid = models.BooleanField(default=False, db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    payment_reference = models.CharField(max_length=120, blank=True, default="")
    dunning_level = models.PositiveSmallIntegerField(default=0)
    last_dunning_at = models.DateTimeField(null=True, blank=True)
    dunning_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    credit_note_number = models.CharField(max_length=40, blank=True, default="")
    finance_booked = models.BooleanField(default=False)
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if not self.due_date and not self.pk:
            self.due_date = timezone.localdate() + timedelta(days=14)
        super().save(*args, **kwargs)

    @property
    def is_overdue(self) -> bool:
        if self.is_paid or self.status == "cancelled" or not self.due_date:
            return False
        return self.due_date < timezone.localdate()

    @property
    def dunning_label(self) -> str:
        return {
            0: "Keine Mahnung",
            1: "Zahlungserinnerung",
            2: "1. Mahnung",
            3: "2. Mahnung (Letzte Frist)",
        }.get(self.dunning_level, f"{self.dunning_level}. Mahnung")

    @property
    def total_with_dunning(self) -> Decimal:
        return ((self.total_gross or Decimal("0.00")) + (self.dunning_fee or Decimal("0.00"))).quantize(Decimal("0.01"))

    def recalculate_total(self, save: bool = True) -> Decimal:
        items_sum = sum((i.line_total for i in self.items.all()), Decimal("0.00"))
        self.total_gross = max(Decimal("0.00"), items_sum + (self.shipping_cost or Decimal("0.00")) - (self.discount_amount or Decimal("0.00")))
        if save:
            self.save(update_fields=["total_gross"])
        return self.total_gross

    def __str__(self):
        return f"{self.order_number} · {self.customer_name}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.SET_NULL, related_name="order_items")
    product_title = models.CharField(max_length=160)
    sku = models.CharField(max_length=64, blank=True, default="")
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    line_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    def save(self, *args, **kwargs):
        self.line_total = (Decimal(self.quantity or 0) * (self.unit_price or Decimal("0.00"))).quantize(Decimal("0.01"))
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.quantity}× {self.product_title}"


class ProductionStage(models.Model):
    ROLE_CHOICES = [
        ("supplier_ordered", "Beim Lieferanten bestellt"),
        ("queue", "Warteschlange / Bestellt"),
        ("production", "In Fertigung / Produziert"),
        ("nfc_coded", "NFC Codiert / Programmiert"),
        ("qa", "Qualitätsprüfung"),
        ("packing", "Verpackt / Versandbereit"),
        ("shipped", "Versendet"),
        ("delivered", "Geliefert / Archiv"),
        ("custom", "Benutzerdefiniert"),
    ]

    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    color_state = models.PositiveSmallIntegerField(default=1)
    position = models.PositiveIntegerField(default=10, db_index=True)
    stage_role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="custom", db_index=True)
    is_done_stage = models.BooleanField(default=False)

    class Meta:
        ordering = ["position", "id"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name) or "stufe"
            cand, idx = base, 2
            while ProductionStage.objects.filter(slug=cand).exclude(pk=self.pk).exists():
                cand = f"{base}-{idx}"
                idx += 1
            self.slug = cand
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class ProductionJob(models.Model):
    PRIORITY_CHOICES = [
        ("low", "Niedrig"),
        ("normal", "Normal"),
        ("high", "Hoch"),
        ("urgent", "Dringend"),
    ]

    job_number = models.CharField(max_length=40, unique=True)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="production_jobs")
    stage = models.ForeignKey(ProductionStage, on_delete=models.PROTECT, related_name="jobs")
    order = models.ForeignKey(Order, null=True, blank=True, on_delete=models.SET_NULL, related_name="production_jobs")
    quantity = models.PositiveIntegerField(default=1)
    priority = models.CharField(max_length=16, choices=PRIORITY_CHOICES, default="normal")
    due_date = models.DateField(null=True, blank=True)
    assignee_ref = models.CharField(max_length=64, blank=True, default="")
    assignee_name = models.CharField(max_length=140, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    position = models.PositiveIntegerField(default=10, db_index=True)
    stock_booked = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "-created_at", "id"]

    def __str__(self):
        return f"{self.job_number}: {self.quantity}× {self.product.title}"


class ProductionBundle(models.Model):
    """Fasst alle Fertigungsaufträge (ProductionJobs) einer Set-Bestellung zusammen."""

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="production_bundles")
    set_product = models.ForeignKey(
        Product,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="production_bundles",
    )
    label = models.CharField(max_length=200)
    jobs = models.ManyToManyField(ProductionJob, blank=True, related_name="bundles")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    @property
    def current_stage(self) -> ProductionStage | None:
        """Status des am weitesten zurückliegenden Jobs (schwächstes Glied)."""
        stages = [j.stage for j in self.jobs.select_related("stage").all() if j.stage_id]
        if not stages:
            return None
        return min(stages, key=lambda s: (s.position, s.id))

    @property
    def is_uniform(self) -> bool:
        stage_ids = set(self.jobs.values_list("stage_id", flat=True))
        return len(stage_ids) <= 1

    def __str__(self):
        return self.label


class Shipment(models.Model):
    STATUS_CHOICES = [
        ("pending", "Offen"),
        ("packed", "Verpackt"),
        ("shipped", "Versendet"),
        ("delivered", "Zugestellt"),
    ]

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="shipments")
    carrier = models.CharField(max_length=80, blank=True, default="DHL")
    tracking_number = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True)
    shipped_at = models.DateTimeField(null=True, blank=True)
    notes = models.CharField(max_length=240, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.order.order_number} · {self.carrier} ({self.get_status_display()})"


class DiscountCode(models.Model):
    DISCOUNT_TYPE_CHOICES = [
        ("percent", "Prozent (%)"),
        ("fixed", "Festbetrag (€)"),
    ]

    code = models.CharField(max_length=40, unique=True, db_index=True)
    title = models.CharField(max_length=140, blank=True, default="")
    discount_type = models.CharField(max_length=16, choices=DISCOUNT_TYPE_CHOICES, default="percent")
    value = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("10.00"))
    min_order_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    max_uses = models.PositiveIntegerField(null=True, blank=True)
    used_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_active", "-created_at", "-id"]

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        super().save(*args, **kwargs)

    def check_validity(self, subtotal: Decimal) -> tuple[bool, str]:
        if not self.is_active:
            return False, "Dieser Rabattcode ist deaktiviert."
        now = timezone.now()
        if self.valid_from and now < self.valid_from:
            return False, "Dieser Rabattcode ist noch nicht gültig."
        if self.valid_until and now > self.valid_until:
            return False, "Dieser Rabattcode ist abgelaufen."
        if self.max_uses is not None and self.used_count >= self.max_uses:
            return False, "Dieser Rabattcode wurde bereits maximal oft eingelöst."
        if self.min_order_amount and subtotal < self.min_order_amount:
            return False, f"Mindestbestellwert: {self.min_order_amount:.2f} €."
        return True, ""

    def is_valid_for(self, subtotal: Decimal) -> bool:
        ok, _ = self.check_validity(subtotal)
        return ok

    def calculate_discount(self, subtotal: Decimal) -> Decimal:
        if not self.is_valid_for(subtotal) or subtotal <= Decimal("0.00"):
            return Decimal("0.00")
        if self.discount_type == "percent":
            pct = max(Decimal("0.00"), min(Decimal("100.00"), self.value or Decimal("0.00")))
            raw = (subtotal * pct / Decimal("100.00")).quantize(Decimal("0.01"))
        else:
            raw = max(Decimal("0.00"), (self.value or Decimal("0.00")).quantize(Decimal("0.01")))
        return min(subtotal, raw)

    def __str__(self):
        suffix = "%" if self.discount_type == "percent" else "€"
        return f"{self.code} ({self.value}{suffix})"
