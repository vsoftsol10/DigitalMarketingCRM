"""Bounded, reusable video metadata extraction for uploaded media objects."""

import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path

from django.conf import settings

from .exceptions import MediaStorageConfigurationError, MediaStorageError
from .http_range import R2RangeProbeProxy

logger = logging.getLogger(__name__)


class VideoMetadataError(ValueError):
    """The uploaded video is invalid, unsupported, or lacks required metadata."""


class VideoMetadataToolUnavailable(RuntimeError):
    """The configured ffprobe executable is unavailable."""


class VideoMetadataProcessingCancelled(RuntimeError):
    """The asynchronous worker no longer owns the processing lease."""


def extract_video_metadata(
    storage,
    object_key,
    *,
    expected_size,
    max_size,
    content_type,
    probe_binary=None,
    timeout_seconds=None,
    correlation_id="",
    heartbeat=None,
    expected_etag=None,
):
    """Extract trusted video metadata with bounded R2 range reads.

    FFprobe receives only an ephemeral loopback HTTP URL. The loopback proxy
    translates its byte ranges to bounded requests against a private,
    short-lived R2 presigned GET URL. MP4 layouts that cannot be inspected
    within the range budget fall back to the existing bounded disk stream.
    No client-supplied media metadata is accepted.
    """
    if not isinstance(expected_size, int) or expected_size < 1:
        raise VideoMetadataError("The uploaded video size is invalid.")
    if not isinstance(max_size, int) or max_size < 1 or expected_size > max_size:
        raise VideoMetadataError("The uploaded video exceeds the inspection limit.")
    if content_type not in {"video/mp4", "video/quicktime"}:
        raise VideoMetadataError("The uploaded video format is not supported.")

    executable_name = probe_binary or getattr(settings, "R2_VIDEO_PROBE_BINARY", "ffprobe")
    executable = shutil.which(executable_name)
    if not executable:
        raise VideoMetadataToolUnavailable("ffprobe is unavailable.")

    timeout = timeout_seconds or getattr(
        settings, "R2_VIDEO_PROBE_TIMEOUT_SECONDS", 30
    )
    suffix = ".mov" if content_type == "video/quicktime" else ".mp4"

    create_download_url = getattr(storage, "create_download_url", None)
    if not callable(create_download_url):
        metadata, downloaded_bytes, stream_ms, write_ms, probe_ms = _inspect_full_object(
            storage,
            object_key,
            expected_size=expected_size,
            max_size=max_size,
            content_type=content_type,
            executable=executable,
            suffix=suffix,
            timeout=timeout,
            correlation_id=correlation_id,
            heartbeat=heartbeat,
        )
        logger.info(
            "r2_video_inspection event=inspection_complete strategy=full_download "
            "upload_id=%s outcome=success bytes=%d range_requests=0",
            correlation_id,
            downloaded_bytes,
        )
        return metadata

    url_started = time.perf_counter()
    try:
        signed_url = create_download_url(
            object_key,
            expires_in=max(60, min(600, int(timeout) * 2)),
        )
    except (MediaStorageConfigurationError, MediaStorageError):
        raise
    except Exception as exc:
        raise MediaStorageError("R2 download URL generation failed.") from exc
    logger.info(
        "r2_video_inspection_stage stage=presigned_url_generation "
        "strategy=range upload_id=%s duration_ms=%d",
        correlation_id,
        int((time.perf_counter() - url_started) * 1000),
    )

    range_started = time.perf_counter()
    proxy = R2RangeProbeProxy(
        signed_url=signed_url,
        object_size=expected_size,
        content_type=content_type,
        expected_etag=expected_etag,
    )
    try:
        with proxy:
            command = _ffprobe_command(
                executable,
                proxy.url,
                remote=True,
                timeout=timeout,
            )
            probe_started = time.perf_counter()
            try:
                result = subprocess.run(
                    command,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                    env=_ffprobe_environment(),
                )
            except subprocess.TimeoutExpired as exc:
                logger.info(
                    "r2_video_inspection_stage stage=ffprobe strategy=range "
                    "upload_id=%s duration_ms=%d outcome=timeout",
                    correlation_id,
                    int((time.perf_counter() - probe_started) * 1000),
                )
                raise VideoMetadataError(
                    "Video metadata extraction exceeded its time limit."
                ) from exc
            except OSError as exc:
                raise VideoMetadataToolUnavailable(
                    "The ffprobe executable could not be started."
                ) from exc

            probe_ms = int((time.perf_counter() - probe_started) * 1000)
            logger.info(
                "r2_video_inspection_stage stage=ffprobe strategy=range "
                "upload_id=%s duration_ms=%d outcome=%s",
                correlation_id,
                probe_ms,
                "success" if result.returncode == 0 else "no_metadata",
            )
    finally:
        range_stats = proxy.stats
        range_failure = proxy.failure_code
        logger.info(
            "r2_video_inspection_stage stage=http_range_requests strategy=range "
            "upload_id=%s duration_ms=%d range_requests=%d bytes=%d "
            "outcome=%s",
            correlation_id,
            int((time.perf_counter() - range_started) * 1000),
            range_stats["range_requests"],
            range_stats["bytes_retrieved"],
            "failed" if range_failure else "complete",
        )

    if range_failure == "object_not_found":
        raise MediaStorageError("R2 object was not found.")
    if range_failure == "source_identity_changed":
        raise VideoMetadataError("The uploaded video changed during verification.")
    if range_failure == "range_transport_error":
        raise MediaStorageError("R2 range retrieval failed temporarily.")

    fallback_reason = range_failure
    probe_result = None
    if not fallback_reason and result.returncode == 0:
        try:
            probe_result = json.loads(result.stdout)
            metadata = _parse_probe_result(probe_result)
        except (TypeError, ValueError, VideoMetadataError):
            fallback_reason = "range_metadata_incomplete"
        else:
            logger.info(
                "r2_video_inspection event=inspection_complete strategy=range "
                "upload_id=%s outcome=success bytes=%d range_requests=%d",
                correlation_id,
                range_stats["bytes_retrieved"],
                range_stats["range_requests"],
            )
            return metadata
    elif not fallback_reason:
        fallback_reason = "range_probe_failed"

    fallback_started = time.perf_counter()
    logger.info(
        "r2_video_inspection event=range_fallback strategy=full_download "
        "upload_id=%s reason_code=%s range_bytes=%d range_requests=%d",
        correlation_id,
        fallback_reason or "unknown",
        range_stats["bytes_retrieved"],
        range_stats["range_requests"],
    )
    metadata, downloaded_bytes, stream_ms, write_ms, probe_ms = _inspect_full_object(
        storage,
        object_key,
        expected_size=expected_size,
        max_size=max_size,
        content_type=content_type,
        executable=executable,
        suffix=suffix,
        timeout=timeout,
        correlation_id=correlation_id,
        heartbeat=heartbeat,
    )
    logger.info(
        "r2_video_inspection event=inspection_complete "
        "strategy=full_download_fallback upload_id=%s outcome=success "
        "range_bytes=%d range_requests=%d fallback_bytes=%d "
        "duration_ms=%d",
        correlation_id,
        range_stats["bytes_retrieved"],
        range_stats["range_requests"],
        downloaded_bytes,
        int((time.perf_counter() - fallback_started) * 1000),
    )
    return metadata


def _ffprobe_environment():
    """Prevent environment proxies from routing loopback inspection elsewhere."""
    environment = os.environ.copy()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        environment.pop(name, None)
        environment.pop(name.lower(), None)
    environment["NO_PROXY"] = "127.0.0.1,localhost"
    environment["no_proxy"] = "127.0.0.1,localhost"
    return environment


def _ffprobe_command(executable, input_url, *, remote, timeout):
    if remote:
        protocols = "http,tcp"
    else:
        protocols = "file,pipe"
    command = [
        executable,
        "-v",
        "error",
        "-protocol_whitelist",
        protocols,
    ]
    if remote:
        # FFprobe's HTTP protocol uses byte ranges for seeking. The proxy caps
        # each response and rejects un-ranged/full-object requests.
        command.extend([
            "-seekable",
            "1",
            "-rw_timeout",
            str(int(timeout * 1_000_000)),
        ])
    command.extend([
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,avg_frame_rate,r_frame_rate,duration:format=duration",
        "-of",
        "json",
        input_url,
    ])
    return command


def _inspect_full_object(
    storage,
    object_key,
    **kwargs,
):
    try:
        return _inspect_full_object_impl(storage, object_key, **kwargs)
    except (
        VideoMetadataProcessingCancelled,
        MediaStorageConfigurationError,
        MediaStorageError,
        VideoMetadataError,
        VideoMetadataToolUnavailable,
    ):
        raise
    except OSError as exc:
        raise VideoMetadataToolUnavailable(
            "Video metadata inspection could not access temporary storage."
        ) from exc
    except Exception as exc:
        raise VideoMetadataError("The uploaded video could not be inspected.") from exc


def _inspect_full_object_impl(
    storage,
    object_key,
    *,
    expected_size,
    max_size,
    content_type,
    executable,
    suffix,
    timeout,
    correlation_id,
    heartbeat,
):
    """Bounded disk fallback for MP4 layouts/ranges FFprobe cannot inspect."""
    stream_seconds = 0.0
    write_seconds = 0.0
    probe_seconds = 0.0
    total_bytes = 0
    last_heartbeat = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="dmcrm-video-probe-") as directory:
        input_path = Path(directory) / f"uploaded{suffix}"
        with storage.open_file(object_key) as reader, input_path.open("wb") as output:
            while True:
                read_started = time.perf_counter()
                chunk = reader.stream.read(1024 * 1024)
                stream_seconds += time.perf_counter() - read_started
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_size or total_bytes > expected_size:
                    raise VideoMetadataError(
                        "The uploaded video exceeds its verified size."
                    )
                write_started = time.perf_counter()
                output.write(chunk)
                write_seconds += time.perf_counter() - write_started
                if heartbeat and time.monotonic() - last_heartbeat >= 30:
                    heartbeat()
                    last_heartbeat = time.monotonic()

        logger.info(
            "r2_video_inspection_stage stage=r2_stream strategy=full_download "
            "upload_id=%s duration_ms=%d bytes=%d",
            correlation_id,
            int(stream_seconds * 1000),
            total_bytes,
        )
        logger.info(
            "r2_video_inspection_stage stage=temp_file_write "
            "strategy=full_download upload_id=%s duration_ms=%d bytes=%d",
            correlation_id,
            int(write_seconds * 1000),
            total_bytes,
        )
        if total_bytes != expected_size:
            raise VideoMetadataError("The uploaded video size could not be verified.")

        command = _ffprobe_command(
            executable,
            str(input_path),
            remote=False,
            timeout=timeout,
        )
        probe_started = time.perf_counter()
        try:
            result = subprocess.run(
                command,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise VideoMetadataError(
                "Video metadata extraction exceeded its time limit."
            ) from exc
        except OSError as exc:
            raise VideoMetadataToolUnavailable(
                "The ffprobe executable could not be started."
            ) from exc
        finally:
            probe_seconds = time.perf_counter() - probe_started
            logger.info(
                "r2_video_inspection_stage stage=ffprobe "
                "strategy=full_download upload_id=%s duration_ms=%d",
                correlation_id,
                int(probe_seconds * 1000),
            )

        if result.returncode != 0:
            raise VideoMetadataError("The uploaded video could not be decoded.")
        try:
            probe_result = json.loads(result.stdout)
            metadata = _parse_probe_result(probe_result)
        except (TypeError, ValueError, VideoMetadataError) as exc:
            raise VideoMetadataError(
                "The uploaded video metadata is invalid."
            ) from exc

    return (
        metadata,
        total_bytes,
        int(stream_seconds * 1000),
        int(write_seconds * 1000),
        int(probe_seconds * 1000),
    )


def _parse_probe_result(probe_result):
    streams = probe_result.get("streams") or []
    if not streams:
        raise VideoMetadataError("The uploaded object contains no supported video stream.")
    stream = streams[0]
    try:
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        duration_value = stream.get("duration") or (probe_result.get("format") or {}).get("duration")
        duration = float(duration_value)
        frame_rate = _frame_rate(stream.get("avg_frame_rate"))
        if frame_rate is None:
            frame_rate = _frame_rate(stream.get("r_frame_rate"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise VideoMetadataError("The uploaded video metadata is invalid.") from exc

    if (
        width <= 0
        or height <= 0
        or not math.isfinite(duration)
        or duration <= 0
        or frame_rate is None
        or not math.isfinite(frame_rate)
        or frame_rate <= 0
    ):
        raise VideoMetadataError(
            "The uploaded video is missing duration, dimensions, or frame rate."
        )

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "frame_rate": frame_rate,
    }


def _frame_rate(value):
    if not value or value in {"0/0", "N/A"}:
        return None
    try:
        return float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError, TypeError):
        return None
