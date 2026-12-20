"""Every test looks at what is left on disk, not at what the program says it did."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from scrubmeta.cli import main  # noqa: E402
from scrubmeta.core import strip_jpeg  # noqa: E402

MARK = "Zq7Secret"


def sh(*cmd):
    subprocess.run(cmd, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=180)


def leaks(path):
    """True if the mark is anywhere: raw bytes, zip members, or tags read by exiftool."""
    with open(path, "rb") as f:
        blobs = [f.read()]
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            blobs += [z.read(n) for n in z.namelist()]
    tags = subprocess.run(["exiftool", "-a", "-u", "-s", path], capture_output=True).stdout
    return any(MARK.encode(e) in b for b in blobs + [tags] for e in ("utf-8", "utf-16-le"))


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name

    def path(self, name):
        return os.path.join(self.dir, name)

    def scrub(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--json", *args])
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def image(self, name):
        p = self.path(name)
        sh("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=64x64:d=1", "-frames:v", "1", p)
        sh("exiftool", "-q", "-overwrite_original", *(["-Comment=" + MARK] if name.endswith("gif")
                                                      else ["-Artist=" + MARK, "-XMP-dc:Title=" + MARK]), p)
        return p

    def pdf(self, name, edit=None):
        import pikepdf
        p = self.path(name)
        doc = pikepdf.new()
        doc.add_blank_page()
        doc.docinfo["/Author"] = MARK
        with doc.open_metadata() as m:
            m["dc:title"] = MARK
        if edit:
            edit(doc, pikepdf)
        doc.save(p)
        return p

    def roundtrip(self, p):
        """check says dirty -> clean -> mark gone -> a second pass changes nothing."""
        self.assertTrue(leaks(p), "fixture carries no metadata")
        with open(p, "rb") as f:
            before = f.read()
        self.assertEqual(self.scrub("--check", p)[0], 1)
        with open(p, "rb") as f:
            self.assertEqual(before, f.read(), "--check modified the file")
        code, res = self.scrub(p)
        self.assertEqual((code, res[0]["status"]), (0, "cleaned"), res)
        self.assertFalse(leaks(p), "metadata survived")
        self.assertEqual(self.scrub("--check", p), (0, [{"file": p, "status": "unchanged"}]))
        self.assertEqual(os.listdir(self.dir), [os.path.basename(p)], "leftover files")


class Images(Base):
    def test_formats(self):
        for ext in ("jpg", "png", "webp", "gif", "tif"):
            with self.subTest(ext):
                p = self.image("a." + ext)
                self.roundtrip(p)
                os.unlink(p)

    def test_orientation_survives(self):
        for ext in ("jpg", "webp", "tif"):
            with self.subTest(ext):
                p = self.path("o." + ext)
                sh("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=64x48:d=0.1", "-frames:v", "1", p)
                sh("exiftool", "-q", "-overwrite_original", "-n", "-Orientation=6", "-Artist=" + MARK, p)
                self.roundtrip(p)
                tag = subprocess.run(["exiftool", "-n", "-s3", "-Orientation", p], capture_output=True, text=True)
                self.assertEqual(tag.stdout.strip(), "6")
                os.unlink(p)

    def test_strip_jpeg_keeps_picture(self):
        with open(self.image("a.jpg"), "rb") as f:
            raw = f.read()
        new = strip_jpeg(raw)
        self.assertNotIn(MARK.encode(), new)
        self.assertEqual(raw[raw.index(b"\xff\xda"):], new[new.index(b"\xff\xda"):])


class Pdf(Base):
    def test_info_xmp_and_embedded_jpeg(self):
        with open(self.image("a.jpg"), "rb") as f:
            jpg = f.read()
        os.unlink(self.path("a.jpg"))

        def edit(doc, pk):
            for flt in (pk.Name.DCTDecode, pk.Array([pk.Name.DCTDecode])):
                s = pk.Stream(doc, jpg)
                s.Type, s.Subtype, s.Width, s.Height = pk.Name.XObject, pk.Name.Image, 64, 64
                s.ColorSpace, s.BitsPerComponent, s.Filter = pk.Name.DeviceRGB, 8, flt
                doc.Root["/Keep%d" % isinstance(flt, pk.Array)] = doc.make_indirect(s)
            doc.Root.Nested = pk.Dictionary(Deep=pk.Dictionary(PieceInfo=pk.Dictionary(X=pk.String(MARK))))
        self.roundtrip(self.pdf("a.pdf", edit))

    def test_scripts_go_links_stay(self):
        import pikepdf

        def edit(doc, pk):
            js = pk.Dictionary(S=pk.Name.JavaScript, JS=pk.String("app.alert(1)"))
            doc.Root.OpenAction = js
            link = pk.Dictionary(Type=pk.Name.Annot, Subtype=pk.Name.Link, Rect=[0, 0, 9, 9],
                                 A=pk.Dictionary(S=pk.Name.URI, URI=pk.String("https://example.org")))
            doc.pages[0].Annots = pk.Array([link])
        p = self.pdf("a.pdf", edit)
        self.assertEqual(self.scrub(p)[0], 0)
        with pikepdf.open(p) as doc:
            self.assertNotIn("/OpenAction", doc.Root)
            self.assertEqual(str(doc.pages[0].Annots[0].A.URI), "https://example.org")

    def test_signed_is_left_alone_unless_asked(self):
        def edit(doc, pk):
            doc.Root.Sig = doc.make_indirect(pk.Dictionary(Type=pk.Name.Sig, ByteRange=[0, 1, 2, 3]))
        p = self.pdf("a.pdf", edit)
        code, res = self.scrub(p)
        self.assertEqual((code, res[0]["status"]), (3, "skipped"))
        self.assertTrue(leaks(p))
        self.assertEqual(self.scrub("--break-signatures", p)[0], 0)
        self.assertFalse(leaks(p))

    def test_encrypted_is_left_alone(self):
        import pikepdf
        p = self.pdf("a.pdf")
        with pikepdf.open(p, allow_overwriting_input=True) as doc:
            doc.save(p, encryption=pikepdf.Encryption(owner="o", user=""))
        self.assertEqual(self.scrub(p)[1][0]["status"], "skipped")


class Media(Base):
    def test_formats(self):
        for ext in ("mp3", "flac", "ogg", "opus", "wav", "m4a", "mp4", "mov", "mkv", "webm", "avi"):
            with self.subTest(ext):
                p = self.path("a." + ext)
                src = ["-f", "lavfi", "-i", "sine=d=0.3"]
                if ext in ("mp4", "mov", "mkv", "webm", "avi"):
                    src += ["-f", "lavfi", "-i", "testsrc=s=64x64:d=0.3"]
                sh("ffmpeg", "-v", "error", "-y", *src, "-metadata", "title=" + MARK, p)
                self.roundtrip(p)
                os.unlink(p)


@unittest.skipUnless(shutil.which("soffice"), "LibreOffice not installed")
class Office(Base):
    def test_doc_reviewers(self):
        """Names, initials and dates of reviewers who appear in no document property."""
        ns = " ".join(f'xmlns:{k}="urn:oasis:names:tc:opendocument:xmlns:{k}:1.0"' for k in ("office", "text", "meta"))
        src, p = self.path("r.fodt"), self.path("r.doc")
        with open(src, "w") as f:
            f.write(f'<?xml version="1.0"?><office:document {ns} xmlns:dc="http://purl.org/dc/elements/1.1/" '
                    'office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.text"><office:body>'
                    '<office:text><text:tracked-changes><text:changed-region text:id="c"><text:insertion>'
                    "<office:change-info><dc:creator>Rev7Person</dc:creator><dc:date>2019-05-05T10:00:00</dc:date>"
                    "</office:change-info></text:insertion></text:changed-region></text:tracked-changes><text:p>Hello "
                    '<text:change-start text:change-id="c"/>inserted<text:change-end text:change-id="c"/> end'
                    "<office:annotation><dc:creator>Atn7Person</dc:creator><dc:date>2019-05-05T10:00:00</dc:date>"
                    "<meta:creator-initials>AP7</meta:creator-initials><text:p>note</text:p></office:annotation>"
                    "</text:p></office:text></office:body></office:document>")
        self.convert(src, "doc", self.dir)

        def found():
            with open(p, "rb") as f:
                d = f.read()
            return [m for m in ("Rev7Person", "Atn7Person", "AP7") if m.encode() in d or m.encode("utf-16-le") in d] + (
                ["date"] if bytes.fromhex("802a7507") in d else [])
        self.assertEqual(found(), ["Rev7Person", "Atn7Person", "AP7", "date"])
        self.assertEqual(self.scrub(p)[0], 0)
        self.assertEqual(found(), [])

    def office(self, ext):
        """A document whose author, title and embedded picture carry the mark."""
        with open(self.image("i.jpg"), "rb") as f:
            import base64
            img = base64.b64encode(f.read()).decode()
        ns = " ".join(f'xmlns:{k}="urn:oasis:names:tc:opendocument:xmlns:{v}:1.0"' for k, v in {
            "office": "office", "text": "text", "meta": "meta", "draw": "drawing",
            "table": "table", "svg": "svg-compatible"}.items())
        frame = ('<draw:frame svg:width="2cm" svg:height="2cm"><draw:image><office:binary-data>'
                 + img + "</office:binary-data></draw:image></draw:frame>")
        kind, body = {
            "t": ("text", "<office:text><text:p>Visible body" + frame + "</text:p></office:text>"),
            "s": ("spreadsheet", '<office:spreadsheet><table:table table:name="H"><table:table-row><table:table-cell>'
                  "<text:p>Visible body</text:p>" + frame + "</table:table-cell></table:table-row></table:table></office:spreadsheet>"),
            "p": ("presentation", '<office:presentation><draw:page draw:name="p"><draw:frame svg:width="9cm" '
                  'svg:height="2cm"><draw:text-box><text:p>Visible body</text:p></draw:text-box></draw:frame>'
                  + frame + "</draw:page></office:presentation>"),
        }[{"doc": "t", "docx": "t", "odt": "t", "xls": "s", "xlsx": "s", "ods": "s"}.get(ext, "p")]
        src = self.path("a.fod" + {"text": "t", "spreadsheet": "s", "presentation": "p"}[kind])
        with open(src, "w") as f:
            f.write(f'<?xml version="1.0"?><office:document {ns} xmlns:dc="http://purl.org/dc/elements/1.1/" '
                    f'office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.{kind}"><office:meta>'
                    f"<meta:initial-creator>{MARK}</meta:initial-creator><dc:creator>{MARK}</dc:creator>"
                    f"<dc:title>{MARK}</dc:title></office:meta><office:body>{body}</office:body></office:document>")
        self.convert(src, ext, self.dir)
        os.unlink(src)
        os.unlink(self.path("i.jpg"))
        return self.path("a." + ext)

    def convert(self, src, fmt, out):
        with tempfile.TemporaryDirectory() as profile:
            sh("soffice", f"-env:UserInstallation=file://{profile}", "--headless", "--convert-to", fmt, "--outdir", out, src)

    def check_format(self, ext):
        p = self.office(ext)
        size = os.path.getsize(p)
        self.roundtrip(p)
        if ext in ("doc", "xls", "ppt"):
            self.assertEqual(size, os.path.getsize(p))
        with tempfile.TemporaryDirectory() as out:  # it still opens, and the content is still there
            self.convert(p, "pdf", out)
            text = subprocess.run(["pdftotext", os.path.join(out, "a.pdf"), "-"], capture_output=True, text=True).stdout
        self.assertIn("Visible body", text)


for _ext in ("doc", "xls", "ppt", "docx", "xlsx", "pptx", "odt", "ods", "odp"):
    setattr(Office, "test_" + _ext, lambda self, e=_ext: self.check_format(e))


class Others(Base):
    def test_svg(self):
        p = self.path("a.svg")
        with open(p, "w") as f:
            f.write('<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9" viewBox="0 0 9 9"><metadata>' + MARK
                    + '</metadata><rect width="5" height="5"/></svg>')
        self.roundtrip(p)

    def test_epub(self):
        p = self.path("a.epub")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" '
                       'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile '
                       'full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            z.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
                       'unique-identifier="i"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                       f'<dc:identifier id="i">x</dc:identifier><dc:title>t</dc:title><dc:creator>{MARK}</dc:creator>'
                       '<dc:language>en</dc:language></metadata><manifest><item id="a" href="a.xhtml" '
                       'media-type="application/xhtml+xml"/></manifest><spine><itemref idref="a"/></spine></package>')
            z.writestr("a.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>t'
                       "</title></head><body><p>Visible body</p></body></html>")
        self.roundtrip(p)

    def test_video_rotation_survives(self):
        a, p = self.path("a.mp4"), self.path("b.mp4")
        sh("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=64x48:d=0.3", "-metadata", "title=" + MARK, a)
        sh("ffmpeg", "-v", "error", "-display_rotation", "90", "-i", a, "-c", "copy", p)
        os.unlink(a)
        self.roundtrip(p)
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream_side_data=rotation", p],
                             capture_output=True, text=True).stdout
        self.assertIn("rotation=90", out)


class Behaviour(Base):
    def test_sealed_folder_is_untouched(self):
        for seal in ("MANIFEST.sha256", "x.ots", ".keep-metadata"):
            with self.subTest(seal):
                d = self.path("d" + seal)
                os.makedirs(os.path.join(d, "sub"))
                open(os.path.join(d, seal), "w").close()
                p = shutil.move(self.pdf("a.pdf"), os.path.join(d, "sub", "a.pdf"))
                self.assertEqual(self.scrub(p)[1][0]["status"], "sealed")
                self.assertTrue(leaks(p))

    def test_mode_and_mtime_survive(self):
        p = self.pdf("a.pdf")
        os.chmod(p, 0o640)
        os.utime(p, (1e9, 1e9))
        self.scrub(p)
        self.assertEqual((os.stat(p).st_mode & 0o777, os.stat(p).st_mtime), (0o640, 1e9))

    def test_broken_file_is_reported_and_kept(self):
        for ext in ("pdf", "doc", "docx", "jpg"):
            with self.subTest(ext):
                p = self.path("a." + ext)
                with open(p, "w") as f:
                    f.write("not really")
                self.assertEqual((self.scrub(p)[0], os.path.getsize(p)), (3, 10))

    def test_folder_named_error(self):
        os.mkdir(self.path("errors"))
        p = shutil.move(self.image("a.png"), self.path("errors/a.png"))
        self.assertEqual(self.scrub(self.dir)[0], 0)
        self.assertFalse(leaks(p))

    def test_missing_path_is_usage_error(self):
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
            main([self.path("nope")])
        self.assertEqual(e.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
