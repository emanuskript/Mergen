import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.routers import predict
from app.services import file_manager


def test_single_export_is_lazy_and_preserves_input(tmp_path, monkeypatch):
    monkeypatch.setattr(file_manager, "TASK_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(predict, "run_models_parallel", lambda *a, **kw: {})
    monkeypatch.setattr(predict, "combine_and_filter_predictions", lambda *a: {
        "images": [], "annotations": [], "categories": []
    })
    image = io.BytesIO()
    Image.new("RGB", (37, 45), "blue").save(image, "JPEG")
    client = TestClient(app)
    result = client.post("/api/predict/single", files={"image": ("annotated.jpg", image.getvalue())})
    assert result.status_code == 200
    data = result.json()
    task = file_manager.get_task(data["task_id"])
    assert not Path(task.annotated_image_path).exists()
    response = client.get(data["annotated_image_url"])
    assert response.status_code == 200
    assert Image.open(io.BytesIO(response.content)).format == "JPEG"
    assert Path(task.source_image_path).read_bytes() == image.getvalue()
    assert client.get(data["annotated_image_url"]).content == response.content


def test_unmapped_zone_does_not_discard_valid_annotations(tmp_path):
    import json
    from app.core.model_runner import combine_and_filter_predictions

    source = tmp_path / "folio.jpg"
    Image.new("RGB", (200, 200)).save(source)
    folders = {}
    for model, names in {"zone": ["DigitizationArtefactZone", "MainZone"],
                         "catmus": [], "emanuskript": []}.items():
        folder = tmp_path / model
        folder.mkdir()
        folders[model] = str(folder)
        rows = [{"name": name, "class": i, "confidence": 0.9,
                 "box": {"x1": i*100, "y1": 0, "x2": i*100+80, "y2": 80}}
                for i, name in enumerate(names)]
        (folder / "folio.json").write_text(json.dumps(rows))
    result = combine_and_filter_predictions(str(source), folders)
    assert [a["category_id"] for a in result["annotations"]] == [21]


def test_low_memory_reuse_respects_input_settings_and_weights(tmp_path, monkeypatch):
    from app.services import inference

    monkeypatch.setattr(inference.settings, "low_memory_inference", True)
    calls = []

    def predict(args):
        calls.append(args)
        folder = Path(args[3]) / args[0]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (Path(args[2]).stem + ".json")).write_text("[]")
        return args[0], str(folder)

    monkeypatch.setattr(inference, "_predict_model", predict)
    weights = tmp_path / "weights.pt"
    weights.write_bytes(b"first")
    for idx, (content, conf) in enumerate([(b"a", .25), (b"a", .25), (b"a", .5), (b"b", .5), (b"b", .5)]):
        if idx == 4:
            weights.write_bytes(b"second")
        page = tmp_path / f"{idx}.jpg"
        page.write_bytes(content)
        dest = tmp_path / f"task{idx}"
        dest.mkdir()
        _, folder = inference._run_single_model(("zone", str(weights), str(page), str(dest), None, conf, .3))
        assert (Path(folder) / f"{idx}.json").read_text() == "[]"
    assert len(calls) == 4
