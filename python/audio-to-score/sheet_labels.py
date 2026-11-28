"""Recognize note positions and overlay names on the original PDF pages."""
import json
import os
from collections import Counter
from pathlib import Path
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import re
from fractions import Fraction
import contextlib
import importlib.util
import io

import numpy as np
import pymupdf


class SheetError(Exception):
    pass


NAMING = {"letters": dict(zip("cdefgab", "C D E F G A B".split())),
          "solfege": dict(zip("cdefgab", "Do Re Mi Fa Sol La Si".split()))}
FONT_DIR = Path(__file__).parent / "web/fonts"
# Built-in PDF fonts by name; others are Bold cuts of Google Fonts (OFL) in web/fonts,
# embedded and subset into the PDF. Adding a font = one entry here + one in the page's picker.
FONTS = {"sans": "hebo", "serif": "tibo", "mono": "cobo",
         "garamond": FONT_DIR / "eb-garamond-bold.ttf", "spartan": FONT_DIR / "league-spartan-bold.ttf",
         "newsreader": FONT_DIR / "newsreader-bold.ttf", "bodoni": FONT_DIR / "bodoni-moda-bold.ttf"}
NOTE_COLORS = dict(zip("cdefgab", ["#dc2626", "#ea580c", "#ca8a04", "#16a34a",
                                    "#0284c7", "#7c3aed", "#db2777"]))
# CSS families for SVG labels (rendered scores and the page preview). File fonts are
# declared as "Label <name>" with @font-face pointing at the same files the PDF embeds.
FONT_CSS = {"sans": "Arial, Helvetica, sans-serif", "serif": "'Times New Roman', Times, serif",
            "mono": "'Courier New', Courier, monospace", "garamond": "'Label EB Garamond', serif",
            "spartan": "'Label League Spartan', sans-serif", "newsreader": "'Label Newsreader', serif",
            "bodoni": "'Label Bodoni Moda', serif"}
SHEET_STAGES = ["Reading the PDF", "Recognizing the music", "Styling the notes", "Preparing downloads"]


def validate_style(show_names=True, color_notes=False, font="sans", label_color="auto", note_colors=None):
    if not show_names and not color_notes:
        raise SheetError("Turn on note names, note colors, or both.")
    if font not in FONTS:
        raise SheetError("Choose one of the listed fonts for the note names.")
    if label_color != "auto" and not re.fullmatch(r"#[0-9a-fA-F]{6}", label_color):
        raise SheetError("Choose a label color in #RRGGBB format, or automatic contrast.")
    palette = {**NOTE_COLORS, **(note_colors or {})}
    if set(palette) != set(NOTE_COLORS) or any(not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in palette.values()):
        raise SheetError("Choose a #RRGGBB color for each note, C through B.")
    return {"show_names": show_names, "color_notes": color_notes, "font": font,
            "label_color": label_color, "note_colors": palette}


def rgb(hex_color):
    return tuple(int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))


def contrast_color(background):
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in background]
    luminance = sum(c * w for c, w in zip(linear, (0.2126, 0.7152, 0.0722)))
    return (0, 0, 0) if (luminance + 0.05) / 0.05 >= 1.05 / (luminance + 0.05) else (1, 1, 1)


def glyph_ink(glyph, width, height):
    """The recognized head's actual ink, excluding its hole, staff and stem.

    Audiveris run lengths alternate foreground/background, beginning with a
    foreground length (possibly zero). Return normalized vector rectangles;
    no page or note image needs to be rasterized in the exported PDF.
    """
    if glyph is None:
        return []
    table = glyph.find("run-table")
    if table is None:
        return []
    left, top = float(glyph.get("left")), float(glyph.get("top"))
    vertical = table.get("orientation") == "VERTICAL"
    rectangles = []
    for index, column in enumerate(table.findall("runs")):
        offset = 0
        for i, length in enumerate(map(int, (column.text or "").split())):
            if i % 2 == 0 and length:
                if vertical:
                    box = (left + index, top + offset, left + index + 1, top + offset + length)
                else:
                    box = (left + offset, top + index, left + offset + length, top + index + 1)
                rectangles.append([box[0] / width, box[1] / height, box[2] / width, box[3] / height])
            offset += length
    return rectangles


def vector_head(drawings, box):
    """The PDF's own filled notehead path inside `box`, or None (scans, font glyphs, ambiguous art).

    Redrawing this exact path in color looks native: no original black edge shows
    around it. A lighter fill painted later over the head (a white hole) would be
    hidden by the redraw, so such heads use the ink fallback instead.
    """
    def fits(r):
        return (0.5 * box.width <= r.width <= 1.6 * box.width and 0.5 * box.height <= r.height <= 1.6 * box.height
                and (r & box).get_area() > 0.6 * r.get_area())

    dark = [d for d in drawings if d.get("fill") is not None and sum(d["fill"]) < 1.5 and fits(d["rect"])]
    if not dark:
        return None
    head = max(dark, key=lambda d: (d["rect"] & box).get_area())
    covered = any(d["seqno"] > head["seqno"] and d.get("fill") not in (None, head["fill"])
                  and d["rect"].intersects(head["rect"]) for d in drawings)
    return None if covered else head


def draw_path(shape, path):
    """Redraw a get_drawings() path; its points are already in unrotated page space."""
    for kind, *args in path["items"]:
        if kind == "l":
            shape.draw_line(*args)
        elif kind == "c":
            shape.draw_bezier(*args)
        elif kind == "re":
            shape.draw_rect(args[0])
        elif kind == "qu":
            shape.draw_quad(args[0])


AI_DPI = 300  # page render size for the AI mask; typical scan resolution


def ai_model():
    """oemer's notehead segmentation model, or None when it isn't installed."""
    spec = importlib.util.find_spec("oemer")
    if not spec:
        return None
    model = Path(spec.submodule_search_locations[0]) / "checkpoints/seg_net"
    return model if (model / "model.onnx").is_file() else None


def notehead_mask(image_path):
    """True where the AI sees notehead ink, at the image's own size."""
    import cv2
    from oemer.inference import inference
    with contextlib.redirect_stdout(io.StringIO()):  # oemer prints batch progress
        classes, _ = inference(str(ai_model()), str(image_path))
    height, width = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE).shape
    return cv2.resize((classes == 2).astype(np.uint8), (width, height), interpolation=cv2.INTER_NEAREST) > 0


def ai_recolor(page, notes, palette, folder):
    """Recolor the page's own notehead pixels found by the AI; returns the indexes of notes it colored.

    Works on any page (scans, image-only PDFs, font noteheads). Pixels keep their
    original darkness, blended toward the note color, so edges stay soft and native.
    """
    import cv2
    pix = page.get_pixmap(dpi=AI_DPI, alpha=False)
    image = folder / f"page-{page.number + 1}.png"
    pix.save(image)
    pixels = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)
    ink = 1 - pixels.min(axis=2) / 255
    # The mask comes from a downscaled page; grow it a pixel to cover anti-aliased edges.
    mask = cv2.dilate(notehead_mask(image).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    overlay, done = np.zeros((pix.h, pix.w, 4), np.uint8), set()
    for i, item in enumerate(notes):
        x0, y0 = int(item["box"][0] * pix.w) - 2, int(item["box"][1] * pix.h) - 2
        x1, y1 = int(item["box"][2] * pix.w) + 3, int(item["box"][3] * pix.h) + 3
        x0, y0 = max(x0, 0), max(y0, 0)
        heads = mask[y0:y1, x0:x1] & (ink[y0:y1, x0:x1] > 0.08)
        if heads.sum() < 0.15 * (x1 - x0) * (y1 - y0):  # the AI missed this head
            continue
        color = np.array([int(palette[item["step"]][k:k + 2], 16) for k in (1, 3, 5)])
        dark = ink[y0:y1, x0:x1][heads][:, None]
        region = overlay[y0:y1, x0:x1]
        region[heads, :3] = (dark * color + (1 - dark) * 255).round()
        region[heads, 3] = 255
        done.add(i)
    if done:
        layer = pymupdf.Pixmap(pymupdf.csRGB, pix.w, pix.h, overlay.tobytes(), True)
        # The render is upright as displayed; place it in unrotated space, turned with the page.
        page.insert_image(page.rect * page.derotation_matrix, stream=layer.tobytes("png"),
                          overlay=True, rotate=page.rotation)
    return done


TRACE_DPI = 600  # high enough that traced curves follow the scan's real shapes
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}


def image_to_pdf(image, output):
    """A sheet photo or scan as a one-page PDF, A4 wide, keeping the picture's aspect.

    Images rarely carry a trustworthy DPI, and a 72-dpi guess makes pages meters
    wide, so the page size is fixed to sheet-music paper width instead.
    """
    try:
        with pymupdf.open(image) as picture, pymupdf.open() as pdf:
            width, height = picture[0].rect.width, picture[0].rect.height
            page = pdf.new_page(width=595, height=595 * height / width)
            page.insert_image(page.rect, filename=str(image))
            pdf.save(output, deflate=True)
    except Exception as exc:
        raise SheetError("That image could not be read. Try a PNG or JPG export.") from exc


def tracer_command():
    return shutil.which("potrace")


def is_vector_page(page):
    return not page.get_images() and bool(page.get_drawings() or page.get_text().strip())


def trace_page(page, folder):
    """Clean the page's ink and trace it into vector curves at the page's displayed size."""
    import cv2
    pix = page.get_pixmap(dpi=TRACE_DPI, colorspace=pymupdf.csGRAY, alpha=False)
    gray = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w)
    # Even out uneven lighting from phone photos, then pick the ink/paper cut automatically.
    # The paper estimate's window must be wider than any ink shape (heads are ~50 px
    # at 600 dpi), or the shape itself is taken for shadowed paper and erased.
    paper = cv2.GaussianBlur(cv2.dilate(gray, np.ones((121, 121), np.uint8)), (0, 0), 35)
    flat = cv2.divide(gray, paper, scale=255)
    # A light blur rounds off the scan's pixel steps (more, sigma 2.5+, erases thin staff
    # lines). Cut halfway between this page's ink and paper: 128 for a crisp black scan,
    # higher for a photo whose ink is dark gray, so faint thin lines survive.
    smooth = cv2.GaussianBlur(flat, (0, 0), 1.5)
    darkest = np.percentile(smooth, 0.5)
    ink = (smooth < (float(darkest) + 255) / 2).astype(np.uint8) * 255
    bitmap = folder / f"page-{page.number + 1}.pbm"
    cv2.imwrite(str(bitmap), 255 - ink)  # potrace traces black pixels
    traced = bitmap.with_suffix(".pdf")
    # -t drops dust specks; -O 0.05 keeps curves close to the ink where stems and staff
    # lines meet heads; -r keeps the page's physical size.
    done = subprocess.run([tracer_command(), "-b", "pdf", "-t", "12", "-a", "1", "-O", "0.05",
                           "-r", str(TRACE_DPI),
                           "-o", str(traced), str(bitmap)], capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise SheetError("A page could not be converted to vector form. Try a clearer scan.")
    return traced


def clean_pdf(source, output, progress=lambda detail: None):
    """A vector PDF of the sheet: scanned pages traced into crisp curves, vector pages kept.

    Ink shapes, layout and page size stay as in the original; only paper tone,
    noise and blur are removed, so the sheet stays sharp at any zoom.
    """
    if not tracer_command():
        raise SheetError("Clean PDF needs potrace. Install it with Homebrew, then restart the app (see README.md).")
    traced_pages = 0
    with pymupdf.open(source) as pdf, pymupdf.open() as out, tempfile.TemporaryDirectory() as scratch:
        for page in pdf:
            if is_vector_page(page):
                out.insert_pdf(pdf, from_page=page.number, to_page=page.number)
                continue
            progress(f"Tracing page {page.number + 1} of {len(pdf)}")
            with pymupdf.open(trace_page(page, Path(scratch))) as traced:
                target = out.new_page(width=page.rect.width, height=page.rect.height)
                target.show_pdf_page(target.rect, traced, 0)
            traced_pages += 1
        out.set_metadata(pdf.metadata)
        out.save(output, garbage=3, deflate=True)
    return traced_pages


def audiveris_command():
    """An explicit executable, a PATH installation, or the bundled macOS launcher."""
    candidates = [os.environ.get("AUDIVERIS_BIN"), shutil.which("audiveris"),
                  str(Path(__file__).parent / ".tools/Audiveris.app/Contents/MacOS/Audiveris"),
                  "/Applications/Audiveris.app/Contents/MacOS/Audiveris"]
    return next((p for p in candidates if p and Path(p).is_file() and os.access(p, os.X_OK)), None)


def homr_command():
    """homr (optical music recognition, needs Python >= 3.11, so its own venv): HOMR_BIN, PATH or .tools/homr."""
    candidates = [os.environ.get("HOMR_BIN"), shutil.which("homr"), str(Path(__file__).parent / ".tools/homr/bin/homr")]
    return next((p for p in candidates if p and Path(p).is_file() and os.access(p, os.X_OK)), None)


HOMR_DPI = 300  # homr was benchmarked on 300-dpi grayscale pages


def homr_read(pdf, folder, progress=lambda detail: None):
    """PDF -> one MusicXML read by homr, a page at a time. A page homr can't read stops the
    reading: failed pages are never silently dropped."""
    folder = Path(folder)
    pages = []
    with pymupdf.open(pdf) as doc:
        for i, page in enumerate(doc):
            progress(f"homr: page {i + 1} of {len(doc)}")
            png = folder / f"page-{i + 1:02d}.png"
            page.get_pixmap(dpi=HOMR_DPI, colorspace=pymupdf.csGRAY, alpha=False).save(str(png))
            done = subprocess.run([homr_command(), png.name], cwd=folder, capture_output=True, text=True, timeout=900)
            xml = png.with_suffix(".musicxml")
            if done.returncode or not xml.is_file():
                (folder / "homr.log").write_text(done.stdout + done.stderr)
                raise SheetError(f"homr could not read page {i + 1}. Try Audiveris for this sheet.")
            pages.append(xml)
    target = join_pages(pages, folder / "score.musicxml")
    tree = ET.parse(target)
    if fix_meter(tree.getroot()):
        tree.write(target, encoding="UTF-8", xml_declaration=True)
    return target


def join_pages(files, target):
    """Page scores -> one score: each page's measures appended to the same part of page 1, renumbered.
    homr writes a time signature at the top of every page, guessed when none is printed there
    (Für Elise page 2: 1/4 instead of 3/8), so later pages' first-bar time signatures are dropped."""
    # ponytail: a real meter change on a page's first bar is lost too; keep it when the page prints one if that shows up
    roots = [ET.parse(f).getroot() for f in files]
    parts = roots[0].findall("part")
    for root in roots[1:]:
        for part, extra in zip(parts, root.findall("part")):
            measures = extra.findall("measure")
            for attributes in measures[0].findall("attributes") if measures else []:
                for time in attributes.findall("time"):
                    attributes.remove(time)
            part.extend(measures)
    for part in parts:
        for n, measure in enumerate(part.findall("measure"), 1):
            measure.set("number", str(n))
    ET.ElementTree(roots[0]).write(target, encoding="UTF-8", xml_declaration=True)
    return Path(target)


def pdf_info(path):
    try:
        with pymupdf.open(path) as pdf:
            if pdf.needs_pass:
                raise SheetError("This PDF is password protected. Upload an unlocked copy.")
            if not pdf.is_pdf or not 1 <= len(pdf) <= 30:
                raise SheetError("Choose a PDF with 1–30 pages of sheet music.")
            return {"pages": len(pdf)}
    except SheetError:
        raise
    except Exception as exc:
        raise SheetError("That PDF could not be read. Try exporting it again.") from exc


# Off by default in Audiveris: small noteheads and beams, i.e. grace notes (playable
# ornament notes). Bump RECOGNITION_VERSION when recognition settings change, so
# cached readings made without them are redone.
SMALL_NOTES = ("-constant", "org.audiveris.omr.sheet.ProcessingSwitches.smallHeads=true",
               "-constant", "org.audiveris.omr.sheet.ProcessingSwitches.smallBeams=true")
RECOGNITION_VERSION = 4
AUDIVERIS_MAX_AREA = 20_000_000 * (72 / 300) ** 2  # its 20-megapixel page limit at 300 dpi, in pt²


def recognition_copy(path, folder):
    """The PDF Audiveris should read: the original, or an A4-sized copy when pages are oversized.

    Audiveris renders PDFs at 300 dpi and drops any page over 20 megapixels (about A3).
    Exports that map 1 px to 1 pt make pages meters wide. Positions it returns are
    page-relative, so labels from the copy still land on the original pages.
    """
    with pymupdf.open(path) as pdf:
        if all(p.rect.width * p.rect.height <= AUDIVERIS_MAX_AREA for p in pdf):
            return path
        with pymupdf.open() as copy:
            for page in pdf:
                k = min(1, 842 / max(page.rect.width, page.rect.height))
                target = copy.new_page(width=page.rect.width * k, height=page.rect.height * k)
                target.show_pdf_page(target.rect, pdf, page.number)
            copy.save(folder / "recognition-source.pdf", garbage=3, deflate=True)
    return folder / "recognition-source.pdf"


TRY_PLAIN_ABOVE = 0.05  # share of broken bars that triggers a second reading without grace notes
CLEARLY_FEWER = 2  # broken bars (after the app's fixes) the plain reading must save to be kept


def broken_bars(mxl):
    """(how many bars are broken, total bars): see broken_bar_list."""
    found, total = broken_bar_list(mxl)
    return len(found), total


def broken_bar_list(mxl):
    """([0-based indices of bars whose notes don't fill them as the time signature says], total
    bars) in MusicXML (an
    Audiveris .mxl, a .musicxml file or a parsed root): a voice running past the bar line, or a bar too short that isn't the first or last
    (upbeat). Bars before any recognized time signature are not judged (Audiveris can miss it:
    the Nocturne's 12/8). An unreadable file gives ([], 0): no evidence either way."""
    try:
        if isinstance(mxl, ET.Element):
            root = mxl
        elif str(mxl).endswith(".mxl"):
            with zipfile.ZipFile(mxl) as archive:
                root = ET.fromstring(archive.read(re.search(r'full-path="([^"]+)"', archive.read("META-INF/container.xml").decode())[1]))
        else:
            root = ET.parse(mxl).getroot()
    except (zipfile.BadZipFile, KeyError, TypeError, ET.ParseError, OSError):
        return [], 0
    fix_zero_divisions(root)
    broken, total = set(), 0
    for part in root.findall("part"):
        measures, divisions, meter = part.findall("measure"), 1, None
        for index, measure in enumerate(measures):
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            if measure.find("attributes/time/beats") is not None:
                meter = int(measure.findtext("attributes/time/beats")) * 4 / int(measure.findtext("attributes/time/beat-type"))
            if meter is None:
                continue
            length = bar_length(measure, divisions)
            total += 1
            if (length and (length > meter + 1e-6 or (length < meter - 1e-6 and 0 < index < len(measures) - 1))
                    or measure.get("id", "").startswith("unread-")):  # restore_dropped_bars: its notes are lost
                broken.add(index)
    return sorted(broken), total


NOTE_QUARTERS = {"whole": 4, "half": 2, "quarter": 1, "eighth": 0.5, "16th": 0.25, "32nd": 0.125, "64th": 0.0625}


def fix_zero_divisions(root):
    """Audiveris can write <divisions>0</divisions> for a bar it couldn't time (Una Mattina's last bar,
    alone on its page: a whole note under a fermata), which no reader can divide by. Give the bar
    the previous bar's divisions and time its notes from their written types. Returns bars fixed."""
    # ponytail: tuplets in such a bar keep plain values; none seen so far
    fixed = 0
    for part in root.findall("part"):
        divisions = 1
        for measure in part.findall("measure"):
            element = measure.find("attributes/divisions")
            if element is None or int(element.text or 0) > 0:
                divisions = int(element.text) if element is not None else divisions
                continue
            element.text, ratio, untyped = str(divisions), None, []
            for note in measure.findall("note"):
                duration, kind = note.find("duration"), note.findtext("type")
                if duration is None:
                    continue
                if kind not in NOTE_QUARTERS:  # e.g. a whole-bar rest: scaled like the rest of the bar
                    untyped.append(duration)
                    continue
                dots = len(note.findall("dot"))
                new = round(NOTE_QUARTERS[kind] * (2 - 0.5 ** dots) * divisions)
                ratio = ratio or (new / int(duration.text) if int(duration.text) else None)
                duration.text = str(new)
            moves = [m.find("duration") for m in measure.findall("backup") + measure.findall("forward")]
            for duration in untyped + [m for m in moves if m is not None]:
                if ratio:
                    duration.text = str(round(int(duration.text) * ratio))
            fixed += 1
    return fixed


def restore_dropped_bars(root):
    """Audiveris leaves a measure out of its export when it can't time its notes (its exporter
    crashes on it: Once upon a December's bars 74, 80 and 116, a voice of 16ths with no rest
    before it), so every bar after it lands one bar early. Its measure numbers skip there: put a
    bar of rests back for each missing number, marked id="unread-N" so it's flagged as broken.
    Returns the numbers restored."""
    # ponytail: the bar's notes are lost; rebuilding them from the .omr book needs its clefs, keys and slots
    restored = []
    for part in root.findall("part"):
        divisions, meter, staves, previous = 1, None, 1, None
        for measure in part.findall("measure"):
            number = int(measure.get("number")) if (measure.get("number") or "").isdigit() else None
            if number and previous and meter and number > previous + 1:
                at = list(part).index(measure)
                for missing in range(previous + 1, number):
                    bar = ET.Element("measure", number=str(missing), id=f"unread-{missing}")
                    length = str(int(meter * divisions))
                    for staff in range(1, staves + 1):
                        if staff > 1:
                            ET.SubElement(ET.SubElement(bar, "backup"), "duration").text = length
                        note = ET.SubElement(bar, "note")
                        ET.SubElement(note, "rest", measure="yes")
                        ET.SubElement(note, "duration").text = length
                        ET.SubElement(note, "voice").text = str(1 + 4 * (staff - 1))
                        ET.SubElement(note, "staff").text = str(staff)
                    part.insert(at, bar)
                    at += 1
                    restored.append(missing)
            divisions = int(measure.findtext("attributes/divisions") or divisions)
            staves = int(measure.findtext("attributes/staves") or staves)
            if measure.find("attributes/time/beats") is not None:
                meter = Fraction(int(measure.findtext("attributes/time/beats")) * 4, int(measure.findtext("attributes/time/beat-type")))
            previous = number or previous
    return restored


def bar_length(measure, divisions):
    """How long a MusicXML measure's notes run, in quarters (the longest voice)."""
    cursor = longest = 0
    for el in measure:
        if el.tag in ("backup", "forward"):
            cursor += int(el.findtext("duration") or 0) * (-1 if el.tag == "backup" else 1)
        elif el.tag == "note" and el.find("chord") is None and el.find("grace") is None:
            cursor += int(el.findtext("duration") or 0)
        longest = max(longest, cursor)
    return longest / divisions


def fix_meter(root):
    """A single time signature that most bars disagree with, while they agree with each other, was
    misread (homr reads Bach's Prelude in C as 5/4): rewrite it to the length the bars have.
    Scores with several time signatures are left alone. Returns the new (beats, beat-type) or None."""
    part = root.find("part")
    times = list(part.iter("time")) if part is not None else []
    if len(times) != 1 or times[0].find("beats") is None:
        return None
    beats, beat_type = int(times[0].findtext("beats")), int(times[0].findtext("beat-type"))
    lengths, divisions = [], 1
    for measure in part.findall("measure"):
        divisions = int(measure.findtext("attributes/divisions") or divisions)
        lengths.append(round(bar_length(measure, divisions) * 2) / 2)  # to the nearest eighth
    common, count = Counter(lengths).most_common(1)[0] if lengths else (0, 0)
    if not common or count < 0.6 * len(lengths) or abs(common - beats * 4 / beat_type) < 1e-6:
        return None
    new = (int(common), 4) if common == int(common) else (int(common * 2), 8)
    times[0].find("beats").text, times[0].find("beat-type").text = map(str, new)
    return new


def recognize(path, folder, progress=lambda detail: None):
    command = audiveris_command()
    if not command:
        raise SheetError("PDF recognition needs Audiveris. Install it, then restart the app (see README.md).")
    readable = recognition_copy(path, folder)
    if readable != path:
        progress("Pages are oversized; reading an A4-sized copy")
    path = readable
    logs = []
    short_staves, high_resolution, small_notes, compared = False, False, True, None
    for _ in range(4):
        label = "Standard recognition"
        if short_staves:
            label = "Short-staff retry"
        if high_resolution:
            label += " at higher resolution"
        if not small_notes:
            label += " without grace notes"
        if logs:  # retries re-read the whole PDF; grace notes are dropped only when they broke the rhythm
            progress(label + ("; keeping every page" if short_staves or high_resolution else ""))
        # Each attempt has a fresh output directory: failed/partial exports from a
        # previous run must never be mistaken for a complete score.
        attempt = Path(tempfile.mkdtemp(prefix="retry-" if logs else "standard-", dir=folder))
        options = (list(SMALL_NOTES) if small_notes else []) + (
            ["-constant", "org.audiveris.omr.sheet.grid.LinesRetriever.minStaffLength=12"] if short_staves else [])
        if high_resolution:
            options += ["-constant", "org.audiveris.omr.image.ImageLoading.pdfResolution=600"]
        try:
            done = subprocess.run([command, "-batch", "-export", *options, "-output", str(attempt), "--", str(path)],
                                  capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired as exc:
            raise SheetError("Music recognition took longer than 30 minutes. Try fewer pages or a clearer PDF.") from exc
        except OSError as exc:
            raise SheetError("Audiveris could not start. Check its installation (see README.md).") from exc
        log = done.stdout + "\n" + done.stderr
        logs.append(label + "\n" + log)
        (folder / "recognition.log").write_text("\n\n".join(logs))
        scores = sorted(attempt.rglob("*.mxl"))
        if not done.returncode and scores:
            # Grace-note reading can mistake normal chords for small ones; those bars then fail
            # rhythm analysis and lose notes and ties. Read once more without it and keep that.
            if small_notes and re.search(r"StackRhythm error.*SmallChord", log):
                small_notes = False
                continue
            if compared:  # piano.pick_reading compares both after the app's own fixes
                (folder / "alternative.json").write_text(json.dumps([str(s.relative_to(folder)) for s in scores]))
                return compared[0]
            broken, total = broken_bars(scores[0])
            if small_notes and broken > TRY_PLAIN_ABOVE * total:
                # Grace-note reading can also quietly break the rhythm of dense textures (Bach's
                # Prelude in C, Debussy's Arabesque). Read once more without it and compare.
                compared, small_notes = (scores, broken), False
                progress("Some bars look broken; comparing a reading without grace notes")
                continue
            return scores
        # A short ending staff can fall below Audiveris's default minimum width
        # (30 staff spaces). Retry the whole PDF; never omit the failed page.
        if "No system found" in log and not short_staves:
            short_staves = True
        elif "too low interline value" in log and not high_resolution:
            high_resolution = True
        elif small_notes:  # the grace-note switch can also make Audiveris fail outright
            small_notes = False
        elif compared:  # the comparison reading failed: keep the first one
            return compared[0]
        else:
            break
    if "No system found" in log:
        raise SheetError("A page's music staves could not be detected, even after retrying short staves. "
                         "The whole PDF was kept; try a different export of the score.")
    if "Too large image" in log:
        raise SheetError("The pages are too large for music recognition, even at A4 size. "
                         "Try exporting the sheet at a normal paper size.")
    raise SheetError("Music recognition could not complete. Try a different PDF export or scan; "
                     "technical details are saved in recognition.log.")


def note_positions(book, page_count, skipped=None):
    """Read original raster coordinates and written pitch from Audiveris's .omr.

    Pitch is a diatonic staff position, positive downwards from the middle line.
    A clef's reference pitch makes this work for clef changes and ledger notes,
    including C clefs. Octave transpositions do not change the letter name.

    When a line's clef was not recognized, the clef that staff (same position in the
    line, e.g. the left hand) ended the previous line with still applies, as in printed
    music. Notes with no clef to go on are left unlabeled and counted in `skipped`.
    """
    pages, carried, missing = {}, {}, 0
    references = {"TREBLE": 4, "BASS": 3, "BARITONE": 3, "ALTO": 0,
                  "TENOR": 0, "MEZZO_SOPRANO": 0, "SOPRANO": 0}
    with zipfile.ZipFile(book) as archive:
        sheets = [m for m in map(lambda n: re.fullmatch(r"sheet#(\d+)/sheet#\1.xml", n), archive.namelist()) if m]
        for match in sorted(sheets, key=lambda m: int(m[1])):  # page order, so clefs carry forward
            filename, index = match[0], int(match[1]) - 1
            root = ET.fromstring(archive.read(filename))
            picture = root.find("picture")
            if picture is None:
                raise SheetError(f"Recognition did not save page {index + 1}'s dimensions.")
            width, height = int(picture.get("width")), int(picture.get("height"))
            if width <= 0 or height <= 0:
                raise SheetError("Recognition returned invalid page dimensions.")
            notes, seen = [], set()
            glyphs = {g.get("id"): g for g in root.iter("glyph")}
            for system in root.iter("system"):
                staves = list(dict.fromkeys(staff.get("id") for staff in system.iter("staff")))
                clefs = {}
                for symbol in system.iter("clef"):
                    bounds = symbol.find("bounds")
                    if symbol.get("kind") not in references or bounds is None:
                        continue
                    staff = symbol.get("staff")
                    clefs.setdefault(staff, []).append((float(bounds.get("x")), symbol))
                for staff in clefs:
                    clefs[staff].sort(key=lambda c: c[0])
                for head in system.iter("head"):
                    bounds = head.find("bounds")
                    if bounds is None or head.get("pitch") is None:
                        continue
                    x, y, w, h = [float(bounds.get(k)) for k in ("x", "y", "w", "h")]
                    if w <= 0 or h <= 0:
                        continue
                    available = clefs.get(head.get("staff"), [])
                    # The header clef can extend slightly into the first note's x.
                    prior = [symbol for cx, symbol in available if cx <= x + w / 2]
                    position = staves.index(head.get("staff")) if head.get("staff") in staves else None
                    symbol = prior[-1] if prior else carried.get(position)
                    if symbol is None:
                        missing += 1
                        continue
                    step = "cdefgab"[(references[symbol.get("kind")] + round(float(symbol.get("pitch")))
                                      - round(float(head.get("pitch")))) % 7]
                    location = (x, y, w, h)
                    if location in seen:  # shared heads in multiple voices need only one label
                        continue
                    seen.add(location)
                    notes.append({"box": [x / width, y / height, (x + w) / width, (y + h) / height],
                                  "step": step, "filled": "BLACK" in head.get("shape", ""),
                                  "ink": glyph_ink(glyphs.get(head.get("glyph")), width, height)})
                for position, staff in enumerate(staves):
                    if clefs.get(staff):
                        carried[position] = clefs[staff][-1][1]
            pages[index] = notes
    if skipped is not None:
        skipped.append(missing)
    if set(pages) != set(range(page_count)):
        raise SheetError("Recognition did not return positions for every page. No partial PDF was created.")
    if not any(pages.values()):
        raise SheetError("No pitched notes were recognized in this sheet.")
    return [pages[i] for i in range(page_count)]


# Performance symbols drawn with a music font: Finale's Maestro (legacy codes + 0xF000) and
# SMuFL fonts (MuseScore, Dorico, newer Finale). Wavy lines are the same glyph for trills
# and arpeggios; only their direction differs (horizontal trill line, vertical arpeggio).
NOTEHEADS = {0xF0CF, 0xE0A4}  # a font that draws black noteheads is a music font
SYMBOL_GLYPHS = {0xF055: "fermata", 0xF075: "fermata", 0xF0D9: "trill", 0xE566: "trill",
                 **{c: "fermata" for c in range(0xE4C0, 0xE4CE)}}
WIGGLES = {0xF07E, 0xF067, 0xE63C, *range(0xEAA0, 0xEABA)}


def music_symbols(pdf_path):
    """[(page, kind, x, top, bottom)] in page fractions: fermatas, trills and arpeggios.
    Exact for PDFs exported from notation software; scans and path-only PDFs give none."""
    found = []
    with pymupdf.open(pdf_path) as pdf:
        for page in pdf:
            W, H = page.rect.width, page.rect.height
            spans = [(line["dir"], span) for block in page.get_text("rawdict")["blocks"]
                     for line in block.get("lines", []) for span in line["spans"]]
            music = {span["font"] for _, span in spans if any(ord(c["c"]) in NOTEHEADS for c in span["chars"])}
            arpeggio = []
            for direction, span in spans:
                if span["font"] not in music:
                    continue
                for c in span["chars"]:
                    code, (x0, y0, x1, y1) = ord(c["c"]), c["bbox"]
                    if code in SYMBOL_GLYPHS:
                        found.append((page.number, SYMBOL_GLYPHS[code], (x0 + x1) / 2 / W, y0 / H, y1 / H))
                    elif code in WIGGLES and abs(direction[1]) > 0.9:  # vertical wiggle: arpeggio piece
                        arpeggio.append(((x0 + x1) / 2, y0, y1))
            # Stacked wiggle pieces at one x form one arpeggio line.
            for x, y0, y1 in sorted(arpeggio):
                last = found[-1] if found and found[-1][1] == "arpeggio" and found[-1][0] == page.number else None
                if last and abs(last[2] * W - x) < 3 and y0 <= last[4] * H + 3:
                    found[-1] = (page.number, "arpeggio", last[2], last[3], max(last[4], y1 / H))
                else:
                    found.append((page.number, "arpeggio", x / W, y0 / H, y1 / H))
    return found


def tuplet_marks(pdf_path):
    """Lone "2" and "6" digits in text fonts: in 6/8, 9/8, 12/8 they mark notes played 1.5x
    their written length (2 in the time of 3, 6 in the time of 9), which Audiveris misses or
    reads as 6:4. [(page, "tuplet2" | "tuplet6", x, top, bottom)] in page fractions. Bar
    numbers sit at the start of a line; place_symbols drops those."""
    found = []
    with pymupdf.open(pdf_path) as pdf:
        for page in pdf:
            W, H = page.rect.width, page.rect.height
            for block in page.get_text("rawdict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        text = "".join(c["c"] for c in span["chars"]).strip()
                        if text in ("2", "6") and span["size"] <= 12:
                            x0, y0, x1, y1 = span["bbox"]
                            found.append((page.number, "tuplet" + text, (x0 + x1) / 2 / W, y0 / H, y1 / H))
    return found


# SMuFL metronome-mark notes (U+ECA2...) -> their length in quarters; U+ECB7 is the augmentation dot.
METRONOME_NOTES = {"": 4, "": 2, "": 2, "": 1, "": 1, "": 0.5, "": 0.5,
                   "": 0.25, "": 0.25}


# Tempo words -> playback speed (♩ per minute; common metronome values, adjust to taste).
TEMPO_TERMS = {"prestissimo": 200, "presto": 180, "vivace": 160, "allegro": 132, "allegretto": 112,
               "moderato": 108, "andantino": 96, "andante": 84, "adagietto": 74, "adagio": 66,
               "larghetto": 60, "lento": 56, "largo": 50, "grave": 40}
SLOWER, FASTER = r"\b(rit|riten|ritard|rall|rallent|ced|céd)", r"\baccel"  # cedere, cédez: give way
BACK = r"\ba tempo\b|\btempo (i|1|primo)\b|\bt[°º](?!\w)"  # T°: tempo
TEMPO_WORDS = re.compile(rf"\b({'|'.join(TEMPO_TERMS)})\b|{SLOWER}|{FASTER}|{BACK}", re.I)


def tempo_marks(pdf_path):
    """Metronome marks ("♩ = 80" -> 80 quarter notes per minute) and tempo words ("rit.", "Allegro")
    from the PDF's text layer: [(page, bpm or words, x, y)], positions as page fractions. Notation
    software draws the note as a SMuFL glyph and "= 80" as text right after it. Empty for scans."""
    found = []
    with pymupdf.open(pdf_path) as pdf:
        for page in pdf:
            W, H = page.rect.width, page.rect.height
            spans = [s for b in page.get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"]]
            for k, span in enumerate(spans):
                glyph = span["text"].strip()
                x0, y0, _, y1 = span["bbox"]
                at = (x0 / W, (y0 + y1) / 2 / H)
                note = METRONOME_NOTES.get(glyph[:1])
                if note is not None:
                    rest = "".join(s["text"] for s in spans[k + 1:k + 3] if abs(s["bbox"][1] - y0) < 15)
                    dots = (glyph[1:] + rest).count("\uECB7")
                    number = re.match(r"\s*(?:\uECB7\s*)*=\s*(\d{2,3})(?!\d)", glyph[1:] + rest)
                    if number:
                        found.append((page.number, round(int(number[1]) * note * (2 - 0.5 ** dots)), *at))
                elif len(glyph.rstrip(". -_")) < 30 and TEMPO_WORDS.search(glyph):  # "rall......": its dots run on  # short: not a title or copyright line
                    found.append((page.number, glyph, *at))
    return found


def metronome_mark(pdf_path):
    """The opening metronome mark (the first one on page 1) in quarter notes per minute, or None."""
    return next((v for page, v, *_ in tempo_marks(pdf_path) if page == 0 and not isinstance(v, str)), None)


def tempo_bars(marks, systems):
    """Tempo marks (tempo_marks) on a bar grid (omr_grid or pdf_grid) -> [(bar index, bpm or words)].
    A mark belongs to the system it sits in or just above, then to the bar under its start."""
    bases, total, placed = [], 0, []
    for system in systems:
        bases.append(total)
        total += len(system[3])
    for page, value, x, y in marks:
        here = [i for i, s in enumerate(systems) if s[0] == page and s[3] and s[1] == s[1]]  # s[1] == s[1]: not NaN
        if not here:
            continue
        # above a system: its own; below one: the next system is still preferred unless it's twice as far
        i = min(here, key=lambda i: systems[i][1] - y if y < systems[i][1] else max(y - systems[i][2], 0) * 2)
        bars = systems[i][3]
        placed.append((bases[i] + next((k for k, (_, right) in enumerate(bars) if x < right), len(bars) - 1), value))
    return sorted(placed, key=lambda m: m[0])


# SMuFL clefs -> (sign, octaves away from the plain clef: an "8" or "15" above or below it)
SMUFL_CLEFS = {0xE050: ("G", 0), 0xE051: ("G", -2), 0xE052: ("G", -1), 0xE053: ("G", 1), 0xE054: ("G", 2),
               0xE062: ("F", 0), 0xE063: ("F", -2), 0xE064: ("F", -1), 0xE065: ("F", 1), 0xE066: ("F", 2)}


def printed_clefs(pdf_path):
    """Every G and F clef drawn as a SMuFL glyph: [(page, sign, octaves, x, y)], positions as
    page fractions. Empty for scans and LilyPond PDFs."""
    found = []
    with pymupdf.open(pdf_path) as pdf:
        for page in pdf:
            W, H = page.rect.width, page.rect.height
            for block in page.get_text("rawdict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        for c in span["chars"]:
                            if ord(c["c"]) in SMUFL_CLEFS:
                                x0, y0, x1, y1 = c["bbox"]
                                found.append((page.number, *SMUFL_CLEFS[ord(c["c"])], x0 / W, (y0 + y1) / 2 / H))
    return found


def omr_clefs(book):
    """The clefs Audiveris read its notes with, in printed_clefs' form: the ones in its .omr book,
    and a treble clef at the start of each staff where it found none (it reads such a staff as
    treble: Once upon a December's bass clefs with an "8" above, from the second line on)."""
    found = []
    octaves = {"8VA": 1, "8VB": -1, "15MA": 2, "15MB": -2}
    with zipfile.ZipFile(book) as archive:
        sheets = sorted((int(m[1]), m[0]) for m in map(lambda n: re.fullmatch(r"sheet#(\d+)/sheet#\1.xml", n),
                                                      archive.namelist()) if m)
        for number, name in sheets:
            root = ET.fromstring(archive.read(name))
            picture = root.find("picture")
            W, H = float(picture.get("width")), float(picture.get("height"))
            clefs = {}
            for clef in root.iter("clef"):
                bounds, shape = clef.find("bounds"), clef.get("shape") or ""
                if bounds is None or None in map(bounds.get, "xywh") or clef.get("kind") not in ("TREBLE", "BASS"):
                    continue
                x, y, w, h = (float(bounds.get(k)) for k in "xywh")
                clefs.setdefault(clef.get("staff"), []).append(x)
                found.append((number - 1, "G" if clef.get("kind") == "TREBLE" else "F",
                              octaves.get(shape.rsplit("_", 1)[-1], 0), x / W, (y + h / 2) / H))
            for staff in root.iter("staff"):
                header, ys = staff.find("header"), [float(pt.get("y")) for pt in staff.iter("point")]
                if header is None or not ys or any(x <= float(header.get("stop")) for x in clefs.get(staff.get("id"), [])):
                    continue
                found.append((number - 1, "G", 0, float(header.get("start")) / W, sum(ys) / len(ys) / H))
    return found


def clef_bars(clefs, systems):
    """Clefs (printed_clefs or omr_clefs) on a bar grid (omr_grid or pdf_grid) ->
    [(bar index, staff, sign, octaves)], staff 1 or 2 (upper or lower half of the system). A clef
    just before a bar line (a change, or the courtesy clef at a system's end) belongs to the next
    bar; of two in one bar, the later one."""
    bases, total, placed = [], 0, []
    for system in systems:
        bases.append(total)
        total += len(system[3])
    for page, sign, octaves, x, y in clefs:
        i = next((i for i, s in enumerate(systems) if s[0] == page and s[3] and s[1] - 0.01 <= y <= s[2] + 0.01), None)
        if i is None:
            continue
        _, top, bottom, bars = systems[i]
        b = next((k for k, (_, right) in enumerate(bars) if x < right), len(bars) - 1)
        if x > bars[b][1] - 0.03:  # drawn right before the bar line
            b += 1
        placed.append((bases[i] + b, 1 if y < (top + bottom) / 2 else 2, x, sign, octaves))
    last = {(bar, staff): (sign, octaves) for bar, staff, x, sign, octaves in sorted(placed)}
    return sorted((bar, staff, *clef) for (bar, staff), clef in last.items())


def place_symbols(symbols, book):
    """Map page positions to music: [{"kind", "bar", "quarter", "staves"}], using Audiveris's
    measure stacks (page x-range per bar) and their time slots. bar is the 0-based index across
    the whole book; staves are 0-based positions within the line (0 = top staff)."""
    placed, bar_base = [], 0
    with zipfile.ZipFile(book) as archive:
        sheets = sorted((int(m[1]), m[0]) for m in map(lambda n: re.fullmatch(r"sheet#(\d+)/sheet#\1.xml", n),
                                                      archive.namelist()) if m)
        for number, name in sheets:
            root = ET.fromstring(archive.read(name))
            picture = root.find("picture")
            W, H = float(picture.get("width")), float(picture.get("height"))
            systems = []
            for system in root.iter("system"):
                staves = []
                for staff in system.iter("staff"):
                    ys = [float(pt.get("y")) for line in staff.iter("line") for pt in line.iter("point")]
                    if ys:
                        staves.append((min(ys), max(ys)))
                stacks = [(float(st.get("left")), float(st.get("right")),
                           [(float(sl.get("x-offset")), float(Fraction(sl.get("time-offset"))) * 4)
                            for sl in st.iter("slot")]) for st in system.iter("stack")]
                systems.append((staves, stacks, bar_base))
                bar_base += len(stacks)
            for page, kind, x, top, bottom in symbols:
                if page != number - 1:
                    continue
                x, top, bottom = x * W, top * H, bottom * H
                middle = (top + bottom) / 2
                in_system = [s for s in systems if s[0] and s[1]]
                if not in_system:
                    continue
                gap = lambda s: max(s[0][0][0] - bottom, top - s[0][-1][1], 0)  # vertical distance to the system
                staves, stacks, base = min(in_system, key=gap)
                index = min(range(len(stacks)), key=lambda i: 0 if stacks[i][0] <= x <= stacks[i][1]
                            else min(abs(x - stacks[i][0]), abs(x - stacks[i][1])))
                left, _, slots = stacks[index]
                if not slots:
                    continue
                if kind.startswith("tuplet"):  # centered on its notes; matched to them in piano.apply_tuplets
                    if x < left + slots[0][0] - 4:  # left of the bar's first note: a bar number
                        continue
                    nearest = min(range(len(staves)), key=lambda i: max(staves[i][0] - middle, middle - staves[i][1], 0))
                    placed.append({"kind": "tuplet", "count": int(kind[6:]), "bar": base + index, "x": x - left,
                                   "slots": slots, "staves": [nearest]})
                    continue
                if kind == "arpeggio":  # drawn left of its chord: the first slot to its right
                    later = [sl for sl in slots if left + sl[0] >= x - 4] or slots[-1:]
                    quarter = min(later, key=lambda sl: sl[0])[1]
                    covered = [i for i, (t, b) in enumerate(staves) if t <= bottom + 4 and b >= top - 4]
                    chosen = covered or [min(range(len(staves)), key=lambda i: abs((staves[i][0] + staves[i][1]) / 2 - middle))]
                else:  # above/below the note it belongs to: nearest slot, nearest staff
                    quarter = min(slots, key=lambda sl: abs(left + sl[0] - x))[1]
                    chosen = [min(range(len(staves)), key=lambda i: max(staves[i][0] - middle, middle - staves[i][1], 0))]
                placed.append({"kind": kind, "bar": base + index, "quarter": quarter, "staves": chosen})
    return placed


PEDAL_DOWN, PEDAL_UP = 0xE650, 0xE655  # SMuFL keyboardPedalPed "Ped." and keyboardPedalUp "*"


def pedal_marks(pdf_path):
    """[(page, "down" | "up" | "sim" | "notch", x, top, bottom)] in page fractions: SMuFL "Ped." and "*"
    glyphs (MuseScore, Dorico, newer Finale), "sim." (keep pedaling likewise) and the line a "Ped." starts,
    which changes the pedal at each notch and lifts it at its end hook. A line broken at a system's end
    goes on, with no "Ped.", from the next system's left; its notches are "notch" (a change if held).
    Scans and path-only PDFs give none."""
    found = []
    with pymupdf.open(pdf_path) as pdf:
        for page in pdf:
            W, H = page.rect.width, page.rect.height
            # ponytail: a line drawn as one path, segments in order (MuseScore); split paths only give the "Ped."
            paths = [[(it[1], it[2]) for it in d["items"] if it[0] == "l"] for d in page.get_drawings()]
            flat = [p for p in paths if p and abs(p[0][0].y - p[0][1].y) < 0.5]  # starting level, not at a hook

            def notches(line, change, top, bottom):
                """Rising above the line: a notch (a change), or the end hook (up)."""
                base, points = line[0][0].y, [b for _, b in line]
                return [(page.number, "up" if all(q.y < base - 1 for q in points[k:]) else change, p.x / W, top / H, bottom / H)
                        for k, p in enumerate(points) if p.y < base - 1 and (k == 0 or points[k - 1].y >= base - 1)]
            for block in page.get_text("rawdict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        x0, y0, x1, y1 = span["bbox"]
                        if "".join(c["c"] for c in span["chars"]).strip().lower() in ("sim.", "simile"):
                            found.append((page.number, "sim", x0 / W, y0 / H, y1 / H))
                        for c in span["chars"]:
                            code, (x0, y0, x1, y1) = ord(c["c"]), c["bbox"]
                            if code == PEDAL_UP:
                                found.append((page.number, "up", (x0 + x1) / 2 / W, y0 / H, y1 / H))
                            if code != PEDAL_DOWN:
                                continue
                            found.append((page.number, "down", x0 / W, y0 / H, y1 / H))  # starts at its note
                            line = next((p for p in flat if x1 - 2 <= p[0][0].x <= x1 + 10 and y0 <= p[0][0].y <= y1 + 2), None)
                            if line:
                                flat.remove(line)
                                found += notches(line, "down", y0, y1)
            # a line with no "Ped." starting at a system's left: the rest of one broken at the system before
            staff = [a.x for p in flat for a, b in p if abs(b.x - a.x) > W / 2]
            for line in flat:
                joined = all(abs(b.x - a.x) + abs(b.y - a.y) < 0.5 for (_, b), (a, _) in zip(line, line[1:]))
                if staff and joined and line[0][0].x < min(staff) + W / 5:
                    found += notches(line, "notch", line[0][0].y - 8, line[0][0].y + 2)
    return found


def omr_grid(book):
    """Audiveris's bars: [(page, top, bottom, [(first note x, right edge) per bar])] per system, in
    book order and page fractions."""
    systems = []
    with zipfile.ZipFile(book) as archive:
        sheets = sorted((int(m[1]), m[0]) for m in map(lambda n: re.fullmatch(r"sheet#(\d+)/sheet#\1.xml", n),
                                                      archive.namelist()) if m)
        for number, name in sheets:
            root = ET.fromstring(archive.read(name))
            picture = root.find("picture")
            W, H = float(picture.get("width")), float(picture.get("height"))
            for system in root.iter("system"):
                ys = [float(pt.get("y")) for staff in system.iter("staff") for line in staff.iter("line") for pt in line.iter("point")] or [float("nan")]
                systems.append((number - 1, min(ys) / H, max(ys) / H,
                                [((float(st.get("left")) + min((float(sl.get("x-offset")) for sl in st.iter("slot")),
                                                                default=0)) / W, float(st.get("right")) / W)
                                 for st in system.iter("stack")]))
    return systems


def pdf_grid(pdf_path):
    """The same bars from the staff and bar lines a notation program drew, for readings with no
    .omr (homr). Bar lines run from a staff's top line to a staff's bottom line; a system's lines
    share one span. A bar's first note is its first stem. Thin filled boxes count as lines (LilyPond
    draws bar lines and stems that way, a bar line in pieces per staff), joined where they meet."""
    systems = []
    with pymupdf.open(pdf_path) as pdf:
        for page in pdf:
            W, H = page.rect.width, page.rect.height
            flat, upright = {}, []
            for d in page.get_drawings():
                for kind, a, *rest in d["items"]:  # quads carry no second point
                    if kind == "re" and a.width < 1.5 and a.height > 5:
                        upright.append(((a.x0 + a.x1) / 2, a.y0, a.y1))
                    if kind != "l":
                        continue
                    b = rest[0]
                    if abs(a.y - b.y) < 0.5 and abs(a.x - b.x) > 20:
                        flat.setdefault((round(min(a.x, b.x)), round(max(a.x, b.x))), []).append(a.y)
                    elif abs(a.x - b.x) < 0.5:
                        upright.append((a.x, min(a.y, b.y), max(a.y, b.y)))
            joined, column = [], []  # a bar line drawn in pieces, end to end; the pieces stay too (a stem may touch a bar line)
            for u in sorted(upright) + [(float("inf"), 0, 0)]:  # columns of pieces at one x, then top to bottom
                if column and u[0] - column[-1][0] >= 0.3:
                    start = len(joined)
                    for x, top, bottom in sorted(column, key=lambda c: c[1]):
                        if len(joined) > start and joined[-1][1] <= top <= joined[-1][2] + 1:
                            joined[-1] = (joined[-1][0], joined[-1][1], max(bottom, joined[-1][2]))
                        else:
                            joined.append((x, top, bottom))
                    column = []
                column.append(u)
            upright += [j for j in joined if j not in upright]
            staves = []  # five evenly spaced lines of one length
            for (left, right), ys in flat.items():
                ys, i = sorted(ys), 0
                while i + 5 <= len(ys):
                    gaps = np.diff(ys[i:i + 5])
                    if 2 < gaps.min() and gaps.max() - gaps.min() < 0.5:
                        staves.append((ys[i], ys[i + 4], left, right))
                        i += 5
                    else:
                        i += 1
            near = lambda y, k: next((s[k] for s in staves if abs(y - s[k]) < 1), None)
            spans = {}
            for x, top, bottom in upright:
                key = (near(top, 0), near(bottom, 1))
                if bottom - top > 5 and None not in key:
                    spans.setdefault(key, []).append(x)
            for (top, bottom), xs in sorted(spans.items()):
                if any(t <= top and bottom <= b and (t, b) != (top, bottom) for t, b in spans):
                    continue  # inside a system's span: one staff's stems, not its bar lines
                start = min((s[2] for s in staves if abs(s[0] - top) < 1), default=min(xs))
                edges = []
                for x in sorted(xs + [start]):
                    if not edges or x - edges[-1] > 5:  # double bar lines are one edge
                        edges.append(x)
                stems = [x for x, y0, y1 in upright if top - 40 < y0 and y1 < bottom + 40 and x not in xs]
                if len(edges) > 1:
                    systems.append((page.number, top / H, bottom / H,
                                    [(min((x for x in stems if a + 2 < x < b - 2), default=a) / W, b / W)
                                     for a, b in zip(edges, edges[1:])]))
    return systems


def pedal_spans(marks, systems):
    """Pedal marks (pedal_marks) on a bar grid (omr_grid or pdf_grid) -> [(down, up)] in bars from
    the start: bar index + how far from its first note to its end. A "Ped." while the pedal is down changes it;
    "sim." below the music changes it at every bar until the next "Ped."; the end releases it."""
    bases, total, events = [], 0, []
    for system in systems:
        bases.append(total)
        total += len(system[3])
    for page, kind, x, top, bottom in marks:
        here = [i for i, s in enumerate(systems) if s[0] == page and s[3] and s[1] == s[1]]  # s[1] == s[1]: not NaN
        if not here:
            continue
        above = [i for i in here if systems[i][1] < (top + bottom) / 2]  # pedal marks sit under their system
        i = max(above, key=lambda i: systems[i][1]) if above else min(here, key=lambda i: systems[i][1])
        _, _, lowest, bars = systems[i]
        if kind == "up" and x >= bars[-1][1] - 0.02:  # a line broken at the end of the system goes on
            continue
        if kind == "sim" and top < lowest:  # "sim." for something else, inside the staves
            continue
        b = next((k for k, (_, right) in enumerate(bars) if x < right), len(bars) - 1)
        first, right = bars[b]
        events.append((bases[i] + b + min(max((x - first) / (right - first), 0), 1), kind))
    downs = sorted(p for p, kind in events if kind == "down")
    for p, kind in list(events):
        if kind == "sim" and downs and downs[0] < p:
            stop = next((d for d in downs if d > p), total)
            events += [(b, "down") for b in range(int(p), total) if b < stop]
    spans, down = [], None
    for p, kind in sorted(events, key=lambda e: (e[0], e[1] != "up")):
        if kind == "down" or (kind in ("up", "notch") and down is not None):  # a held line's notch: a change
            kind = "down" if kind == "notch" else kind
            if down is not None and p > down:
                spans.append((down, p))
            down = p if kind == "down" else None
    return spans + ([(down, total)] if down is not None and down < total else [])


def annotate_pdf(source, output, positions, naming, *, show_names=True, color_notes=False,
                 font="sans", label_color="auto", note_colors=None, method="vector",
                 progress=lambda detail: None):
    """Overlay names and/or colored head ink without replacing original pages.

    method "vector" recolors the PDF's own head shapes; "ai" recolors the page's
    head pixels found by a local AI model (for scans and unusual PDFs).
    """
    if naming not in NAMING:
        raise SheetError("Choose letter names or fixed-Do solfège.")
    if method not in ("vector", "ai"):
        raise SheetError("Choose the standard or AI coloring method.")
    use_ai = method == "ai" and color_notes
    if use_ai and not ai_model():
        raise SheetError("AI coloring needs the oemer model. Install it, then restart the app (see README.md).")
    style = validate_style(show_names, color_notes, font, label_color, note_colors)
    font_file = str(FONTS[font]) if isinstance(FONTS[font], Path) else None
    fontname = font if font_file else FONTS[font]
    text_font = pymupdf.Font(fontfile=font_file) if font_file else pymupdf.Font(fontname)
    count = 0
    with pymupdf.open(source) as pdf, tempfile.TemporaryDirectory() as scratch:
        if len(pdf) != len(positions):
            raise SheetError("The recognized pages do not match the uploaded PDF.")
        for page, notes in zip(pdf, positions):
            drawings = page.get_drawings() if color_notes else []
            ai_done = set()
            if use_ai:
                progress(f"AI coloring page {page.number + 1} of {len(pdf)}")
                ai_done = ai_recolor(page, notes, style["note_colors"], Path(scratch))
            shape = page.new_shape()

            def page_box(normalized):
                a, b, c, d = normalized
                return pymupdf.Rect(a * page.rect.width, b * page.rect.height,
                                    c * page.rect.width, d * page.rect.height)

            for index, item in enumerate(notes):
                box = page_box(item["box"])
                head_color = rgb(style["note_colors"][item["step"]]) if color_notes else (0, 0, 0)
                head = vector_head(drawings, box * page.derotation_matrix) if color_notes else None
                if index in ai_done:
                    pass
                elif head:
                    draw_path(shape, head)
                    shape.finish(color=None, fill=head_color, width=0,
                                 even_odd=head.get("even_odd") or False, closePath=head.get("closePath") or False)
                elif color_notes:
                    if not item.get("ink"):
                        raise SheetError("The shape of a notehead is missing. Upload the sheet again to recognize it.")
                    for ink in item["ink"]:
                        clipped = page_box(ink) & box
                        if not clipped.is_empty:
                            shape.draw_rect(clipped * page.derotation_matrix)
                    shape.finish(color=None, fill=head_color, width=0)
                count += 1
                if not show_names:
                    continue
                name = NAMING[naming][item["step"]]
                # Font metrics center the visible letters inside the head. A small
                # horizontal stretch keeps two/three-letter names tall enough to read.
                size = box.height * (0.72 if item["filled"] else 0.55)
                text_width = text_font.text_length(name, fontsize=size)
                available = box.width * (0.76 if item["filled"] else 0.57)
                stretch = min(1.0, available / text_width)
                start = pymupdf.Point((box.x0 + box.x1 - text_width * stretch) / 2,
                                     (box.y0 + box.y1) / 2 + size * 0.36)
                start = start * page.derotation_matrix
                # The scale is applied in unrotated PDF coordinates.
                scale = pymupdf.Matrix(stretch, 1) if page.rotation in (0, 180) else pymupdf.Matrix(1, stretch)
                text_color = (contrast_color(head_color) if item["filled"] else (0, 0, 0)) if label_color == "auto" else rgb(label_color)
                shape.insert_text(start, name, fontsize=size, fontname=fontname, fontfile=font_file,
                                  color=text_color,
                                  rotate=page.rotation, morph=(start, scale))
            shape.commit(overlay=True)
        if font_file and show_names:
            pdf.subset_fonts()  # keep only the letters used (Do, Re, …), not the whole font
        # garbage=3 merges the per-page copies of an embedded font; built-in fonts need none.
        pdf.save(output, garbage=3 if font_file else 0, deflate=True)
    return count


def pdf_previews(path, folder):
    """Only previews are rasterized. The downloadable PDF retains original vectors."""
    paths = []
    with pymupdf.open(path) as pdf:
        for i, page in enumerate(pdf, 1):
            image = folder / f"page-{i}.png"
            page.get_pixmap(dpi=144, alpha=False).save(image)
            paths.append(image)
    return paths
