# scrubmeta

Remove metadata from files before you share them: author, company, GPS position, camera serial number, editing
history, software names, dates. It works **in place** and **without re-encoding** your pictures, audio or video.

```console
$ scrubmeta --check thesis/
would-clean thesis/cover.jpg
would-clean thesis/draft.doc
$ scrubmeta thesis/
cleaned     thesis/cover.jpg
cleaned     thesis/draft.doc
```

> Files are modified in place and there is no undo. Use `--check` first, and keep a copy of anything irreplaceable.

## What it cleans

| Files | Removed |
|---|---|
| PDF | document info, XMP, per-object metadata, EXIF of embedded JPEGs, document scripts and auto-run actions |
| docx, xlsx, pptx, odt, ods, odp, odg, epub | document properties, plus the metadata of every embedded picture |
| doc, xls, ppt | properties, embedded picture metadata and, in `.doc`, reviewer names, initials and dates |
| jpg, png, webp, gif, tiff, heic, avif, svg | EXIF, XMP, IPTC, comments. Colour profile and orientation are kept |
| mp4, mkv, webm, mov, avi, mp3, m4a, flac, ogg, opus, wav | tags, chapters and data tracks (such as GPS telemetry) |

Running it twice changes nothing the second time, so it fits in hooks and scripts.

## Install

Linux, Python 3.10 or later. scrubmeta drives well-known tools, which you install from your distribution:

```sh
sudo apt install libimage-exiftool-perl mat2 ffmpeg     # Debian, Ubuntu
sudo pacman -S perl-image-exiftool mat2 ffmpeg          # Arch, Manjaro

pipx install git+https://github.com/opsigna-works/scrubmeta
```

## Use

```sh
scrubmeta FILE_OR_FOLDER...        # clean, folders are recursive
scrubmeta --check PATH...          # change nothing, list what would change
scrubmeta --json PATH...           # one JSON object per file
scrubmeta --break-signatures PATH  # also clean signed PDFs (the signature stops being valid)
```

Exit codes: `0` done, `1` `--check` found files to clean, `2` wrong usage, `3` some file could not be cleaned.

### As a pre-commit hook

```yaml
repos:
  - repo: https://github.com/opsigna-works/scrubmeta
    rev: v0.1.0
    hooks:
      - id: scrubmeta
```

## What it leaves alone

- **Encrypted PDFs, and signed PDFs** unless you ask: reported as `skipped`, never silently.
- **Folders holding sealed evidence**: any folder (and its subfolders) containing `MANIFEST.sha256`,
  `CHAIN_OF_CUSTODY.md`, an OpenTimestamps `*.ots` file, or an empty `.keep-metadata` file that you create.
- **Symbolic links**, and `.git`, `node_modules` and virtualenv folders.
- A file that fails is kept exactly as it was, and reported.

## Limits

- It removes metadata, not content. A name written in the text, a face in a photo or a watermark stays.
- Embedded parts of unknown type (some `.emf` pictures, for example) are kept, with a warning.
- It is a convenience, not a guarantee. If your safety depends on it, check the result yourself.

## Tests

```sh
python -m unittest discover -s tests
```

The tests plant a mark in every supported kind of metadata and look for it in the raw bytes afterwards. LibreOffice and
poppler are needed only for the tests.

## Licence

MIT. Provided as is, with no support promised. Forks are welcome.
