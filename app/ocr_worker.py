"""OCR child process: PDF bytes on stdin -> JSON words on stdout.

Run as `python -m app.ocr_worker`. It's a separate process on purpose: the OCR model needs ~330 MB at peak,
Render's free tier has 512 MB, and if OCR runs out of memory or hangs only this child dies — the web app keeps
serving and the user falls back to manual entry. Memory is fully returned to the OS when the child exits.

Output: {"words": [{"text", "x0", "x1", "top", "conf"}...]} with coordinates in PDF points (same units as
pdfplumber), so the normal text-layer parser can be reused unchanged.
"""
import json
import math
import statistics
import sys

DPI = 100           # measured: 100 DPI reads every value on sample 4 at ~330 MB peak; 200 DPI needs ~640 MB
MAX_PAGES = 2


def main() -> None:
    import pypdfium2 as pdfium
    from rapidocr_onnxruntime import RapidOCR

    data = sys.stdin.buffer.read()
    pdf = pdfium.PdfDocument(data)
    engine = RapidOCR(use_cls=False, intra_op_num_threads=1, inter_op_num_threads=1, rec_batch_num=1)
    scale = DPI / 72.0
    words = []
    for page_no in range(min(len(pdf), MAX_PAGES)):
        img = pdf[page_no].render(scale=scale, grayscale=True).to_numpy()
        result, _ = engine(img, use_cls=False)
        result = result or []
        # Deskew: scans are often tilted, so a printed row drifts in y across the page. Measure the slope of the
        # wide text boxes (top-left -> top-right corner) and remove it, so one row shares one y again.
        slopes = [(b[1][1] - b[0][1]) / (b[1][0] - b[0][0]) for b, _, _ in result if b[1][0] - b[0][0] > 60]
        slope = statistics.median(slopes) if slopes else 0.0
        if abs(math.degrees(math.atan(slope))) > 5:     # beyond small tilts, don't guess
            slope = 0.0
        for box, text, conf in result:
            xs = [p[0] for p in box]
            ys = [p[1] - slope * p[0] for p in box]
            words.append({"text": text, "x0": min(xs) / scale, "x1": max(xs) / scale,
                          "top": min(ys) / scale + page_no * 10000, "conf": round(float(conf), 3)})
    pdf.close()
    json.dump({"words": words}, sys.stdout)


if __name__ == "__main__":
    main()
