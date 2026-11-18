import argparse
import logging
import subprocess
import sys

import pytest
from PIL import Image

from dashcamutils import tag_images


def test_ocr_only_prints_results_without_writes(tmp_path, monkeypatch, capsys):
    image = tmp_path / "sample.jpg"
    Image.new("RGB", (1200, 1440)).save(image)
    original = image.read_bytes()
    before = image.stat().st_mtime_ns
    sidecar = tmp_path / "sample.txt"
    sidecar.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        tag_images.helpers, "_ocr_stamp", lambda strip: "GARMIN 2026/10/04 16:01:31"
    )
    monkeypatch.setattr(sys, "argv", ["dashcam-tag", "--ocr-only", str(image)])
    monkeypatch.setattr(
        tag_images.autofit, "fit_segments", lambda *args: pytest.fail("autofit called")
    )

    tag_images.main()

    assert capsys.readouterr().out == f"{image}: GARMIN 2026/10/04 16:01:31\n"
    assert image.read_bytes() == original
    assert image.stat().st_mtime_ns == before
    assert sidecar.read_text(encoding="utf-8") == "keep"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sample.jpg", "sample.txt"]


def test_ocr_only_continues_after_failures(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "missing.jpg"
    image = tmp_path / "good.jpg"
    Image.new("RGB", (1200, 1440)).save(image)
    monkeypatch.setattr(tag_images.helpers, "_ocr_stamp", lambda strip: "result")
    monkeypatch.setattr(
        sys, "argv", ["dashcam-tag", "--ocr-only", str(missing), str(image)]
    )
    with pytest.raises(SystemExit) as exc:
        tag_images.main()
    assert exc.value.code == 1
    assert capsys.readouterr().out == f"{image}: result\n"


@pytest.mark.parametrize(
    "extra", [[], ["--repair"], ["--skip_ocr"], ["--validity_check_manual"]]
)
def test_ocr_only_rejects_missing_images_and_incompatible_modes(extra, monkeypatch):
    images = ["image.jpg"] if extra else []
    monkeypatch.setattr(sys, "argv", ["dashcam-tag", "--ocr-only", *extra, *images])
    with pytest.raises(SystemExit) as exc:
        tag_images.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("value", ["-1", "-10", "1.5", "bad"])
def test_nonnegative_crop_value_rejected(value):
    with pytest.raises(argparse.ArgumentTypeError, match="nonnegative integer"):
        tag_images._nonnegative_int(value)


def test_crop_value_accepts_zero_and_positive():
    assert tag_images._nonnegative_int("0") == 0
    assert tag_images._nonnegative_int("123") == 123


def test_default_logging_threshold_is_warning(monkeypatch):
    configured = {}
    monkeypatch.setattr(
        tag_images.logging,
        "basicConfig",
        lambda **kwargs: configured.update(kwargs),
    )

    tag_images._configure_logging(False)
    assert configured["level"] == tag_images.logging.WARNING

    tag_images._configure_logging(True)
    assert configured["level"] == tag_images.logging.DEBUG


def test_configure_logging_also_configures_ocr(monkeypatch):
    levels = []
    monkeypatch.setattr(tag_images.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(tag_images.helpers, "configure_ocr_logging", levels.append)

    tag_images._configure_logging(False)
    tag_images._configure_logging(True)

    assert levels == [False, True]


@pytest.mark.parametrize(
    ("verbose", "level"), [(False, logging.ERROR), (True, logging.DEBUG)]
)
def test_rapidocr_logging_level(verbose, level):
    script = f"""
import rapidocr
from rapidocr.utils.log import logger
from PIL import Image
from dashcamutils import helpers
rapidocr.RapidOCR = lambda: lambda image: None
helpers.configure_ocr_logging({verbose!r})
helpers._ocr(Image.new('RGB', (1, 1)))
assert logger.level == {level}
assert all(handler.level == {level} for handler in logger.handlers)
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_tqdm_logging_handler_writes_above_progress(monkeypatch):
    messages = []
    monkeypatch.setattr(
        tag_images.tqdm,
        "write",
        lambda message, **kwargs: messages.append(message),
    )
    handler = tag_images._TqdmLoggingHandler()
    handler.emit(logging.LogRecord("root", logging.WARNING, "", 0, "warning", (), None))
    assert messages == ["warning"]


def test_empty_input_exits_before_autofit(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["dashcam-tag"])
    monkeypatch.setattr(
        tag_images.autofit,
        "fit_segments",
        lambda *args: pytest.fail("empty input must not auto-fit"),
    )

    with pytest.raises(SystemExit) as exc:
        tag_images.main()

    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "no images or ManualTimestamps.txt supplied" in output.err
    assert "Example: dashcam-tag" in output.err


def test_existing_manual_file_is_still_processed(tmp_path, monkeypatch):
    (tmp_path / "ManualTimestamps.txt").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["dashcam-tag"])
    monkeypatch.setattr(
        tag_images.helpers,
        "process_manual_timestamps",
        lambda settings, check_only: False,
    )
    monkeypatch.setattr(
        tag_images.autofit,
        "fit_segments",
        lambda *args: [(0, 0, 0.0)],
    )

    tag_images.main()


def test_settings_summary_hides_hemisphere_without_repair(caplog):
    args = argparse.Namespace(crop_bottom=0, angle=0.0, date_order="auto")
    settings = tag_images.helpers.Settings()
    with caplog.at_level("INFO"):
        tag_images._log_settings(args, settings, False)
    messages = [record.message for record in caplog.records]
    assert any("explicit 0px" in message for message in messages)
    assert any("explicit 0°" in message for message in messages)
    assert any("month-first fallback" in message for message in messages)
    assert not any("expected hemisphere" in message for message in messages)


def test_settings_summary_shows_hemisphere_for_repair(caplog):
    args = argparse.Namespace(crop_bottom=None, angle=None, date_order="dmy")
    with caplog.at_level("INFO"):
        tag_images._log_settings(args, tag_images.helpers.Settings(repair=True), False)
    assert any("expected hemisphere: NW" in record.message for record in caplog.records)


def test_settings_summary_reports_time_only_opt_in(caplog):
    args = argparse.Namespace(crop_bottom=0, angle=0.0, date_order="auto")
    settings = tag_images.helpers.Settings(allow_time_only_manual=True)
    with caplog.at_level("INFO"):
        tag_images._log_settings(args, settings, False)
    assert any("manual time-only entries: allowed" in r.message for r in caplog.records)


def test_normal_progress_counts_only_existing_files(
    tmp_path, monkeypatch, caplog, capsys
):
    first = tmp_path / "first.jpg"
    second = tmp_path / "second.jpg"
    first.touch()
    second.touch()
    missing = tmp_path / "missing.jpg"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "dashcam-tag",
            "-c",
            "0",
            "-r",
            "0",
            str(first),
            str(second),
            str(missing),
        ],
    )
    monkeypatch.setattr(
        tag_images.helpers,
        "process_image",
        lambda imagefile, settings, skip_ocr=False: True,
    )
    with caplog.at_level("INFO"):
        tag_images.main()
    progress = capsys.readouterr().err.splitlines()
    messages = [record.getMessage() for record in caplog.records]
    assert f"[1/2] processing {first}" in progress
    assert f"[2/2] processing {second}" in progress
    assert any(f"Image file {missing} not found" in message for message in messages)
