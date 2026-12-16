import io
import re
import struct
import zipfile
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader

from app import create_app


def make_image_bytes(fmt="PNG", size=(1600, 1200), color=(180, 120, 60)) -> io.BytesIO:
    buf = io.BytesIO()
    mode = "RGBA" if fmt in ("PNG", "WEBP") else "RGB"
    img = Image.new(mode, size, color)
    img.save(buf, format=fmt)
    buf.seek(0)
    return buf


def make_ascii_stl_bytes(name="ring") -> io.BytesIO:
    content = (
        f"solid {name}\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 0 0 0\n"
        "      vertex 1 0 0\n"
        "      vertex 0 1 0\n"
        "    endloop\n"
        "  endfacet\n"
        f"endsolid {name}\n"
    ).encode("utf-8")
    return io.BytesIO(content)


def make_binary_stl_bytes(tri_count=1) -> io.BytesIO:
    header = b"Binary STL test header".ljust(80, b"\x00")
    count = struct.pack("<I", tri_count)
    tri = b"\x00" * 50
    return io.BytesIO(header + count + tri * tri_count)


def extract_csrf(html_bytes: bytes) -> str:
    match = re.search(rb'name="csrf_token"\s+value="([^"]+)"', html_bytes)
    assert match, "CSRF token not found in HTML"
    return match.group(1).decode("utf-8")


@pytest.fixture()
def app_ctx(tmp_path: Path):
    data_dir = tmp_path / "data"
    app = create_app(
        {
            "TESTING": True,
            "DATA_DIR": str(data_dir),
            "ADMIN_PASSWORD": "test-secret-password",
            "BUSINESS_NAME": "Aurelia Fine Jewels",
            "HTTPS": "0",
        }
    )
    return app, data_dir


@pytest.fixture()
def client(app_ctx):
    app, _ = app_ctx
    return app.test_client()


def login_admin(client, password="test-secret-password"):
    resp = client.get("/login")
    token = extract_csrf(resp.data)
    return client.post(
        "/login",
        data={"csrf_token": token, "password": password},
        follow_redirects=False,
    )


def test_role_access_and_public_store(client):
    # Public client routes work WITHOUT login
    assert client.get("/").status_code == 200
    assert client.get("/scan").status_code == 200
    assert client.get("/search-image").status_code == 200
    assert client.get("/cart").status_code == 200

    # Admin & Uploader routes MUST require login
    protected_gets = [
        "/designs",
        "/designs/new",
        "/designs/1/edit",
        "/clients",
        "/clients/new",
        "/clients/1",
        "/orders/1",
        "/orders/1/pdf",
        "/orders/1/stl.zip",
        "/orders/1/items/1/stl",
        "/images/anything.jpg",
        "/admin",
        "/admin/backups",
        "/admin/trash",
        "/admin/uploaders",
        "/admin/logs",
        "/admin/security",
        "/admin/tags",
        "/upload",
    ]
    for path in protected_gets:
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302, f"{path} should redirect to login"
        assert "/login" in resp.headers["Location"]


def test_csrf_protection(client):
    # POST to login without CSRF token fails
    resp = client.post("/login", data={"password": "test-secret-password"})
    assert resp.status_code == 400

    # Authenticated POST without CSRF token fails
    login_admin(client)
    resp = client.post("/clients/new", data={"name": "Alice"})
    assert resp.status_code == 400


def test_safe_redirect_and_rate_limit(client):
    # Open redirect attempt should go to /designs, not evil.com
    resp = client.get("/login?next=https://evil.com")
    token = extract_csrf(resp.data)
    resp = client.post(
        "/login",
        data={"csrf_token": token, "password": "test-secret-password", "next": "https://evil.com"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/designs")

    # Logout and test rate limiting on wrong passwords
    resp = client.get("/designs")
    logout_token = extract_csrf(resp.data)
    client.post("/logout", data={"csrf_token": logout_token})

    for i in range(4):
        resp = client.get("/login")
        tok = extract_csrf(resp.data)
        r = client.post("/login", data={"csrf_token": tok, "password": "wrong"})
        assert r.status_code == 401

    resp = client.get("/login")
    tok = extract_csrf(resp.data)
    r5 = client.post("/login", data={"csrf_token": tok, "password": "wrong"})
    assert r5.status_code == 429


def test_upload_validation_and_no_orphan_files(client, app_ctx):
    _, data_dir = app_ctx
    login_admin(client)

    resp = client.get("/designs/new")
    token = extract_csrf(resp.data)

    # 1. Invalid image extension
    r1 = client.post(
        "/designs/new",
        data={
            "csrf_token": token,
            "name": "Bad Image",
            "weight_grams": "4.5",
            "width_mm": "2.2",
            "image": (io.BytesIO(b"not-an-image"), "bad.txt"),
            "stl": (make_ascii_stl_bytes(), "ring.stl"),
        },
        content_type="multipart/form-data",
    )
    assert r1.status_code == 400
    assert list((data_dir / "images").iterdir()) == []
    assert list((data_dir / "stl").iterdir()) == []

    # 2. Valid image, but invalid STL -> image must be cleaned up (no orphans!)
    r2 = client.post(
        "/designs/new",
        data={
            "csrf_token": token,
            "name": "Bad STL",
            "weight_grams": "4.5",
            "width_mm": "2.2",
            "image": (make_image_bytes("PNG"), "ring.png"),
            "stl": (io.BytesIO(b"definitely not stl content"), "fake.stl"),
        },
        content_type="multipart/form-data",
    )
    assert r2.status_code == 400
    assert list((data_dir / "images").iterdir()) == []
    assert list((data_dir / "stl").iterdir()) == []


def test_design_crud_resize_filters_and_delete_files(client, app_ctx):
    _, data_dir = app_ctx
    login_admin(client)

    # Add Design 1 with "Add and enter another"
    token = extract_csrf(client.get("/designs/new").data)
    r1 = client.post(
        "/designs/new",
        data={
            "csrf_token": token,
            "name": "Solitaire Ring",
            "weight_grams": "4.25",
            "width_mm": "2.50",
            "image": (make_image_bytes("PNG", size=(2000, 1000)), "solitaire.png"),
            "stl": (make_binary_stl_bytes(2), "solitaire.stl"),
            "action": "save_and_add",
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert r1.status_code == 302
    assert r1.headers["Location"].endswith("/designs/new")

    # Verify original + sharp WebP + thumb WebP + JPEG fallback are all saved
    saved_images = list((data_dir / "images").iterdir())
    assert len(saved_images) == 4
    jpgs = [p for p in saved_images if p.suffix == ".jpg"]
    webps = [p for p in saved_images if p.suffix == ".webp" and not p.name.startswith("thumb_")]
    assert len(jpgs) == 1 and len(webps) == 1
    with Image.open(jpgs[0]) as im:
        assert max(im.size) == 1200
    with Image.open(webps[0]) as im:
        assert max(im.size) == 1200

    # Add Design 2
    token = extract_csrf(client.get("/designs/new").data)
    r2 = client.post(
        "/designs/new",
        data={
            "csrf_token": token,
            "name": "Royal Bangle",
            "weight_grams": "18.50",
            "width_mm": "6.00",
            "image": (make_image_bytes("WEBP", size=(800, 800)), "bangle.webp"),
            "stl": (make_ascii_stl_bytes("bangle"), "bangle.stl"),
            "action": "save",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r2.status_code == 200
    assert b"Solitaire Ring" in r2.data
    assert b"Royal Bangle" in r2.data

    # Test exact match filter (min == max)
    rf = client.get("/designs?weight_min=4.25&weight_max=4.25&width_min=2.50&width_max=2.50")
    assert b"Solitaire Ring" in rf.data
    assert b"Royal Bangle" not in rf.data

    # Test name search
    rq = client.get("/designs?q=bangle")
    assert b"Royal Bangle" in rq.data
    assert b"Solitaire Ring" not in rq.data

    # Delete Design 1 (soft delete -> moves to Trash, files kept until purge)
    del_token = extract_csrf(client.get("/designs").data)
    rdel = client.post("/designs/1/delete", data={"csrf_token": del_token}, follow_redirects=True)
    assert rdel.status_code == 200
    assert b"moved to Trash" in rdel.data

    # Purge Design 1 from Trash -> files are permanently deleted from disk
    purge_token = extract_csrf(client.get("/admin/trash").data)
    rpurge = client.post("/admin/trash/purge/designs/1", data={"csrf_token": purge_token}, follow_redirects=True)
    assert rpurge.status_code == 200
    assert len(list((data_dir / "stl").iterdir())) == 1


def test_order_flow_pdf_and_stl_downloads(client):
    login_admin(client)

    # Create 2 designs
    for name, w, wd in [("Lotus Pendant", "6.20", "14.00"), ("Twisted Band", "3.10", "2.00")]:
        tok = extract_csrf(client.get("/designs/new").data)
        client.post(
            "/designs/new",
            data={
                "csrf_token": tok,
                "name": name,
                "weight_grams": w,
                "width_mm": wd,
                "image": (make_image_bytes("JPEG", size=(600, 600)), f"{name}.jpg"),
                "stl": (make_ascii_stl_bytes(name), f"{name}.stl"),
                "action": "save",
            },
            content_type="multipart/form-data",
        )

    # Create client
    tok = extract_csrf(client.get("/clients/new").data)
    r_client = client.post(
        "/clients/new",
        data={"csrf_token": tok, "name": "Meera Jewellers", "phone": "9876543210", "notes": "VIP"},
        follow_redirects=True,
    )
    assert b"Meera Jewellers" in r_client.data

    # Create order from client page
    tok = extract_csrf(r_client.data)
    r_order = client.post("/clients/1/orders/new", data={"csrf_token": tok}, follow_redirects=True)
    assert b"ORD-0001" in r_order.data

    # Add design 1 twice (to test unique filenames in zip!) and design 2 once
    tok = extract_csrf(r_order.data)
    r_add1 = client.post(
        "/orders/1/add",
        data={
            "csrf_token": tok,
            "design_id": "1",
            "remark": "Rose gold finish",
            "q": "Lotus",
        },
        follow_redirects=True,
    )
    assert b"Rose gold finish" in r_add1.data
    # Filter q=Lotus kept in picker!
    assert b'value="Lotus"' in r_add1.data

    # Add design 1 again with different remark
    tok = extract_csrf(r_add1.data)
    r_add2 = client.post(
        "/orders/1/add",
        data={"csrf_token": tok, "design_id": "1", "remark": "Yellow gold 22K"},
        follow_redirects=True,
    )
    assert b"Yellow gold 22K" in r_add2.data

    # Update remark on item 2
    tok = extract_csrf(r_add2.data)
    r_upd = client.post(
        "/orders/1/items/2/update",
        data={"csrf_token": tok, "remark": "Updated 18K yellow"},
        follow_redirects=True,
    )
    assert b"Updated 18K yellow" in r_upd.data

    # Add design 2 then remove it
    tok = extract_csrf(r_upd.data)
    r_add3 = client.post(
        "/orders/1/add",
        data={"csrf_token": tok, "design_id": "2", "remark": "Temp item"},
        follow_redirects=True,
    )
    assert b"Temp item" in r_add3.data

    tok = extract_csrf(r_add3.data)
    r_rem = client.post(
        "/orders/1/items/3/remove",
        data={"csrf_token": tok},
        follow_redirects=True,
    )
    assert b"Temp item" not in r_rem.data

    # Verify PDF is valid and contains NO CAD/STL info
    r_pdf = client.get("/orders/1/pdf")
    assert r_pdf.status_code == 200
    assert r_pdf.mimetype == "application/pdf"
    assert r_pdf.data.startswith(b"%PDF")

    reader = PdfReader(io.BytesIO(r_pdf.data))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Aurelia Fine Jewels" in pdf_text
    assert "ORD-0001" in pdf_text
    assert "Meera Jewellers" in pdf_text
    assert "Lotus Pendant" in pdf_text
    assert "6.20 g" in pdf_text
    assert "14.00 mm" in pdf_text
    assert "Rose gold finish" in pdf_text
    assert "Updated 18K yellow" in pdf_text
    assert "stl" not in pdf_text.lower()
    assert "cad" not in pdf_text.lower()

    # Single STL download works
    r_stl = client.get("/orders/1/items/1/stl")
    assert r_stl.status_code == 200
    assert b"solid Lotus Pendant" in r_stl.data

    # Zip STL download works and has unique filenames
    r_zip = client.get("/orders/1/stl.zip")
    assert r_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_zip.data), "r") as zf:
        names = zf.namelist()
        assert len(names) == 2
        assert len(set(names)) == 2

    # Logout and verify PDF & STL downloads are blocked
    tok = extract_csrf(client.get("/orders/1").data)
    client.post("/logout", data={"csrf_token": tok})
    assert client.get("/orders/1/pdf", follow_redirects=False).status_code == 302
    assert client.get("/orders/1/items/1/stl", follow_redirects=False).status_code == 302
    assert client.get("/orders/1/stl.zip", follow_redirects=False).status_code == 302


def test_bulk_zip_upload_parses_folders_and_skips_invalid(client, app_ctx):
    _, data_dir = app_ctx
    login_admin(client)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Folder 1: exact format from user prompt
        zf.writestr("10 inch 10mm 8 gm/render.png", make_image_bytes("PNG", size=(1500, 900)).getvalue())
        zf.writestr("10 inch 10mm 8 gm/cad.stl", make_ascii_stl_bytes("d1").getvalue())
        # Folder 2: nested inside a top-level wrapper folder
        zf.writestr("AllDesigns/Lotus Ring 2.5mm 4.25g/photo.webp", make_image_bytes("WEBP", size=(600, 600)).getvalue())
        zf.writestr("AllDesigns/Lotus Ring 2.5mm 4.25g/lotus.stl", make_binary_stl_bytes(1).getvalue())
        # macOS metadata folder should be ignored
        zf.writestr("__MACOSX/10 inch 10mm 8 gm/._render.png", b"junk")
        # Invalid folder (valid image, missing STL) -> should skip with no orphan image!
        zf.writestr("Bad Folder 5mm 3gm/only_img.jpg", make_image_bytes("JPEG").getvalue())

    zip_buf.seek(0)
    token = extract_csrf(client.get("/designs/bulk").data)
    resp = client.post(
        "/designs/bulk",
        data={"csrf_token": token, "zip_file": (zip_buf, "designs.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert b"10 inch 10mm 8 gm" in resp.data
    assert b"Lotus Ring 2.5mm 4.25g" in resp.data
    assert b"Bad Folder 5mm 3gm" in resp.data
    assert b"No .stl file found in folder" in resp.data

    # Exactly 2 STLs stored (no orphan from Bad Folder)
    assert len(list((data_dir / "stl").iterdir())) == 2

    # Verify exact filter works on bulk-imported design (10mm, 8g)
    rf = client.get("/designs?weight_min=8&weight_max=8&width_min=10&width_max=10")
    assert b"10 inch 10mm 8 gm" in rf.data
    assert b"Lotus Ring 2.5mm 4.25g" not in rf.data

    # Corrupted .rar should return 400 cleanly with no orphan files
    token2 = extract_csrf(client.get("/designs/bulk").data)
    r_bad_rar = client.post(
        "/designs/bulk",
        data={"csrf_token": token2, "zip_file": (io.BytesIO(b"not-a-real-rar"), "designs.rar")},
        content_type="multipart/form-data",
    )
    assert r_bad_rar.status_code == 400
    assert len(list((data_dir / "stl").iterdir())) == 2


def test_bulk_nested_grm_sibling_pdf_and_multi_stl(client, app_ctx):
    _, data_dir = app_ctx
    login_admin(client)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cpx/BRS 10 GRM/BRS - 8 IN - 7 MM - 10 GM.pdf", b"%PDF-1.4 dummy")
        zf.writestr("cpx/BRS 10 GRM/JCH - BRS001/JCH - BRS001/JCH - BRS001.jpg", make_image_bytes("JPEG").getvalue())
        zf.writestr("cpx/BRS 10 GRM/JCH - BRS001/JCH - BRS001/JCH - BRS001 STL- 01.stl", make_ascii_stl_bytes("p1").getvalue())
        zf.writestr("cpx/BRS 10 GRM/JCH - BRS001/JCH - BRS001/JCH - BRS001 STL- 02.stl", make_ascii_stl_bytes("p2").getvalue())
        zf.writestr("cpx/BRS 10 GRM/JCH - BRS001/JCH - BRS001/Thumbs.db", b"thumbs")

    zip_buf.seek(0)
    token = extract_csrf(client.get("/designs/bulk").data)
    resp = client.post(
        "/designs/bulk",
        data={"csrf_token": token, "zip_file": (zip_buf, "cpx.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert b"JCH - BRS001" in resp.data
    assert b"10.00 g" in resp.data
    assert b"7.00 mm" in resp.data
    assert b"Skipped:" not in resp.data

    # Filter by 10 g and 7 mm
    rf = client.get("/designs?weight_min=10&weight_max=10&width_min=7&width_max=7")
    assert b"JCH - BRS001" in rf.data


def test_v2_roles_public_checkout_backup_2fa_search_and_tags(client, app_ctx):
    import pyotp

    # 1. Admin creates an uploader, tests 2FA, uploads a design, prints tags, downloads backup
    login_admin(client)
    tok = extract_csrf(client.get("/designs/new").data)
    client.post(
        "/designs/new",
        data={
            "csrf_token": tok,
            "name": "Emerald Kada",
            "weight_grams": "15.50",
            "width_mm": "9.00",
            "image": (make_image_bytes("PNG", size=(900, 900), color=(30, 140, 90)), "kada.png"),
            "stl": (make_ascii_stl_bytes("kada"), "kada.stl"),
            "action": "save",
        },
        content_type="multipart/form-data",
    )

    # Create uploader account
    utok = extract_csrf(client.get("/admin/uploaders").data)
    ru = client.post(
        "/admin/uploaders/new",
        data={"csrf_token": utok, "username": "staff1", "password": "staffpassword1"},
        follow_redirects=True,
    )
    assert b"staff1" in ru.data

    # Download full backup ZIP and verify SHA-256 manifest
    rbkp = client.get("/admin/backup/download")
    assert rbkp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(rbkp.data), "r") as zf:
        assert "catalog_export.json" in zf.namelist()
        assert "MANIFEST_SHA256.json" in zf.namelist()

    # Check admin dashboard shows Last successful backup
    rdash = client.get("/admin")
    assert rdash.status_code == 200
    assert b"Last successful backup" in rdash.data

    # Print tags PDF
    rtags = client.get("/admin/tags/pdf")
    assert rtags.status_code == 200
    assert rtags.data.startswith(b"%PDF")

    # Enable 2FA for admin
    stok = extract_csrf(client.get("/admin/security").data)
    r2fa = client.post("/admin/security", data={"csrf_token": stok, "action": "start_2fa"})
    m = re.search(rb"<code>([A-Z2-7]+)</code>", r2fa.data)
    assert m
    secret = m.group(1).decode("utf-8")
    vtok = extract_csrf(r2fa.data)
    otp = pyotp.TOTP(secret).now()
    rver = client.post("/admin/security", data={"csrf_token": vtok, "action": "verify_2fa", "otp_code": otp}, follow_redirects=True)
    assert b"ENABLE" in rver.data

    # Log out admin, verify admin login requires 2FA code
    ltok = extract_csrf(rver.data)
    client.post("/logout", data={"csrf_token": ltok})
    tok_login = extract_csrf(client.get("/login").data)
    r_no_otp = client.post("/login", data={"csrf_token": tok_login, "password": "test-secret-password", "otp_code": "000000"})
    assert r_no_otp.status_code == 401

    # 2. Uploader logs in -> can upload, CANNOT view /designs or /clients (403)
    utok_login = extract_csrf(client.get("/uploader/login").data)
    r_ul = client.post("/uploader/login", data={"csrf_token": utok_login, "username": "staff1", "password": "staffpassword1"}, follow_redirects=True)
    assert r_ul.status_code == 200
    assert client.get("/designs").status_code == 403
    assert client.get("/clients").status_code == 403

    uptok = extract_csrf(r_ul.data)
    r_up = client.post(
        "/upload",
        data={
            "csrf_token": uptok,
            "name": "Staff Ring",
            "weight_grams": "3.50",
            "width_mm": "2.20",
            "image": (make_image_bytes("JPEG", size=(500, 500)), "sr.jpg"),
        },
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 200
    assert b"Uploaded successfully" in r_up.data

    # Log out uploader
    client.post("/logout", data={"csrf_token": extract_csrf(r_up.data)})

    # 3. Public visitor (no login): browse, search by image, scan /d/JND-0001, add to cart & checkout
    r_detail = client.get("/d/JND-0001")
    assert r_detail.status_code == 200
    assert b"Emerald Kada" in r_detail.data

    r_search = client.post(
        "/search-image",
        data={
            "csrf_token": extract_csrf(client.get("/search-image").data),
            "image": (make_image_bytes("PNG", size=(900, 900), color=(30, 140, 90)), "q.png"),
        },
        content_type="multipart/form-data",
    )
    assert r_search.status_code == 200
    assert b"Emerald Kada" in r_search.data

    ctok = extract_csrf(r_detail.data)
    client.post("/cart/add", data={"csrf_token": ctok, "design_id": "1", "karat": "22K"})
    rcart = client.get("/cart")
    assert b"Emerald Kada" in rcart.data

    ch_tok = extract_csrf(rcart.data)
    r_done = client.post(
        "/checkout",
        data={"csrf_token": ch_tok, "name": "Priyank Bhai", "firm_name": "JND Gems", "phone": "9820606841", "karat_0": "22K"},
    )
    assert r_done.status_code == 200
    assert b"ORD-0001" in r_done.data
