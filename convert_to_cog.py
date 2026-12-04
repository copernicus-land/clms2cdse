"""
Convert one raster, or every raster in an input directory, into Cloud
Optimized GeoTIFFs (COGs) using gdal_translate, with optional validation of
the generated output.

Example:
    -- Single file --
    python convert_to_cog.py --input data/sample.tif --output output/result.tif

    -- All files in directory --
    python convert_to_cog.py --input-dir data --output-dir output

    -- S3 input, output, report, and operational log --
    python convert_to_cog.py \
        --input-dir s3://source-bucket/rasters/ \
        --output-dir s3://destination-bucket/cogs/ \
        --report-file s3://destination-bucket/logs/report.xlsx \
        --log-file s3://destination-bucket/logs/convert_to_cog.log \
        --input-aws-profile source \
        --output-aws-profile destination

S3 objects are staged one at a time on local disk. S3 access requires boto3;
Excel reporting requires openpyxl. GDAL command-line utilities must be installed.
COG structure analysis and compliance checks use the Rust ``cog_analyzer``
tool (install with ``cargo install --git
https://github.com/j-musial/cog_analyzer`` or set ``COG_ANALYZER_BIN``).

Windows installation (need admin rights to install Visual C++ build tools):
1) winget install --id Microsoft.VisualStudio.2022.BuildTools -e --override "--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
2) winget install --id Rustlang.Rustup -e
3) cargo install --git https://github.com/j-musial/cog_analyzer


In LINUX (easy to install witout admin rights):
1) sudo apt update
2) sudo apt install -y curl build-essential pkg-config
3) curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
4) source "$HOME/.cargo/env"
5) cargo install --git https://github.com/j-musial/cog_analyzer

Test the installation with
cargo --version
rustc --version
"""


import argparse
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

import cog_analyzer

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("convert_to_cog")


def is_s3_path(path: str) -> bool:
    """Return whether a location uses an S3 URI."""
    return path.lower().startswith("s3://")


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Split an S3 URI into bucket and key."""
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "s3" or not parsed.netloc:
        raise ValueError(f"Invalid S3 URI: {uri!r}")
    return parsed.netloc, parsed.path.lstrip("/")


def join_location(folder: str, relative_path: str) -> str:
    """Join a relative path to either a local folder or an S3 prefix."""
    if is_s3_path(folder):
        relative_key = relative_path.replace("\\", "/").lstrip("/")
        return folder.rstrip("/") + "/" + relative_key
    return os.path.join(folder, relative_path)


def get_s3_client(profile_name: str | None, endpoint_url: str | None):
    """Create an S3 client lazily so local-only use does not require boto3."""
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError(
            "S3 paths require boto3. Install it with "
            "'python -m pip install boto3'."
        ) from exc

    session = boto3.Session(profile_name=profile_name) if profile_name else boto3.Session()
    return session.client("s3", endpoint_url=endpoint_url)


def list_s3_objects(s3_client, uri: str):
    """Yield objects below an S3 prefix."""
    bucket, prefix = parse_s3_uri(uri)
    prefix = prefix.rstrip("/") + "/" if prefix else ""
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            yield bucket, prefix, item["Key"]


def download_s3_file(s3_client, uri: str, local_path: str) -> None:
    """Download one S3 object to a local staging path."""
    bucket, key = parse_s3_uri(uri)
    if not key or key.endswith("/"):
        raise ValueError(f"S3 file URI must include an object name: {uri!r}")
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    s3_client.download_file(bucket, key, local_path)


def upload_s3_file(s3_client, local_path: str, uri: str) -> None:
    """Upload one local file to an S3 object URI."""
    bucket, key = parse_s3_uri(uri)
    if not key or key.endswith("/"):
        raise ValueError(f"S3 file URI must include an object name: {uri!r}")
    s3_client.upload_file(local_path, bucket, key)


def download_s3_file_if_exists(s3_client, uri: str, local_path: str) -> bool:
    """Download an S3 object when present and return whether it existed."""
    bucket, key = parse_s3_uri(uri)
    try:
        s3_client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:
        response = getattr(exc, "response", {})
        code = str(response.get("Error", {}).get("Code", ""))
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            return False
        raise
    download_s3_file(s3_client, uri, local_path)
    return True


@lru_cache(maxsize=None)
def find_gdal_utility(name: str) -> str:
    """Find a GDAL command on PATH or in the active Python/Conda install."""
    # Optional explicit override, useful for non-standard installations.
    if gdal_bin := os.environ.get("GDAL_BIN"):
        found = shutil.which(name, path=str(Path(gdal_bin).expanduser()))
        if found:
            return found

    found = shutil.which(name)
    if found:
        return found

    # Conda puts GDAL executables in Library/bin on Windows. Regular virtual
    # environments and Linux installs normally put them in <prefix>/bin.
    search_dirs: list[Path] = []
    prefixes = dict.fromkeys(
        (Path(sys.prefix), Path(sys.base_prefix), Path(sys.executable).parent)
    )
    for prefix in prefixes:
        search_dirs.extend((prefix / "Library" / "bin", prefix / "bin", prefix))

    for directory in search_dirs:
        found = shutil.which(name, path=str(directory))
        if found:
            return found

    raise FileNotFoundError(
        f"Cannot find GDAL utility '{name}'. Install GDAL and ensure its bin "
        "directory is on PATH, or set GDAL_BIN to that directory."
    )


# ── Settings ────────────────────────────────────────────────────────

@dataclass
class CogSettings:
    """All tunables in one place. Override via CLI flags or JSON config."""

    # Input
    input_file: str = ""
    input_dir: str = ""

    # Output
    output: str = ""                    # output COG path
    output_dir: str = ""                # output directory for batch conversion
    work_dir: str = ""                  # temp VRT location (default: output dir)

    # VRT options
    strip_palette: bool = True           # convert Palette->Gray in a VRT wrapper
    keep_vrt: bool = False               # keep generated VRT files on disk

    # COG options
    compress: str = "LZW"               # LZW, DEFLATE, ZSTD, NONE
    predictor: int = 2                  # 1=none, 2=horizontal, 3=floating point
    blocksize: int = 1024
    overview_resampling: str = "MODE"   # MODE, NEAREST, AVERAGE, BILINEAR
    overviews: str = "AUTO"             # AUTO, NONE, or explicit levels
    num_threads: str = "ALL_CPUS"
    bigtiff: str | None = None          # None=leave GDAL default; YES, NO, IF_NEEDED
    output_type: str = ""               # empty=keep source, Byte, UInt16, Float32...
    nodata: str | None = None           # nodata value

    # Behaviour
    validate: bool = True               # run gdalinfo after creation
    dry_run: bool = False               # print commands without executing
    max_files: int | None = None         # optional batch limit

    # Report
    report_file: str = ""               # optional .xlsx analysis report
    log_file: str = ""                  # optional local/S3 operational log

    # S3/storage
    aws_profile: str | None = None
    input_aws_profile: str | None = None
    output_aws_profile: str | None = None
    s3_endpoint_url: str | None = None
    staging_folder: str | None = None     # local parent for temporary S3 files


    @classmethod
    def from_json(cls, path: str) -> "CogSettings":
        with open(path) as f:
            data = json.load(f)
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def to_json(self, path: str):
        with open(path, "w") as f:
            json.dump(asdict(self), f, indent=2)
        log.info(f"Settings saved to {path}")


# ── Helpers ─────────────────────────────────────────────────────────

def run(cmd: list[str], dry_run: bool = False) -> subprocess.CompletedProcess:
    """Run a command, log it, return result."""
    cmd_str = " ".join(cmd)
    if dry_run:
        log.info(f"[DRY RUN] {cmd_str}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    log.info(f"Running: {cmd_str}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"FAILED (rc={result.returncode}): {result.stderr.strip()}")
        sys.exit(1)
    return result


def _single_output_location(input_location: str, output_location: str) -> str:
    """Allow a single-file output to be either a filename or a directory."""
    if is_s3_path(input_location):
        _bucket, input_key = parse_s3_uri(input_location)
        input_name = posixpath.basename(input_key)
    else:
        input_name = os.path.basename(input_location)

    if is_s3_path(output_location):
        _bucket, output_key = parse_s3_uri(output_location)
        if not output_key or output_location.endswith("/"):
            return join_location(output_location, input_name)
    elif os.path.isdir(output_location) or output_location.endswith((os.sep, "/", "\\")):
        return os.path.join(output_location, input_name)
    return output_location


def _safe_local_join(root: str, relative_path: str) -> str:
    """Join an S3-derived relative path without allowing traversal."""
    root_absolute = os.path.abspath(root)
    parts = [part for part in relative_path.replace("\\", "/").split("/") if part]
    candidate = os.path.abspath(os.path.join(root_absolute, *parts))
    if os.path.commonpath([root_absolute, candidate]) != root_absolute:
        raise ValueError(f"Unsafe relative object path: {relative_path!r}")
    return candidate


def resolve_jobs(settings: CogSettings, input_s3_client=None) -> list[tuple[str, str]]:
    """Resolve local/S3 single-file or recursive batch conversion jobs."""
    if settings.input_file:
        if not is_s3_path(settings.input_file) and not os.path.isfile(settings.input_file):
            raise FileNotFoundError(f"Input file not found: {settings.input_file}")
        output_location = _single_output_location(settings.input_file, settings.output)
        if not is_s3_path(output_location):
            output_dir = os.path.dirname(output_location)
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)
        log.info(f"Using input raster: {settings.input_file}")
        return [(settings.input_file, output_location)]

    if not settings.input_dir:
        raise ValueError("No input: set --input or --input-dir")

    jobs: list[tuple[str, str]] = []
    if is_s3_path(settings.input_dir):
        if input_s3_client is None:
            raise ValueError("An S3 client is required for an S3 input prefix")
        for bucket, prefix, key in list_s3_objects(input_s3_client, settings.input_dir):
            if key.endswith("/") or not key.lower().endswith((".tif", ".tiff")):
                continue
            relative_path = key[len(prefix):].lstrip("/") if prefix else key
            input_location = f"s3://{bucket}/{key}"
            output_location = (
                join_location(settings.output_dir, relative_path)
                if is_s3_path(settings.output_dir)
                else _safe_local_join(settings.output_dir, relative_path)
            )
            jobs.append((input_location, output_location))
    else:
        if not os.path.isdir(settings.input_dir):
            raise FileNotFoundError(f"Input directory not found: {settings.input_dir}")
        for root, dirs, files in os.walk(settings.input_dir):
            dirs.sort()
            for name in sorted(files):
                if not name.lower().endswith((".tif", ".tiff")):
                    continue
                input_location = os.path.join(root, name)
                relative_path = os.path.relpath(input_location, settings.input_dir)
                output_location = join_location(settings.output_dir, relative_path)
                jobs.append((input_location, output_location))

    if not jobs:
        raise FileNotFoundError(f"No TIFF files found under: {settings.input_dir}")

    if not is_s3_path(settings.output_dir):
        os.makedirs(settings.output_dir, exist_ok=True)
        for _input_location, output_location in jobs:
            output_parent = os.path.dirname(output_location)
            if output_parent:
                os.makedirs(output_parent, exist_ok=True)

    jobs.sort(key=lambda job: job[0].lower())
    if settings.max_files is not None:
        jobs = jobs[:settings.max_files]
    log.info(f"Found {len(jobs)} input rasters under {settings.input_dir}")
    log.info(f"Output root: {settings.output_dir}")
    return jobs


def build_vrt(input_path: str, output_path: str, settings: CogSettings) -> str:
    """Build a single-source VRT that can override palette metadata safely."""
    vrt_dir = settings.work_dir or os.path.dirname(output_path)
    if vrt_dir:
        os.makedirs(vrt_dir, exist_ok=True)

    vrt_path = os.path.join(
        vrt_dir,
        f"{os.path.splitext(os.path.basename(output_path))[0]}.vrt",
    )
    run([find_gdal_utility("gdalbuildvrt"), "-overwrite", vrt_path, input_path], settings.dry_run)

    if settings.strip_palette:
        strip_palette_from_vrt(vrt_path, settings.dry_run)

    return vrt_path


def strip_palette_from_vrt(vrt_path: str, dry_run: bool = False):
    """Remove palette metadata from a VRT without touching source pixel values."""
    if dry_run:
        log.info(f"[DRY RUN] Strip palette from {vrt_path}")
        return

    with open(vrt_path, "r", encoding="utf-8") as file_handle:
        content = file_handle.read()

    content = content.replace(
        "<ColorInterp>Palette</ColorInterp>",
        "<ColorInterp>Gray</ColorInterp>",
    )
    content = re.sub(r"<ColorTable>.*?</ColorTable>", "", content, flags=re.DOTALL)

    with open(vrt_path, "w", encoding="utf-8") as file_handle:
        file_handle.write(content)

    log.info(f"Stripped palette/colortable from VRT: {vrt_path}")


# ── Pipeline ────────────────────────────────────────────────────────

def build_cog(input_path: str, output_path: str, settings: CogSettings) -> str:
    """Convert a source raster directly to COG."""
    cmd = [
        find_gdal_utility("gdal_translate"),
        "-of", "COG",
        "-co", f"COMPRESS={settings.compress}",
        "-co", f"PREDICTOR={settings.predictor}",
        "-co", f"BLOCKSIZE={settings.blocksize}",
        "-co", f"OVERVIEW_RESAMPLING={settings.overview_resampling}",
        "-co", f"OVERVIEWS={settings.overviews}",
        "-co", f"NUM_THREADS={settings.num_threads}",
    ]

    if settings.bigtiff is not None:
        cmd.extend(["-co", f"BIGTIFF={settings.bigtiff}"])
    if settings.output_type:
        cmd.extend(["-ot", settings.output_type])
    if settings.nodata is not None:
        cmd.extend(["-a_nodata", str(settings.nodata)])

    cmd.extend([input_path, output_path])
    run(cmd, settings.dry_run)
    return output_path


def validate_cog(output: str, dry_run: bool = False):
    """Step 3: Validate with gdalinfo and check COG compliance."""
    result = run([find_gdal_utility("gdalinfo"), output], dry_run)
    if dry_run:
        return

    for line in result.stdout.splitlines():
        if any(k in line for k in ["Size", "LAYOUT", "Band 1", "Overviews:"]):
            log.info(f"  {line.strip()}")
    size_mb = os.path.getsize(output) / (1024 * 1024)
    log.info(f"Output size: {size_mb:,.1f} MB")

    try:
        compliant, errors, warnings = cog_analyzer.validate(output)
    except (RuntimeError, ValueError) as exc:
        log.warning(f"COG compliance check skipped: {exc}")
        return

    if compliant:
        log.info("COG compliance: valid COG")
    else:
        log.error(f"COG compliance: NOT compliant ({len(errors)} error(s))")
        for error in errors:
            log.error(f"  {error}")
    for warning in warnings:
        log.warning(f"  {warning}")


def collect_tiff_info(file_path: str) -> dict:
    """Collect report fields using the Rust cog_analyzer tool."""
    analysis = cog_analyzer.analyze(file_path)

    ifds = analysis.get("ifds") or []
    main_ifd = next(
        (ifd for ifd in ifds if ifd.get("role") == "main"),
        ifds[0] if ifds else {},
    )

    first_data_offset = analysis.get("first_image_data_offset")
    metadata_end_bytes = max(
        (
            entry["end"]
            for entry in analysis.get("byte_map", [])
            if entry.get("kind") in {"ifd_directory", "tag_value"}
        ),
        default=None,
    )

    return {
        "file": file_path,
        "size_mb": round(analysis.get("size", 0) / (1024 * 1024), 2),
        "width": main_ifd.get("width"),
        "height": main_ifd.get("height"),
        "compression": main_ifd.get("compression_name"),
        "block_x": main_ifd.get("block_width"),
        "block_y": main_ifd.get("block_height"),
        "overview_count": sum(
            1 for ifd in ifds if str(ifd.get("role", "")).startswith("overview")
        ),
        "tiff_format": (
            "BigTIFF" if "Big" in str(analysis.get("format", "")) else "Classic"
        ),
        "byte_order": (
            "LE" if str(analysis.get("byte_order", "")).startswith("little") else "BE"
        ),
        "header_bytes": (
            first_data_offset if first_data_offset is not None else metadata_end_bytes
        ),
        "metadata_end_bytes": (
            metadata_end_bytes if metadata_end_bytes is not None else first_data_offset
        ),
        "first_data_offset": first_data_offset,
    }


REPORT_COLUMNS = [
    "timestamp",
    "input_file",
    "output_file",
    "orig_size_mb",
    "new_size_mb",
    "orig_width",
    "orig_height",
    "new_width",
    "new_height",
    "orig_compression",
    "new_compression",
    "orig_block_x",
    "orig_block_y",
    "new_block_x",
    "new_block_y",
    "orig_overview_count",
    "new_overview_count",
    "orig_tiff_format",
    "new_tiff_format",
    "orig_byte_order",
    "new_byte_order",
    "orig_header_bytes",
    "new_header_bytes",
    "orig_metadata_end_bytes",
    "new_metadata_end_bytes",
    "orig_first_data_offset",
    "new_first_data_offset",
]


def normalize_report_location(report_path: str) -> str:
    """Resolve a local/S3 report directory or explicit .xlsx filename."""
    if is_s3_path(report_path):
        bucket, key = parse_s3_uri(report_path)
        if not key or report_path.endswith("/") or not posixpath.splitext(key)[1]:
            key = posixpath.join(key.rstrip("/"), "report.xlsx")
        if posixpath.splitext(key)[1].lower() != ".xlsx":
            raise ValueError(f"Report file must use the .xlsx extension: {report_path}")
        return f"s3://{bucket}/{key}"
    return report_path


def normalize_log_location(log_path: str) -> str:
    """Resolve a local/S3 log directory or explicit filename."""
    if is_s3_path(log_path):
        bucket, key = parse_s3_uri(log_path)
        if not key or log_path.endswith("/") or not posixpath.splitext(key)[1]:
            key = posixpath.join(key.rstrip("/"), "convert_to_cog.log")
        return f"s3://{bucket}/{key}"

    target = Path(log_path).expanduser()
    if target.is_dir() or not target.suffix:
        target /= "convert_to_cog.log"
    return os.fspath(target)


def append_report_row(
    report_path: str,
    before: dict,
    after: dict
):
    """Append one row to the conversion report workbook."""
    report_target = Path(report_path).expanduser()
    if report_target.is_dir() or not report_target.suffix:
        report_target /= "report.xlsx"

    if report_target.suffix.lower() != ".xlsx":
        raise ValueError(f"Report file must use the .xlsx extension: {report_path}")
    report_path = os.fspath(report_target)

    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.table import Table, TableStyleInfo
    except ImportError as exc:
        raise RuntimeError(
            "Excel reporting requires openpyxl. Install it with "
            "'python -m pip install openpyxl'."
        ) from exc

    report_dir = os.path.dirname(report_path)
    if report_dir:
        os.makedirs(report_dir, exist_ok=True)

    report_exists = os.path.exists(report_path) and os.path.getsize(report_path) > 0
    if report_exists:
        workbook = load_workbook(report_path)
        worksheet = workbook["COG Report"]
        existing_columns = [cell.value for cell in worksheet[1]]
        if existing_columns != REPORT_COLUMNS:
            raise ValueError(
                f"Existing workbook has an incompatible report schema: {report_path}. "
                "Use a new report file."
            )
    else:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "COG Report"
        worksheet.append(REPORT_COLUMNS)
        worksheet.freeze_panes = "A2"
        worksheet.sheet_view.showGridLines = False
        worksheet.row_dimensions[1].height = 32

        header_fill = PatternFill("solid", fgColor="1F4E78")
        for cell in worksheet[1]:
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        for column_index, column_name in enumerate(REPORT_COLUMNS, start=1):
            if column_name in {"input_file", "output_file"}:
                width = 55
            elif column_name == "timestamp":
                width = 20
            else:
                width = min(max(len(column_name) + 2, 14), 24)
            worksheet.column_dimensions[get_column_letter(column_index)].width = width

    worksheet.append([
        datetime.now(),
        before["file"],
        after["file"],
        before["size_mb"],
        after["size_mb"],
        before["width"],
        before["height"],
        after["width"],
        after["height"],
        before["compression"],
        after["compression"],
        before["block_x"],
        before["block_y"],
        after["block_x"],
        after["block_y"],
        before["overview_count"],
        after["overview_count"],
        before["tiff_format"],
        after["tiff_format"],
        before["byte_order"],
        after["byte_order"],
        before["header_bytes"],
        after["header_bytes"],
        before["metadata_end_bytes"],
        after["metadata_end_bytes"],
        before["first_data_offset"],
        after["first_data_offset"],
    ])

    worksheet.cell(worksheet.max_row, 1).number_format = "yyyy-mm-dd hh:mm:ss"
    for column_index in (4, 5):
        worksheet.cell(worksheet.max_row, column_index).number_format = "#,##0.00"
    for column_index in (*range(6, 10), *range(12, 18), *range(22, 28)):
        worksheet.cell(worksheet.max_row, column_index).number_format = "#,##0"

    table_ref = f"A1:{get_column_letter(len(REPORT_COLUMNS))}{worksheet.max_row}"
    if "CogReportTable" in worksheet.tables:
        worksheet.tables["CogReportTable"].ref = table_ref
    else:
        table = Table(displayName="CogReportTable", ref=table_ref)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        worksheet.add_table(table)

    workbook.save(report_path)
    workbook.close()


def _pipeline_impl(
    settings: CogSettings,
    *,
    s3_client=None,
    input_s3_client=None,
    output_s3_client=None,
):
    """Run the pipeline with independently local or S3-backed locations."""
    if settings.max_files is not None and (
        isinstance(settings.max_files, bool)
        or not isinstance(settings.max_files, int)
        or settings.max_files < 1
    ):
        raise ValueError("max_files must be a positive integer")

    required_utilities = ["gdal_translate"]
    if settings.validate:
        required_utilities.append("gdalinfo")
    if settings.strip_palette:
        required_utilities.append("gdalbuildvrt")
    try:
        for utility in required_utilities:
            resolved = find_gdal_utility(utility)
            log.info(f"Using {utility}: {resolved}")
    except FileNotFoundError as exc:
        log.error(exc)
        raise SystemExit(1) from exc

    try:
        log.info(f"Using cog_analyzer: {cog_analyzer.find_cog_analyzer()}")
    except RuntimeError as exc:
        if settings.report_file:
            log.error(exc)
            raise SystemExit(1) from exc
        log.warning(f"{exc} COG compliance checks will be skipped.")

    if settings.work_dir and is_s3_path(settings.work_dir):
        raise ValueError("--work-dir must be a local directory")
    if settings.staging_folder and is_s3_path(settings.staging_folder):
        raise ValueError("--staging-folder must be a local directory")

    input_location = settings.input_file or settings.input_dir
    output_location = settings.output or settings.output_dir
    report_location = (
        normalize_report_location(settings.report_file)
        if settings.report_file
        else ""
    )

    input_uses_s3 = is_s3_path(input_location)
    output_uses_s3 = is_s3_path(output_location)
    report_uses_s3 = bool(report_location) and is_s3_path(report_location)

    if input_uses_s3:
        input_s3_client = input_s3_client or s3_client or get_s3_client(
            settings.input_aws_profile or settings.aws_profile,
            settings.s3_endpoint_url,
        )
    if output_uses_s3 or report_uses_s3:
        output_s3_client = output_s3_client or s3_client or get_s3_client(
            settings.output_aws_profile or settings.aws_profile,
            settings.s3_endpoint_url,
        )

    if settings.staging_folder:
        os.makedirs(settings.staging_folder, exist_ok=True)

    t0 = time.time()
    log.info("=" * 60)
    log.info("COG Builder Pipeline")
    log.info("=" * 60)

    with tempfile.TemporaryDirectory(
        prefix="convert_to_cog_",
        dir=settings.staging_folder,
    ) as staging_root:
        jobs = resolve_jobs(settings, input_s3_client)
        total_jobs = len(jobs)

        local_report_path = report_location
        if report_uses_s3:
            local_report_path = os.path.join(staging_root, "report.xlsx")
            if not settings.dry_run and download_s3_file_if_exists(
                output_s3_client,
                report_location,
                local_report_path,
            ):
                log.info(f"Downloaded existing report: {report_location}")

        for index, (input_path, output_path) in enumerate(jobs, start=1):
            local_input_path = input_path
            if is_s3_path(input_path):
                _bucket, input_key = parse_s3_uri(input_path)
                local_input_path = os.path.join(
                    staging_root,
                    "input",
                    f"{index:06d}_{posixpath.basename(input_key)}",
                )
                if not settings.dry_run:
                    log.info(f"[{index}/{total_jobs}] Downloading {input_path}")
                    download_s3_file(input_s3_client, input_path, local_input_path)

            local_output_path = output_path
            if is_s3_path(output_path):
                _bucket, output_key = parse_s3_uri(output_path)
                local_output_path = os.path.join(
                    staging_root,
                    "output",
                    f"{index:06d}_{posixpath.basename(output_key)}",
                )
                os.makedirs(os.path.dirname(local_output_path), exist_ok=True)

            source_path = local_input_path
            vrt_path = ""
            before_info = None

            if report_location and not settings.dry_run:
                before_info = collect_tiff_info(local_input_path)
                before_info["file"] = input_path

            try:
                if settings.strip_palette:
                    log.info(f"[{index}/{total_jobs}] Building VRT wrapper...")
                    vrt_path = build_vrt(local_input_path, local_output_path, settings)
                    source_path = vrt_path

                log.info(f"[{index}/{total_jobs}] Converting to COG -> {output_path}")
                build_cog(source_path, local_output_path, settings)

                if settings.validate:
                    log.info(f"[{index}/{total_jobs}] Validating...")
                    validate_cog(local_output_path, settings.dry_run)

                if is_s3_path(output_path) and not settings.dry_run:
                    upload_s3_file(output_s3_client, local_output_path, output_path)
                    log.info(f"Uploaded COG: {output_path}")

                if report_location and not settings.dry_run:
                    after_info = collect_tiff_info(local_output_path)
                    after_info["file"] = output_path
                    append_report_row(local_report_path, before_info, after_info)
                    if report_uses_s3:
                        upload_s3_file(
                            output_s3_client,
                            local_report_path,
                            report_location,
                        )
                        log.info(f"Uploaded report: {report_location}")
            finally:
                if vrt_path and not settings.keep_vrt and not settings.dry_run:
                    try:
                        os.remove(vrt_path)
                        log.info(f"Removed temporary VRT: {vrt_path}")
                    except FileNotFoundError:
                        pass

    elapsed = time.time() - t0
    log.info(f"Done in {elapsed:.0f}s ✓ ({total_jobs} file(s))")


def pipeline(
    settings: CogSettings,
    *,
    s3_client=None,
    input_s3_client=None,
    output_s3_client=None,
):
    """Run the conversion and optionally persist operational logs."""
    if not settings.log_file:
        return _pipeline_impl(
            settings,
            s3_client=s3_client,
            input_s3_client=input_s3_client,
            output_s3_client=output_s3_client,
        )

    log_location = normalize_log_location(settings.log_file)
    log_uses_s3 = is_s3_path(log_location)
    if settings.staging_folder and is_s3_path(settings.staging_folder):
        raise ValueError("--staging-folder must be a local directory")
    if settings.staging_folder:
        os.makedirs(settings.staging_folder, exist_ok=True)

    log_s3_client = output_s3_client
    if log_uses_s3:
        log_s3_client = log_s3_client or s3_client or get_s3_client(
            settings.output_aws_profile or settings.aws_profile,
            settings.s3_endpoint_url,
        )

    with tempfile.TemporaryDirectory(
        prefix="convert_to_cog_log_",
        dir=settings.staging_folder,
    ) as log_staging:
        local_log_path = log_location
        if log_uses_s3:
            local_log_path = os.path.join(log_staging, "convert_to_cog.log")
            download_s3_file_if_exists(log_s3_client, log_location, local_log_path)
        else:
            log_parent = os.path.dirname(local_log_path)
            if log_parent:
                os.makedirs(log_parent, exist_ok=True)

        file_handler = logging.FileHandler(local_log_path, mode="a", encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter(
                "[%(asctime)s] %(levelname)s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        log.addHandler(file_handler)
        try:
            return _pipeline_impl(
                settings,
                s3_client=s3_client,
                input_s3_client=input_s3_client,
                output_s3_client=output_s3_client or log_s3_client,
            )
        except BaseException:
            log.exception("COG pipeline failed")
            raise
        finally:
            file_handler.flush()
            log.removeHandler(file_handler)
            file_handler.close()
            if log_uses_s3:
                upload_s3_file(log_s3_client, local_log_path, log_location)


# ── CLI ─────────────────────────────────────────────────────────────

def parse_args() -> CogSettings:
    p = argparse.ArgumentParser(
        description="Generic raster-to-COG pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Input/Output
    p.add_argument("--input", help="Local path or s3:// URI for one raster")
    p.add_argument("--input-dir", help="Local directory or s3:// input prefix")
    p.add_argument("--output", "-o", help="Local path or s3:// URI for one COG")
    p.add_argument("--output-dir", help="Local directory or s3:// output prefix")
    p.add_argument("--work-dir", help="Working directory for temporary VRT files")
    p.add_argument(
        "--report-file",
        help="Local/S3 .xlsx path, or a directory/prefix for report.xlsx",
    )
    p.add_argument(
        "--log-file",
        help="Local/S3 operational log path, or directory/prefix",
    )
    p.add_argument(
        "--staging-folder",
        help="Optional local parent directory for temporary S3 files",
    )

    # S3
    p.add_argument("--aws-profile", help="AWS profile used for all S3 access")
    p.add_argument("--input-aws-profile", help="AWS profile used to read S3 inputs")
    p.add_argument(
        "--output-aws-profile",
        help="AWS profile used to write S3 COGs and reports",
    )
    p.add_argument("--s3-endpoint-url", help="Optional S3-compatible endpoint URL")

    # Config
    p.add_argument("--config", "-c", help="Load settings from JSON file")
    p.add_argument("--save-config", help="Save current settings to JSON and exit")

    # VRT options
    p.add_argument("--no-strip-palette", action="store_true", help="Skip VRT palette stripping")
    p.add_argument("--keep-vrt", action="store_true", help="Keep generated VRT files")

    # COG options
    p.add_argument("--compress", default="LZW", choices=["LZW", "DEFLATE", "ZSTD", "NONE"])
    p.add_argument("--predictor", type=int, default=2)
    p.add_argument("--blocksize", type=int, default=1024)
    p.add_argument("--overview-resampling", default="MODE")
    p.add_argument("--overviews", default="AUTO")
    p.add_argument("--bigtiff", default=None, choices=["YES", "NO", "IF_NEEDED"])
    p.add_argument("--output-type", default="", help="GDAL output type (Byte, UInt16, ...)")
    p.add_argument("--nodata", default=None, help="Nodata value")

    # Behaviour
    p.add_argument("--no-validate", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--max-files", type=int, help="Maximum batch files to process")

    args = p.parse_args()

    # Start from config file or defaults
    if args.config:
        settings = CogSettings.from_json(args.config)
    else:
        settings = CogSettings()

    # CLI overrides
    if args.input:
        settings.input_file = args.input
    if args.input_dir:
        settings.input_dir = args.input_dir
    if args.output:
        settings.output = args.output
    if args.output_dir:
        settings.output_dir = args.output_dir
    if args.work_dir:
        settings.work_dir = args.work_dir
    if args.report_file:
        settings.report_file = args.report_file
    if args.log_file:
        settings.log_file = args.log_file
    if args.staging_folder:
        settings.staging_folder = args.staging_folder
    if args.aws_profile:
        settings.aws_profile = args.aws_profile
    if args.input_aws_profile:
        settings.input_aws_profile = args.input_aws_profile
    if args.output_aws_profile:
        settings.output_aws_profile = args.output_aws_profile
    if args.s3_endpoint_url:
        settings.s3_endpoint_url = args.s3_endpoint_url

    settings.strip_palette = not args.no_strip_palette
    settings.keep_vrt = args.keep_vrt

    settings.compress = args.compress
    settings.predictor = args.predictor
    settings.blocksize = args.blocksize
    settings.overview_resampling = args.overview_resampling
    settings.overviews = args.overviews
    settings.bigtiff = args.bigtiff
    settings.output_type = args.output_type
    settings.nodata = args.nodata

    settings.validate = not args.no_validate
    settings.dry_run = args.dry_run
    if args.max_files is not None:
        if args.max_files < 1:
            p.error("--max-files must be a positive integer")
        settings.max_files = args.max_files

    # Save config mode
    if args.save_config:
        settings.to_json(args.save_config)
        sys.exit(0)

    # Validate required
    using_single_input = bool(settings.input_file)
    using_batch_input = bool(settings.input_dir)
    if using_single_input == using_batch_input:
        p.error("set exactly one of --input or --input-dir")

    if using_single_input and not settings.output:
        p.error("--output is required when using --input")
    if using_batch_input and not settings.output_dir:
        p.error("--output-dir is required when using --input-dir")

    return settings


if __name__ == "__main__":
    settings = parse_args()
    pipeline(settings)
