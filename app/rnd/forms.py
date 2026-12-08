from decimal import Decimal
from io import BytesIO
from pathlib import Path

from django import forms
from django.core.files.base import ContentFile
from django.forms import inlineformset_factory
from PIL import Image, ImageOps, UnidentifiedImageError

from config.image_files import ImageProcessingError, optimized_upload

from .models import (
    Collection,
    DesignAsset,
    DesignAssetComment,
    DevelopmentProduct,
    DevelopmentProductMaterial,
    DevelopmentProductStageMaterial,
    MarketingRecommendation,
    PrototypeSampleReport,
)


class DesignAssetForm(forms.ModelForm):
    category = forms.ChoiceField(
        label="Product Category",
        choices=[("", "Pilih kategori"), *DesignAsset.Category.choices],
    )

    FILE_MAX_BYTES = 10 * 1024 * 1024
    IMAGE_MAX_EDGE = 2400
    IMAGE_MAX_PIXELS = 40_000_000
    FILE_TYPES = {
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/webp": (b"RIFF",),
    }

    class Meta:
        model = DesignAsset
        fields = ("category", "image")
        labels = {"image": "Upload Foto Design"}
        help_texts = {"image": "JPG, PNG, atau WebP. Maksimal 10 MB."}
        widgets = {"image": forms.FileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp"})}

    def clean_image(self):
        uploaded = self.cleaned_data["image"]
        if uploaded.size > self.FILE_MAX_BYTES:
            raise forms.ValidationError("File maksimal 10 MB.")
        signatures = self.FILE_TYPES.get(uploaded.content_type, ())
        header = uploaded.read(12)
        uploaded.seek(0)
        if not signatures or not any(header.startswith(signature) for signature in signatures):
            raise forms.ValidationError("Foto harus berupa JPG, PNG, atau WebP yang valid.")
        if uploaded.content_type == "image/webp" and header[8:12] != b"WEBP":
            raise forms.ValidationError("File WebP tidak valid.")
        try:
            with Image.open(uploaded) as source:
                if source.width * source.height > self.IMAGE_MAX_PIXELS:
                    raise forms.ValidationError("Resolusi foto terlalu besar untuk diproses.")
                image = ImageOps.exif_transpose(source)
                image.thumbnail((self.IMAGE_MAX_EDGE, self.IMAGE_MAX_EDGE), Image.Resampling.LANCZOS)
                has_alpha = image.mode in {"RGBA", "LA"} or "transparency" in image.info
                image = image.convert("RGBA" if has_alpha else "RGB")
                output = BytesIO()
                image.save(output, "WEBP", quality=82, method=6)
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
            raise forms.ValidationError("Foto tidak dapat diproses sebagai gambar yang valid.")
        return ContentFile(output.getvalue(), name=f"{Path(uploaded.name).stem[:220]}.webp")


class DesignAssetCommentForm(forms.ModelForm):
    class Meta:
        model = DesignAssetComment
        fields = ("body",)
        labels = {"body": "Notes / Komentar"}
        widgets = {
            "body": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Tulis masukan untuk Design ini..."}
            )
        }


class CollectionForm(forms.ModelForm):
    class Meta:
        model = Collection
        fields = ("code", "name", "objective")
        labels = {
            "code": "Collection Code",
            "name": "Collection Name",
            "objective": "Tujuan Collection",
        }
        help_texts = {
            "objective": "Contoh: Membuat koleksi tas kerja perempuan yang ringan, rapi, dan terjangkau.",
        }
        widgets = {
            "objective": forms.Textarea(
                attrs={
                    "rows": 4,
                    "placeholder": "Jelaskan tujuan utama dan kebutuhan pelanggan yang ingin dijawab.",
                }
            ),
        }

    def clean_code(self):
        return self.cleaned_data["code"].strip().upper()


class DevelopmentProductForm(forms.ModelForm):
    FILE_MAX_BYTES = 10 * 1024 * 1024
    FILE_TYPES = {
        "application/pdf": (b"%PDF",),
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/webp": (b"RIFF",),
    }

    class Meta:
        model = DevelopmentProduct
        fields = (
            "name",
            "category",
            "product_cover",
            "mockup",
            "technical_drawing",
        )
        labels = {
            "name": "Nama Product",
            "product_cover": "Upload Product Cover",
            "mockup": "Upload Mockup",
            "technical_drawing": "Upload Technical Drawing",
        }
        help_texts = {
            "product_cover": "JPG, PNG, atau WebP. Maksimal 10 MB.",
            "mockup": "PDF, JPG, PNG, atau WebP. Maksimal 10 MB.",
            "technical_drawing": "PDF, JPG, PNG, atau WebP. Maksimal 10 MB.",
        }
        widgets = {
            "product_cover": forms.FileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp"}),
            "mockup": forms.FileInput(attrs={"accept": ".pdf,.jpg,.jpeg,.png,.webp"}),
            "technical_drawing": forms.FileInput(attrs={"accept": ".pdf,.jpg,.jpeg,.png,.webp"}),
        }

    def _clean_file(self, field_name, *, image_only=False):
        uploaded = self.cleaned_data.get(field_name)
        if not uploaded or not hasattr(uploaded, "content_type"):
            return uploaded
        if uploaded.size > self.FILE_MAX_BYTES:
            raise forms.ValidationError("File maksimal 10 MB.")
        if image_only and uploaded.content_type not in {"image/jpeg", "image/png", "image/webp"}:
            raise forms.ValidationError("Product Cover harus berupa JPG, PNG, atau WebP.")
        signatures = self.FILE_TYPES.get(uploaded.content_type, ())
        header = uploaded.read(12)
        uploaded.seek(0)
        if not signatures or not any(header.startswith(signature) for signature in signatures):
            raise forms.ValidationError("File harus berupa PDF, JPG, PNG, atau WebP yang valid.")
        if uploaded.content_type == "image/webp" and header[8:12] != b"WEBP":
            raise forms.ValidationError("File WebP tidak valid.")
        return uploaded

    def clean_mockup(self):
        return self._clean_file("mockup")

    def clean_technical_drawing(self):
        return self._clean_file("technical_drawing")

    def clean_product_cover(self):
        uploaded = self._clean_file("product_cover", image_only=True)
        if not uploaded or not hasattr(uploaded, "content_type"):
            return uploaded
        try:
            return optimized_upload(uploaded)
        except ImageProcessingError as exc:
            raise forms.ValidationError(str(exc)) from exc


def _clean_development_image(uploaded):
    if uploaded.size > 10 * 1024 * 1024:
        raise forms.ValidationError("Gambar maksimal 10 MB.")
    signatures = {
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/webp": (b"RIFF",),
    }.get(uploaded.content_type, ())
    header = uploaded.read(12)
    uploaded.seek(0)
    if not signatures or not any(header.startswith(signature) for signature in signatures):
        raise forms.ValidationError("Gambar harus berupa JPG, PNG, atau WebP yang valid.")
    if uploaded.content_type == "image/webp" and header[8:12] != b"WEBP":
        raise forms.ValidationError("File WebP tidak valid.")
    try:
        return optimized_upload(uploaded)
    except ImageProcessingError as exc:
        raise forms.ValidationError(str(exc)) from exc


class DevelopmentStageDateForm(forms.Form):
    target_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    actual_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 4}))
    image = forms.FileField(
        required=False,
        widget=forms.FileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp"}),
    )

    def clean_image(self):
        uploaded = self.cleaned_data.get("image")
        return _clean_development_image(uploaded) if uploaded else None


class PrototypePhotoInput(forms.FileInput):
    allow_multiple_selected = True


class PrototypeSampleReportForm(forms.ModelForm):
    photos = forms.Field(
        label="Attach Foto",
        required=False,
        widget=PrototypePhotoInput(attrs={"accept": ".jpg,.jpeg,.png,.webp"}),
        help_text="JPG, PNG, atau WebP. Maksimal 8 foto sekali simpan dan 10 MB per foto.",
    )

    class Meta:
        model = PrototypeSampleReport
        fields = (
            "product_type", "material", "size", "vendor", "received_date",
            "checking_date", "checked_by", "photo_reference", "proposed_decision",
        )
        labels = {
            "product_type": "Product Type",
            "material": "Material",
            "size": "Size",
            "vendor": "Vendor",
            "received_date": "Received Date",
            "checking_date": "Checking Date",
            "checked_by": "Checked By",
            "photo_reference": "Referensi foto / folder",
            "proposed_decision": "Usulan keputusan",
        }
        widgets = {
            "received_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "checking_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.aspect_rows = []
        for key, label, description in PrototypeSampleReport.ASPECTS:
            check = self.instance.checks.get(key, {})
            status_name = f"{key}_status"
            findings_name = f"{key}_findings"
            self.fields[status_name] = forms.ChoiceField(
                label=f"Status {label}",
                choices=[("", "Pilih status"), *PrototypeSampleReport.CheckStatus.choices],
                required=False,
                initial=check.get("status", ""),
                widget=forms.Select(attrs={"aria-label": f"Status {label}"}),
            )
            self.fields[findings_name] = forms.CharField(
                label=f"Temuan {label}",
                required=False,
                max_length=1800,
                initial=check.get("findings", ""),
                widget=forms.Textarea(attrs={"rows": 3, "aria-label": f"Temuan {label}"}),
            )
            self.aspect_rows.append((label, description, self[status_name], self[findings_name]))

    def clean_photos(self):
        uploads = self.cleaned_data["photos"] or []
        if len(uploads) > 8:
            raise forms.ValidationError("Maksimal 8 foto sekali simpan.")
        return [
            (photo.name, _clean_development_image(photo))
            for photo in uploads
        ]

    def save(self, commit=True):
        self.instance.checks = {
            key: {
                "status": self.cleaned_data[f"{key}_status"],
                "findings": self.cleaned_data[f"{key}_findings"],
            }
            for key, _label, _description in PrototypeSampleReport.ASPECTS
        }
        return super().save(commit=commit)


class DevelopmentStageMaterialForm(forms.ModelForm):
    class Meta:
        model = DevelopmentProductStageMaterial
        fields = ("material", "purchase_price")
        labels = {"material": "Material", "purchase_price": "Harga Beli"}
        widgets = {
            "material": forms.TextInput(attrs={"placeholder": "Nama material"}),
            "purchase_price": forms.NumberInput(attrs={"min": "0", "step": "1"}),
        }


class DevelopmentProductMaterialForm(forms.ModelForm):
    requirement = forms.DecimalField(
        label="Kebutuhan",
        max_digits=12,
        decimal_places=1,
        min_value=Decimal("0.1"),
        widget=forms.NumberInput(
            attrs={"min": "0.1", "step": "0.1", "inputmode": "decimal", "placeholder": "0.0"}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound and self.instance.pk and self.instance.requirement is not None:
            self.initial["requirement"] = self.instance.requirement.quantize(Decimal("0.1"))

    class Meta:
        model = DevelopmentProductMaterial
        fields = ("material", "requirement", "eom", "notes")
        labels = {
            "material": "Material",
            "requirement": "Kebutuhan",
            "eom": "EOM / Satuan",
            "notes": "Notes",
        }
        widgets = {
            "material": forms.TextInput(attrs={"placeholder": "Contoh: Canvas 12 oz"}),
            "eom": forms.TextInput(attrs={"placeholder": "Contoh: meter, pcs, gram"}),
            "notes": forms.TextInput(attrs={"placeholder": "Catatan material"}),
        }


DevelopmentProductMaterialFormSet = inlineformset_factory(
    DevelopmentProduct,
    DevelopmentProductMaterial,
    form=DevelopmentProductMaterialForm,
    extra=1,
    can_delete=True,
)


class MarketingRecommendationForm(forms.ModelForm):
    class Meta:
        model = MarketingRecommendation
        fields = ("recommendation", "recommended_quantity", "rationale")
        widgets = {"rationale": forms.Textarea(attrs={"rows": 5})}

    def clean(self):
        data = super().clean()
        if data.get("recommendation") == MarketingRecommendation.Decision.GO:
            if not data.get("recommended_quantity"):
                self.add_error("recommended_quantity", "Quantity wajib diisi untuk rekomendasi GO.")
        else:
            data["recommended_quantity"] = None
        return data


class OfficialDecisionForm(forms.ModelForm):
    class Meta:
        model = MarketingRecommendation
        fields = ("official_decision", "official_quantity", "official_note")
        labels = {
            "official_decision": "Official Decision",
            "official_quantity": "Approved Quantity",
            "official_note": "Approval Note",
        }
        widgets = {"official_note": forms.Textarea(attrs={"rows": 5})}

    def clean(self):
        data = super().clean()
        if not data.get("official_decision"):
            self.add_error("official_decision", "Official Decision wajib dipilih.")
        elif data.get("official_decision") == MarketingRecommendation.Decision.GO:
            if not data.get("official_quantity"):
                self.add_error("official_quantity", "Approved Quantity wajib diisi untuk GO.")
        else:
            data["official_quantity"] = None
        return data
