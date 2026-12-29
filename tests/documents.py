"""Optional offline document suite. Run with requirements-documents.txt."""

import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from hashlib import sha256
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from brain import documents
from brain.vault import Vault
from tests.smoke_mcp import ROOT, payload

PDF = "Projects/Farol/Report.pdf"
DOC = "01-Projects/Serra/Decisão.docx"
PT = "Decisão aprovada no farol. Revisão amanhã."
EN = "Lighthouse release approved for Friday."


def pdf(*pages, encrypted=False):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        if text is None:
            # One black pixel, without a text layer.
            image = DecodedStreamObject()
            image.set_data(b"q 24 0 0 24 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q")
            page.replace_contents(image)
            continue
        if not text:
            continue
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(
            b"BT /F1 12 Tf 36 720 Td <" + text.encode("cp1252").hex().encode() + b"> Tj ET"
        )
        page.replace_contents(stream)
    if encrypted:
        writer.encrypt("synthetic")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def docx(*paragraphs, extra=(), prefix="", rel="", target="word/document.xml"):
    body = "".join(f"<w:p><w:r><w:t>{escape(t)}</w:t></w:r></w:p>" for t in paragraphs)
    parts = [
        (
            "[Content_Types].xml",
            f'<Types xmlns="{documents.TYPES[1:-1]}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/word/document.xml" ContentType="{documents.MAIN}"/></Types>',
        ),
        (
            "_rels/.rels",
            f'<Relationships xmlns="{documents.RELS[1:-1]}">'
            f'<Relationship Id="rId1" Type="{documents.OFFICE}" Target="{target}"/>{rel}</Relationships>',
        ),
        (
            "word/document.xml",
            f'{prefix}<w:document xmlns:w="{documents.WORD[1:-1]}">'
            f"<w:body>{body}</w:body></w:document>",
        ),
    ]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in [*parts, *extra]:
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


class Documents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "vault"
        self.pdf, self.doc = self.root / PDF, self.root / DOC
        for path in (self.pdf, self.doc):
            path.parent.mkdir(parents=True)
        env = patch.dict(os.environ, LOCALAPPDATA=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.v = Vault(self.root, documents=[PDF, DOC])

    def test_default_scope_and_dependencies(self):
        self.pdf.write_bytes(pdf(PT))
        self.doc.write_bytes(docx(PT))
        (self.root / "Decision.md").write_text("lighthouse")
        default = Vault(self.root)
        self.assertEqual(default.paths(), ["Decision.md"])
        self.assertFalse(default.search("decisao")["results"])
        self.assertEqual(default.read("Decision.md")["start_line"], 1)
        with self.assertRaises(ValueError):
            default.read(PDF, page=1)
        with patch("importlib.metadata.version", side_effect=PackageNotFoundError):
            with self.assertRaisesRegex(ValueError, "requirements-documents"):
                Vault(self.root, documents=[PDF])
            self.assertEqual(Vault(self.root, documents=[DOC]).read(DOC, paragraph=1)["text"], PT)
        for bad in (
            None,
            PDF,
            [None],
            [PDF] * 7,
            ["Report.pdf"],
            ["Projects/Farol/*.pdf"],
            ["/" + PDF],
            ["Projects/Farol/../x.docx"],
            ["Projects/X/.hidden.pdf"],
            ["Projects/X/Private/file.pdf"],
            ["Projects/X/SECRETS.docx"],
            ["Projects/X/Credentials.old.pdf"],
            ["Projects/X/x.docm"],
            ["Projects/X/~$x.docx"],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Vault(self.root, documents=bad)

    def test_incremental_and_revoke(self):
        self.pdf.write_bytes(pdf("cobalt"))
        self.doc.write_bytes(docx("indigo"))
        start = time.perf_counter()
        initial = self.v.status()
        cold = (time.perf_counter() - start) * 1000
        self.assertEqual((initial["updated"], initial["chunks"]), (2, 2))
        with patch.object(documents, "extract", side_effect=AssertionError):
            samples = []
            for _ in range(20):
                start = time.perf_counter()
                warm = self.v.search("indigo")
                samples.append((time.perf_counter() - start) * 1000)
                self.assertEqual(warm["generation"], initial["generation"])
            print(
                f"2 documents build {cold:.1f} ms, warm p50 {sorted(samples)[9]:.1f} p95 {sorted(samples)[18]:.1f} ms"
            )
        with patch("brain.vault._stamp", return_value="fixed"):
            self.v.status()
            self.doc.write_bytes(docx("violet"))
            self.assertEqual(self.v.search("indigo")["results"], [])
            self.assertEqual(self.v.read(DOC, paragraph=1)["text"], "violet")
        renamed = DOC.replace("Decisão", "Novo")
        self.doc.rename(self.root / renamed)
        self.assertFalse(self.v.search("violet")["results"])
        other = Vault(self.root, documents=[renamed])
        self.assertEqual(other.search("violet")["results"][0]["path"], renamed)
        self.assertFalse(other.search("cobalt")["results"])
        with self.assertRaises(ValueError):
            other.read(PDF, page=1)
        (self.root / renamed).unlink()
        self.assertEqual(other.paths(), [])
        self.assertFalse(other.search("violet")["results"])

    def test_withdraw_on_failure(self):
        self.pdf.write_bytes(pdf("cobalt"))
        self.doc.write_bytes(docx("cobalt"))
        self.assertEqual(len(self.v.search("cobalt")["results"]), 2)
        self.pdf.write_bytes(b"%PDF-corrupt")
        self.doc.write_bytes(b"PK-corrupt")
        result = self.v.search("cobalt")
        self.assertEqual(
            (result["results"], result["deleted"], result["skipped_notes"]), ([], 2, 2)
        )
        self.assertEqual(self.v.paths(), [])
        with self.assertRaises(ValueError):
            self.v.read(DOC, paragraph=1)
        self.pdf.write_bytes(pdf("cobalt"))
        self.doc.unlink()
        self.assertTrue(self.v.search("cobalt")["results"])
        with patch.object(documents, "TIMEOUT", 0.001):
            self.assertEqual(self.v.status(refresh=True)["notes"], 0)
            with self.assertRaises(ValueError):
                self.v.read(PDF, page=1)
        self.assertEqual(self.v.status()["updated"], 1)
        self.pdf.write_bytes(b"x" * (documents.MAX_FILE + 1))
        self.assertFalse(self.v.search("cobalt")["results"])

    def test_parser_limits(self):
        for data in (pdf("secret", encrypted=True), pdf(""), pdf(None), pdf(*["a"] * 65)):
            with self.assertRaises(ValueError):
                documents.extract(data, "pdf")
        for data in (
            docx(""),
            docx("x" * 12001),
            docx(*["x"] * 1025),
            docx(*["x" * 12000] * 22),
            docx(PT, extra=[("../evil", "x")]),
            docx(PT, extra=[("word/vbaProject.bin", "x")]),
            docx(PT, extra=[("Word/Document.xml", "x")]),
            docx(PT, extra=[(str(n), "x") for n in range(126)]),
            docx(PT, extra=[("large", b"x" * documents.MAX_EXPANDED)]),
            docx(PT, prefix='<!DOCTYPE doc [<!ENTITY x SYSTEM "file:///no">]>'),
            docx(PT, rel='<Relationship TargetMode="External" Target="https://example.invalid"/>'),
            docx(PT, target="word/other.xml"),
        ):
            with self.assertRaises(ValueError):
                documents.extract(data, "docx")

    def test_links_and_hidden(self):
        outside = self.root.parent / "external"
        outside.mkdir()
        source = outside / "Report.pdf"
        source.write_bytes(pdf("outside"))
        os.link(source, self.pdf)
        self.assertEqual(self.v.paths(), [])
        with self.assertRaises(ValueError):
            self.v.read(PDF, page=1)
        self.pdf.unlink()
        self.pdf.parent.rmdir()
        if os.name == "nt":
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(self.pdf.parent), str(outside)],
                check=True,
                capture_output=True,
            )
        else:
            self.pdf.parent.symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.v.search("outside")["results"])
        with self.assertRaises(ValueError):
            self.v.read(PDF, page=1)
        if os.name == "nt":
            self.doc.write_bytes(docx("orchid"))
            for path in (self.doc, self.doc.parent):
                self.assertTrue(self.v.search("orchid")["results"])
                subprocess.run(["attrib", "+H", str(path)], check=True)
                try:
                    self.assertFalse(self.v.search("orchid")["results"])
                    with self.assertRaises(ValueError):
                        self.v.read(DOC, paragraph=1)
                finally:
                    subprocess.run(["attrib", "-H", str(path)], check=True)

    def test_locations(self):
        text = "word " * 600 + "AUTH-123 reviewed."
        self.doc.write_bytes(docx("", text))
        hit = self.v.search("AUTH-123")["results"][0]
        self.assertIn("AUTH-123", hit["excerpt"])
        self.assertEqual(hit["excerpt"], text[hit["char_offset"] :])
        self.assertEqual(
            self.v.read(DOC, paragraph=2, char_offset=hit["char_offset"])["text"], hit["excerpt"]
        )
        self.assertFalse(self.v.search("AUTH-123", folder="Projects/Farol")["results"])
        self.assertFalse(self.v.search("AUTH-123", note_type="pdf")["results"])
        (self.doc.parent / "note.md").write_text("AUTH-123")
        mixed = self.v.search("AUTH-123")["results"]
        self.assertEqual(len(mixed), 2)
        self.assertEqual(next(row for row in mixed if row["path"].endswith(".md"))["start_line"], 1)
        for args in (
            {},
            {"page": 1},
            {"paragraph": 1},
            {"paragraph": 0},
            {"paragraph": 3},
            {"paragraph": 2, "page": 1},
            {"paragraph": 2, "start_line": 2},
            {"paragraph": 2, "char_offset": len(text)},
        ):
            with self.assertRaises(ValueError):
                self.v.read(DOC, **args)

    def test_stdio(self):
        asyncio.run(self.exercise())

    async def exercise(self):
        original = pdf("Overview", PT)
        self.pdf.write_bytes(original)
        self.doc.write_bytes(docx("Overview", "", PT, EN))
        (self.pdf.parent / "Other.pdf").write_bytes(pdf("unselected"))
        env = dict(
            os.environ,
            BRAIN_VAULT=str(self.root),
            MEMORA_DOCUMENTS=json.dumps([PDF, DOC]),
            MEMORA_E5_DIR="",
        )
        params = StdioServerParameters(
            command=sys.executable, args=[str(ROOT / "server.py")], env=env
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()

            async def call(name, **kwargs):
                return payload(await session.call_tool(name, kwargs))

            self.assertEqual((await call("list_notes"))["paths"], [DOC, PDF])
            for path, project, location, number in (
                (PDF, "Farol", "page", 2),
                (DOC, "Serra", "paragraph", 3),
            ):
                hits = (await call("search_notes", query="decisao", project=project))["results"]
                self.assertEqual(len(hits), 1)
                hit = hits[0]
                self.assertEqual((hit["path"], hit[location], hit["excerpt"]), (path, number, PT))
                source = await call("read_note", path=path, **{location: number})
                self.assertEqual(source["text"], PT)
                for item in (source, hit):
                    self.assertEqual(
                        item["version"], sha256((self.root / path).read_bytes()).hexdigest()
                    )
                    self.assertTrue({"start_line", "end_line"}.isdisjoint(item))
            context = await call("get_project_context", project="Serra", query="lighthouse")
            self.assertEqual(context["results"][0]["paragraph"], 4)
            self.assertEqual(context["results"][0]["excerpt"], EN)
            self.assertFalse(
                (await call("search_notes", query="lighthouse", project="Farol"))["results"]
            )
            self.assertTrue(
                (
                    await session.call_tool(
                        "read_note", {"path": "Projects/Farol/Other.pdf", "page": 1}
                    )
                ).isError
            )
            self.pdf.write_bytes(pdf("Changed"))
            updated = await call("read_note", path=PDF, page=1)
            self.assertEqual(updated["text"], "Changed")
            self.assertNotEqual(updated["version"], sha256(original).hexdigest())
            self.doc.unlink()
            self.assertFalse((await call("search_notes", query="decisao"))["results"])
