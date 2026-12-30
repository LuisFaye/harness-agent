from __future__ import annotations

from pathlib import Path

from PIL import Image

from daily_agent.attachment_service import AttachmentService
from daily_agent.chat_runtime import attachment_tools, model_pool
from daily_agent.deep_file_reader import DeepFileReader
from daily_agent.model_provider import model_supports_vision


def test_qwen4_and_vl_models_are_treated_as_vision_capable():
    assert model_supports_vision("qwen4-35b") is True
    assert model_supports_vision("qwen2.5-vl-7b") is True
    assert model_supports_vision("deepseek-chat") is False
    assert model_supports_vision("qwen-plus") is False


def test_image_outline_returns_dimensions_instead_of_failing(tmp_path: Path):
    image_path = tmp_path / "menu.png"
    Image.new("RGB", (120, 80), "white").save(image_path)
    reader = DeepFileReader()
    record = reader.register_file(file_id="img-1", path=image_path, owner_user_id="alice")

    outline = reader.inspect_outline("img-1", user_id="alice")

    assert outline["kind"] == "image"
    assert outline["file_version"] == record.file_version
    assert outline["width"] == 120
    assert outline["height"] == 80
    assert "无需按页深读" in outline["coverage"]


def test_attachment_tools_outline_png_without_raising(tmp_path: Path):
    service = AttachmentService(root=tmp_path / "attachments")
    image_path = tmp_path / "shot.png"
    Image.new("RGBA", (64, 32), (255, 0, 0, 255)).save(image_path)
    record = service.save(
        filename=image_path.name,
        content_type="image/png",
        content=image_path.read_bytes(),
        user_id="u1",
        session_id="s1",
    )
    tools = {tool.__name__: tool for tool in attachment_tools(service, "u1", "s1", [record.id])}

    outline = tools["attachment_outline"](record.id)
    read = tools["attachment_read"](record.id, outline["file_version"], 1, 1)

    assert outline["kind"] == "image"
    assert read["kind"] == "image"
    assert read["width"] == 64
    assert read["evidence_id"] == "ev-01"
    assert read["locator"] == "图片"


def test_attachment_read_mints_evidence_for_pdf(tmp_path: Path):
    from pypdf import PdfWriter

    service = AttachmentService(root=tmp_path / "attachments")
    pdf_path = tmp_path / "note.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with pdf_path.open("wb") as handle:
        writer.write(handle)
    record = service.save(
        filename=pdf_path.name,
        content_type="application/pdf",
        content=pdf_path.read_bytes(),
        user_id="u1",
        session_id="s1",
    )
    catalog: dict = {}
    tools = {
        tool.__name__: tool
        for tool in attachment_tools(service, "u1", "s1", [record.id], evidence_catalog=catalog)
    }

    outline = tools["attachment_outline"](record.id)
    read = tools["attachment_read"](record.id, outline["file_version"], 1, 1)

    assert read["evidence_id"] == "ev-01"
    assert catalog["ev-01"]["filename"] == "note.pdf"
    assert catalog["ev-01"]["locator"] == "第 1 页"


def test_model_pool_marks_qwen4_as_vision():
    class Settings:
        model_id = "qwen4-35b"
        model_provider = "openai_compatible"

    pool = model_pool(Settings(), {})
    assert pool.models[0].supports_vision is True
