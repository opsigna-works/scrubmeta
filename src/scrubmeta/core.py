"""Cleaners for every format except legacy Office (see ole.py)."""
import filecmp
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from .ole import clean_ole

PDF = {".pdf"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff", ".heic", ".avif"}
OLE = {".doc", ".xls", ".ppt"}
ZIPS = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".odg", ".epub"}
VECTOR = {".svg"}
MEDIA = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".wav", ".mp3", ".m4a", ".ogg", ".opus", ".flac"}
SUPPORTED = PDF | IMAGES | OLE | ZIPS | VECTOR | MEDIA

# Actions that run by themselves or send data out.
ACTIVE_ACTIONS = {"/JavaScript", "/URI", "/Launch", "/SubmitForm", "/ImportData", "/GoToR", "/GoToE"}
# A link the reader clicks is content, so those stay.
LINK_ACTIONS = {"/URI", "/GoToR", "/GoToE"}


class Skip(Exception):
    """The file was deliberately left alone; its metadata is still there."""


def run(cmd, cwd=None, timeout=600):
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace",
                           stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError(f"{cmd[0]} is not installed") from None
    return r.returncode, (r.stderr.strip() or r.stdout.strip())[:300]


def strip_jpeg(b):
    """Drop EXIF/XMP, IPTC, C2PA, comments and other APPn segments without recompressing.

    Keeps APP0 (JFIF), APP2 (ICC profile) and APP14 (Adobe colour transform).
    """
    if b[:2] != b"\xff\xd8":
        return b
    out, i = bytearray(b[:2]), 2
    while i < len(b) - 3:
        if b[i] != 0xFF:
            return b
        m = b[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xDA, 0xD9):
            return bytes(out + b[i:])
        if m == 0x01 or 0xD0 <= m <= 0xD7:
            out += b[i:i + 2]
            i += 2
            continue
        size = int.from_bytes(b[i + 2:i + 4], "big")
        if not (m == 0xFE or (0xE1 <= m <= 0xEF and m not in (0xE2, 0xEE))):
            out += b[i:i + 2 + size]
        i += 2 + size
    return b


def clean_pdf(src, dst, break_signatures=False):
    import pikepdf
    containers = (pikepdf.Dictionary, pikepdf.Stream)
    try:
        pdf = pikepdf.open(src)
    except pikepdf.PasswordError:
        raise Skip("encrypted PDF") from None
    with pdf:
        if pdf.is_encrypted:
            raise Skip("encrypted PDF")
        if not break_signatures and any("/ByteRange" in o for o in _walk(pdf)):
            raise Skip("digitally signed PDF (use --break-signatures to clean it anyway)")
        if "/Info" in pdf.trailer:
            del pdf.trailer["/Info"]
        root = pdf.Root
        if "/Names" in root and "/JavaScript" in root.Names:
            del root.Names["/JavaScript"]
        action = root.get("/OpenAction")
        if isinstance(action, pikepdf.Dictionary) and action.get("/S") in ACTIVE_ACTIONS:
            del root["/OpenAction"]
        for obj in _walk(pdf):
            for k in ("/Metadata", "/PieceInfo", "/LastModified", "/AA"):
                if k in obj:
                    del obj[k]
            for k in [k for k in obj.keys() if k.startswith("/PTEX.")]:
                del obj[k]  # pdfTeX stores author/file name of every included figure
            if obj.get("/S") == "/JavaScript" and "/JS" in obj:
                del obj["/JS"]
            action = obj.get("/A")
            if isinstance(action, pikepdf.Dictionary) and action.get("/S") in ACTIVE_ACTIONS - LINK_ACTIONS:
                del obj["/A"]
            if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == "/Image" and _is_jpeg(obj):
                raw = obj.read_raw_bytes()
                new = strip_jpeg(raw)
                if new != raw:
                    obj.write(new, filter=pikepdf.Name.DCTDecode)
        pdf.save(dst, deterministic_id=True, compress_streams=True,
                 object_stream_mode=pikepdf.ObjectStreamMode.generate)


def _is_jpeg(stream):
    import pikepdf
    f = stream.get("/Filter")
    if isinstance(f, pikepdf.Array):
        return len(f) == 1 and f[0] == "/DCTDecode"
    return f == "/DCTDecode"


def _walk(pdf):
    """Every dictionary and stream in the file, including those nested directly inside others."""
    import pikepdf
    for top in pdf.objects:
        stack = [top]
        while stack:
            obj = stack.pop()
            if isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
                yield obj
                children = [obj.get(k) for k in list(obj.keys())]
            elif isinstance(obj, pikepdf.Array):
                children = list(obj)
            else:
                continue
            stack += [c for c in children
                      if isinstance(c, (pikepdf.Dictionary, pikepdf.Array)) and not c.is_indirect]


def clean_image(path):
    cmd = ["exiftool", "-q", "-q", "-overwrite_original", "-P", "-all=", "--icc_profile:all"]
    if path.lower().endswith((".tif", ".tiff")):
        cmd.append("-CommonIFD0=")  # in TIFF, -all= leaves Artist, Software, dates... in IFD0
    cmd += ["-tagsfromfile", "@", "-IFD0:Orientation"]  # without it, phone photos would show up rotated
    code, msg = run(cmd + [path], timeout=120)
    if code:
        raise RuntimeError("exiftool: " + msg)


def clean_zip(path, work, notes):
    """mat2 for the document itself, exiftool for every image inside it.

    mat2 recompresses embedded JPEGs, which costs quality on every run, so images are
    taken from the original document and cleaned losslessly instead.
    """
    name = os.path.basename(path)
    backup = os.path.join(work, "original")
    shutil.copyfile(path, backup)
    code, _ = run(["mat2", "--inplace", name], cwd=work)
    if code:  # a member mat2 does not know (e.g. an .emf picture): keep it, clean the rest
        shutil.copyfile(backup, path)
        code, msg = run(["mat2", "--inplace", "--unknown-members", "keep", name], cwd=work)
        if code:
            raise RuntimeError("mat2: " + msg)
        notes.append("kept embedded parts of unknown type; they may carry metadata")
    out = os.path.join(work, "rezipped")
    with zipfile.ZipFile(backup) as orig, zipfile.ZipFile(path) as zin, zipfile.ZipFile(out, "w") as zout:
        originals = set(orig.namelist())
        for info in zin.infolist():
            data = zin.read(info)
            ext = os.path.splitext(info.filename)[1].lower()
            if ext in IMAGES and info.filename in originals:
                img = os.path.join(work, "img" + ext)
                with open(img, "wb") as f:
                    f.write(orig.read(info.filename))
                try:
                    clean_image(img)
                    with open(img, "rb") as f:
                        data = f.read()
                except RuntimeError as e:
                    notes.append(f"embedded image {info.filename} not cleaned: {e}")
            zi = zipfile.ZipInfo(info.filename, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_STORED if info.filename == "mimetype" else zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            zout.writestr(zi, data)
    os.replace(out, path)


def _canonical(name, data):
    """XML without the noise mat2 adds on every run: namespace prefixes and random slide master ids and EPUB identifiers."""
    if not name.lower().endswith((".xml", ".rels", ".opf")):
        return data
    try:
        xml = ET.canonicalize(data.decode("utf-8-sig"), with_comments=True, rewrite_prefixes=True)
    except (ET.ParseError, UnicodeDecodeError, ValueError):
        return data
    xml = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "uuid", xml) if name.endswith(".opf") else xml
    return re.sub(r'(<[^<>]*sld(?:Master|Layout)Id [^<>]*?\bid=")\d+', r"\1", xml)


def same_zip(a, b):
    """True if cleaning `a` into `b` removed nothing: same members, envelope and content."""
    with zipfile.ZipFile(a) as za, zipfile.ZipFile(b) as zb:
        def envelope(z):
            return z.comment, [(i.filename, i.date_time, i.extra, i.comment) for i in z.infolist()]
        return envelope(za) == envelope(zb) and all(
            _canonical(n, za.read(n)) == _canonical(n, zb.read(n)) for n in za.namelist())


def clean_media(path, work):
    name = os.path.basename(path)
    code, _ = run(["mat2", "--inplace", name], cwd=work)
    if code == 0:
        return
    # Containers mat2 cannot handle: copy the streams, drop tags, chapters and data tracks (GPS telemetry).
    # The first remux can still adjust duration tags, so repeat until the output settles.
    out = os.path.join(work, "remuxed" + os.path.splitext(name)[1])
    for _ in range(4):
        code, msg = run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", name, "-map", "0", "-dn",
                         "-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
                         "-c", "copy", "-fflags", "+bitexact", out], cwd=work, timeout=1800)
        if code:
            raise RuntimeError("ffmpeg: " + msg)
        settled = filecmp.cmp(path, out, shallow=False)
        os.replace(out, path)
        if settled:
            break


def clean_file(path, check=False, break_signatures=False):
    """Clean one file. Returns a dict with status: cleaned | unchanged | would-clean | skipped | error."""
    ext = os.path.splitext(path)[1].lower()
    notes = []
    try:
        st = os.stat(path)
        if st.st_size == 0:
            return {"status": "unchanged"}
        # Next to the file, so that the final replace is atomic.
        where = None if check else os.path.dirname(path) or "."
        with tempfile.TemporaryDirectory(prefix=".scrubmeta-", dir=where) as work:
            tmp = os.path.join(work, "file" + ext)
            if ext in PDF:
                clean_pdf(path, tmp, break_signatures)
            else:
                shutil.copyfile(path, tmp)
                if ext in IMAGES:
                    clean_image(tmp)
                elif ext in OLE:
                    clean_ole(tmp)
                elif ext in ZIPS:
                    clean_zip(tmp, work, notes)
                elif ext in VECTOR:
                    code, msg = run(["mat2", "--inplace", "file" + ext], cwd=work)
                    if code:
                        raise RuntimeError("mat2: " + msg)
                else:
                    clean_media(tmp, work)
            if os.path.getsize(tmp) == 0:
                raise RuntimeError("cleaning produced an empty file")
            same = filecmp.cmp(path, tmp, shallow=False) or (ext in ZIPS and same_zip(path, tmp))
            result = {"status": "unchanged" if same else "would-clean" if check else "cleaned"}
            if not same and not check:
                os.chmod(tmp, st.st_mode & 0o7777)
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.replace(tmp, path)
    except Skip as e:
        return {"status": "skipped", "reason": str(e)}
    except Exception as e:  # one bad file must not stop the run; the original is untouched
        return {"status": "error", "reason": f"{type(e).__name__}: {e}"[:400]}
    if notes:
        result["warnings"] = notes
    return result
