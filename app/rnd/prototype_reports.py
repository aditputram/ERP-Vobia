from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image as PdfImage
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .models import PrototypeSampleReport


PAGE_WIDTH, PAGE_HEIGHT = landscape(A4)
MARGIN = 24
LEFT_WIDTH = 505
FINDINGS_WIDTH = LEFT_WIDTH - 208
RIGHT_X = MARGIN + LEFT_WIDTH + 24
RIGHT_WIDTH = PAGE_WIDTH - RIGHT_X - MARGIN
GRAY = colors.HexColor("#EBEBEB")
LINE = colors.HexColor("#A4A4A4")
LOGO_PATH = Path(__file__).resolve().parents[1] / "static" / "img" / "logo-vobia.png"
BODY = ParagraphStyle("PrototypeReport", fontName="Helvetica", fontSize=9.5, leading=12)
SMALL = ParagraphStyle("PrototypeSmall", parent=BODY, fontSize=8, leading=10)


def _text(value, style=BODY):
    return Paragraph(escape(str(value or "-")).replace("\n", "<br/>"), style)


def _field(label, value):
    return Paragraph(f"<b>{label}</b><br/>{escape(str(value or '-'))}", BODY)


def _date_label(value):
    return value.strftime("%d %b %Y") if value else ""


def _finding_parts(value):
    paragraph = _text(value)
    width = FINDINGS_WIDTH - 12
    while paragraph.wrap(width, 132)[1] > 132:
        first, paragraph = paragraph.split(width, 132)
        yield first
    yield paragraph


def _read_photo(attachment):
    try:
        with attachment.image.open("rb") as stored, Image.open(stored) as image:
            image.thumbnail((1200, 1200))
            if "A" in image.getbands():
                background = Image.new("RGB", image.size, "white")
                background.paste(image, mask=image.getchannel("A"))
            else:
                background = image.convert("RGB")
            output = BytesIO()
            background.save(output, format="JPEG", quality=85)
            output.seek(0)
            return output
    except OSError:
        return None


def build_prototype_sample_pdf(
    *, product, report, prototype_number, revision_label, approved_by, official_decision, attachments,
):
    width = PAGE_WIDTH - 2 * MARGIN
    meta = Table([
        [_field("Collection", product.collection.name), _field("Article", product.name),
         _field("Received Date", _date_label(report.received_date)), _field("Approved By", approved_by)],
        [_field("Category", product.category), _field("Material", report.material),
         _field("Checking Date", _date_label(report.checking_date)), ""],
        [_field("Product Type", report.product_type), _field("Size", report.size),
         _field("Prototype", prototype_number), ""],
        [_field("Vendor", report.vendor), _field("MDR Rev", revision_label),
         _field("Checked By", report.checked_by), ""],
    ], colWidths=[width * part for part in (0.30, 0.30, 0.25, 0.15)])
    meta.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("SPAN", (3, 0), (3, 2)),
        ("SPAN", (2, 3), (3, 3)),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("GRID", (0, 0), (-1, -1), 0.5, LINE),
    ]))
    _, meta_height = meta.wrap(width, PAGE_HEIGHT)
    meta_top = PAGE_HEIGHT - 66
    report_top = meta_top - meta_height - 18
    with Image.open(LOGO_PATH) as source:
        alpha = source.convert("RGBA").getchannel("A")
        alpha = alpha.crop(alpha.getbbox())
        white_logo = Image.new("RGBA", alpha.size, "white")
        white_logo.putalpha(alpha)
        logo = ImageReader(white_logo)

    def draw_header(canvas, doc):
        canvas.setFillColor(colors.black)
        canvas.rect(MARGIN, PAGE_HEIGHT - 54, width, 32, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 18)
        canvas.drawString(MARGIN + 9, PAGE_HEIGHT - 44, "PROTOTYPE SAMPLE REPORT")
        canvas.drawImage(logo, PAGE_WIDTH - MARGIN - 111, PAGE_HEIGHT - 51, 102, 26,
                         preserveAspectRatio=True, anchor="c", mask="auto")
        meta.drawOn(canvas, MARGIN, meta_top - meta_height)
        canvas.setFillColor(colors.HexColor("#545454"))
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(PAGE_WIDTH - MARGIN, 19, f"Halaman {doc.page}")

    def draw_right_panel(canvas, doc):
        draw_header(canvas, doc)
        y = report_top

        def section(title):
            nonlocal y
            y -= 19
            canvas.setFillColor(GRAY)
            canvas.rect(RIGHT_X, y, RIGHT_WIDTH, 19, stroke=0, fill=1)
            canvas.setFillColor(colors.black)
            canvas.setFont("Helvetica-Bold", 10)
            canvas.drawString(RIGHT_X + 7, y + 6, title)

        def paragraph_block(paragraph, padding=8):
            nonlocal y
            _, height = paragraph.wrap(RIGHT_WIDTH - 2 * padding, PAGE_HEIGHT)
            y -= height + padding
            paragraph.drawOn(canvas, RIGHT_X + padding, y)
            y -= padding

        section("FOTO")
        photo_width = RIGHT_WIDTH / 2
        photo_height = 105
        y -= photo_height
        for index in range(2):
            x = RIGHT_X + index * photo_width
            canvas.setStrokeColor(LINE)
            canvas.rect(x, y, photo_width, photo_height, stroke=1, fill=0)
            if index < len(attachments):
                photo = _read_photo(attachments[index])
                if photo:
                    canvas.drawImage(ImageReader(photo), x + 3, y + 3, photo_width - 6, photo_height - 6,
                                     preserveAspectRatio=True, anchor="c")
                else:
                    canvas.setFont("Helvetica", 8)
                    canvas.drawCentredString(x + photo_width / 2, y + 50, "Foto tidak tersedia")
        paragraph_block(_field("Referensi foto / folder", report.photo_reference))
        section("KEPUTUSAN & TINDAK LANJUT")
        decision = official_decision or (
            f"Usulan: {report.get_proposed_decision_display()}" if report.proposed_decision else "-"
        )
        paragraph_block(_text(decision))
        paragraph_block(Paragraph(
            "Final Development: lanjut proses berikutnya<br/>Resample required: wajib sample ulang", SMALL,
        ))

    labels = dict(PrototypeSampleReport.CheckStatus.choices)
    rows = [[Paragraph(f"<b>{title}</b>", BODY) for title in (
        "ASPEK", "STATUS", "TEMUAN &amp; INSTRUKSI PERBAIKAN",
    )]]
    for key, label, description in PrototypeSampleReport.ASPECTS:
        check = report.checks.get(key, {})
        for index, findings in enumerate(_finding_parts(check.get("findings"))):
            aspect = f"{label} (lanjutan)" if index else label
            subtitle = "" if index else f"<br/>{escape(description)}"
            rows.append([
                Paragraph(f"<b>{escape(aspect)}</b>{subtitle}", BODY),
                _text(labels.get(check.get("status"))),
                findings,
            ])
    table = Table(
        rows, colWidths=(112, 96, FINDINGS_WIDTH), repeatRows=1,
        minRowHeights=[19] + [60] * (len(rows) - 1),
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), GRAY),
        ("GRID", (0, 0), (-1, -1), 0.5, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))

    output = BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=landscape(A4), title="Prototype Sample Report",
        leftMargin=MARGIN - 6, rightMargin=PAGE_WIDTH - MARGIN - LEFT_WIDTH - 6,
        topMargin=PAGE_HEIGHT - report_top - 6, bottomMargin=28,
    )
    story = [table]
    for index in range(2, len(attachments), 4):
        story.extend((PageBreak(), Paragraph("<b>FOTO LANJUTAN</b>", BODY), Spacer(1, 9)))
        photos = []
        for attachment in attachments[index:index + 4]:
            photo = _read_photo(attachment)
            photos.append([
                PdfImage(photo, width=LEFT_WIDTH / 2 - 14, height=112, kind="proportional")
                if photo else _text("Foto tidak tersedia"),
                _text(attachment.original_name, SMALL),
            ])
        if len(photos) % 2:
            photos.append("")
        photo_rows = [photos[offset:offset + 2] for offset in range(0, len(photos), 2)]
        photo_grid = Table(photo_rows, colWidths=(LEFT_WIDTH / 2, LEFT_WIDTH / 2))
        photo_grid.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story.append(photo_grid)
    document.build(story, onFirstPage=draw_right_panel, onLaterPages=draw_header)
    output.seek(0)
    return output
