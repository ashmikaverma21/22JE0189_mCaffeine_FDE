"""Generate extra test POs in other layouts (sample-4 style template with a real text layer, other label/date
formats) to check the parser beyond the four given samples. Usage: python scripts/make_test_pdfs.py samples/"""
import sys
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def boxed_template(path, po_no, date, total, rows):
    c = canvas.Canvas(path, pagesize=A4)
    w, h = A4
    c.setFont("Helvetica-Bold", 14); c.drawCentredString(w / 2, h - 50, "HYPHEN SKINCARE - PURCHASE ORDER")
    c.rect(40, h - 140, w - 80, 70)
    c.setFont("Helvetica", 10)
    c.drawString(50, h - 90, f"Purchase Order No. {po_no}"); c.drawString(330, h - 90, f"Order Date : {date}")
    c.drawString(50, h - 110, "Supplier : Sunrise Packaging Pvt Ltd"); c.drawString(330, h - 110, "Ship to : Bhiwandi")
    y = h - 180
    for x, t in ((45, "Sr."), (75, "SKU"), (150, "Description"), (360, "Qty"), (420, "Rate"), (500, "Amount")):
        c.drawString(x, y, t)
    for i, (sku, desc, q, r, a) in enumerate(rows, 1):
        y -= 20
        c.drawString(45, y, str(i)); c.drawString(75, y, sku)
        parts = desc.split("|")
        c.drawString(150, y, parts[0])
        c.drawRightString(385, y, q); c.drawRightString(470, y, r); c.drawRightString(555, y, a)
        for extra in parts[1:]:
            y -= 14; c.drawString(150, y, extra)
    y -= 25; c.drawString(380, y, "Sub Total"); c.drawRightString(555, y, total)
    y -= 18; c.drawString(380, y, "Grand Total"); c.drawRightString(555, y, total)
    y -= 40; c.drawString(45, y, "Authorised Signatory")
    c.save()


out = sys.argv[1] if len(sys.argv) > 1 else "."
boxed_template(f"{out}/test_boxed_template.pdf", "HY/PO/2026/0457", "15/11/2026", "Rs. 1,06,750.00", [
    ("PK-100", "Amber Bottle 100ml", "2,500", "Rs. 18.50", "Rs. 46,250.00"),
    ("PK-220", "Flip Top Cap 24mm|(white, food grade)", "5000", "Rs. 6.10", "Rs. 30,500.00"),
    ("LB-031", "Front Label Sunscreen", "10000", "Rs. 3.00", "Rs. 30,000.00"),
])
boxed_template(f"{out}/test_month_name_date.pdf", "OR-88812", "5 Dec 2026", "INR 12,000", [
    ("CT-9", "Shipper Carton 5-ply", "400", "INR 30", "INR 12,000"),
])
print("written to", out)


def scanned_copy(src_pdf, out_pdf, angle=1.2):
    """Simulate a scan: rasterise a digital PO, tilt it, grey it, save as an image-only PDF (no text layer)."""
    import pypdfium2 as pdfium
    from PIL import ImageFilter
    img = pdfium.PdfDocument(src_pdf)[0].render(scale=150 / 72, grayscale=True).to_pil()
    img = img.rotate(angle, expand=True, fillcolor=255).filter(ImageFilter.GaussianBlur(0.6))
    img = img.point(lambda p: min(255, int(p * 0.85 + 30)))          # faint, low-contrast
    img.save(out_pdf, "PDF", resolution=150)


if __name__ == "__main__" and len(sys.argv) > 1:
    scanned_copy(f"{out}/sample_1_digital.pdf", f"{out}/test_scanned_sample1.pdf")
    print("scanned copy written")
