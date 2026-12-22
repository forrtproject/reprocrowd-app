import hashlib
import io
import json
import zipfile

import httpx
import pytest
import respx
from PIL import Image

from conftest import FIXTURES
from test_api import problem

# The fixture TEI, with GROBID coordinates for its figure: page 1, x=20, y=30 (from the top), 100 × 50 pt.
TEI = (FIXTURES / "paper.tei.xml").read_text().replace(
    '<figure xml:id="fig_0">', '<figure xml:id="fig_0" coords="1,20,30,100,50"><graphic coords="1,20,30,100,50" type="bitmap"/>')


@respx.mock
def test_crop_from_converted_tei(client, pkg):
    P = f"/v1/packages/{pkg}"
    respx.post("http://grobid.test/api/processFulltextDocument").mock(return_value=httpx.Response(200, text=TEI))
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")})
    tei = client.post(P + "/fulltexts", json={"source": "ft-paper-pdf", "converter": "grobid"}).json()["name"]
    ex = client.post(P + "/extractions", json={"method": "parse", "fulltext": tei}).json()["name"]
    fig = client.post(P + "/targets", json={"type": "figure", "description": "RT plot", "refs": [{"extraction": ex, "id": "fig1.s1"}]}).json()["id"]
    num = client.post(P + "/targets", json={"type": "number", "description": "n", "expected": 1, "refs": [{"extraction": ex, "id": "sec2.p1.s1"}]}).json()["id"]

    r = client.put(f"{P}/figures/{fig}", json={"scale": 2})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["pdf"] == "ft-paper-pdf" and out["page"] == 1 and out["resource"]["path"] == f"targets/figures/{fig}.png"
    w, h = out["size"]
    assert abs(w - 2 * (100 + 8)) <= 2 and abs(h - 2 * (50 + 8)) <= 2  # the box plus a 4 pt margin, at 2 px/pt
    png = client.get(f"{P}/figures/{fig}")
    assert png.headers["content-type"] == "image/png"
    assert client.put(f"{P}/figures/{fig}", json={}).status_code == 200
    problem(client.put(f"{P}/figures/{num}", json={}), 422, "not_a_figure_target")
    assert client.put(f"{P}/figures", json={}).json() == [{"target": fig, "ok": True, "path": f"targets/figures/{fig}.png", "page": 1,
                                                            "method": "crop", "note": None, "error": None, "code": None}]
    assert client.get(P + "/validation").json()["valid"]


def test_crop_needs_coordinates_and_a_pdf(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    local = tmp_path / "local.tei.xml"
    local.write_text(TEI)
    client.post(P + "/fulltexts", json={"path": str(local)})
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.jats.xml")})
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-local-tei"})
    client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-paper-jats"})
    t1 = client.post(P + "/targets", json={"type": "figure", "description": "a", "refs": [{"extraction": "ex-local-tei", "id": "fig1"}]}).json()["id"]
    t2 = client.post(P + "/targets", json={"type": "figure", "description": "b", "refs": [{"extraction": "ex-paper-jats", "id": "fig1"}]}).json()["id"]
    problem(client.put(f"{P}/figures/{t1}", json={}), 409, "pdf_unknown")  # a local TEI: which PDF?
    assert client.put(f"{P}/figures/{t1}", json={"pdf": "ft-paper-pdf"}).status_code == 201
    problem(client.put(f"{P}/figures/{t2}", json={"pdf": "ft-paper-pdf"}), 422, "no_coordinates")  # JATS has none
    problem(client.put(f"{P}/figures/T999", json={}), 404, "not_found")
    outcomes = {o["target"]: o for o in client.put(f"{P}/figures", json={"pdf": "ft-paper-pdf"}).json()}
    assert outcomes[t1]["ok"] and outcomes[t2]["code"] == "no_coordinates"


def test_figure_found_by_mention(client, pkg, tmp_path):
    from reprocrowd.extractions import Scope, get, listing
    from reprocrowd.package import Registry

    P = f"/v1/packages/{pkg}"
    client.post(P + "/fulltexts", json={"path": str(FIXTURES / "paper.pdf")})
    local = tmp_path / "mention.tei.xml"  # the Methods section mentions the figure, which sits in Results
    local.write_text(TEI.replace("Data were cleaned first.", "Data were cleaned first (Fig 1)."))
    client.post(P + "/fulltexts", json={"path": str(local)})
    ex = client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-mention-tei"}).json()["name"]
    t = client.post(P + "/targets", json={"type": "figure", "description": "RT by group", "refs": [{"extraction": ex, "id": "sec2.p1.s2"}]}).json()["id"]
    r = client.put(f"{P}/figures/{t}", json={"pdf": "ft-paper-pdf"})
    assert r.status_code == 201 and r.json()["figure"].endswith("fig1 (mentioned as Fig 1)"), r.text
    # the prompt listing of a section also shows the figures its text mentions
    doc = get(Registry().get(pkg), ex)[1]
    assert "[fig1] Figure 1" in listing(doc, Scope(sections=["sec2"]))
    assert "[fig1]" not in listing(doc, Scope(sections=["sec1"]))


CAPTION = "Box plot of mouth opening at admission and discharge in all patients"


def pdf_with(*pages: str) -> bytes:
    """A PDF with one line of text per page (the size of the fixture's, 200 × 200 pt)."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    for text in pages:
        n = len(objs) + 1
        kids.append(f"{n} 0 R")
        stream = f"BT /F1 4 Tf 5 100 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents {n + 1} 0 R /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, o)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)


def tei(figures: str, md5: str = "") -> str:
    """The fixture TEI with its figure replaced, as GROBID writes them."""
    start, end = TEI.index("<figure xml:id"), TEI.index('<figure type="table"')
    body = TEI[:start] + figures + TEI[end:]
    return body.replace("<teiHeader>", f'<teiHeader><fileDesc><sourceDesc><biblStruct><idno type="MD5">{md5.upper()}</idno></biblStruct></sourceDesc></fileDesc>', 1) if md5 else body


def docling(pictures: list[dict], binary_hash: int | None = None) -> str:
    d = json.loads((FIXTURES / "paper.docling.json").read_text())
    d["texts"] = [*d["texts"], *[{"self_ref": f"#/texts/{900 + i}", "label": "caption", "text": p["caption"]} for i, p in enumerate(pictures) if p.get("caption")]]
    d["pictures"] = [{"self_ref": f"#/pictures/{i}", "label": "picture", "captions": [{"$ref": f"#/texts/{900 + i}"}] if p.get("caption") else [],
                      "prov": [{"page_no": p["page"], "bbox": {"l": 20, "t": 170, "r": 120, "b": 120, "coord_origin": "BOTTOMLEFT"}}]} for i, p in enumerate(pictures)]
    d["body"]["children"] = [*d["body"].get("children", []), *[{"$ref": f"#/pictures/{i}"} for i in range(len(pictures))]]
    d["origin"] = {"binary_hash": binary_hash} if binary_hash is not None else {}
    return json.dumps(d)


def docling_hash(pdf: bytes) -> int:
    return int.from_bytes(hashlib.sha256(pdf).digest()[-8:], "big")


def jats_figure(client, P, tmp_path, caption: str) -> str:
    """A target on a figure of an extraction without coordinates, as with JATS or a reconciled extraction."""
    jats = tmp_path / "pub.jats.xml"
    jats.write_text((FIXTURES / "paper.jats.xml").read_text().replace("<p>Reaction times.</p>", f"<p>{caption}</p>"))
    client.post(P + "/fulltexts", json={"path": str(jats)})
    ex = client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-pub-jats"}).json()["name"]
    return client.post(P + "/targets", json={"type": "figure", "description": "plot", "refs": [{"extraction": ex, "id": "fig1"}]}).json()["id"]


def add(client, P, tmp_path, name: str, content) -> None:
    f = tmp_path / name
    f.write_bytes(content) if isinstance(content, bytes) else f.write_text(content)
    r = client.post(P + "/fulltexts", json={"path": str(f)})
    assert r.status_code == 201, r.text


def test_crop_by_caption_from_a_full_text_of_the_same_pdf(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = jats_figure(client, P, tmp_path, CAPTION)
    pdf = pdf_with("no figure here", "still nothing")
    add(client, P, tmp_path, "paper.pdf", pdf)
    add(client, P, tmp_path, "dl.docling.json", docling([{"caption": f"Fig 1. {CAPTION}.", "page": 2}, {"page": 1}], docling_hash(pdf)))
    r = client.put(f"{P}/figures/{t}", json={}).json()
    assert (r["method"], r["page"], r["source"], r["pdf"]) == ("crop", 2, "ft-dl-docling", "ft-paper-pdf"), r
    assert client.get(f"{P}/figures").json() == [{"target": t, "path": f"targets/figures/{t}.png", "method": "crop", "page": 2, "source": None}]
    report = {x["format"]: x for x in client.get(f"{P}/coordinates").json()}
    assert report["jats"] == {"fulltext": "ft-pub-jats", "format": "jats", "has_coordinates": False, "figures": 0, "tables": 0, "pdf": None, "pdf_match": None}
    assert report["docling"] == {"fulltext": "ft-dl-docling", "format": "docling", "has_coordinates": True, "figures": 1, "tables": 0,
                                 "pdf": "ft-paper-pdf", "pdf_match": "verified"}


def test_full_page_when_no_full_text_locates_the_figure(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = jats_figure(client, P, tmp_path, CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with("some text", f"Fig 1. {CAPTION}."))
    r = client.put(f"{P}/figures/{t}", json={"scale": 1}).json()
    assert (r["method"], r["page"], r["size"], r["source"]) == ("page", 2, [200, 200], None), r
    assert client.get(f"{P}/figures").json()[0]["method"] == "page"
    assert client.put(f"{P}/figures", json={}).json()[0]["method"] == "page"
    assert client.get(P + "/validation").json()["valid"]


def test_grobid_figure_without_graphic_is_not_located(client, pkg, tmp_path):
    """GROBID tags a paragraph quoting the caption as a figure, with coordinates on the running text."""
    P = f"/v1/packages/{pkg}"
    t = jats_figure(client, P, tmp_path, CAPTION)
    pdf = pdf_with("first", f"Fig 1. {CAPTION}.")
    add(client, P, tmp_path, "paper.pdf", pdf)
    add(client, P, tmp_path, "g.tei.xml", tei(f'<figure xml:id="fig_0" coords="1,10,10,100,10"><figDesc>{CAPTION}</figDesc></figure>', hashlib.md5(pdf).hexdigest()))
    r = client.put(f"{P}/figures/{t}", json={}).json()
    assert (r["method"], r["page"]) == ("page", 2), r
    report = next(x for x in client.get(f"{P}/coordinates").json() if x["format"] == "tei")
    assert report["figures"] == 0 and report["has_coordinates"] and report["pdf_match"] == "verified"


def test_docling_uncaptioned_picture_is_not_located(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    pdf = pdf_with("logo page")
    add(client, P, tmp_path, "paper.pdf", pdf)
    add(client, P, tmp_path, "dl.docling.json", docling([{"page": 1}], docling_hash(pdf)))
    ex = client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-dl-docling"}).json()["name"]
    doc = client.get(f"{P}/extractions/{ex}").json()
    t = client.post(P + "/targets", json={"type": "figure", "description": "plot", "refs": [{"extraction": ex, "id": doc["figures"][0]["id"]}]}).json()["id"]
    r = client.put(f"{P}/figures/{t}", json={}).json()
    assert (r["method"], r["page"]) == ("page", 1), r  # no caption: its box still tells the page, but it isn't a crop
    assert client.get(f"{P}/coordinates").json()[0]["figures"] == 0


def test_ambiguous_captions_are_not_guessed(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = jats_figure(client, P, tmp_path, CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with(f"Fig 1. {CAPTION}.", f"Fig 2. {CAPTION}."))
    problem(client.put(f"{P}/figures/{t}", json={}), 422, "no_coordinates")


def test_near_identical_captions_are_told_apart(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = jats_figure(client, P, tmp_path, CAPTION + " at the first hospital of the study in the northern part of the country, measured at admission")
    twin = CAPTION + " at the first hospital of the study in the northern part of the country, measured at discharge"
    add(client, P, tmp_path, "paper.pdf", pdf_with(f"Fig 2. {twin}.", f"Fig 1. {CAPTION} at the first hospital of the study in the northern part of the country, measured at admission."))
    assert client.put(f"{P}/figures/{t}", json={}).json()["page"] == 2


def test_hash_finds_the_pdf_of_an_uploaded_full_text(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    pdf = pdf_with("page one")
    add(client, P, tmp_path, "other.pdf", pdf_with("another paper"))
    add(client, P, tmp_path, "paper.pdf", pdf)
    add(client, P, tmp_path, "g.tei.xml", tei(f'<figure xml:id="fig_0" coords="1,20,30,100,50"><graphic coords="1,20,30,100,50"/><figDesc>{CAPTION}</figDesc></figure>', hashlib.md5(pdf).hexdigest()))
    ex = client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-g-tei"}).json()["name"]
    t = client.post(P + "/targets", json={"type": "figure", "description": "plot", "refs": [{"extraction": ex, "id": "fig1"}]}).json()["id"]
    r = client.put(f"{P}/figures/{t}", json={}).json()
    assert (r["method"], r["pdf"]) == ("crop", "ft-paper-pdf"), r


def test_a_hash_of_another_pdf_is_reported_and_not_cropped_from(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = jats_figure(client, P, tmp_path, CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with(f"Fig 1. {CAPTION}."))
    add(client, P, tmp_path, "g.tei.xml", tei(f'<figure xml:id="fig_0" coords="1,20,30,100,50"><graphic coords="1,20,30,100,50"/><figDesc>{CAPTION}</figDesc></figure>', "0" * 32))
    r = client.put(f"{P}/figures/{t}", json={}).json()
    assert (r["method"], r["page"]) == ("page", 1), r
    report = next(x for x in client.get(f"{P}/coordinates").json() if x["format"] == "tei")
    assert (report["pdf"], report["pdf_match"]) == (None, "mismatch")


ARCHIVE = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/supplementaryFiles"


def image(size: tuple[int, int] = (30, 20), format: str = "JPEG", mode: str = "RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, "white").save(out, format=format)
    return out.getvalue()


def archive(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def published(client, P, tmp_path, graphics: str = '<graphic xlink:href="pub.g001.jpg"/>', pmcid: str | None = "PMC123", caption: str = "Reaction times.", label: str = "Figure 1") -> str:
    """A JATS full text that names the figure's image, and a target on its figure."""
    xml = (FIXTURES / "paper.jats.xml").read_text()
    xml = xml.replace("<label>Figure 1</label><caption><p>Reaction times.</p></caption>", f"<label>{label}</label><caption><p>{caption}</p></caption>{graphics}")
    if pmcid:
        xml = xml.replace("<article-meta>", f'<article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id>', 1)
    add(client, P, tmp_path, "pub.jats.xml", xml)
    ex = client.post(P + "/extractions", json={"method": "parse", "fulltext": "ft-pub-jats"}).json()["name"]
    return client.post(P + "/targets", json={"type": "figure", "description": "plot", "refs": [{"extraction": ex, "id": "fig1"}]}).json()["id"]


@respx.mock
def test_the_published_image_comes_first(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t1 = published(client, P, tmp_path, caption=CAPTION)
    t2 = client.post(P + "/targets", json={"type": "figure", "description": "the same", "refs": [{"extraction": "ex-pub-jats", "id": "fig1"}]}).json()["id"]
    add(client, P, tmp_path, "paper.pdf", pdf_with("no figure here", CAPTION))
    add(client, P, tmp_path, "paper.tei.xml", tei(f'<figure xml:id="fig_0" coords="1,20,30,100,50"><graphic coords="1,20,30,100,50" type="bitmap"/><figDesc>{CAPTION}</figDesc></figure>'))
    route = respx.get(ARCHIVE).mock(return_value=httpx.Response(200, content=archive({"pub.g001.jpg": image(), "pub.g001.gif": image((5, 5), "GIF", "P")})))

    r = client.put(f"{P}/figures/{t1}", json={})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["method"] == "published" and out["pdf"] is None and out["page"] is None and out["size"] == [30, 20]
    assert out["source"] == f"{ARCHIVE}#pub.g001.jpg" and out["resource"]["reprocrowd"]["source"] == out["source"]
    assert client.get(f"{P}/figures/{t1}").headers["content-type"] == "image/png"

    calls = route.call_count
    outcomes = client.put(P + "/figures", json={}).json()
    assert [o["method"] for o in outcomes] == ["published", "published"] and route.call_count == calls + 1  # one download for all
    listed = {f["target"]: f for f in client.get(P + "/figures").json()}
    assert listed[t1]["method"] == "published" and listed[t1]["source"] == out["source"]
    assert client.get(P + "/validation").json()["valid"]

    calls = route.call_count
    named = client.put(f"{P}/figures/{t1}", json={"pdf": "ft-paper-pdf"}).json()
    assert named["method"] == "crop" and named["note"] is None and route.call_count == calls  # that PDF was asked for


@respx.mock
@pytest.mark.parametrize("response, pmcid, reason", [
    (httpx.Response(404), "PMC123", "HTTP 404"),
    (httpx.Response(200, text='{"error": "not available"}'), "PMC123", "no archive of files"),
    (httpx.Response(200, content=archive({"other.jpg": image()})), "PMC123", "isn't in the archive"),
    (httpx.Response(200, content=archive({"pub.g001.jpg": b"not an image"})), "PMC123", "can't be read"),
    (httpx.Response(200, content=archive({"pub.g001.gif": image((5, 5), "GIF", "P")})), "PMC123", "isn't in the archive"),  # only a thumbnail
    (None, None, "no PMCID"),
])
def test_without_a_published_image_the_pdf_provides_the_figure(client, pkg, tmp_path, response, pmcid, reason):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, pmcid=pmcid, caption=CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with("no figure here", CAPTION))
    if response:
        respx.get(ARCHIVE).mock(return_value=response)
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "page" and out["page"] == 2 and reason in out["note"]
    assert client.get(P + "/figures").json()[0]["source"] is None
    assert reason in client.put(P + "/figures", json={}).json()[0]["note"]


@respx.mock
def test_no_original_at_all_says_why(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path)
    respx.get(ARCHIVE).mock(return_value=httpx.Response(503))
    r = problem(client.put(f"{P}/figures/{t}", json={}), 422, "no_coordinates")
    assert "HTTP 503" in r["detail"]


@respx.mock
@pytest.mark.parametrize("graphics, files, size", [
    ('<graphic xlink:href="pub.g001.jpg"/>', {"pub.g001.jpg": image((30, 20)), "pub.g001.tif": image((90, 60), "TIFF")}, [90, 60]),  # the better format
    ('<graphic xlink:href="pub.g001"/>', {"folder/pub.g001.png": image((30, 20), "PNG")}, [30, 20]),  # no extension, in a folder
    ('<alternatives><graphic xlink:href="pub.g001.tif"/><graphic xlink:href="pub.g001.jpg"/></alternatives>', {"pub.g001.jpg": image()}, [30, 20]),  # one image, two formats
    ('<graphic xlink:href="pub.g001.gif"/>', {"pub.g001.gif": image((5, 5), "GIF", "P")}, [5, 5]),  # what the full text names
    ('<graphic xlink:href="pub.g001.jpg"/>', {"PUB.G001.JPG": image((30, 20), "JPEG", "CMYK")}, [30, 20]),  # case, and a mode PNG can't hold
    ('<graphic xlink:href="pub.g001.webp"/>', {"pub.g001.webp": image((30, 20), "WEBP"), "pub.g001.gif": image((5, 5), "GIF", "P")}, [30, 20]),  # webp, next to its gif thumbnail
])
def test_which_file_of_the_archive(client, pkg, tmp_path, graphics, files, size):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics=graphics)
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, content=archive(files)))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "published" and out["size"] == size


@respx.mock
def test_a_nested_figure_supplement_is_not_a_panel(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics='<graphic xlink:href="pub.g001.jpg"/><fig id="s1"><label>Figure 1—figure supplement 1.</label>'
                                                '<caption><p>More reaction times.</p></caption><graphic xlink:href="pub.g001-s1.jpg"/></fig>')
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, content=archive({"pub.g001.jpg": image((30, 20)), "pub.g001-s1.jpg": image((40, 20))})))
    assert client.put(f"{P}/figures/{t}", json={}).json()["size"] == [30, 20]


@respx.mock  # no route: asking Europe PMC would fail the test
def test_panels_have_no_single_image_to_fetch(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics='<graphic xlink:href="pub.g001a.jpg"/><graphic xlink:href="pub.g001b.jpg"/>', caption=CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with(CAPTION))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "page" and out["note"] is None


def fig(label: str, caption: str):
    from reprocrowd.schemas.document import Figure, Sentence

    return Figure(id="fig1", label=label, caption=[Sentence(id="fig1.s1", text=caption)] if caption else [])


def test_which_fig_a_figure_is():
    from reprocrowd.formats.base import Graphic
    from reprocrowd.published import Gallery

    one, other = "Reaction times of the participants by group", "Accuracy of the participants over all sessions"
    gallery = Gallery.__new__(Gallery)
    gallery.graphics = {"a": Graphic("Fig 1", one, "a"), "b": Graphic("Fig 2", other, "b"), "s": Graphic("S1 Fig", "Sessions of the pilot study", "s")}
    file = lambda label, caption: getattr(gallery.find(fig(label, caption)), "file", None)
    assert file("Figure 1.", one) == "a"
    assert file("Figure 1", "A caption rewritten completely") == "a"  # label alone
    assert file("unnumbered", other) == "b"  # caption alone
    assert file("S1 Figure", "") == "s" and file("Fig 3", "") is None
    assert file("Fig 1", other) is None  # they disagree: don't guess


PLOS_REF = '<graphic xlink:href="info:doi/10.1371/journal.pbio.1234567.g001"/>'
PLOS_IMAGE = "https://journals.plos.org/plosone/article/figure/image"


def plos(size: str):
    return respx.get(PLOS_IMAGE, params={"size": size, "id": "10.1371/journal.pbio.1234567.g001"})


@respx.mock  # no Europe PMC route: PLOS's JATS names its figures by DOI, so Europe PMC isn't asked
def test_a_plos_figure_comes_from_plos(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics=PLOS_REF, pmcid=None)
    original = plos("original").mock(return_value=httpx.Response(200, content=image((90, 60), "TIFF", "CMYK")))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "published" and out["size"] == [90, 60] and original.called
    assert out["source"] == f"{PLOS_IMAGE}?size=original&id=10.1371%2Fjournal.pbio.1234567.g001"
    assert client.get(f"{P}/figures/{t}").headers["content-type"] == "image/png"
    # all figures at once: another target on the same figure doesn't fetch it again
    client.post(P + "/targets", json={"type": "figure", "description": "the same", "refs": [{"extraction": "ex-pub-jats", "id": "fig1"}]})
    calls = original.call_count
    assert [o["method"] for o in client.put(P + "/figures", json={}).json()] == ["published", "published"]
    assert original.call_count == calls + 1


@respx.mock
def test_a_plos_figure_that_cant_be_had_is_asked_for_once(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    published(client, P, tmp_path, graphics=PLOS_REF, pmcid=None, caption=CAPTION)
    client.post(P + "/targets", json={"type": "figure", "description": "the same", "refs": [{"extraction": "ex-pub-jats", "id": "fig1"}]})
    add(client, P, tmp_path, "paper.pdf", pdf_with("no figure here", CAPTION))
    original, large = plos("original").mock(return_value=httpx.Response(404)), plos("large").mock(return_value=httpx.Response(404))
    outcomes = client.put(P + "/figures", json={}).json()
    assert [o["method"] for o in outcomes] == ["page", "page"] and all("HTTP 404" in o["note"] for o in outcomes)
    assert (original.call_count, large.call_count) == (1, 1)


@respx.mock
def test_a_plos_figure_falls_back_to_the_large_image(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics=PLOS_REF, pmcid=None)
    plos("original").mock(return_value=httpx.Response(200, content=b"not an image"))
    plos("large").mock(return_value=httpx.Response(200, content=image((30, 20), "PNG")))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "published" and out["size"] == [30, 20] and "size=large" in out["source"]


@respx.mock
def test_without_plos_figure_the_pdf_provides_it(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics=PLOS_REF, pmcid=None, caption=CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with("no figure here", CAPTION))
    plos("original").mock(return_value=httpx.Response(404))
    plos("large").mock(return_value=httpx.Response(200, content=b"<html>not found</html>"))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "page" and "HTTP 404" in out["note"] and "large image" in out["note"]


@respx.mock  # no route at all: neither PLOS nor Europe PMC is asked
def test_only_plos_figure_dois_are_fetched_from_plos(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    t = published(client, P, tmp_path, graphics='<graphic xlink:href="info:doi/10.1371/journal.pbio.1234567.g001/../../x"/>', pmcid=None, caption=CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with("no figure here", CAPTION))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "page" and "no PMCID" in out["note"]


PLOS_FILE = '<graphic xlink:href="pbio.1234567.g001.jpg"/>'


def of_plos(client, P, doi: str = "10.1371/journal.pbio.1234567") -> None:
    from reprocrowd.package import Registry
    from reprocrowd.schemas.common import Identifier

    with Registry().get(P.rsplit("/", 1)[-1]).edit() as m:
        m.reprocrowd.identifier = Identifier(scheme="doi", value=doi)


@respx.mock  # no Europe PMC route: its archive isn't needed
def test_europe_pmcs_name_of_a_plos_figure_leads_to_plos(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    of_plos(client, P)
    t = published(client, P, tmp_path, graphics=PLOS_FILE)
    plos("original").mock(return_value=httpx.Response(200, content=image((90, 60), "TIFF")))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "published" and out["size"] == [90, 60] and out["source"].startswith(PLOS_IMAGE)


@respx.mock
def test_europe_pmcs_archive_is_tried_after_plos(client, pkg, tmp_path):
    P = f"/v1/packages/{pkg}"
    of_plos(client, P)
    t = published(client, P, tmp_path, graphics=PLOS_FILE)
    plos("original").mock(return_value=httpx.Response(503))
    plos("large").mock(return_value=httpx.Response(503))
    route = respx.get(ARCHIVE).mock(return_value=httpx.Response(200, content=archive({"pbio.1234567.g001.jpg": image()})))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "published" and out["source"] == f"{ARCHIVE}#pbio.1234567.g001.jpg"
    route.mock(return_value=httpx.Response(404))
    detail = problem(client.put(f"{P}/figures/{t}", json={}), 422, "no_coordinates")["detail"]
    assert "PLOS figure 10.1371/journal.pbio.1234567.g001: HTTP 503" in detail and "Europe PMC files of PMC123: HTTP 404" in detail


@respx.mock  # no PLOS route: asking it would fail the test
@pytest.mark.parametrize("doi", ["10.1371/journal.pbio.7654321", "10.5555/journal.pbio.1234567"])
def test_a_file_name_of_another_article_isnt_asked_from_plos(client, pkg, tmp_path, doi):
    P = f"/v1/packages/{pkg}"
    of_plos(client, P, doi)
    t = published(client, P, tmp_path, graphics=PLOS_FILE)
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, content=archive({"pbio.1234567.g001.jpg": image()})))
    assert client.put(f"{P}/figures/{t}", json={}).json()["source"].startswith(ARCHIVE)


@respx.mock
def test_fetching_figures_has_a_time_limit_in_all(client, pkg, tmp_path, monkeypatch):
    from reprocrowd import openalex

    P = f"/v1/packages/{pkg}"
    of_plos(client, P)
    t = published(client, P, tmp_path, graphics=PLOS_FILE, caption=CAPTION)
    add(client, P, tmp_path, "paper.pdf", pdf_with(CAPTION))
    clock = [0.0]
    monkeypatch.setattr(openalex, "_now", lambda: clock[0])

    def trickle():
        for _ in range(1000):
            clock[0] += 10
            yield b"x"

    original = plos("original").mock(side_effect=lambda _: httpx.Response(200, content=trickle()))
    plos("large").mock(side_effect=lambda _: httpx.Response(200, content=trickle()))
    respx.get(ARCHIVE).mock(side_effect=lambda _: httpx.Response(200, content=trickle()))
    out = client.put(f"{P}/figures/{t}", json={}).json()
    assert out["method"] == "page" and "not complete within 45 s" in out["note"]
    assert original.call_count == 1 and clock[0] <= 210  # the PDF took over soon after the limit of 180 s


@respx.mock
def test_plos_and_archive_figures_share_the_temp_folder():
    """Opening Europe PMC's archive after a PLOS figure must not throw away the PLOS figure's downloaded file."""
    from reprocrowd.formats.base import Graphic
    from reprocrowd.published import Gallery

    original = plos("original").mock(return_value=httpx.Response(200, content=image((90, 60), "PNG")))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, content=archive({"pub.g002.jpg": image((30, 20))})))
    gallery = Gallery.__new__(Gallery)
    gallery.graphics = {
        "p": Graphic("Fig 1", "Reaction times of the participants by group", "info:doi/10.1371/journal.pbio.1234567.g001"),
        "a": Graphic("Fig 2", "Accuracy of the participants over all sessions", "pub.g002.jpg"),
    }
    gallery.pmcid, gallery._folder, gallery._archive, gallery._failed, gallery._plos_images = "PMC123", None, None, None, {}
    gallery.doi, gallery._deadline = None, None
    with gallery:
        assert gallery.image(fig("Fig 1", ""))[0].size == (90, 60)
        assert gallery.image(fig("Fig 2", ""))[0].size == (30, 20)
        assert gallery.image(fig("Fig 1", ""))[0].size == (90, 60)  # from the file downloaded first
    assert original.call_count == 1
