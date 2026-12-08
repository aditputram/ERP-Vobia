from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from master_data.models import UUIDTimestampedModel


class Collection(UUIDTimestampedModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        DOCUMENT_APPROVAL = "DOCUMENT_APPROVAL", "Approval Dokumen"
        READY_FOR_DEVELOPMENT = "READY_FOR_DEVELOPMENT", "Siap Development"
        DEVELOPMENT = "DEVELOPMENT", "Development"
        FINAL_DEVELOPMENT = "FINAL_DEVELOPMENT", "Final Development"
        MARKETING_REVIEW = "MARKETING_REVIEW", "Marketing Review"
        COMMERCIAL_APPROVED = "COMMERCIAL_APPROVED", "Commercial Approved"

    code = models.CharField(max_length=80, unique=True)
    name = models.CharField(max_length=180)
    objective = models.TextField(blank=True)
    target_launch_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_collections_created",
    )
    handed_over_at = models.DateTimeField(null=True, blank=True)
    handed_over_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_collections_handed_over",
    )
    marketing_previewed_at = models.DateTimeField(null=True, blank=True)
    marketing_previewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_collections_previewed_to_marketing",
    )
    development_started_at = models.DateTimeField(null=True, blank=True)
    development_started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_collections_development_started",
    )
    commercial_approved_at = models.DateTimeField(null=True, blank=True)
    commercial_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_collections_commercially_approved",
    )

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.code} · {self.name}"


class DesignAsset(UUIDTimestampedModel):
    class Category(models.TextChoices):
        OUTER = "outer", "Outer"
        SHIRT = "shirt", "Shirt"
        T_SHIRT = "t-shirt", "T-Shirt"
        PANTS = "pants", "Pants"
        HEADWEAR = "headwear", "Headwear"
        SANDALS = "sandals", "Sandals"
        BAG = "bag", "Bag"
        ACCESSORIES = "accessories", "Accessories"

    image = models.FileField(upload_to="rnd/designing/")
    original_name = models.CharField(max_length=255)
    category = models.CharField(max_length=16, choices=Category.choices, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_designs_uploaded",
    )
    recommended_at = models.DateTimeField(null=True, blank=True)
    recommended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_designs_recommended",
    )

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return self.original_name


class DesignAssetComment(UUIDTimestampedModel):
    design = models.ForeignKey(DesignAsset, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_design_comments",
    )
    body = models.TextField(max_length=2000)

    class Meta:
        ordering = ("created_at",)


class RndNotification(UUIDTimestampedModel):
    class Module(models.TextChoices):
        SALES = "sales", "Sales"
        OPERATION = "operation", "Operation"
        RND = "rnd", "R&D"
        MARKETING = "marketing", "Marketing"
        FINANCE = "finance", "Finance"
        HRGA = "hrga", "HRGA"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="rnd_notifications",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_notifications_created",
    )
    source_key = models.CharField(max_length=140)
    module = models.CharField(max_length=20, choices=Module.choices, default=Module.RND, db_index=True)
    title = models.CharField(max_length=180)
    message = models.CharField(max_length=360)
    target_url = models.CharField(max_length=500)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("recipient", "source_key"),
                name="rnd_unique_notification_source_user",
            )
        ]


class DevelopmentProduct(UUIDTimestampedModel):
    class DocumentStatus(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Menunggu Approval"
        REJECTED = "REJECTED", "Rejected"
        APPROVED = "APPROVED", "Approved"
        REVISION_REQUESTED = "REVISION_REQUESTED", "Revisi Diminta"

    class Status(models.TextChoices):
        CONCEPT = "CONCEPT", "Concept"
        SAMPLING = "SAMPLING", "Sampling"
        REVISION = "REVISION", "Revision"
        COSTING = "COSTING", "Costing"
        FINAL_APPROVED = "FINAL_APPROVED", "Final R&D"

    class DevelopmentStage(models.TextChoices):
        NOT_STARTED = "NOT_STARTED", "Belum Dimulai"
        MATERIAL_PURCHASE = "MATERIAL_PURCHASE", "Pembelian Material Development"
        SAMPLING = "SAMPLING", "Sampling"
        PROTOTYPE = "PROTOTYPE", "Prototype"
        RESAMPLING = "RESAMPLING", "Resampling"
        FINAL = "FINAL", "Final Development"

    collection = models.ForeignKey(Collection, on_delete=models.PROTECT, related_name="products")
    working_code = models.CharField(max_length=100)
    name = models.CharField(max_length=180)
    category = models.CharField(max_length=100, blank=True)
    product_story = models.TextField(blank=True)
    target_customer = models.TextField(blank=True)
    target_retail_price = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    estimated_cogs = models.DecimalField(
        max_digits=18,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    final_sample_url = models.URLField(blank=True)
    material_provided_by_vendor = models.BooleanField(default=False, db_default=False)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.CONCEPT)
    development_stage = models.CharField(
        max_length=30,
        choices=DevelopmentStage.choices,
        default=DevelopmentStage.NOT_STARTED,
    )
    prototype_number = models.PositiveSmallIntegerField(default=0)
    notes = models.TextField(blank=True)
    product_cover = models.FileField(upload_to="rnd/product_covers/", blank=True)
    mockup = models.FileField(upload_to="rnd/mockups/", blank=True)
    technical_drawing = models.FileField(upload_to="rnd/technical_drawings/", blank=True)
    document_status = models.CharField(
        max_length=20,
        choices=DocumentStatus.choices,
        default=DocumentStatus.DRAFT,
    )
    document_revision = models.PositiveSmallIntegerField(default=0)
    submitted_document = models.FileField(upload_to="rnd/submitted_documents/", blank=True)
    approved_document = models.FileField(upload_to="rnd/approved_documents/", blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_products_submitted",
    )
    rnd_approved_at = models.DateTimeField(null=True, blank=True)
    rnd_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_products_approved",
    )

    class Meta:
        ordering = ("created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("collection", "working_code"),
                name="rnd_unique_working_code_per_collection",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        development_stage__in=(
                            "NOT_STARTED",
                            "MATERIAL_PURCHASE",
                            "SAMPLING",
                        ),
                        prototype_number=0,
                    )
                    | Q(
                        development_stage__in=("PROTOTYPE", "RESAMPLING", "FINAL"),
                        prototype_number__gte=1,
                    )
                ),
                name="rnd_development_stage_prototype_number_rule",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def development_stage_label(self):
        if self.development_stage == self.DevelopmentStage.PROTOTYPE and self.prototype_number:
            return f"Prototype {self.prototype_number}"
        if self.development_stage == self.DevelopmentStage.RESAMPLING:
            return f"Resampling menuju Prototype {self.prototype_number + 1}"
        return self.get_development_stage_display()


class DevelopmentProductDocumentRevision(UUIDTimestampedModel):
    class Status(models.TextChoices):
        SUBMITTED = "SUBMITTED", "Menunggu Approval"
        REJECTED = "REJECTED", "Rejected"
        APPROVED = "APPROVED", "Approved"
        REVISION_REQUESTED = "REVISION_REQUESTED", "Revisi Diminta"

    class RevisionTarget(models.TextChoices):
        MOCKUP = "MOCKUP", "Mockup"
        TECHNICAL_DRAWING = "TECHNICAL_DRAWING", "Technical Drawing"
        BILL_OF_MATERIAL = "BILL_OF_MATERIAL", "Bill of Material"
        BOTH = "BOTH", "Mockup dan Technical Drawing"

    product = models.ForeignKey(
        DevelopmentProduct,
        on_delete=models.CASCADE,
        related_name="document_revisions",
    )
    revision = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices)
    submitted_document = models.FileField(upload_to="rnd/document_revisions/submitted/")
    approved_document = models.FileField(upload_to="rnd/document_revisions/approved/", blank=True)
    submitted_at = models.DateTimeField()
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_document_revisions_submitted",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_document_revisions_approved",
    )
    revision_requested_at = models.DateTimeField(null=True, blank=True)
    revision_note = models.TextField(blank=True)
    revision_target = models.CharField(
        max_length=30,
        choices=RevisionTarget.choices,
        blank=True,
    )
    revision_requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_document_revisions_requested",
    )

    class Meta:
        ordering = ("revision",)
        constraints = [
            models.UniqueConstraint(
                fields=("product", "revision"),
                name="rnd_unique_document_revision_per_product",
            )
        ]

    def __str__(self):
        return f"{self.product} · Rev {self.revision:03d}"


class DevelopmentProductMaterial(UUIDTimestampedModel):
    product = models.ForeignKey(
        DevelopmentProduct,
        on_delete=models.CASCADE,
        related_name="materials",
    )
    material = models.CharField(max_length=180)
    requirement = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(0.0001)],
    )
    eom = models.CharField(max_length=40)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("created_at",)

    def __str__(self):
        return f"{self.material} · {self.requirement} {self.eom}"


class DevelopmentProductStageDate(UUIDTimestampedModel):
    product = models.ForeignKey(
        DevelopmentProduct,
        on_delete=models.CASCADE,
        related_name="stage_dates",
    )
    stage_key = models.CharField(max_length=80)
    target_date = models.DateField(null=True, blank=True)
    actual_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    document_revision = models.PositiveSmallIntegerField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_development_stage_dates_updated",
    )

    class Meta:
        ordering = ("created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("product", "stage_key"),
                name="rnd_unique_stage_date_per_product",
            )
        ]

    def __str__(self):
        return f"{self.product} · {self.stage_key}"


class PrototypeSampleReport(UUIDTimestampedModel):
    class CheckStatus(models.TextChoices):
        OK = "OK", "OK"
        NEEDS_FIX = "NEEDS_FIX", "Perlu Perbaikan"
        NOT_APPLICABLE = "NA", "N/A"

    class Decision(models.TextChoices):
        FINAL = "FINAL", "Final Development"
        RESAMPLE = "RESAMPLE", "Resample required"

    ASPECTS = (
        ("construction", "Konstruksi", "Panel, jahitan, finishing"),
        ("fit", "Fit & spec", "Ukuran, proporsi, kenyamanan"),
        ("artwork", "Artwork", "Posisi, ukuran, hasil"),
        ("material", "Material & trims", "Bahan, warna, aksesori"),
    )

    stage = models.OneToOneField(
        DevelopmentProductStageDate,
        on_delete=models.CASCADE,
        related_name="sample_report",
    )
    product_type = models.CharField(max_length=120, blank=True)
    material = models.CharField(max_length=180, blank=True)
    size = models.CharField(max_length=80, blank=True)
    vendor = models.CharField(max_length=180, blank=True)
    received_date = models.DateField(null=True, blank=True)
    checking_date = models.DateField(null=True, blank=True)
    checked_by = models.CharField(max_length=150, blank=True)
    photo_reference = models.CharField(max_length=250, blank=True)
    checks = models.JSONField(default=dict, blank=True)
    proposed_decision = models.CharField(max_length=8, choices=Decision.choices, blank=True)


class DevelopmentProductStageAttachment(UUIDTimestampedModel):
    stage = models.ForeignKey(
        DevelopmentProductStageDate,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    image = models.FileField(upload_to="rnd/development_attachments/")
    original_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_development_stage_attachments_uploaded",
    )

    class Meta:
        ordering = ("created_at",)


class DevelopmentProductStageMaterial(UUIDTimestampedModel):
    stage = models.ForeignKey(
        DevelopmentProductStageDate,
        on_delete=models.CASCADE,
        related_name="purchased_materials",
    )
    material = models.CharField(max_length=180)
    purchase_price = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ("created_at",)


class MarketingRecommendation(UUIDTimestampedModel):
    class Decision(models.TextChoices):
        GO = "GO", "GO"
        REVISE = "REVISE", "Revise"
        HOLD = "HOLD", "Hold"
        DROP = "DROP", "Drop"

    product = models.OneToOneField(
        DevelopmentProduct,
        on_delete=models.PROTECT,
        related_name="marketing_recommendation",
    )
    recommendation = models.CharField(max_length=20, choices=Decision.choices)
    recommended_quantity = models.PositiveIntegerField(null=True, blank=True)
    rationale = models.TextField()
    recommended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_marketing_recommendations",
    )
    recommended_at = models.DateTimeField()
    official_decision = models.CharField(max_length=20, choices=Decision.choices, blank=True)
    official_quantity = models.PositiveIntegerField(null=True, blank=True)
    official_note = models.TextField(blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rnd_official_decisions",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("product__created_at",)
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(recommendation="GO", recommended_quantity__gt=0)
                    | (~Q(recommendation="GO") & Q(recommended_quantity__isnull=True))
                ),
                name="rnd_recommendation_go_quantity_rule",
            ),
            models.CheckConstraint(
                condition=(
                    Q(official_decision="", official_quantity__isnull=True)
                    | Q(official_decision="GO", official_quantity__gt=0)
                    | (
                        ~Q(official_decision__in=("", "GO"))
                        & Q(official_quantity__isnull=True)
                    )
                ),
                name="rnd_official_go_quantity_rule",
            ),
        ]

    def __str__(self):
        return f"{self.product} · {self.recommendation}"
