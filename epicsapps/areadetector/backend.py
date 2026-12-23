"""Transport backends for the AD viewer.

BackendProtocol defines the shared interface. PVABackend wraps p4p pvAccess;
CABackend wraps pyepics Channel Access. Both deliver FrameModel objects via the
same subscribe/unsubscribe interface so the controller is transport-agnostic.
"""

import logging
import struct
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Event, Lock, Thread
from typing import Protocol, runtime_checkable

try:
    import bitshuffle
except ImportError:
    bitshuffle = None

import blosc
import lz4.block
import numpy as np
from p4p.client.thread import Context, Subscription, WorkQueue

__all__ = [
    "BackendProtocol", "FrameModel", "StreamStatsModel", "StreamRatesModel",
    "FrameCallback", "PVABackend", "CABackend",
]

_log = logging.getLogger(__name__)

FrameCallback = Callable[["FrameModel"], None]

# Map areaDetector NTNDArray scalar-type code to (numpy dtype name, element size).
_SCALAR_TYPE_MAP: dict[int, tuple[str, int]] = {
    1: ("int8", 1),
    2: ("int16", 2),
    3: ("int32", 4),
    4: ("int64", 8),
    5: ("uint8", 1),
    6: ("uint16", 2),
    7: ("uint32", 4),
    8: ("uint64", 8),
    9: ("float32", 4),
    10: ("float64", 8),
}

_FRAME_ID_RESET_THRESHOLD = 1000

# areaDetector ColorMode enum values
_COLORMODE_MONO = 0
_COLORMODE_BAYER = 1
_COLORMODE_RGB1 = 2


@dataclass(frozen=True)
class FrameModel:
    """A single decoded areaDetector frame plus per-frame metadata."""

    image: np.ndarray
    timestamp: float
    unique_id: int
    codec_name: str
    compressed_bytes: int
    uncompressed_bytes: int
    decode_time_ms: float
    attributes: dict[str, object]

    def __repr__(self) -> str:
        return (
            f"unique id={self.unique_id} shape={self.image.shape} "
            f"dtype={self.image.dtype} codec={self.codec_name!r} "
            f"compressed={self.compressed_bytes} B "
            f"uncompressed={self.uncompressed_bytes} B "
            f"decode={self.decode_time_ms:.1f} ms "
            f"timestamp={self.timestamp:.3f}"
        )


@dataclass
class StreamStatsModel:
    """Aggregate stream counters. Mutated under the backend's lock."""

    frames_received: int = 0
    frames_dropped: int = 0
    frames_dropped_at_input: int = 0
    decode_errors: int = 0
    subscription_errors: int = 0
    uncompressed_bytes_total: int = 0
    first_unique_id: int = -1
    last_unique_id: int = -1
    last_update_wall_time: float = 0.0

    def snapshot(self) -> "StreamStatsModel":
        return replace(self)


@dataclass
class StreamRatesModel:
    """Derived rates computed from two StreamStatsModel snapshots."""

    fps: float
    drop_rate: float
    input_drop_rate: float
    throughput_mb_s: float
    decode_time_ms: float
    total_received: int
    total_dropped: int
    last_unique_id: int

    @classmethod
    def between(
        cls,
        prev: StreamStatsModel,
        curr: StreamStatsModel,
        elapsed_s: float,
        last_decode_time_ms: float,
    ) -> "StreamRatesModel":
        dt = max(elapsed_s, 1e-9)
        return cls(
            fps=(curr.frames_received - prev.frames_received) / dt,
            drop_rate=(curr.frames_dropped - prev.frames_dropped) / dt,
            input_drop_rate=(curr.frames_dropped_at_input - prev.frames_dropped_at_input) / dt,
            throughput_mb_s=(curr.uncompressed_bytes_total - prev.uncompressed_bytes_total) / dt / 1e6,
            decode_time_ms=last_decode_time_ms,
            total_received=curr.frames_received,
            total_dropped=curr.frames_dropped,
            last_unique_id=curr.last_unique_id,
        )


@runtime_checkable
class BackendProtocol(Protocol):
    """Structural interface shared by PVABackend and CABackend."""

    @property
    def is_subscribed(self) -> bool: ...

    @property
    def stats(self) -> StreamStatsModel: ...

    @property
    def frame(self) -> "FrameModel | None": ...

    def subscribe(self, identifier: str, frame_callback: FrameCallback) -> None: ...

    def unsubscribe(self) -> None: ...

    def shutdown(self) -> None: ...


class LatestSlot:
    def __init__(self) -> None:
        self._lock = Lock()
        self._value: object | None = None
        self._has_value = Event()

    def put(self, value: object) -> bool:
        with self._lock:
            overwritten = self._value is not None
            self._value = value
        self._has_value.set()
        return overwritten

    def take(self, timeout: float | None = None) -> object | None:
        if not self._has_value.wait(timeout=timeout):
            return None
        with self._lock:
            value, self._value = self._value, None
            if value is not None:
                self._has_value.clear()
        return value

    def wake(self) -> None:
        self._has_value.set()


def _decompress_payload(
    compressed_bytes: bytes,
    codec_name: str,
    scalar_type: int,
    compressed_size: int,
    uncompressed_size: int,
) -> np.ndarray:
    dtype, elem_size = _SCALAR_TYPE_MAP.get(scalar_type, ("uint8", 1))
    chunk = compressed_bytes[:compressed_size]

    if codec_name == "zlib":
        return np.frombuffer(zlib.decompress(chunk), dtype=dtype)

    if codec_name == "lz4hdf5":
        orig_size = struct.unpack_from(">Q", chunk, 0)[0]
        block_size = struct.unpack_from(">I", chunk, 8)[0]
        out_parts: list[bytes] = []
        pos, write_pos = 12, 0
        while write_pos < orig_size:
            comp_block_size = struct.unpack_from(">I", chunk, pos)[0]
            pos += 4
            current_block = min(block_size, orig_size - write_pos)
            if comp_block_size == current_block:
                out_parts.append(chunk[pos : pos + current_block])
            else:
                out_parts.append(lz4.block.decompress(chunk[pos : pos + comp_block_size], uncompressed_size=current_block))
            pos += comp_block_size
            write_pos += current_block
        return np.frombuffer(b"".join(out_parts), dtype=dtype)

    if codec_name == "blosc":
        return np.frombuffer(blosc.decompress(chunk), dtype=dtype)

    if codec_name == "lz4":
        return np.frombuffer(lz4.block.decompress(chunk, uncompressed_size=uncompressed_size), dtype=dtype)

    if codec_name == "bslz4" and bitshuffle is not None:
        n_elem = uncompressed_size // elem_size
        out = bitshuffle.decompress_lz4(np.frombuffer(chunk, dtype=np.uint8), (n_elem,), np.dtype(dtype))
        return out.reshape(-1)

    raise RuntimeError(f"Unsupported codec: {codec_name!r}")


FrameObserver = Callable[["PVABackend"], None]


class PVABackend:
    """pvAccess backend: subscribes to a PVA NTNDArray image channel via p4p.

    identifier passed to subscribe is the full PVA channel name, e.g. 13IDD:Pva1:Image.
    """

    def __init__(
        self,
        num_decoder_threads: int = 2,
        work_queue_size: int = 4096,
        join_timeout: float = 2.0,
    ) -> None:
        self.num_decoder_threads = num_decoder_threads
        self.work_queue_size = work_queue_size
        self.join_timeout = join_timeout

        self._context: Context = Context("pva", nt=False)
        self._pv_name: str = ""
        self._frame_callback: FrameCallback | None = None
        self._subscription: Subscription | None = None
        self._work_queue: WorkQueue | None = None
        self._monitor_thread: Thread | None = None
        self._decoder_threads: list[Thread] = []

        self._slot = LatestSlot()
        self._stop_event = Event()

        self._lock = Lock()
        self._acquire_prefix: str = ""
        self._cam_suffix: str = "cam1:"
        self._frame: FrameModel | None = None
        self._stats = StreamStatsModel()
        self._observers: list[FrameObserver] = []
        self._last_roi_max_intensity: float | None = None
        self._has_roi: bool = False
        self._max_intensity_observers: list[Callable[[float | None], None]] = []

    @property
    def pv_name(self) -> str:
        with self._lock:
            return self._pv_name

    @property
    def is_subscribed(self) -> bool:
        with self._lock:
            return self._subscription is not None

    @property
    def frame(self) -> FrameModel | None:
        with self._lock:
            return self._frame

    @property
    def stats(self) -> StreamStatsModel:
        with self._lock:
            return self._stats.snapshot()

    @property
    def last_roi_max_intensity(self) -> float | None:
        with self._lock:
            return self._last_roi_max_intensity

    @property
    def has_roi(self) -> bool:
        with self._lock:
            return self._has_roi

    def set_last_roi_max_intensity(self, value: float | None) -> None:
        with self._lock:
            self._last_roi_max_intensity = value
            self._has_roi = True
            observers = list(self._max_intensity_observers)
        for cb in observers:
            try:
                cb(value)
            except Exception:
                pass

    def clear_last_roi_max_intensity(self) -> None:
        with self._lock:
            self._last_roi_max_intensity = None
            self._has_roi = False
            observers = list(self._max_intensity_observers)
        for cb in observers:
            try:
                cb(None)
            except Exception:
                pass

    def add_max_intensity_observer(self, callback: Callable[[float | None], None]) -> None:
        with self._lock:
            self._max_intensity_observers.append(callback)

    def remove_max_intensity_observer(self, callback: Callable[[float | None], None]) -> None:
        with self._lock:
            if callback in self._max_intensity_observers:
                self._max_intensity_observers.remove(callback)

    def add_observer(self, callback: FrameObserver) -> None:
        with self._lock:
            self._observers.append(callback)

    def remove_observer(self, callback: FrameObserver) -> None:
        with self._lock:
            if callback in self._observers:
                self._observers.remove(callback)

    def subscribe(self, pv_name: str, frame_callback: FrameCallback) -> None:
        self.unsubscribe()
        with self._lock:
            self._pv_name = pv_name
            self._frame_callback = frame_callback
            self._stats = StreamStatsModel()
            self._frame = None
            self._stop_event.clear()

            self._work_queue = WorkQueue(maxsize=self.work_queue_size)
            self._monitor_thread = Thread(
                target=self._work_queue.handle,
                name=f"ADViewerMonitor[{pv_name}]",
                daemon=True,
            )
            self._monitor_thread.start()

            self._decoder_threads = [
                Thread(target=self._decoder_loop, name=f"ADViewerDecoder[{pv_name}]-{i}", daemon=True)
                for i in range(self.num_decoder_threads)
            ]
            for t in self._decoder_threads:
                t.start()

            _log.info(f"PVABackend subscribing to {pv_name} (decoders={self.num_decoder_threads})")
            self._subscription = self._context.monitor(
                pv_name,
                self._on_update,
                request="",
                notify_disconnect=True,
                queue=self._work_queue,
            )

    def unsubscribe(self) -> None:
        with self._lock:
            subscription = self._subscription
            work_queue = self._work_queue
            monitor_thread = self._monitor_thread
            decoder_threads = self._decoder_threads
            self._subscription = None
            self._work_queue = None
            self._monitor_thread = None
            self._decoder_threads = []
            self._pv_name = ""
            self._frame_callback = None

        if subscription is None and not decoder_threads:
            return

        if subscription is not None:
            try:
                subscription.close()
            except Exception:
                _log.exception("Error closing PVA subscription")

        if work_queue is not None:
            try:
                work_queue.interrupt()
            except Exception:
                _log.exception("Error interrupting monitor WorkQueue")
            if monitor_thread is not None:
                monitor_thread.join(timeout=self.join_timeout)

        self._stop_event.set()
        self._slot.wake()
        for t in decoder_threads:
            t.join(timeout=self.join_timeout)

    def set_acquire_prefix(self, prefix: str, cam_suffix: str = "cam1:") -> None:
        with self._lock:
            self._acquire_prefix = prefix if prefix.endswith(":") else prefix + ":"
            self._cam_suffix = cam_suffix

    def start_acquire(self) -> None:
        self._caput_acquire(1)

    def stop_acquire(self) -> None:
        self._caput_acquire(0)

    def start_free_run(self, acquire_time: float = 0.5) -> None:
        import epics
        with self._lock:
            cam = self._acquire_prefix + self._cam_suffix
        try:
            epics.caput(f"{cam}AcquireTime", acquire_time)
            epics.caput(f"{cam}AcquirePeriod", acquire_time)
            epics.caput(f"{cam}NumImages", int(3 * 86400 / max(acquire_time, 0.001)))
            epics.caput(f"{cam}Acquire", 1)
        except Exception:
            _log.exception("PVABackend: error starting free-run")

    def _caput_acquire(self, value: int) -> None:
        import epics
        with self._lock:
            cam = self._acquire_prefix + self._cam_suffix
        if not cam.strip(":"):
            return
        try:
            epics.caput(f"{cam}Acquire", value)
        except Exception:
            _log.exception(f"PVABackend: error setting Acquire={value}")

    def shutdown(self) -> None:
        self.unsubscribe()
        try:
            self._context.close()
        except Exception:
            _log.exception("Error closing PVA context")

    def _record_input_drop(self) -> None:
        with self._lock:
            self._stats.frames_dropped_at_input += 1

    def _record_decode_error(self) -> None:
        with self._lock:
            self._stats.decode_errors += 1

    def _record_subscription_error(self) -> None:
        with self._lock:
            self._stats.subscription_errors += 1

    def _store_frame(self, frame: FrameModel) -> None:
        with self._lock:
            stats = self._stats
            is_reset = stats.last_unique_id >= 0 and frame.unique_id < stats.last_unique_id - _FRAME_ID_RESET_THRESHOLD
            if is_reset:
                stats.first_unique_id = frame.unique_id
                stats.last_unique_id = -1

            if frame.unique_id <= stats.last_unique_id:
                return

            if stats.first_unique_id < 0:
                stats.first_unique_id = frame.unique_id
            elif stats.last_unique_id >= 0:
                gap = frame.unique_id - stats.last_unique_id - 1
                if gap > 0:
                    stats.frames_dropped += gap

            self._frame = frame
            stats.frames_received += 1
            stats.uncompressed_bytes_total += frame.uncompressed_bytes
            stats.last_unique_id = frame.unique_id
            stats.last_update_wall_time = time.time()

            callback = self._frame_callback
            observers = list(self._observers)

        if callback is not None:
            try:
                callback(frame)
            except Exception:
                _log.exception("Frame callback raised")
        for obs in observers:
            try:
                obs(self)
            except Exception:
                _log.exception("Observer raised")

    def _on_update(self, value: object) -> None:
        if isinstance(value, Exception):
            self._record_subscription_error()
            _log.debug(f"PVA subscription error on {self._pv_name}: {value!r}")
            return
        if self._slot.put(value):
            self._record_input_drop()

    def _decoder_loop(self) -> None:
        while not self._stop_event.is_set():
            value = self._slot.take(timeout=0.5)
            if self._stop_event.is_set():
                return
            if value is None:
                continue
            frame = self._decode_value(value)
            if frame is not None:
                self._store_frame(frame)

    def _decode_value(self, value: object) -> FrameModel | None:
        if value["value"] is None:
            return None
        decode_start = time.perf_counter()
        try:
            image, codec_name, compressed_size, uncompressed_size = self._decode_image(value)
        except Exception:
            self._record_decode_error()
            _log.exception(f"Error decoding NTNDArray frame on {self._pv_name}")
            return None
        decode_time_ms = (time.perf_counter() - decode_start) * 1000.0

        try:
            ts = value["dataTimeStamp"]
            timestamp = float(ts["secondsPastEpoch"]) + float(ts["nanoseconds"]) * 1e-9
        except Exception:
            timestamp = time.time()

        try:
            unique_id = int(value["uniqueId"])
        except Exception:
            unique_id = -1

        return FrameModel(
            image=image,
            timestamp=timestamp,
            unique_id=unique_id,
            codec_name=codec_name,
            compressed_bytes=compressed_size,
            uncompressed_bytes=uncompressed_size,
            decode_time_ms=decode_time_ms,
            attributes=self._extract_attributes(value),
        )

    @staticmethod
    def _decode_image(value: object) -> tuple[np.ndarray, str, int, int]:
        raw = value["value"]
        if raw is None:
            raise RuntimeError("NTNDArray has no value")
        dims: list[int] = [d["size"] for d in value["dimension"] if d["size"] > 0]
        if not dims:
            raise RuntimeError("NTNDArray has empty dimensions")
        shape = tuple(dims[::-1])

        flat = np.array(raw, copy=False)
        if flat.size == 0:
            raise RuntimeError("NTNDArray value buffer is empty")
        _log.info(f"Raw PVA array (before decompression): dtype={flat.dtype}, size={flat.size}, nbytes={flat.nbytes}")

        codec_name: str = ""
        try:
            codec_name = value["codec"]["name"] or ""
        except Exception:
            codec_name = ""

        try:
            compressed_size = int(value["compressedSize"])
        except Exception:
            compressed_size = int(flat.nbytes)
        try:
            uncompressed_size = int(value["uncompressedSize"])
        except Exception:
            uncompressed_size = int(flat.nbytes)

        if codec_name:
            try:
                raw_param = value["codec"]["parameters"]
                scalar_type = int(raw_param) if raw_param is not None else 5
            except Exception:
                scalar_type = 5
            _log.info(f"Decompressing with codec={codec_name!r}, scalar_type={scalar_type}, compressed_size={compressed_size}, uncompressed_size={uncompressed_size}")
            flat = _decompress_payload(flat.tobytes(), codec_name, scalar_type, compressed_size, uncompressed_size)
            _log.info(f"Decompressed array: dtype={flat.dtype}, min={flat.min()}, max={flat.max()}, shape={flat.shape}")

        image = flat.reshape(shape)
        _log.info(f"Reshaped image: dtype={image.dtype}, min={image.min()}, max={image.max()}, shape={image.shape}")
        if image.ndim == 3:
            if image.shape[0] in (3, 4):
                image = np.moveaxis(image, 0, -1)
            elif image.shape[1] in (3, 4):
                image = np.swapaxes(image, 1, 2)
                image = np.moveaxis(image, 0, -1)
        return image, codec_name, compressed_size, uncompressed_size

    @staticmethod
    def _extract_attributes(value: object) -> dict[str, object]:
        try:
            ad_attributes = value.get("attribute")
        except Exception:
            return {}
        if ad_attributes is None:
            return {}
        attributes: dict[str, object] = {}
        for attr in ad_attributes:
            try:
                attributes[attr["name"]] = attr["value"]
            except Exception:
                continue
        return attributes


class CABackend:
    """Channel Access backend: triggers on ArrayCounter_RBV, fetches ArrayData.

    identifier passed to subscribe is the detector PV prefix, e.g. 13IDD_PG3:. 
    Camera PVs are built as {prefix}{cam_suffix}* and image PVs as {prefix}{image_suffix}*.
    """

    def __init__(
        self,
        cam_suffix: str = "cam1:",
        image_suffix: str = "image1:",
    ) -> None:
        self.cam_suffix = cam_suffix
        self.image_suffix = image_suffix

        self._lock = Lock()
        self._frame_callback: FrameCallback | None = None
        self._pvs: dict = {}
        self._counter_cb_index: int | None = None
        self._acquire_pv = None
        self._filesaver_prefix: str | None = None
        self._stats = StreamStatsModel()
        self._frame: FrameModel | None = None

    @property
    def is_subscribed(self) -> bool:
        with self._lock:
            return bool(self._pvs)

    @property
    def frame(self) -> FrameModel | None:
        with self._lock:
            return self._frame

    @property
    def stats(self) -> StreamStatsModel:
        with self._lock:
            return self._stats.snapshot()

    def subscribe(self, prefix: str, frame_callback: FrameCallback) -> None:
        self.unsubscribe()
        import epics

        cam = prefix + self.cam_suffix
        image = prefix + self.image_suffix

        pvs = {
            "counter":   epics.get_pv(f"{cam}ArrayCounter_RBV"),
            "data":      epics.get_pv(f"{image}ArrayData"),
            "size0":     epics.get_pv(f"{image}ArraySize0_RBV"),
            "size1":     epics.get_pv(f"{image}ArraySize1_RBV"),
            "colormode": epics.get_pv(f"{cam}ColorMode_RBV"),
        }
        acquire_pv = epics.get_pv(f"{cam}Acquire")

        idx = pvs["counter"].add_callback(self._on_counter_changed)
        with self._lock:
            self._frame_callback = frame_callback
            self._stats = StreamStatsModel()
            self._frame = None
            self._pvs = pvs
            self._acquire_pv = acquire_pv
            self._counter_cb_index = idx

        _log.info(f"CABackend: subscribed to {prefix} (cam={cam}, image={image})")

    def unsubscribe(self) -> None:
        with self._lock:
            pvs = self._pvs
            idx = self._counter_cb_index
            self._pvs = {}
            self._counter_cb_index = None
            self._frame_callback = None
            self._acquire_pv = None

        if "counter" in pvs and idx is not None:
            try:
                pvs["counter"].remove_callback(idx)
            except Exception:
                _log.exception("CABackend: error removing counter callback")

    def shutdown(self) -> None:
        self.unsubscribe()

    def start_acquire(self) -> None:
        self._caput_acquire(1)

    def stop_acquire(self) -> None:
        self._caput_acquire(0)

    def start_free_run(self, acquire_time: float = 0.5) -> None:
        import epics
        with self._lock:
            pv = self._acquire_pv
        if pv is None:
            return
        prefix = pv.pvname.replace(self.cam_suffix + "Acquire", "")
        cam = prefix + self.cam_suffix
        try:
            epics.caput(f"{cam}AcquireTime", acquire_time)
            epics.caput(f"{cam}AcquirePeriod", acquire_time)
            epics.caput(f"{cam}NumImages", int(3 * 86400 / max(acquire_time, 0.001)))
            pv.put(1)
        except Exception:
            _log.exception("CABackend: error starting free-run")

    def configure_filesaver(self, prefix: str, fsaver_suffix: str = "TIFF1:") -> None:
        import epics
        fsaver = prefix + fsaver_suffix
        self._filesaver_prefix = fsaver
        try:
            epics.caput(f"{fsaver}EnableCallbacks", 1)
            epics.caput(f"{fsaver}AutoSave", 0)
            epics.caput(f"{fsaver}AutoIncrement", 0)
            epics.caput(f"{fsaver}FileWriteMode", 0)
            _log.info(f"CABackend: filesaver configured at {fsaver}")
        except Exception:
            _log.exception(f"CABackend: error configuring filesaver at {fsaver}")

    def save_file(self) -> None:
        import epics
        if self._filesaver_prefix is None:
            _log.warning("CABackend.save_file: no filesaver configured")
            return
        try:
            epics.caput(f"{self._filesaver_prefix}WriteFile", 1)
        except Exception:
            _log.exception("CABackend: error triggering file save")

    def _caput_acquire(self, value: int) -> None:
        with self._lock:
            pv = self._acquire_pv
        if pv is not None:
            try:
                pv.put(value)
            except Exception:
                _log.exception(f"CABackend: error setting Acquire={value}")

    def _on_counter_changed(self, **kwargs) -> None:
        with self._lock:
            if not self._pvs or self._frame_callback is None:
                return
            pvs = self._pvs
            callback = self._frame_callback

        try:
            t0 = time.perf_counter()
            data = pvs["data"].get(timeout=0.5)
            if data is None:
                return
            w = int(pvs["size0"].get() or 0)
            h = int(pvs["size1"].get() or 0)
            if w <= 0 or h <= 0:
                return
            colormode = pvs["colormode"].get()
            if colormode == _COLORMODE_RGB1:
                image = data[:h * w * 3].reshape(h, w, 3)
            else:
                image = data[:h * w].reshape(h, w)

            decode_ms = (time.perf_counter() - t0) * 1000.0
            unique_id = int(kwargs.get("value", 0))
            nbytes = int(image.nbytes)
            now = time.time()

            frame = FrameModel(
                image=image,
                timestamp=now,
                unique_id=unique_id,
                codec_name="",
                compressed_bytes=nbytes,
                uncompressed_bytes=nbytes,
                decode_time_ms=decode_ms,
                attributes={},
            )
            with self._lock:
                self._frame = frame
                self._stats.frames_received += 1
                self._stats.uncompressed_bytes_total += nbytes
                self._stats.last_unique_id = unique_id
                self._stats.last_update_wall_time = now
            callback(frame)

        except Exception:
            _log.exception("CABackend: error building frame from counter callback")
