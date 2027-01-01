"""Exports re-encode only when the pixels have to change."""
import asyncio
import io
import json
import threading
import zipfile
from pathlib import Path

import piexif
import pytest
from PIL import Image, ImageCms
from PIL.PngImagePlugin import PngInfo

import routes.media_files as media_files
from tests.helpers.media import create_media_item

PROMPT = "a fox in a café 🦊"
GENERATION = json.dumps({
    "source": "stimma", "tool_id": "test:t2i", "task_type": "text-to-image",
    "prompt": PROMPT, "parameters": {"seed": 7, "steps": 20},
})
ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


@pytest.fixture
def no_encoding(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("re-encoded")
    for name in ("_convert_image", "_convert_video", "_convert_audio"):
        monkeypatch.setattr(media_files, name, refuse)


@pytest.fixture
def add(db_session):
    async def _add(path, **kwargs):
        async with db_session() as session:
            item = await create_media_item(session, file_path=path, file_format=path.suffix[1:], **kwargs)
            return item.id
    return _add


async def export(client, ids, **options):
    response = await client.post("/api/media/export", json={"media_ids": ids, "options": options})
    assert response.status_code == 200, response.text
    return response


def noise(mode="RGB", size=(48, 32)):
    gray = Image.effect_noise(size, 80)
    return gray.convert(mode)


def write_png(path, mode="RGBA"):
    info = PngInfo()
    info.add_text("parameters", "stale prompt")
    info.add_text("stimma", "stale sidecar")
    info.add_text("Author", "someone")
    noise(mode).save(path, pnginfo=info, icc_profile=ICC, dpi=(300, 300))


def write_jpeg(path, orientation=1):
    exif = piexif.dump({
        "0th": {piexif.ImageIFD.Orientation: orientation, piexif.ImageIFD.Make: b"Camera"},
        "Exif": {piexif.ExifIFD.UserComment: b"ASCII\0\0\0stale prompt"},
    })
    noise().save(path, quality=90, exif=exif, icc_profile=ICC, dpi=(300, 300), comment=b"a comment")


def same_picture(data, path):
    with Image.open(io.BytesIO(data)) as out, Image.open(path) as src:
        assert out.mode == src.mode and out.tobytes() == src.tobytes()
        assert out.info["icc_profile"] == ICC
        assert [round(v) for v in out.info["dpi"]] == [300, 300]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"format": "png"}])
async def test_png_gets_its_metadata_without_encoding(client, add, tmp_path, no_encoding, options):
    path = tmp_path / "fox.png"
    write_png(path)
    data = (await export(client, [await add(path, generation_metadata=GENERATION)], **options)).content
    same_picture(data, path)
    with Image.open(io.BytesIO(data)) as out:
        assert PROMPT in out.info["parameters"] and "stale" not in out.info["parameters"]
        assert json.loads(out.info["stimma"])
        assert out.info["Author"] == "someone"
    assert b"stale" not in data


@pytest.mark.asyncio
async def test_jpeg_original_gets_its_metadata_without_encoding(client, add, tmp_path, no_encoding):
    path = tmp_path / "fox.jpg"
    write_jpeg(path, orientation=6)
    data = (await export(client, [await add(path, generation_metadata=GENERATION)])).content
    same_picture(data, path)
    exif = piexif.load(data)
    assert PROMPT.encode() in exif["Exif"][piexif.ExifIFD.UserComment]
    assert exif["Exif"][piexif.ExifIFD.MakerNote].startswith(b"stimma\0")
    assert exif["0th"][piexif.ImageIFD.Orientation] == 6
    assert exif["0th"][piexif.ImageIFD.Make] == b"Camera"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,write", [("fox.png", write_png), ("fox.jpg", write_jpeg)])
async def test_stripping_leaves_only_the_picture(client, add, tmp_path, no_encoding, name, write):
    path = tmp_path / name
    write(path)
    data = (await export(client, [await add(path, generation_metadata=GENERATION)], strip_metadata=True)).content
    same_picture(data, path)
    for leftover in (b"stale", b"someone", b"Camera", b"a comment", b"Exif", b"tool_id"):
        assert leftover not in data


@pytest.mark.asyncio
async def test_stripping_handles_what_a_copy_cannot(client, add, tmp_path):
    turned = tmp_path / "turned.jpg"
    write_jpeg(turned, orientation=6)
    burst = tmp_path / "burst.jpg"
    write_jpeg(burst)
    burst.write_bytes(burst.read_bytes() * 2)
    for path, size in ((turned, (32, 48)), (burst, (48, 32))):
        data = (await export(client, [await add(path)], strip_metadata=True)).content
        assert b"Camera" not in data
        with Image.open(io.BytesIO(data)) as out:
            assert out.size == size


@pytest.mark.asyncio
async def test_png_contents_decide_over_the_name(client, add, tmp_path, no_encoding):
    path = tmp_path / "really-a-png.jpg"
    noise().save(path, format="PNG")
    response = await export(client, [await add(path)], format="png")
    assert response.content == path.read_bytes()
    assert 'filename="really-a-png.png"' in response.headers["content-disposition"]


@pytest.mark.asyncio
async def test_a_size_the_picture_already_has_is_not_a_resize(client, add, tmp_path, monkeypatch):
    path = tmp_path / "fox.png"
    write_png(path)
    media_id = await add(path)
    smaller = await export(client, [media_id], format="png", resize={"mode": "max_dimension", "max_dimension": 24})
    with Image.open(io.BytesIO(smaller.content)) as out:
        assert out.size == (24, 16)
    monkeypatch.setattr(media_files, "_convert_image", None)
    for resize in (
        {"mode": "max_dimension", "max_dimension": 48}, {"mode": "exact", "width": 48, "height": 32},
        {"mode": "scale", "scale": 1},
    ):
        same = await export(client, [media_id], format="png", resize=resize)
        assert same.content == path.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["fox.jpg", "fox.png"])
async def test_a_jpeg_quality_is_honored_without_a_format(client, add, tmp_path, name):
    write_jpeg(tmp_path / "fox.jpg")
    path = (tmp_path / "fox.jpg").rename(tmp_path / name)
    data = (await export(client, [await add(path)], quality=10)).content
    with Image.open(io.BytesIO(data)) as out, Image.open(path) as src:
        assert out.format == "JPEG" and out.quantization != src.quantization


@pytest.mark.asyncio
async def test_a_cancelled_conversion_leaves_nothing_behind(add, db_session, tmp_path, monkeypatch):
    started, finish = threading.Event(), threading.Event()
    made = []

    def convert(_source, _options, directory):
        made.append(Path(directory))
        started.set()
        finish.wait(5)
        return Path(directory) / "clip.mp4", "clip.mp4", "video/mp4"

    monkeypatch.setattr(media_files, "_convert_video", convert)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    media_id = await add(clip)
    async with db_session() as session:
        request = media_files.ExportRequest(media_ids=[media_id], options={"format": "mp4"})
        running = asyncio.create_task(media_files.export_media(request, session))
        await asyncio.to_thread(started.wait, 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    finish.set()
    for _ in range(100):
        if not made[0].exists():
            break
        await asyncio.sleep(0.02)
    assert not made[0].exists()


@pytest.mark.asyncio
async def test_originals_of_every_other_kind_are_untouched(client, add, tmp_path, no_encoding):
    noise().save(tmp_path / "a.webp")
    noise().save(tmp_path / "b.gif")
    for name in ("c.mp4", "d.mp3", "e.txt", "naïve fox.bin"):
        (tmp_path / name).write_bytes(b"bytes of " + name.encode())
    for path in sorted(tmp_path.iterdir()):
        media_id = await add(path, generation_metadata=GENERATION)
        assert (await export(client, [media_id], quality=35)).content == path.read_bytes()
        response = await export(client, [media_id])
        assert response.content == path.read_bytes()
        assert not response.headers["content-type"].startswith("application/zip")
    assert "na%C3%AFve%20fox.bin" in (await export(client, [await add(tmp_path / "naïve fox.bin")])).headers["content-disposition"]


@pytest.mark.asyncio
async def test_one_directory_comes_back_as_a_zip_of_it(client, add, tmp_path):
    layout = tmp_path / "Poster.stimmalayout"
    (layout / "img").mkdir(parents=True)
    (layout / "index.html").write_text("page")
    (layout / "img" / "a.png").write_bytes(b"a")
    response = await export(client, [await add(layout)])
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        assert zf.namelist() == ["Poster.stimmalayout/img/a.png", "Poster.stimmalayout/index.html"]


@pytest.mark.asyncio
async def test_zip_keeps_order_and_does_not_recompress(client, add, tmp_path):
    ids = []
    for i in range(10):
        folder = tmp_path / str(i)
        folder.mkdir()
        write_png(folder / "fox.png")
        ids.append(await add(folder / "fox.png", generation_metadata=GENERATION))
    notes = tmp_path / "notes.txt"
    notes.write_text("words " * 500)
    broken = tmp_path / "broken.webp"
    broken.write_bytes(b"not a picture")
    ids = [*reversed(ids), await add(notes), await add(broken)]
    response = await export(client, ids, format="png")
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert names == ["fox.png", *(f"fox_{i}.png" for i in range(1, 10)), "notes.txt", "broken.webp"]
        assert zf.getinfo("fox.png").compress_type == zipfile.ZIP_STORED
        assert zf.getinfo("notes.txt").compress_type == zipfile.ZIP_DEFLATED
        assert zf.read("broken.webp") == b"not a picture"
        with Image.open(zf.open("fox_3.png")) as out:
            assert PROMPT in out.info["parameters"]
