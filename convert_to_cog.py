"""
Convert one raster, or every raster in an input directory, into Cloud
Optimized GeoTIFFs (COGs) using gdal_translate, with optional validation of
the generated output.

Example:
    -- Single file --
    python convert_to_cog.py --input data/sample.tif --output output/result.tif
    
    -- All files in directory --
    python convert_to_cog.py --input-dir data --output-dir output
"""

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, asdict
import csv
from datetime import datetime
from functools import lru_cache
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("convert_to_cog")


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

    # Report
    report_file: str = ""               # create a report from config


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


def resolve_jobs(settings: CogSettings) -> list[tuple[str, str]]:
    """Resolve single-file or batch conversion jobs."""
    if settings.input_file:
        if not os.path.isfile(settings.input_file):
            log.error(f"Input file not found: {settings.input_file}")
            sys.exit(1)
        output_dir = os.path.dirname(settings.output)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        log.info(f"Using input raster: {settings.input_file}")
        return [(settings.input_file, settings.output)]

    if not settings.input_dir:
        log.error("No input: set --input or --input-dir")
        sys.exit(1)
    if not os.path.isdir(settings.input_dir):
        log.error(f"Input directory not found: {settings.input_dir}")
        sys.exit(1)

    input_files = sorted(
        os.path.join(settings.input_dir, name)
        for name in os.listdir(settings.input_dir)
        if os.path.isfile(os.path.join(settings.input_dir, name))
        and name.lower().endswith((".tif", ".tiff"))
    )
    if not input_files:
        log.error(f"No TIFF files found in input directory: {settings.input_dir}")
        sys.exit(1)

    ## Automatically derive output directory if not specified
    #if not settings.output_dir:
    #    settings.output_dir = settings.input_dir.replace(
    #        r"M:\raw_data",
    #        r"M:\delivery_data"
    #    )

    os.makedirs(settings.output_dir, exist_ok=True)

    log.info(f"Found {len(input_files)} input rasters in {settings.input_dir}")
    log.info(f"Output root: {settings.output_dir}")

    jobs = []

    for input_path in input_files:

        rel_path = os.path.relpath(
            input_path,
            settings.input_dir
        )

        output_path = os.path.join(
            settings.output_dir,
            rel_path
        )

        os.makedirs(
            os.path.dirname(output_path),
            exist_ok=True
        )

        jobs.append((input_path, output_path))

    return jobs

    #os.makedirs(settings.output_dir, exist_ok=True)
    #log.info(f"Found {len(input_files)} input rasters in {settings.input_dir}")
    #return [
    #    (input_path, os.path.join(settings.output_dir, os.path.basename(input_path)))
    #    for input_path in input_files
    #]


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
    """Step 3: Quick validation via gdalinfo."""
    result = run([find_gdal_utility("gdalinfo"), output], dry_run)
    if not dry_run:
        for line in result.stdout.splitlines():
            if any(k in line for k in ["Size", "LAYOUT", "Band 1", "Overviews:"]):
                log.info(f"  {line.strip()}")
        size_mb = os.path.getsize(output) / (1024 * 1024)
        log.info(f"Output size: {size_mb:,.1f} MB")

def collect_gdal_info(file_path: str) -> dict:
    """
    Collect basic GDAL information for reporting.
    """

    result = {
        "file": file_path,
        "size_mb": None,
        "width": None,
        "height": None,
        "bands": None,
        "compression": None,
        "layout": None,
        "photometric": None,
        "block_x": None,
        "block_y": None,
        "overview_count": None,
    }

    try:
        info = run([find_gdal_utility("gdalinfo"), file_path], False)

        if os.path.exists(file_path):
            result["size_mb"] = round(
                os.path.getsize(file_path) / (1024 * 1024),
                2
            )

        for line in info.stdout.splitlines():

            if line.startswith("Size is"):
                parts = line.replace("Size is", "").split(",")
                result["width"] = parts[0].strip()
                result["height"] = parts[1].strip()

            elif "LAYOUT=" in line:
                result["layout"] = line.split("=")[1].strip()

            elif "COMPRESSION=" in line:
                result["compression"] = line.split("=")[1].strip()

            elif "Band 1 Block=" in line:
                block = line.split("Block=")[1].split()[0]
                bx, by = block.split("x")
                result["block_x"] = bx
                result["block_y"] = by

                if "ColorInterp=" in line:
                    result["photometric"] = (line.split("ColorInterp=")[1].split(",")[0].strip())

            elif "Overviews:" in line:
                ovrs = line.split("Overviews:")[1]
                result["overview_count"] = len(
                    [o for o in ovrs.split(",") if o.strip()]
                )

    except Exception as exc:
        log.warning(f"Could not collect info from {file_path}: {exc}")

        print(f"{os.path.basename(file_path)} -> "f"ColorInterp={result['photometric']}")
    return result

def append_report_row(
    report_path: str,
    before: dict,
    after: dict
):
    """
    Append one row to conversion report CSV.
    """

    file_exists = os.path.exists(report_path)

    with open(
        report_path,
        "a",
        newline="",
        encoding="utf-8"
    ) as f:

        writer = csv.writer(f)

        if not file_exists:
            writer.writerow([
                "timestamp",
                "input_file",
                "output_file",
                "orig_size_mb",
                "new_size_mb",
                "orig_width",
                "orig_height",
                "new_width",
                "new_height",
                "orig_layout",
                "new_layout",
                "orig_compression",
                "new_compression",
                "orig_photometric",
                "new_photometric",
                "overview_count"
            ])

        writer.writerow([
            datetime.now().isoformat(timespec="seconds"),
            before["file"],
            after["file"],
            before["size_mb"],
            after["size_mb"],
            before["width"],
            before["height"],
            after["width"],
            after["height"],
            before["layout"],
            after["layout"],
            before["compression"],
            after["compression"],
            before["photometric"],
            after["photometric"],
            after["overview_count"]
        ])

def pipeline(settings: CogSettings):
    """Run the full pipeline."""
    required_utilities = ["gdal_translate", "gdalinfo"]
    if settings.strip_palette:
        required_utilities.append("gdalbuildvrt")
    try:
        for utility in required_utilities:
            resolved = find_gdal_utility(utility)
            log.info(f"Using {utility}: {resolved}")
    except FileNotFoundError as exc:
        log.error(exc)
        raise SystemExit(1) from exc

    t0 = time.time()
    log.info("=" * 60)
    log.info("COG Builder Pipeline")
    log.info("=" * 60)

    jobs = resolve_jobs(settings)
    total_jobs = len(jobs)

    for index, (input_path, output_path) in enumerate(jobs, start=1):
        source_path = input_path
        vrt_path = ""

        if settings.strip_palette:
            log.info(f"[{index}/{total_jobs}] Building VRT wrapper...")
            vrt_path = build_vrt(input_path, output_path, settings)
            source_path = vrt_path

        log.info(f"[{index}/{total_jobs}] Converting to COG → {output_path}")
        build_cog(source_path, output_path, settings)

        if settings.report_file:

            before_info = collect_gdal_info(input_path)

            after_info = collect_gdal_info(output_path)

            append_report_row(
                settings.report_file,
                before_info,
                after_info
            )

        if settings.validate:
            log.info(f"[{index}/{total_jobs}] Validating...")
            validate_cog(output_path, settings.dry_run)

        if vrt_path and not settings.keep_vrt and not settings.dry_run:
            os.remove(vrt_path)
            log.info(f"Removed temporary VRT: {vrt_path}")

    elapsed = time.time() - t0
    log.info(f"Done in {elapsed:.0f}s ✓ ({total_jobs} file(s))")


# ── CLI ─────────────────────────────────────────────────────────────

def parse_args() -> CogSettings:
    p = argparse.ArgumentParser(
        description="Generic raster → COG pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Input/Output
    p.add_argument("--input", help="Input raster path")
    p.add_argument("--input-dir", help="Directory containing input rasters")
    p.add_argument("--output", "-o", help="Output COG path")
    p.add_argument("--output-dir", help="Output directory for batch conversion")
    p.add_argument("--work-dir", help="Working directory for temporary VRT files")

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
