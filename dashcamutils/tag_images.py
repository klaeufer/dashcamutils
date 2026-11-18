#!/usr/bin/env python

import argparse
import datetime
import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path

from tqdm import tqdm

from . import autofit, helpers


def _timezone(name: str) -> datetime.tzinfo:
    try:
        return helpers.parse_timezone(name)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _auto_or[T](convert: Callable[[str], T]) -> Callable[[str], T | None]:
    def parse(value: str) -> T | None:
        return None if value.lower() == "auto" else convert(value)

    return parse


def _nonnegative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            "expected auto or a nonnegative integer (>= 0)"
        ) from e
    if number < 0:
        raise argparse.ArgumentTypeError(
            "expected auto or a nonnegative integer (>= 0)"
        )
    return number


class _TqdmLoggingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            tqdm.write(message, file=sys.stderr)
        except Exception:
            self.handleError(record)


def _configure_logging(verbose: bool) -> None:
    if sys.stderr.isatty():
        handler: logging.Handler = _TqdmLoggingHandler()
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        handlers=[handler],
    )
    helpers.configure_ocr_logging(verbose)


def _log_settings(
    args: argparse.Namespace,
    settings: helpers.Settings,
    validation_only: bool,
) -> None:
    crop = (
        f"explicit {args.crop_bottom}px"
        if args.crop_bottom is not None
        else "automatic (detected from the batch)"
    )
    angle = (
        f"explicit {args.angle:g}°"
        if args.angle is not None
        else "automatic (detected from the batch)"
    )
    date_order = (
        f"explicit {args.date_order}"
        if args.date_order != "auto"
        else "automatic (month-first fallback until detected)"
    )
    logging.info("Effective processing settings:")
    logging.info("  crop bottom: %s", crop)
    logging.info("  rotation: %s", angle)
    logging.info("  camera timezone: %s", settings.tz)
    logging.info("  date order: %s", date_order)
    logging.info("  GPS time only: %s", "yes" if settings.gps_time_only else "no")
    if settings.repair:
        logging.info("  expected hemisphere: %s", settings.hemisphere)
    if settings.allow_time_only_manual:
        logging.info(
            "  manual time-only entries: allowed; existing GPS is preserved and "
            "local-time EXIF tags are kept when no location is supplied"
        )
    logging.info(
        "  originals: EXIF metadata and file timestamps change; local-time EXIF "
        "tags are removed when a location is available"
    )
    if validation_only:
        logging.info("  validation mode: no images or OCR sidecars will be modified")


def main() -> None:
    parser = argparse.ArgumentParser(prog="dashcam-tag")
    parser.add_argument(
        "-c",
        "--crop-bottom",
        "--crop_height",
        dest="crop_bottom",
        help="nonnegative pixels to crop from the bottom (0 disables cropping), "
        "or auto (default) "
        "to detect the hood from the whole batch",
        type=_auto_or(_nonnegative_int),
        default=None,
    )
    parser.add_argument(
        "-r",
        "--angle",
        "--rotation_angle",
        dest="angle",
        help="rotation in degrees counterclockwise, as in PIL.Image.rotate, or "
        "auto (default) to estimate the camera tilt from the whole batch",
        type=_auto_or(float),
        default=None,
    )
    parser.add_argument(
        "--hood-method",
        choices=("batch", "boundary"),
        default="batch",
        help="hood crop estimator; boundary is experimental, batch is the default",
    )
    parser.add_argument(
        "--hood-margin",
        type=_nonnegative_int,
        default=10,
        help="pixels to retain above the estimated boundary (boundary method)",
    )
    parser.add_argument(
        "--hood-reference-fraction",
        type=float,
        default=1 / 3,
        help="image-width fraction used for center-reference crop (boundary method)",
    )
    parser.add_argument(
        "--hood-overrides",
        type=Path,
        help="JSON object keyed by image path; entries may provide crop_bottom/angle or boundary_y/angle",
    )
    parser.add_argument(
        "-z",
        "--timezone",
        help="time zone the camera clock is set to: UTC (default), an offset "
        "like -05:00, or a name like America/Chicago",
        type=_timezone,
        default=datetime.UTC,
    )
    parser.add_argument(
        "--gps-time-only",
        help="write the time only as UTC GPS date/time and remove the local-time "
        "tags, so Google Photos infers the time zone from the location (default; "
        "images without a location keep their local-time tags); "
        "--no-gps-time-only keeps DateTimeOriginal and the offset tags",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "-d",
        "--date-order",
        help="how to read ambiguous nn/nn/yyyy dates; auto (default) infers it "
        "from unambiguous stamps, e.g. 23/10/2022",
        choices=["auto", "mdy", "dmy"],
        default="auto",
    )
    parser.add_argument(
        "--hemisphere",
        help="expected hemispheres of the coordinates, latitude then longitude "
        "(NW default; the camera prints '-' for S and W); used by --repair to "
        "judge signs",
        choices=["NW", "NE", "SW", "SE"],
        default="NW",
    )
    parser.add_argument(
        "--repair",
        help="repair misread stamps by fuzzy parsing and checking them against "
        "neighbouring images (images must be in capture order); repairs are "
        "listed in RepairedTimestamps.txt",
        action="store_true",
    )
    parser.add_argument(
        "--interpolate",
        help="with --repair, estimate the position of images whose GPS can't be "
        "read from neighbouring images (default); otherwise, or when the "
        "neighbours are too far apart in time, the position is left blank and "
        "only the time is tagged",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--sort-by-time",
        help="with --repair, process images in the order of their readable "
        "timestamps rather than the order given",
        action="store_true",
    )
    parser.add_argument(
        "-s",
        "--skip_ocr",
        help="skip extraction of timestamp using OCR",
        action="store_true",
    )
    parser.add_argument(
        "--ocr-only",
        help="print OCR text for each image without modifying images or writing sidecars",
        action="store_true",
    )
    parser.add_argument(
        "-v",
        "--validity_check_manual",
        help="check validity of manual timestamps",
        action="store_true",
    )
    parser.add_argument(
        "--allow-time-only-manual",
        help="with ManualTimestamps.txt, accept valid timestamps without GPS; "
        "existing GPS metadata is preserved and local-time EXIF tags are kept",
        action=argparse.BooleanOptionalAction,
        default=False,
    )
    parser.add_argument("--verbose", help="enable debug logging", action="store_true")
    parser.add_argument("image", help="images to process", nargs="*")

    args = parser.parse_args()

    _configure_logging(args.verbose)
    logging.debug(args)

    if args.ocr_only:
        if not args.image:
            parser.error("--ocr-only requires at least one image")
        if args.skip_ocr or args.repair or args.validity_check_manual:
            parser.error(
                "--ocr-only cannot be combined with --skip_ocr, --repair, or --validity_check_manual"
            )
        failed = False
        for imagefile in args.image:
            try:
                text = " ".join(helpers.extract_timestamp(imagefile).split())
                if not text:
                    raise ValueError("OCR returned no text")
                print(f"{imagefile}: {text}")
            except Exception as e:
                logging.error("%s: OCR failed: %s", imagefile, e)
                failed = True
        if failed:
            sys.exit(1)
        return

    settings = helpers.Settings(
        crop_bottom=args.crop_bottom or 0,
        angle=args.angle or 0.0,
        tz=args.timezone,
        gps_time_only=args.gps_time_only,
        date_order=args.date_order,
        hemisphere=args.hemisphere,
        repair=args.repair,
        interpolate=args.interpolate,
        sort_by_time=args.sort_by_time,
        allow_time_only_manual=args.allow_time_only_manual,
        hood_method=args.hood_method,
        hood_margin=args.hood_margin,
        hood_reference_fraction=args.hood_reference_fraction,
        hood_overrides=json.loads(args.hood_overrides.read_text())
        if args.hood_overrides
        else {},
        crop_explicit=args.crop_bottom is not None,
        angle_explicit=args.angle is not None,
    )

    if not 0 < settings.hood_reference_fraction <= 1:
        parser.error("--hood-reference-fraction must be in (0, 1]")

    if not args.image and not settings.manual_ts_file.is_file():
        parser.print_usage(sys.stderr)
        parser.exit(
            2,
            "dashcam-tag: no images or ManualTimestamps.txt supplied. "
            "Pass image paths or create ManualTimestamps.txt.\n"
            "Example: dashcam-tag --repair -z America/Chicago GRMN*.JPG\n",
        )

    if (
        settings.hood_method == "batch"
        and not args.validity_check_manual
        and (args.crop_bottom is None or args.angle is None)
    ):
        images = args.image or helpers.manual_timestamp_images(settings)
        found = [f for f in images if Path(f).is_file()]
        stretches = autofit.fit_segments(found, args.crop_bottom, args.angle)
        _, settings.crop_bottom, settings.angle = stretches[0]
        if len(stretches) > 1:
            ends = [s[0] for s in stretches[1:]] + [len(found)]
            for (first, c, a), end in zip(stretches, ends, strict=True):
                for f in found[first:end]:
                    settings.mounts[f] = (c, a)

    _log_settings(args, settings, args.validity_check_manual)

    if not args.image:
        result = helpers.process_manual_timestamps(settings, args.validity_check_manual)
        if result == "missing":
            sys.exit(2 if args.validity_check_manual else 0)
        if result == "invalid":
            sys.exit(1)
        return

    helpers.check_invalid_timestamps_exist(settings)
    if settings.repair:
        found_invalid = not helpers.process_batch(args.image, settings, args.skip_ocr)
    else:
        files = [imagefile for imagefile in args.image if Path(imagefile).is_file()]
        for imagefile in set(args.image) - set(files):
            logging.warning("Image file %s not found, skipping", imagefile)
        found_invalid = False
        total = len(files)
        progress = helpers._Progress(total, "Processing")
        try:
            for imagefile in files:
                progress.update(f"processing {imagefile}")
                if not helpers.process_image(imagefile, settings, args.skip_ocr):
                    found_invalid = True
        finally:
            progress.close()
    helpers.check_invalid_timestamps_found(settings, found_invalid)
    if found_invalid:
        sys.exit(1)


# ROTATION = 1.4
# CROP = 256 # 1080
# CROP = 365 # 1440

# TODO command-line option for original image resolution - or detect automatically?
# 1080
#    subprocess.run(f'convert -crop 1150x35+10+1035 +repage {imagefile} {tsfile}'.split())
# 1440
