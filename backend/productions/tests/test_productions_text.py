"""Text pictures: one transparent frame-sized PNG per text item, cached by content."""

from PIL import Image

from productions.text import available_fonts, ensure_text_images, text_image_path, text_key


def timeline(*texts, width=640, height=360):
    return {"width": width, "height": height, "fps": 24, "tracks": [
        {"id": "text", "kind": "text", "items": [dict(t) for t in texts]}]}


def text_item(text="Hello", **kw):
    item = {"id": "t", "kind": "text", "text": text, "style": "caption", "size": 24, "color": "#FFFFFF",
            "align": "center", "position": None, "font": "LiberationSans-Bold", "start": 0, "duration": 1}
    item.update(kw)
    return item


def test_fonts_are_the_bundled_ones():
    fonts = available_fonts()
    assert "LiberationSans-Bold" in fonts and "ZenMaruGothic-Regular" in fonts


def test_key_is_stable_and_follows_the_pixels():
    a = text_key(text_item(), 640, 360)
    assert a == text_key(text_item(start=5, duration=9, id="other", label="x"), 640, 360)
    assert a != text_key(text_item(text="Hello!"), 640, 360)
    assert a != text_key(text_item(color="#FF0000"), 640, 360)
    assert a != text_key(text_item(), 1280, 720)


def test_picture_is_frame_sized_and_transparent_around_the_text(tmp_path):
    tl = timeline(text_item("Night market", style="title", size=48))
    ensure_text_images(tl, tmp_path)
    item = tl["tracks"][0]["items"][0]
    assert item["image"]["width"] == 640 and item["image"]["height"] == 360
    path = text_image_path(tmp_path, item["image"]["key"])
    img = Image.open(path)
    assert img.size == (640, 360) and img.mode == "RGBA"
    assert img.getpixel((0, 0))[3] == 0
    bbox = img.getchannel("A").getbbox()
    assert bbox is not None
    # A title sits in the middle of the frame.
    assert bbox[1] < 180 < bbox[3] and bbox[0] < 320 < bbox[2]
    # Cached: a second call writes nothing new.
    mtime = path.stat().st_mtime_ns
    ensure_text_images(tl, tmp_path)
    assert path.stat().st_mtime_ns == mtime


def test_caption_label_and_position(tmp_path):
    tl = timeline(text_item("Caption", id="c"), text_item("Label", id="l", style="label", align="left"),
                  text_item("Here", id="p", position=[0.25, 0.25]))
    ensure_text_images(tl, tmp_path)
    boxes = {i["id"]: Image.open(text_image_path(tmp_path, i["image"]["key"])).getchannel("A").getbbox()
             for i in tl["tracks"][0]["items"]}
    assert boxes["c"][1] > 360 * 0.7  # lower third
    assert boxes["l"][0] < 640 * 0.15 and boxes["l"][3] < 360 * 0.3  # upper left
    cx, cy = (boxes["p"][0] + boxes["p"][2]) / 2, (boxes["p"][1] + boxes["p"][3]) / 2
    assert abs(cx - 160) < 20 and abs(cy - 90) < 20


def test_long_multiline_and_non_latin_text_render(tmp_path):
    long = "word " * 80
    tl = timeline(text_item(long, id="long"), text_item("one\ntwo\nthree", id="multi"),
                  text_item("夜市 · 야시장 · Ночной рынок", id="cjk"), text_item("", id="empty"))
    ensure_text_images(tl, tmp_path)
    for item in tl["tracks"][0]["items"]:
        img = Image.open(text_image_path(tmp_path, item["image"]["key"]))
        assert img.size == (640, 360)
        bbox = img.getchannel("A").getbbox()
        if item["id"] == "empty":
            assert bbox is None
            continue
        assert bbox is not None
        # Wrapped inside the frame's margins.
        assert bbox[0] >= 640 * 0.06 - 8 and bbox[2] <= 640 * 0.94 + 8
    multi = Image.open(text_image_path(tmp_path, tl["tracks"][0]["items"][1]["image"]["key"]))
    top, bottom = multi.getchannel("A").getbbox()[1::2]
    assert bottom - top > 24 * 2.5  # three lines tall
