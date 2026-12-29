"""Local document extraction. The disposable child receives bytes, never a vault path."""

import io
import json
import os
import stat
import subprocess
import sys
import zipfile
from xml.etree import ElementTree

MAX_FILE = 2 * 1024 * 1024
MAX_EXPANDED = 8 * 1024 * 1024
MAX_TEXT = 256 * 1024
MAX_UNIT = 12000
MAX_PAGES = 64
MAX_PARAGRAPHS = 1024
TIMEOUT = 4
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"


def check_pdf():
    from importlib.metadata import PackageNotFoundError, version

    try:
        if version("pypdf") == "7.4.2":
            return
    except PackageNotFoundError:
        pass
    raise ValueError("PDF support requires pip install -r requirements-documents.txt")


def extract(data, kind, timeout=TIMEOUT):
    if not 0 < len(data) <= MAX_FILE or timeout <= 0:
        raise ValueError("Document size or extraction budget exceeded")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", __file__, kind],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ
            },
            timeout=timeout,
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Document extraction timed out") from None
    except (OSError, subprocess.CalledProcessError):
        raise ValueError("Unsupported, unreadable or over-limit document") from None
    return json.loads(result.stdout)


def _pdf(data):
    import pypdf

    pypdf.overwrite_configuration(
        disable_legacy_handling=True,
        jbig2dec_binary=None,
        maximum_declared_stream_length=MAX_FILE,
        stream_decoding_work_maximum_length=MAX_EXPANDED,
        zlib_maximum_output_length=MAX_EXPANDED,
        array_based_stream_maximum_output_length=MAX_EXPANDED,
        page_tree_maximum_entries=2 * MAX_PAGES,
        xform_maximum_invocations_per_extraction=128,
    )
    reader = pypdf.PdfReader(
        io.BytesIO(data),
        strict=True,
        xref_stream_maximum_entries=20000,
        xref_rebuild_maximum_entries=20000,
    )
    if reader.is_encrypted or len(reader.pages) > MAX_PAGES:
        raise ValueError
    for page in reader.pages:
        yield page.extract_text()


def _docx(data):
    # Never unpack to disk or dereference a relationship. Accept only UTF-8
    # XML without declarations of entities, DTDs or alternate encodings.
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 128 or sum(m.file_size for m in members) > MAX_EXPANDED:
            raise ValueError
        names = set()
        body = None
        main = False
        linked = False
        for member in members:
            name = member.filename
            key = name.casefold()
            if (
                name != member.orig_filename
                or key in names
                or any(c in name for c in "\\:%")
                or any(part in ("", ".", "..") for part in name.removesuffix("/").split("/"))
                or member.flag_bits & 1
                or stat.S_ISLNK(member.external_attr >> 16)
                or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or key.endswith(".bin")
                or "vbaproject" in key
                or key.startswith(("word/embeddings/", "word/activex/"))
            ):
                raise ValueError
            names.add(key)
            # Use a bounded inflate call even if a member misstates its size.
            with archive.open(member) as stream:
                raw = stream.read(member.file_size + 1)
            if len(raw) != member.file_size:
                raise ValueError
            if not key.endswith((".xml", ".rels")):
                continue
            xml = raw.decode("utf-8-sig")
            if "<!" in xml or "\0" in xml:
                raise ValueError
            tree = ElementTree.fromstring(xml)
            if key.endswith(".rels"):
                if tree.tag != RELS + "Relationships":
                    raise ValueError
                for rel in tree:
                    target = rel.get("Target", "")
                    if rel.tag != RELS + "Relationship" or not target:
                        raise ValueError
                    if name == "_rels/.rels" and rel.get("Type") == OFFICE:
                        if linked or target not in ("word/document.xml", "/word/document.xml"):
                            raise ValueError
                        linked = True
                    if (
                        rel.get("TargetMode", "Internal") != "Internal"
                        or ":" in target
                        or target.startswith(("//", "\\"))
                    ):
                        raise ValueError
            elif name == "[Content_Types].xml" and tree.tag == TYPES + "Types":
                for item in tree:
                    mime = item.get("ContentType", "")
                    if "macroenabled" in mime.lower() or "vba" in mime.lower():
                        raise ValueError
                    if item.get("PartName") == "/word/document.xml":
                        if main or item.tag != TYPES + "Override" or mime != MAIN:
                            raise ValueError
                        main = True
            elif name == "word/document.xml" and tree.tag == WORD + "document":
                body = tree.find(WORD + "body")
        if not main or body is None or not linked:
            raise ValueError
        paragraphs = body.findall(WORD + "p")
        if len(paragraphs) > MAX_PARAGRAPHS:
            raise ValueError
        for paragraph in paragraphs:
            pieces = []
            for run in paragraph:
                if run.tag in (
                    WORD + "pPr",
                    WORD + "bookmarkStart",
                    WORD + "bookmarkEnd",
                    WORD + "proofErr",
                ):
                    continue
                if run.tag != WORD + "r":
                    raise ValueError  # Do not stitch text across unsupported fields or revisions.
                for node in run:
                    if node.tag == WORD + "t":
                        pieces.append(node.text or "")
                    elif node.tag == WORD + "tab":
                        pieces.append("\t")
                    elif node.tag in (WORD + "br", WORD + "cr"):
                        pieces.append("\n")
                    elif node.tag not in (WORD + "rPr", WORD + "lastRenderedPageBreak"):
                        raise ValueError
            yield "".join(pieces)


def _bounded(units):
    total = 0
    output = []
    for number, text in enumerate(units, 1):
        total += len(text.encode("utf-8"))
        if total > MAX_TEXT or len(text) > MAX_UNIT or "\0" in text or "\x1f" in text:
            raise ValueError
        if text.strip():
            output.append((number, text))
    if not output:
        raise ValueError
    return output


def _limit_memory():
    limit = 256 * 1024 * 1024
    if os.name == "nt":
        # pywin32 is already installed with the Windows MCP SDK.
        import win32api
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, info)
        limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        limits["ProcessMemoryLimit"] = limit
        win32job.SetInformationJobObject(job, info, limits)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        return job
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


if __name__ == "__main__":
    job = _limit_memory()
    parser = {"pdf": _pdf, "docx": _docx}[sys.argv[1]]
    raw = sys.stdin.buffer.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise ValueError
    sys.stdout.buffer.write(json.dumps(_bounded(parser(raw)), ensure_ascii=False).encode("utf-8"))
