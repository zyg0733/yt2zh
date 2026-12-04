"""Fair resource scheduling, owned-memory admission and advisory model hints.

Only inference executed by this project reserves its estimated working set.
HTTP services own their weights even on loopback; reserving those weights again
against current free memory would double count an already resident service.
HTTP work still observes global/provider slots, critical pressure and the system
reserve. Its bounded client buffers are not presented as measured memory usage.

Model lifecycle remains owned by the external services. ``residency`` is an observed/hint
view (recently used models + active reservations), never a fake claim that a model
was physically loaded or unloaded.
"""
from __future__ import annotations

import os
import json
import math
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Literal, Optional

from yt2zh.backends.factory import effective_tts_model, service_client
from yt2zh.backends.omlx_client import OmlxClient, OmlxError, inventory_model_ids
from yt2zh.backends.lmstudio_client import LMStudioClient
from yt2zh.errors import JobCanceledError
from yt2zh.schemas import JobOptions, RuntimeWaitInfo, utc_now_iso

ResourceName = Literal["inference", "media_cpu", "download"]

RESOURCE_REASONS = {
    "inference": "等待模型推理资源",
    "media_cpu": "等待媒体处理资源",
    "download": "等待下载资源",
}
STAGE_RESOURCES: dict[str, ResourceName] = {
    "download": "download", "separate": "inference", "transcribe": "inference",
    "translate": "inference", "synthesize": "inference", "align": "inference", "mux": "media_cpu",
}
_ENV_KEYS = {
    "inference": "YT2ZH_RUNTIME_INFERENCE_SLOTS",
    "media_cpu": "YT2ZH_RUNTIME_MEDIA_CPU_SLOTS",
    "download": "YT2ZH_RUNTIME_DOWNLOAD_SLOTS",
}
_DEFAULT_LIMITS = {"inference": 1, "media_cpu": 2, "download": 2}


def _env_slot(name: ResourceName) -> int:
    try: value = int(os.environ.get(_ENV_KEYS[name], "") or _DEFAULT_LIMITS[name])
    except ValueError: value = _DEFAULT_LIMITS[name]
    return max(1, min(value, 16))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try: value = float(os.environ.get(name, "") or default)
    except ValueError: value = default
    return max(lo, min(value, hi)) if math.isfinite(value) else default


def runtime_limits_from_env() -> dict[ResourceName, int]:
    return {name: _env_slot(name) for name in _DEFAULT_LIMITS}


@dataclass(frozen=True)
class MemorySnapshot:
    total_gb: float
    available_gb: float
    source: str

    @property
    def pressure(self) -> str:
        if self.total_gb <= 0: return "unknown"
        ratio = self.available_gb / self.total_gb
        if ratio < 0.08: return "critical"
        if ratio < 0.18: return "warning"
        return "normal"


def system_memory_snapshot() -> MemorySnapshot:
    """Best-effort physical/unified memory snapshot without third-party deps."""
    # Linux / CI.
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                key, value = line.split(":", 1)
                info[key] = int(value.strip().split()[0]) * 1024
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if total > 0:
            return MemorySnapshot(total / 2**30, avail / 2**30, "proc_meminfo")
    except (OSError, ValueError, IndexError):
        pass
    # macOS. vm_stat values are pages; available ~= free + inactive + speculative.
    try:
        total = int(subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.memsize"], text=True, timeout=1).strip())
        raw = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=1)
        page = 4096
        first = raw.splitlines()[0]
        m = re.search(r"page size of (\d+) bytes", first)
        if m: page = int(m.group(1))
        values: dict[str, int] = {}
        for line in raw.splitlines()[1:]:
            if ":" not in line: continue
            key, val = line.split(":", 1)
            values[key.strip()] = int(val.strip().rstrip("."))
        pages = sum(values.get(k, 0) for k in ("Pages free", "Pages inactive", "Pages speculative"))
        return MemorySnapshot(total / 2**30, pages * page / 2**30, "vm_stat")
    except (OSError, subprocess.SubprocessError, ValueError):
        return MemorySnapshot(0.0, 0.0, "unavailable")


_GGUF_BITS = {
    "Q2_K": 3, "Q3_K_S": 4, "Q3_K_M": 4, "Q3_K_L": 4,
    "Q4_0": 5, "Q4_1": 5, "Q4_K_S": 5, "Q4_K_M": 5,
    "Q5_0": 6, "Q5_1": 6, "Q5_K_S": 6, "Q5_K_M": 6,
    "Q6_K": 7, "Q8_0": 9, "F16": 16, "BF16": 16,
}


def estimate_model_gb(model_id: str, quantization: str | None = None) -> float:
    """Configuration estimate: admission for owned execution, advisory for HTTP."""
    low = model_id.lower()
    if "whisper-large-v3-turbo" in low: return 2.5
    if "whisper-large-v3" in low: return 3.5
    if "qwen3-tts" in low: return 3.0
    # Generic '<N>B' + quantization hint. Add 30% runtime/KV overhead + 1.5GB fixed.
    m = re.search(r"(?:^|[-_/.])(\d+(?:\.\d+)?)b(?:[-_/.]|$)", low)
    if m:
        params = float(m.group(1))
        id_bits = None
        gguf = re.search(r"(?:^|[-_/.])(q[2-8](?:_[01]|_k(?:_[sml])?)|bf16|f16)(?:[-_/.]|$)", low)
        q = re.search(r"(?:^|[-_/])(\d+)[-_]?bit(?:[-_/]|$)", low)
        if gguf and gguf.group(1).upper() in _GGUF_BITS: id_bits = _GGUF_BITS[gguf.group(1).upper()]
        elif q: id_bits = int(q.group(1))
        elif "4bit" in low: id_bits = 4
        elif "8bit" in low: id_bits = 8
        else:
            # oQ4 is a quantization hint, not the MoE active parameter count.
            # This remains a conservative estimate, not measured residency.
            quant = re.search(r"(?:^|[-_/])o?q(\d{1,2})(?:[-_/]|$)", low)
            if quant and 1 <= int(quant.group(1)) <= 16:
                id_bits = int(quant.group(1))
        # A leftover default hint must not understate a model whose saved ID
        # explicitly indicates a larger quantization. Missing ID information
        # is a conservative unquantized assumption unless a hint was supplied.
        bits = max(_GGUF_BITS[quantization], id_bits or 0) if quantization in _GGUF_BITS else id_bits or 16
        return round(params * bits / 8 * 1.30 + 1.5, 1)
    return 4.0


def _stage_roles(stage, options):
    if stage == "transcribe" and options.subtitle_input_path:
        return []
    if options.output == "srt":
        if stage == "transcribe":
            return ["asr"]
        if stage in {"synthesize", "align", "mux"}:
            return []
    if stage == "transcribe": return ["asr", "alignment"] if options.forced_alignment == "source_and_dubbed" else ["asr"]
    if stage == "translate": return ["translate"]
    if stage == "synthesize": return ["tts", "asr"] if options.clone_voice else ["tts"]
    if stage == "align": return ["rewrite", "tts"] if options.services.roles["rewrite"] else ["tts"]
    if stage == "mux" and options.forced_alignment is not None: return ["alignment"]
    if stage == "mux" and options.realign_subtitles: return ["asr"]
    return []


def _binding_for(options, role):
    return options.services.alignment if role == "alignment" else options.services.roles[role]


def _active_bindings(options):
    result = dict(options.services.roles)
    if options.output == "srt":
        roles = ("translate",) if options.subtitle_input_path else ("asr", "translate")
        return {role: result[role] for role in roles}
    if options.subtitle_input_path and not (options.clone_voice or options.realign_subtitles):
        result.pop("asr", None)
    if options.forced_alignment is not None and options.services.alignment is not None:
        result["alignment"] = options.services.alignment
    return result


def _stage_model_specs(stage: str, options: JobOptions, *, roles=None) -> list[tuple[str, str, str | None]]:
    """Local configuration hints, not proof of execution ownership or residency."""
    if options.mock or options.backend_mode == "mock" or os.environ.get("YT2ZH_MOCK") == "1": return []
    if stage == "separate" and options.separate_vocals: return [("local", "local:htdemucs", None)]
    if options.backend_mode == "embedded":
        fields = {"transcribe": options.asr_model, "translate": options.translate_model,
                  "synthesize": effective_tts_model(options), "align": options.translate_model}
        return [("embedded", fields[stage], None)] if stage in fields else []
    specs = {}
    for role in _stage_roles(stage, options) if roles is None else roles:
        binding = _binding_for(options, role)
        profile = options.services.profile(role)
        if binding and profile.deployment == "local":
            owner = ("native_" + role if profile.dialect in {"managed_mlx_audio", "managed_mlx_text"} else
                     "local" if role == "alignment" and binding.protocol == "managed_mlx" else profile.dialect)
            specs.setdefault((profile.id, binding.model_id), (owner, binding.model_id, getattr(binding, "quantization", None)))
    return list(specs.values())


def _spec_estimate(owner, model, quantization, options):
    if owner in {"native_asr", "native_tts", "native_translate", "native_rewrite"}:
        role = owner.removeprefix("native_")
        binding = options.services.roles[role]
        try:
            if role in {"translate", "rewrite"}:
                from yt2zh.text_model import verify_model
            else:
                from yt2zh.audio_model import verify_model
            manifest = verify_model(binding.local_model_path, binding.local_model_sha256, role=role)
            size = sum(item["size"] for item in manifest["files"] if item["name"].endswith(".safetensors"))
            return round(size / 2**30 * 1.6 + 2.0, 1)
        except (OSError, ValueError, TypeError):
            # Preflight reports the model error separately. Never turn a bad
            # native path into a zero-weight HTTP reservation.
            return 8.0
    return estimate_model_gb(model, quantization)


def stage_admission(stage: str, options: JobOptions, *, roles=None) -> tuple[float, list[str]]:
    specs = _stage_model_specs(stage, options, roles=roles)
    # Deployment location does not transfer HTTP service weights to this process.
    # Keep advisory model IDs while reserving only project-owned inference.
    owned = sum(_spec_estimate(owner, model, quant, options) for owner, model, quant in specs
                if owner in {"embedded", "local"})
    # The audio manager keeps one ASR-or-TTS worker, switching only after the
    # old process is idle and exited. Reference ASR precedes TTS in a stage.
    audio = max((_spec_estimate(owner, model, quant, options) for owner, model, quant in specs
                 if owner in {"native_asr", "native_tts"}), default=0.0)
    text = max((_spec_estimate(owner, model, quant, options) for owner, model, quant in specs
                if owner in {"native_translate", "native_rewrite"}), default=0.0)
    return (round(max(owned + audio, text), 1),
            list(dict.fromkeys(model for _, model, _ in specs)))


def compact_rewrite_admission(options, preferred_gb):
    """Only the job's already-bound native translator can serve as an alternative."""
    config = options.services
    if (options.output == "srt" or options.mock or options.backend_mode != "omlx"
            or any(not config.roles.get(role) or config.profile(role).dialect != "managed_mlx_text"
                   for role in ("rewrite", "translate"))):
        return None
    alternative = stage_admission("align", options, roles=("translate", "tts"))
    return alternative if 0 < alternative[0] < preferred_gb else None


def stage_model_bindings(stage: str, options: JobOptions, *, roles=None) -> list[dict]:
    bindings = []
    if options.mock or options.backend_mode == "mock" or os.environ.get("YT2ZH_MOCK") == "1": return bindings
    for role in _stage_roles(stage, options) if roles is None else roles:
        binding, profile = _binding_for(options, role), options.services.profile(role)
        if binding:
            client = service_client(options.services, role)
            native = profile.dialect in {"managed_mlx_audio", "managed_mlx_text"} or role == "alignment" and binding.protocol == "managed_mlx"
            owner = "native_" + role if profile.dialect in {"managed_mlx_audio", "managed_mlx_text"} else profile.dialect
            bindings.append({"role": role, "model": binding.model_id, "provider": profile.dialect,
                "provider_id": profile.id, "origin": client.origin,
                "estimated_gb": _spec_estimate(owner, binding.model_id, getattr(binding, "quantization", None), options) if profile.deployment == "local" else 0.0,
                "estimate_basis": "native_model_manifest_estimate" if native else "external_service_advisory_not_residency" if profile.deployment == "local" else "remote_service_not_local_ram",
                "execution_scope": "managed_local_process" if native else "external_http", "client_working_set_gb": None,
                "quantization": getattr(binding, "quantization", None), "provider_concurrency": profile.concurrency})
    return bindings



@dataclass(frozen=True)
class _Waiter:
    ticket: int
    job_id: str
    priority: int = 0
    enqueued: float = 0.0


class SmallerModelFits(Exception):
    """The preferred reservation was never granted and no request was sent."""


class ResourceLease:
    def __init__(self, scheduler: "ResourceScheduler", resource: ResourceName, memory_gb: float = 0.0, models: tuple[str, ...] = (), providers: tuple[tuple[str, int], ...] = ()):
        self._scheduler, self.resource, self.memory_gb, self.models = scheduler, resource, memory_gb, models
        self.providers = providers
        self._released = False
        self._release_lock = threading.Lock()
    def release(self) -> None:
        with self._release_lock:
            if not self._released:
                self._released = True
                self._scheduler.release(self.resource, self.memory_gb, self.models, self.providers)
    def __enter__(self): return self
    def __exit__(self, exc_type, exc, tb): self.release()


class ResourceScheduler:
    """Fair scheduler with cancelable waits and dynamic unified-memory admission."""
    def __init__(self, limits: Optional[dict[str, int]] = None, *, memory_provider: Callable[[], MemorySnapshot] = system_memory_snapshot,
                 max_memory_fraction: Optional[float] = None, reserve_gb: Optional[float] = None,
                 aging_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic):
        configured = runtime_limits_from_env()
        if limits:
            for key, value in limits.items():
                if key in configured: configured[key] = max(1, min(int(value), 16))
        self.limits = configured
        self.max_memory_fraction = max_memory_fraction if max_memory_fraction is not None else _env_float("YT2ZH_RUNTIME_MAX_MEMORY_FRACTION", .78, .30, .95)
        self.reserve_gb = reserve_gb if reserve_gb is not None else _env_float("YT2ZH_RUNTIME_MEMORY_RESERVE_GB", 4.0, 1.0, 64.0)
        if not math.isfinite(aging_seconds) or aging_seconds <= 0:
            raise ValueError("aging_seconds must be finite and positive")
        if not math.isfinite(self.max_memory_fraction) or not 0 < self.max_memory_fraction <= 1:
            raise ValueError("max_memory_fraction must be in (0, 1]")
        if not math.isfinite(self.reserve_gb) or self.reserve_gb < 0:
            raise ValueError("reserve_gb must be finite and nonnegative")
        self.aging_seconds, self._clock = aging_seconds, clock
        self._memory_provider = memory_provider
        self._active = {k: 0 for k in configured}
        self._active_memory_gb = 0.0
        self._queues = {k: deque() for k in configured}
        self._cv = threading.Condition(); self._ticket = 0
        self._models: dict[str, dict] = {}
        self._provider_active: dict[str, list[int]] = {}

    def _memory(self) -> MemorySnapshot:
        try:
            value = self._memory_provider()
            if not all(math.isfinite(n) and n >= 0 for n in (value.total_gb, value.available_gb)):
                raise ValueError("invalid memory sample")
            return MemorySnapshot(value.total_gb, min(value.available_gb, value.total_gb), value.source)
        except Exception: return MemorySnapshot(0.0, 0.0, "provider_error")

    def _admissible_gb(self, snap: MemorySnapshot) -> float:
        if snap.total_gb <= 0: return float("inf")  # metrics unavailable: slots still protect us
        cap = max(0.0, snap.total_gb * self.max_memory_fraction - self.reserve_gb - self._active_memory_gb)
        system = max(0.0, snap.available_gb - self.reserve_gb)
        return max(0.0, min(cap, system))

    def _ordered(self, queue) -> list[_Waiter]:
        now = self._clock()
        return sorted(queue, key=lambda w: (
            -(w.priority + int(max(0.0, now - w.enqueued) / self.aging_seconds)), w.ticket))

    def acquire(self, *, job_id: str, resource: ResourceName, is_canceled: Callable[[], bool],
                on_wait: Optional[Callable[[RuntimeWaitInfo], None]] = None,
                on_acquired: Optional[Callable[[], None]] = None,
                memory_gb: float = 0.0, models: Optional[list[str]] = None,
                priority: str = "normal", model_bindings: Optional[list[dict]] = None,
                before_memory_admission: Optional[Callable[[], None]] = None,
                memory_preparation_needed: Optional[Callable[[], bool]] = None,
                alternative_memory_gb: float | None = None) -> ResourceLease:
        if resource not in self._queues:
            raise ValueError("unknown runtime resource")
        if priority not in ("low", "normal", "high"):
            raise ValueError("unknown runtime priority")
        if before_memory_admission is not None and (resource != "inference" or not callable(before_memory_admission)):
            raise ValueError("native admission preparation requires an inference resource callback")
        if memory_preparation_needed is not None and (before_memory_admission is None or not callable(memory_preparation_needed)):
            raise ValueError("dynamic preparation predicate requires its callback")
        if not math.isfinite(memory_gb) or memory_gb < 0:
            raise ValueError("memory_gb must be finite and nonnegative")
        if alternative_memory_gb is not None and not (resource == "inference" and 0 < alternative_memory_gb < memory_gb):
            raise ValueError("invalid alternative inference reservation")
        display_models = tuple(dict.fromkeys(models or ()))
        bindings = model_bindings if model_bindings is not None else [
            {"model": model, "provider": "omlx", "origin": "unknown", "estimated_gb": estimate_model_gb(model)}
            for model in display_models
        ]
        usage, provider_limits = {}, {}
        for binding in bindings:
            model, provider, origin = binding["model"], binding["provider"], binding["origin"]
            if not all(isinstance(value, str) and value for value in (model, provider, origin)):
                raise ValueError("invalid model usage binding")
            estimated = binding["estimated_gb"]
            if not isinstance(estimated, (int, float)) or not math.isfinite(estimated) or estimated < 0:
                raise ValueError("invalid model footprint")
            key = json.dumps([provider, origin, model], separators=(",", ":"))
            usage[key] = dict(binding)
            limit = binding.get("provider_concurrency")
            if limit is not None:
                if type(limit) is not int or not 1 <= limit <= 32:
                    raise ValueError("invalid provider concurrency")
                provider_key = json.dumps([provider, origin], separators=(",", ":"))
                provider_limits[provider_key] = min(limit, provider_limits.get(provider_key, limit))
        models_tuple = tuple(usage)
        providers_tuple = tuple(sorted(provider_limits.items())) if resource == "inference" else ()
        # A zero owned-weight reservation is not zero process memory. Real HTTP
        # bindings still need pressure/headroom protection; empty mock work does
        # not become blocked on unrelated host memory measurements.
        guard_memory = resource == "inference" and (memory_gb > 0 or bool(bindings))
        last_signature = None
        reserved_slot = prepared = granted = False
        with self._cv:
            self._ticket += 1
            waiter = _Waiter(self._ticket, job_id, {"low": -1, "normal": 0, "high": 1}[priority], self._clock())
            queued_at = utc_now_iso()
            queue = self._queues[resource]
            queue.append(waiter)
        try:
            while True:
                prepare = False
                with self._cv:
                    if is_canceled(): raise JobCanceledError()
                    snap = self._memory() if resource == "inference" else MemorySnapshot(0, 0, "n/a")
                    admissible = self._admissible_gb(snap) if resource == "inference" else float("inf")
                    ordered = self._ordered(queue)
                    # Once selected for native housekeeping this stage owns its
                    # non-preemptive slot. No model use/owned bytes are counted
                    # until the subsequent ordinary memory admission succeeds.
                    at_head = reserved_slot or ordered[0] == waiter
                    slot_ok = reserved_slot or self._active[resource] < self.limits[resource]
                    provider_ok = reserved_slot or all(len(self._provider_active.get(key, ())) <
                                      min([limit, *self._provider_active.get(key, ())])
                                      for key, limit in providers_tuple)
                    pressure_ok = not (guard_memory and snap.pressure == "critical")
                    headroom_ok = not guard_memory or snap.total_gb <= 0 or (
                        snap.available_gb > self.reserve_gb
                        and snap.total_gb * self.max_memory_fraction > self.reserve_gb + self._active_memory_gb)
                    memory_ok = memory_gb <= admissible and pressure_ok and headroom_ok
                    # A worker can be registered after this stage was queued.
                    # The optional predicate is a pure registry observation,
                    # re-evaluated here instead of frozen before acquire().
                    needs_preparation = (before_memory_admission is not None and not prepared
                        and (memory_preparation_needed is None or memory_preparation_needed()))
                    if (needs_preparation and at_head and slot_ok and provider_ok and self._active[resource] == 0):
                        self._active[resource] += 1
                        for key, limit in providers_tuple:
                            self._provider_active.setdefault(key, []).append(limit)
                        reserved_slot = prepare = True
                    elif (at_head and slot_ok and provider_ok and memory_ok
                            and not needs_preparation):
                        queue.remove(waiter)
                        if not reserved_slot:
                            self._active[resource] += 1
                            for key, limit in providers_tuple:
                                self._provider_active.setdefault(key, []).append(limit)
                        if resource == "inference": self._active_memory_gb += memory_gb
                        now = utc_now_iso()
                        for model in models_tuple:
                            item = self._models.setdefault(model, {**usage[model], "uses": 0, "active": 0})
                            item.update(usage[model])
                            item.update(uses=item["uses"] + 1, active=item["active"] + 1, last_used_at=now)
                        granted = True
                        self._cv.notify_all()
                        break
                    if (alternative_memory_gb is not None and not needs_preparation and at_head and slot_ok
                            and provider_ok and pressure_ok and headroom_ok
                            and alternative_memory_gb <= admissible < memory_gb):
                        raise SmallerModelFits
                    if not prepare:
                        position = 1 if reserved_slot else ordered.index(waiter) + 1
                        reason = RESOURCE_REASONS[resource]
                        if at_head and slot_ok and not provider_ok:
                            reason = "等待所选服务的并发额度"
                        elif resource == "inference" and at_head and slot_ok and not memory_ok:
                            reason = "等待内存压力下降" if not pressure_ok else "等待统一内存预算"
                        signature = (position, reason, round(admissible, 1))
                        if signature != last_signature and on_wait:
                            last_signature = signature
                            on_wait(RuntimeWaitInfo(resource=resource, reason=reason, position=position,
                                queued_at=queued_at, required_memory_gb=memory_gb or None,
                                available_memory_gb=None if math.isinf(admissible) else round(admissible, 1), models=list(display_models)))
                        self._cv.wait(timeout=0.25)
                if prepare:
                    # In particular, never hold the scheduler condition while
                    # querying loopback health or waiting for owned child exit.
                    before_memory_admission()
                    prepared = True
        finally:
            with self._cv:
                if waiter in queue: queue.remove(waiter)
                if reserved_slot and not granted:
                    self._active[resource] -= 1
                    for key, limit in providers_tuple:
                        active = self._provider_active.get(key)
                        if active and limit in active:
                            active.remove(limit)
                            if not active: del self._provider_active[key]
                self._cv.notify_all()
        lease = ResourceLease(self, resource, memory_gb, models_tuple, providers_tuple)
        try:
            if on_acquired:
                on_acquired()
        except BaseException:
            lease.release()
            raise
        return lease

    def release(self, resource: ResourceName, memory_gb: float = 0.0, models: tuple[str, ...] = (), providers: tuple[tuple[str, int], ...] = ()) -> None:
        with self._cv:
            if self._active[resource] > 0: self._active[resource] -= 1
            if resource == "inference": self._active_memory_gb = max(0.0, self._active_memory_gb - memory_gb)
            for model in models:
                if model in self._models: self._models[model]["active"] = max(0, self._models[model]["active"] - 1)
            for key, limit in providers:
                active = self._provider_active.get(key)
                if active and limit in active:
                    active.remove(limit)
                    if not active: del self._provider_active[key]
            self._cv.notify_all()

    def assess_memory(self, required_gb: float) -> dict:
        """Return whether a footprint can ever fit this machine/runtime budget.

        This intentionally uses the hard configured cap, not momentary available
        memory. Temporary pressure should queue; an impossible footprint should fail
        before a job is created.
        """
        with self._cv:
            snap = self._memory()
            if snap.total_gb <= 0:
                return {"possible": True, "required_gb": round(required_gb, 1), "capacity_gb": None, "source": snap.source}
            capacity = max(0.0, snap.total_gb * self.max_memory_fraction - self.reserve_gb)
            return {
                "possible": required_gb <= capacity,
                "required_gb": round(required_gb, 1),
                "capacity_gb": round(capacity, 1),
                "source": snap.source,
            }

    def snapshot(self) -> dict:
        with self._cv:
            snap = self._memory(); admissible = self._admissible_gb(snap)
            models = sorted(self._models.values(), key=lambda x: x.get("last_used_at", ""), reverse=True)
            return {
                "resources": {name: {"limit": self.limits[name], "active": self._active[name], "waiting": len(self._queues[name])} for name in ("inference", "media_cpu", "download")},
                "scheduling": {"policy": "priority_aging", "aging_seconds": self.aging_seconds, "preemptive": False},
                "memory": {
                    "total_gb": round(snap.total_gb, 1), "available_gb": round(snap.available_gb, 1),
                    "admissible_gb": None if admissible == float("inf") else round(admissible, 1),
                    "reserved_active_gb": round(self._active_memory_gb, 1), "reserve_gb": round(self.reserve_gb, 1),
                    "max_fraction": round(self.max_memory_fraction, 2), "pressure": snap.pressure, "source": snap.source,
                    "pressure_basis": "available_ratio_heuristic",
                },
                "residency": {"managed_by": "project_and_external" if any(m.get("execution_scope") == "managed_local_process" for m in models) else "external_services" if any(m.get("provider") in {"lmstudio", "mlx_serve"} for m in models) else "omlx", "truth": "usage_hint", "recent_models": [dict(m) for m in models[:12]]},
            }


def stage_resource(stage: str, options: JobOptions | None = None) -> ResourceName:
    if options is not None and ((stage == "transcribe" and options.subtitle_input_path)
                                or (stage == "mux" and options.output == "srt")):
        return "media_cpu"
    if stage == "mux" and options is not None and (options.realign_subtitles or options.forced_alignment is not None):
        return "inference"
    return STAGE_RESOURCES[stage]


def required_models(options: JobOptions) -> list[str]:
    if options.mock or options.backend_mode == "mock": return []
    return list(dict.fromkeys(binding.model_id for binding in _active_bindings(options).values() if binding))


def required_models_by_provider(options: JobOptions) -> dict[str, list[str]]:
    if options.mock or options.backend_mode == "mock": return {}
    result = {}
    for binding in _active_bindings(options).values():
        if binding and binding.model_id not in result.setdefault(binding.provider_id, []):
            result[binding.provider_id].append(binding.model_id)
    return result


def freeze_service_endpoints(options: JobOptions) -> None:
    """Canonical provider snapshot is already explicit; no origin/role migration."""
    from yt2zh.providers import ServiceConfig
    options.services = ServiceConfig.model_validate(options.services.model_dump())
    roles = options.services.roles
    # These presentation fields do not choose a route. Keep labels truthful
    # while existing task views move to the role configuration.
    options.asr_model = roles["asr"].model_id
    options.translate_model = roles["translate"].model_id
    options.tts_model = roles["tts"].model_id
    options.rewrite_model = roles["rewrite"].model_id if roles["rewrite"] else None
    options.translate_quantization = roles["translate"].quantization
    options.rewrite_quantization = roles["rewrite"].quantization if roles["rewrite"] else None


def _model_ids(payload: dict) -> set[str]:
    return inventory_model_ids(payload)


def option_issue(options: JobOptions) -> tuple[str, str] | None:
    """Shared product validation; preflight and create must not contradict."""
    if (options.burn_subtitles or options.embed_subtitles) and options.output != "mp4":
        return "SUBTITLE_VIDEO_REQUIRED", "MP4 软字幕和烧录需选择视频 MP4 输出"
    if options.burn_subtitles and options.embed_subtitles:
        return "SUBTITLE_MODE_CONFLICT", "软字幕与烧录只能选择一种"
    if options.forced_alignment is not None and options.output != "srt":
        if options.forced_alignment not in {"dubbed", "source_and_dubbed"}:
            return "CONFIG_UNSUPPORTED", "未知的已知文本对齐模式"
        if options.realign_subtitles:
            return "CONFIG_UNSUPPORTED", "已知文本强制对齐与配音后二次ASR不可同时选择"
        if options.services.alignment is None:
            return "ALIGNMENT_CONFIG_REQUIRED", "请在对齐设置中选取本机 ForcedAligner，或配置支持音频、正文和语言参数的对齐服务。"
        if options.forced_alignment == "source_and_dubbed" and not options.subtitle_input_path and not (options.services.alignment.source_language or options.services.roles["asr"].language):
            return "ALIGNMENT_SOURCE_LANGUAGE_REQUIRED", "请填写源音对齐语言，例如英文en；这不会改变原ASR请求或缓存"
    if options.output != "srt" and options.realign_subtitles and options.services.roles["asr"].timestamp_mode != "word":
        return "ASR_TIMING_UNAVAILABLE", "配音后词级字幕定位需要将外部ASR时间模式设为word；当前服务尚未提供可靠词时"
    if options.omlx_base_url:
        try: OmlxClient(base_url=options.omlx_base_url, api_key="")
        except OmlxError:
            return "CONFIG_UNSUPPORTED", "oMLX 服务地址格式无效，请使用不含凭据或查询参数的 HTTP(S) 地址"
    if options.lmstudio_base_url:
        try: LMStudioClient(base_url=options.lmstudio_base_url, api_key="")
        except OmlxError:
            return "CONFIG_UNSUPPORTED", "LM Studio 服务地址格式无效，请使用不含凭据或查询参数的 HTTP(S) 地址"
    if options.mock or options.backend_mode == "mock" or os.environ.get("YT2ZH_MOCK") == "1":
        return None
    if options.backend_mode == "embedded":
        return "CONFIG_UNSUPPORTED", "旧 embedded 执行模式已停用。请在任务角色配置中使用 App 内置 MLX，或显式选择外部服务。"
    if options.backend_mode == "omlx":
        for item in options.services.providers:
            limit = 25_000_000 if item.dialect in {"openai", "openai_compatible"} else 50_000_000 if item.dialect == "siliconflow" else 100 * 1024 * 1024
            if item.max_upload_bytes > limit:
                return "CONFIG_UNSUPPORTED", "服务上传限制超过所选API方言的安全上限"
        profile = options.services.profile("tts")
        binding = options.services.roles["tts"]
        if options.output != "srt" and options.clone_voice and profile.capabilities.voice_clone in {"unknown", "unsupported"}:
            return "CONFIG_UNSUPPORTED", "所选TTS没有声明参考音频克隆能力；普通TTS不能冒充克隆"
        if options.output != "srt" and binding.language and profile.dialect not in {"omlx", "managed_mlx_audio"}:
            return "CONFIG_UNSUPPORTED", "所选TTS方言没有独立language字段；请使用中文输入并清除该请求参数"
        if options.output != "srt" and options.clone_voice and profile.dialect not in {"omlx", "siliconflow", "managed_mlx_audio"}:
            return "CONFIG_UNSUPPORTED", "所选API方言没有参考音频克隆请求契约"
        if options.output != "srt" and options.clone_voice and binding.voice:
            return "CONFIG_UNSUPPORTED", "参考音频克隆与预置音色不能同时选择"
        if options.output != "srt" and profile.dialect == "managed_mlx_audio" and not options.clone_voice:
            return "VOICE_REFERENCE_REQUIRED", "本机Qwen3-TTS Base需要参考音频克隆，请启用音色克隆或选择其他外部TTS"
        if options.output != "srt" and not options.clone_voice and profile.dialect in {"openai", "openai_compatible", "siliconflow"} and not binding.voice:
            return "CONFIG_UNSUPPORTED", "普通云端配音需要显式选择音色"
        asr_profile = options.services.profile("asr")
        asr_binding = options.services.roles["asr"]
        if "asr" in _active_bindings(options) and asr_profile.dialect == "siliconflow" and (asr_binding.language or asr_binding.prompt):
            return "CONFIG_UNSUPPORTED", "SiliconFlow转写方言未声明language或prompt参数"
        for role, active in _active_bindings(options).items():
            if active and options.services.profile(role).credential_env == "OMLX_API_KEY" and os.environ.get("YT2ZH_CREDENTIAL_ERROR_OMLX") == "unavailable":
                return "SERVICE_CREDENTIAL_UNAVAILABLE", "外部oMLX凭据不可读取，请在设置中修复凭据或选择App内置音频"
    from yt2zh.release_mode import is_bundled
    separates = options.separate_vocals and not (options.output == "srt" and options.subtitle_input_path)
    if is_bundled() and (options.backend_mode == "embedded" or separates):
        return "RUNTIME_PROFILE_UNSUPPORTED", "此 App 未附带 Demucs 人声分离。请关闭人声分离后继续使用当前模型配置。"
    if options.backend_mode == "embedded" and (options.text_backend != "omlx" or options.lmstudio_base_url or options.translate_quantization or options.rewrite_quantization):
        return "CONFIG_UNSUPPORTED", "LM Studio 文本服务配置仅支持外部音频服务模式"
    if options.backend_mode == "embedded" and options.tts_backend != "qwen3_tts":
        return "CONFIG_UNSUPPORTED", "内置模型模式目前仅支持 Qwen3-TTS；F5-TTS / IndexTTS2 请切换到 oMLX"
    if options.backend_mode == "embedded" and (options.tts_model or options.rewrite_model):
        return "CONFIG_UNSUPPORTED", "自定义 TTS/时长翻译模型 ID 仅支持 oMLX 模式"
    if options.output != "srt" and options.backend_mode == "omlx" and options.tts_backend == "mock":
        return "CONFIG_UNSUPPORTED", "oMLX 模式不能选择 Mock TTS；演示请切换推理后端为 Mock"
    return None


def preflight(options: JobOptions, *, probe: bool = False) -> dict:
    """Configuration diagnosis; optional discovery never submits inference.

    Automatic creation/doctor does not visit cloud APIs. An explicit model ID
    remains usable when discovery is absent. A list never proves inference.
    """
    required = required_models(options)
    mode = "mock" if options.mock or os.environ.get("YT2ZH_MOCK") == "1" else options.backend_mode
    stage_footprints = {stage: stage_admission(stage, options)[0] for stage in STAGE_RESOURCES}
    preferred_align_gb = stage_footprints["align"]
    compact = compact_rewrite_admission(options, preferred_align_gb)
    if compact is not None:
        stage_footprints["align"] = compact[0]
    active_bindings = _active_bindings(options)
    common = {"estimated_peak_gb": max(stage_footprints.values(), default=0),
              "model_footprints_gb": {model: _spec_estimate(owner, model, quant, options) for stage in STAGE_RESOURCES for owner, model, quant in _stage_model_specs(stage, options)},
              "stage_footprints_gb": stage_footprints, "text_backend": options.text_backend,
              "services": {}, "estimate_basis": "inprocess_estimates_http_service_weights_advisory",
              "memory_scope": "project_owned_inference_only", "client_working_set_gb": None,
              "model_footprints_basis": "advisory_not_measured_residency",
              "upload_summary": [row for row in options.services.upload_summary(clone_voice=options.clone_voice,
                  realign_subtitles=options.realign_subtitles, forced_alignment=options.forced_alignment)
                  if row["role"] in active_bindings]}
    if compact is not None:
        common["preferred_alignment_gb"] = preferred_align_gb
    if issue := option_issue(options):
        return {"ok": False, "backend_mode": mode, "required_models": required, "missing_models": [],
                "inventory_complete": False, "error_code": issue[0], "message": issue[1], **common}
    if mode in {"mock", "embedded"}:
        return {"ok": True, "backend_mode": mode, "required_models": required, "missing_models": [],
                "inventory_complete": mode == "mock", "message": "已检查显式执行配置", **common}
    for provider_id, models in required_models_by_provider(options).items():
        role = next(role for role, binding in _active_bindings(options).items() if binding and binding.provider_id == provider_id)
        profile = options.services.profile(role)
        service = {"ok": True, "provider": profile.dialect, "provider_id": provider_id,
                   "required_models": models, "missing_models": [], "inventory_complete": False,
                   "inventory_models": [], "inventory_status": "not_probed", "capabilities": profile.capabilities.model_dump(),
                   "deployment": profile.deployment, "message": "已配置显式模型ID；推理能力尚未实测"}
        if role == "alignment" and options.services.alignment.protocol == "managed_mlx":
            from yt2zh.managed_alignment import inspect_alignment
            binding = options.services.alignment
            report = inspect_alignment(binding.local_model_path)
            ready = report.get("available") and report.get("model_sha256") == binding.local_model_sha256
            service.update(ok=bool(ready), inventory_status="local_files_verified" if ready else "local_supply_unavailable",
                           message="本机对齐模型与运行环境已检查；尚未执行推理" if ready else report.get("error", "本机对齐模型已变化，请重新检查模型目录"))
            common["services"][provider_id] = service
            continue
        if profile.dialect in {"managed_mlx_audio", "managed_mlx_text"}:
            if profile.dialect == "managed_mlx_text":
                from yt2zh.managed_text import inspect_text as inspect_native
                roles, label = ("translate", "rewrite"), "文本"
            else:
                from yt2zh.managed_audio import inspect_audio as inspect_native
                roles, label = ("asr", "tts"), "音频"
            checked = []
            for native_role in roles:
                binding = active_bindings.get(native_role)
                if binding is None or binding.provider_id != provider_id:
                    continue
                report = inspect_native(native_role, binding.local_model_path)
                checked.append(bool(report.get("available") and report.get("model_sha256") == binding.local_model_sha256))
            ready = bool(checked) and all(checked)
            service.update(ok=ready, inventory_status="local_files_verified" if ready else "local_supply_unavailable",
                           message=f"本机{label}模型与运行时已检查；尚未执行推理" if ready else f"本机{label}模型或运行时缺失/变化，请重新检查所选目录")
            common["services"][provider_id] = service
            continue
        if probe and profile.deployment == "local" and profile.discovery != "disabled":
            client = service_client(options.services, role)
            try:
                available = inventory_model_ids(client.list_models(), client.service_name)
                missing = [model for model in models if model not in available]
                service.update(ok=not missing, missing_models=missing, inventory_complete=True,
                               inventory_models=sorted(available), inventory_status="observed")
                if profile.dialect == "mlx_serve":
                    service["message"] = "请按本机清单核对模型 ID 或手动下载模型" if missing else "已在本机服务清单找到所选模型"
            except OmlxError as exc:
                if exc.status in (404, 405, 501) and profile.dialect != "mlx_serve": service["inventory_status"] = "unsupported_optional"
                else:
                    status = ("unauthorized" if exc.status in (401, 403) else
                              "invalid_inventory" if exc.execution_state == "invalid_response" else "unavailable")
                    service.update(ok=False, inventory_status=status, message=str(exc))
        common["services"][provider_id] = service
    missing = list(dict.fromkeys(model for service in common["services"].values() for model in service["missing_models"]))
    return {"ok": all(service["ok"] for service in common["services"].values()), "backend_mode": mode,
            "required_models": required, "missing_models": missing,
            "inventory_complete": all(service["inventory_complete"] for service in common["services"].values()),
            "message": "配置的模型未在本次清单中列出" if missing else "服务配置检查完成；未提交推理请求", **common}
