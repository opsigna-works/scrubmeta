"""Legacy Office (.doc, .xls, .ppt) cleaned in place, using only the standard library."""
import struct
import zlib


class Stream:
    """One stream of an OLE (CFB) file: where each piece lives inside the file."""
    def __init__(self, unit, offs, size):
        self.u, self.offs, self.size = unit, offs, size

    def read(self, buf):
        return b"".join(bytes(buf[o:o + self.u]) for o in self.offs)[:self.size]

    def write(self, buf, rel, data):
        if rel < 0 or rel + len(data) > self.size:
            raise ValueError("write outside the stream")
        for i, b in enumerate(data):
            r = rel + i
            buf[self.offs[r // self.u] + r % self.u] = b


def _streams(buf):
    """Parse the CFB structure (header, DIFAT, FAT, miniFAT, directory). Returns {name: Stream}."""
    if bytes(buf[:8]) != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError("not an OLE/CFB file")
    u32 = lambda o: struct.unpack_from("<I", buf, o)[0]
    ss = 1 << struct.unpack_from("<H", buf, 0x1E)[0]
    mss = 1 << struct.unpack_from("<H", buf, 0x20)[0]
    nfat, dir0, _tx, cutoff, mf0, _nmf, dif0, ndif = struct.unpack_from("<8I", buf, 0x2C)
    off = lambda s: (s + 1) * ss
    difat = list(struct.unpack_from("<109I", buf, 0x4C))
    s = dif0
    for _ in range(ndif):
        if s >= 0xFFFFFFFA:
            break
        difat += list(struct.unpack_from("<%dI" % (ss // 4 - 1), buf, off(s)))
        s = u32(off(s) + ss - 4)
    fat = []
    for fs in [x for x in difat if x < 0xFFFFFFFA][:nfat]:
        fat += list(struct.unpack_from("<%dI" % (ss // 4), buf, off(fs)))

    def chain(s, table):
        out = []
        while s < 0xFFFFFFFA:
            if s >= len(table) or len(out) > len(table):
                raise ValueError("broken sector chain")
            out.append(s)
            s = table[s]
        return out

    entries = []
    for ds in chain(dir0, fat):
        for i in range(ss // 128):
            e = off(ds) + i * 128
            nl = struct.unpack_from("<H", buf, e + 0x40)[0]
            kind = buf[e + 0x42]
            if kind in (2, 5) and 2 <= nl <= 64:
                name = bytes(buf[e:e + nl - 2]).decode("utf-16-le", "replace")
                entries.append((name, kind, u32(e + 0x74), u32(e + 0x78)))
    root = next((x for x in entries if x[1] == 5), None)
    if root is None:
        raise ValueError("OLE file without root entry")
    mini_offs = [off(s) for s in chain(root[2], fat)] if root[3] else []
    minifat = []
    for s in chain(mf0, fat) if mf0 < 0xFFFFFFFA else []:
        minifat += list(struct.unpack_from("<%dI" % (ss // 4), buf, off(s)))
    streams = {}
    for name, kind, start, size in entries:
        if kind != 2:
            continue
        if size < cutoff:
            offs = []
            for m in (chain(start, minifat) if size else []):
                r = m * mss
                offs.append(mini_offs[r // ss] + r % ss)
            streams[name] = Stream(mss, offs, size)
        else:
            streams[name] = Stream(ss, [off(s) for s in chain(start, fat)], size)
        if len(streams[name].offs) * streams[name].u < size:
            raise ValueError("stream %r shorter than its size" % name)
    return streams


def _clean_properties(buf, fl, names):
    """Blank a property set in place: strings, dates, vectors, blobs, thumbnail.

    Keeps code page, dictionary and numbers. Adds author/last author/manager/company to `names`
    so that they can be erased where they are repeated."""
    d = fl.read(buf)
    if len(d) < 48 or d[:2] != b"\xfe\xff":
        return 0
    u16 = lambda o: struct.unpack_from("<H", d, o)[0]
    u32 = lambda o: struct.unpack_from("<I", d, o)[0]
    changes = 0
    for k in range(u32(24)):
        fmtid = d[28 + k * 20:44 + k * 20].hex()
        so = u32(44 + k * 20)
        size, nprop = u32(so), u32(so + 4)
        if so + size > len(d) or nprop > 4096:
            raise ValueError("inconsistent property set")
        props = [struct.unpack_from("<II", d, so + 8 + 8 * i) for i in range(nprop)]
        if any(o >= size for _, o in props):
            raise ValueError("property outside its section")
        cp = next((u16(so + o + 4) for p, o in props if p == 1), 1252)
        bounds = sorted({o for _, o in props} | {size})
        for pid, o in props:
            if pid in (0, 1) or pid & 0x80000000:
                continue
            a, b = so + o, so + next(x for x in bounds if x > o)
            t = u16(a)
            if t in (0x1E, 0x1F):
                n = u32(a + 4)
                raw = d[a + 8:a + 8 + (n * 2 if t == 0x1F else n)]
                # author/last author (Summary f29f85e0...) and manager/company (DocSummary d5cdd502...)
                if (fmtid.startswith("e0859ff2") and pid in (4, 8)) or (fmtid.startswith("02d5cdd5") and pid in (14, 15)):
                    enc = "utf-16-le" if (t == 0x1F or cp == 1200) else ("utf-8" if cp == 65001 else "cp%d" % cp)
                    try:
                        v = raw.decode(enc).rstrip("\x00").strip()
                    except (LookupError, UnicodeDecodeError):
                        v = raw.decode("latin-1").rstrip("\x00").strip()
                    if len(v) >= 3:
                        names.add(v)
                z0 = a + 8
            elif t == 0x40:
                z0, b = a + 4, min(b, a + 12)
            elif t & 0x1000 or t in (0x41, 0x46, 0x47):
                z0 = a + 4
            else:
                continue
            if any(d[z0:b]):
                fl.write(buf, z0, bytes(b - z0))
                changes += 1
    return changes


def _blank_names(buf, fl, names):
    """Overwrite every occurrence of the names with spaces of the same length (UTF-16 and 8-bit)."""
    d = fl.read(buf)
    n = 0
    for v in names:
        for enc in ("utf-16-le", "cp1252"):
            try:
                pat = v.encode(enc)
            except UnicodeEncodeError:
                continue
            blank = " ".encode(enc) * len(v)
            i = d.find(pat)
            while i >= 0:
                fl.write(buf, i, blank)
                n += 1
                i = d.find(pat, i + len(pat))
    return n


def _clean_word_authorship(buf, wdf, table):
    """Word 97-2003: who and when of revisions and comments, which are NOT in the property sets.

    Table stream (MS-DOC FibRgFcLcb97/2002): names become spaces, dates become zero.
    WordDocument stream: dates of revision marks in the formatting pages (FKP). Text is never touched."""
    wd, t = wdf.read(buf), table.read(buf)
    nfl = struct.unpack_from("<H", wd, 0x98)[0]

    def pair(i):
        if i >= nfl or 0x9A + 8 * i + 8 > len(wd):
            return 0, 0
        fc, lcb = struct.unpack_from("<II", wd, 0x9A + 8 * i)
        return (fc, lcb) if lcb and fc + lcb <= len(t) else (0, 0)

    done = {"word_authors": 0, "mark_dates": 0}

    def blank(o, cch, end):  # cch UTF-16 characters at t[o:] become spaces
        if o + 2 * cch > end:
            raise ValueError("string outside its list in the Word table stream")
        if any(t[o + 2 * k:o + 2 * k + 2] != b" \x00" for k in range(cch)):
            table.write(buf, o, " ".encode("utf-16-le") * cch)
            done["word_authors"] += 1

    def sttb(i):  # extended Sttb: 0xFFFF, cData u16, cbExtra u16, (cch u16 + UTF-16 + extra)*
        fc, lcb = pair(i)
        if lcb < 6 or struct.unpack_from("<H", t, fc)[0] != 0xFFFF:
            return
        n, extra = struct.unpack_from("<HH", t, fc + 2)
        o, end = fc + 6, fc + lcb
        for _ in range(n):
            cch = struct.unpack_from("<H", t, o)[0]
            blank(o + 2, cch, end)
            o += 2 + 2 * cch + extra

    for i in (51, 71, 72):  # SttbfRMark, SttbSavedBy, SttbFnm
        sttb(i)
    for i in (35, 36):  # AutosaveSource (Xstz), GrpXstAtnOwners (consecutive Xst)
        fc, lcb = pair(i)
        o, end = fc, fc + lcb
        while lcb and o + 2 <= end:
            cch = struct.unpack_from("<H", t, o)[0]
            blank(o + 2, cch, end)
            o += 2 + 2 * cch + (2 if i == 35 else 0)
            if i == 35:
                break
    fc, lcb = pair(4)  # PlcfandRef: CP[n+1] + ATRDPre10[n] (30 B; xstUsrInitl = cch + 9 chars)
    if lcb >= 34 and (lcb - 4) % 34 == 0:
        n = (lcb - 4) // 34
        for k in range(n):
            a = fc + 4 * (n + 1) + 30 * k
            blank(a + 2, min(t[a], 9), a + 20)
    fc, lcb = pair(112)  # AtrdExtra: ATRDPost10 (18 B), comment DTTM first
    for k in range(lcb // 18):
        if any(t[fc + 18 * k:fc + 18 * k + 4]):
            table.write(buf, fc + 18 * k, bytes(4))
            done["mark_dates"] += 1

    # sprm -> offset of the DTTM in its operand: CDttmRMark, CDttmRMarkDel, and PropRMark
    # (cb, fPropRMark, ibst, dttm) of CPropRMark90 / PPropRMark90
    dates = {0x6805: 0, 0x6864: 0, 0xCA89: 4, 0xC63F: 4}

    def sprms(o, end):
        while o + 2 <= end:
            s = struct.unpack_from("<H", wd, o)[0]
            a, spra = o + 2, s >> 13
            if spra == 6:
                if a >= end:
                    return
                if s == 0xD608:
                    n = struct.unpack_from("<H", wd, a)[0] + 1
                elif s == 0xC615 and wd[a] == 255:
                    return  # long PChgTabs: rare, the rest of this run is not inspected
                else:
                    n = 1 + wd[a]
            else:
                n = (1, 1, 2, 4, 2, 2, 0, 3)[spra]
            if a + n > end:
                return
            if s in dates and n >= dates[s] + 4 and any(wd[a + dates[s]:a + dates[s] + 4]):
                wdf.write(buf, a + dates[s], bytes(4))
                done["mark_dates"] += 1
            o = a + n

    for i, papx in ((12, False), (13, True)):  # PlcBteChpx / PlcBtePapx -> 512-byte FKP pages
        fc, lcb = pair(i)
        if lcb < 12 or (lcb - 4) % 8:
            continue
        n = (lcb - 4) // 8
        for k in range(n):
            p = (struct.unpack_from("<I", t, fc + 4 * (n + 1) + 4 * k)[0] & 0x3FFFFF) * 512
            if p + 512 > len(wd):
                continue
            c = wd[p + 511]
            if 4 * (c + 1) + (13 if papx else 1) * c > 511:
                continue
            for j in range(c):
                b = 2 * wd[p + 4 * (c + 1) + (13 * j if papx else j)]
                if not b:
                    continue
                if papx:
                    cb = wd[p + b]
                    start, size = (p + b + 1, 2 * cb - 1) if cb else (p + b + 2, 2 * wd[p + b + 1])
                    start, size = start + 2, size - 2  # istd
                else:
                    start, size = p + b + 1, wd[p + b]
                if size > 0 and start + size <= p + 511:
                    sprms(start, start + size)
    return done


def _clean_pictures(buf, stream):
    """Blank metadata of embedded JPEG and PNG pictures without moving a byte."""
    d, n = stream.read(buf), 0
    i = d.find(b"\xff\xd8\xff")
    while i >= 0:
        o, segments = i + 2, []
        while o + 4 <= len(d) and d[o] == 0xFF and 0xC0 <= d[o + 1] <= 0xFE and d[o + 1] not in (0xD8, 0xD9, 0xDA):
            size = struct.unpack_from(">H", d, o + 2)[0]
            if size < 2:
                break
            m = d[o + 1]
            if m == 0xFE or (0xE1 <= m <= 0xEF and m not in (0xE2, 0xEE)):
                segments.append((o + 4, size - 2))
            o += 2 + size
        if d[o:o + 2] == b"\xff\xda":  # only a header that parses up to the image data is a real JPEG
            for a, size in segments:
                if any(d[a:a + size]):
                    stream.write(buf, a, bytes(size))
                    n += 1
        else:
            o = i + 3
        i = d.find(b"\xff\xd8\xff", o)
    i = d.find(b"\x89PNG\r\n\x1a\n")
    while i >= 0:
        o = i + 8
        while o + 12 <= len(d):
            size, kind = struct.unpack_from(">I4s", d, o)
            if o + 12 + size > len(d) or kind == b"IEND":
                break
            if kind in (b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"):
                blank = b"skIp" + bytes(size)  # an ancillary chunk type that every reader ignores
                stream.write(buf, o + 4, blank + struct.pack(">I", zlib.crc32(blank)))
                n += 1
            o += 12 + size
        i = d.find(b"\x89PNG\r\n\x1a\n", o)
    return n


def _excel_drawings(wb, stream):
    """The pictures of a workbook: MSODRAWINGGROUP records and their CONTINUEs joined into one stream."""
    offs, i, inside = [], 0, False
    while i + 4 <= len(wb):
        kind, n = struct.unpack_from("<HH", wb, i)
        inside = kind == 0x00EB or (inside and kind == 0x003C)
        if inside:
            offs += [stream.offs[r // stream.u] + r % stream.u for r in range(i + 4, min(i + 4 + n, len(wb)))]
        i += 4 + n
    return Stream(1, offs, len(offs))


def clean_ole(path):
    """Clean a .doc/.xls/.ppt in place, without converting it or changing its size."""
    with open(path, "rb") as f:
        buf = bytearray(f.read())
    fls = _streams(buf)
    names, done = set(), {}
    for nm in ("\x05SummaryInformation", "\x05DocumentSummaryInformation"):
        if nm in fls:
            done["properties"] = done.get("properties", 0) + _clean_properties(buf, fls[nm], names)
    if "WordDocument" in fls:
        wd = fls["WordDocument"].read(buf)
        if len(wd) >= 0x19A and struct.unpack_from("<H", wd, 0)[0] == 0xA5EC:
            table = fls.get("1Table" if struct.unpack_from("<H", wd, 0x0A)[0] & 0x0200 else "0Table")
            if table is not None:
                fc, lcb = struct.unpack_from("<II", wd, 0x192)
                if lcb >= 0x26 and fc + 0x26 <= table.size:
                    # DopBase: dttmCreated, dttmRevised, dttmLastPrint, nRev, tmEdited
                    table.write(buf, fc + 0x14, bytes(0x12))
                    done["word_dates"] = 1
                done["table_names"] = _blank_names(buf, table, names)
                done.update(_clean_word_authorship(buf, fls["WordDocument"], table))
    for nm in ("Workbook", "Book"):
        if nm in fls:
            wb = fls[nm].read(buf)
            i = 0
            while i + 4 <= len(wb):
                kind, n = struct.unpack_from("<HH", wb, i)
                if kind == 0x005C and n >= 3:
                    fls[nm].write(buf, i + 4, b"\x00\x00\x00" + b" " * (n - 3))
                    done["excel_user"] = 1
                if kind == 0x000A:
                    break
                i += 4 + n
    if "Current User" in fls:
        cu = fls["Current User"].read(buf)
        if len(cu) >= 28:
            n = struct.unpack_from("<H", cu, 20)[0]
            if 28 + n <= len(cu):
                fls["Current User"].write(buf, 28, b" " * n)
                if 32 + 3 * n <= len(cu):
                    fls["Current User"].write(buf, 32 + n, " ".encode("utf-16-le") * n)
                done["ppt_user"] = 1
    for nm, stream in fls.items():
        if nm in ("Workbook", "Book"):
            stream = _excel_drawings(stream.read(buf), stream)
        done["pictures"] = done.get("pictures", 0) + _clean_pictures(buf, stream)
    with open(path, "r+b") as f:
        f.write(buf)
    return done
