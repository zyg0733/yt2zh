"""Pure generation identity. Credentials and transport settings never regenerate media."""

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import stat

GENERATION_STAGES = ("transcribe", "translate", "synthesize", "align", "mux")
REFERENCE_PROCESSING_VERSION = 5
TRANSLATION_PROCESSING_VERSION = 10
USER_GLOSSARY_VERSION = 1
TRANSCRIPTION_PROCESSING_VERSION = 6
TTS_PROCESSING_VERSION = 5
ALIGNMENT_PROCESSING_VERSION = 23
# Complete-PCM placement is independent of accepted rewrite/TTS decisions.
ALIGNMENT_PLACEMENT_VERSION = 1
SUBTITLE_CUES_VERSION = 3
_ROLES = {"transcribe": ("asr",), "translate": ("asr", "translate"),
          "synthesize": ("asr", "translate", "tts"),
          "align": ("asr", "translate", "tts", "rewrite"),
          "mux": ("asr", "translate", "tts", "rewrite")}
_INPUTS = {"transcribe": ("01_source.wav", "02_vocals.wav"),
           "translate": ("01_source.wav", "02_vocals.wav", "03_transcript.json"),
           "synthesize": ("01_source.wav", "02_vocals.wav", "03_transcript.json", "04_translation.json"),
           "align": ("01_source.wav", "02_vocals.wav", "03_transcript.json", "04_translation.json", "05_synthesis.json"),
           "mux": ("01_source.wav", "02_vocals.wav", "03_transcript.json", "04_translation.json", "05_synthesis.json", "06_aligned.json")}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _stamp(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("generation input is not a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=256)
def _file_digest(path: str, stamp: tuple) -> str:
    """Cache by actual file identity so UI reads do not scan full media repeatedly."""
    source = Path(path)
    result = hashlib.sha256()
    with source.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            result.update(block)
    if _stamp(source) != stamp:
        raise ValueError("generation input changed during hashing")
    return result.hexdigest()


def file_digest(path: Path) -> str | None:
    try:
        stamp = _stamp(path)
    except FileNotFoundError:
        return None
    return _file_digest(str(path.absolute()), stamp)


def saved_options(job_dir: Path):
    """Read a snapshot only; do not construct a runner or resolve credentials."""
    from yt2zh.schemas import JobOptions
    path = job_dir / "job.json"
    if not path.exists():
        return None  # independent unit producers can pass options explicitly
    if _stamp(path)[2] > 16 * 1024 * 1024:
        raise ValueError("configuration snapshot too large")
    raw = json.loads(path.read_text(encoding="utf-8"))
    options = raw.get("options") if isinstance(raw, dict) else None
    if not isinstance(options, dict) or options.get("config_version") != 2 or "services" not in options:
        raise ValueError("unsupported configuration version")
    return JobOptions.model_validate(options)


def asr_cache_fingerprint(job_dir: Path, options=None) -> str | None:
    """Raw ASR requests are independent of a later known-text aligner."""
    options = options if options is not None else saved_options(job_dir)
    if options is None:
        return None
    if getattr(options, "forced_alignment", None) is not None or options.source_audio_head is not None:
        # An explicit intro decision filters the published transcript; it does
        # not change any already received ASR input or known-text request.
        options = options.model_copy(update={"forced_alignment": None, "source_audio_head": None})
    return generation_fingerprint(job_dir, "transcribe", options, raw_asr=True)


@lru_cache(maxsize=128)
def _uses_layered_context(root: Path, transcript_sha: str, source_revision: str | None) -> bool:
    from yt2zh.context_coverage import requires_layered_context
    from yt2zh.review import ReviewError
    from yt2zh.source_review import load_effective_transcript

    # A digest-keyed read avoids deserializing a long transcript on every
    # status or stage query. The translation entry point validates input.
    try:
        segments = load_effective_transcript(root).segments
    except (OSError, ValueError, ReviewError):
        return False
    return requires_layered_context(segments)


def translation_prompt_rule(services):
    """Retain existing identities for providers whose prompts are unchanged."""
    profile = services.profile("translate")
    binding = services.roles.get("translate")
    if binding and profile and profile.dialect == "managed_mlx_text" and "index-translate" in binding.model_id.casefold():
        return {"translation": TRANSLATION_PROCESSING_VERSION, "native_index_prompt": 1}
    return TRANSLATION_PROCESSING_VERSION


def generation_fingerprint(job_dir: Path, stage: str, options=None, *, raw_asr: bool = False) -> str | None:
    if stage not in GENERATION_STAGES:
        return None
    options = options if options is not None else saved_options(job_dir)
    if options is None:
        return None
    from yt2zh import review
    from yt2zh.media_inspection import MEDIA_SUFFIXES
    subtitle_only = options.output == "srt"
    imported = options.subtitle_input_path is not None
    names = _INPUTS[stage] if stage != "mux" or not subtitle_only else _INPUTS["synthesize"]
    inputs = {name: file_digest(review._safe_relative(job_dir, name)) for name in names}
    roles = list(_ROLES[stage])
    # Full source identity includes picture changes, not just decoded PCM.
    # The stat-keyed digest cache prevents repeated full-video scans on UI reads.
    source = {path.name: file_digest(review._safe_relative(job_dir, path.name))
              for path in sorted(job_dir.glob("01_source.*"))
              if path.stem == "01_source" and path.suffix.lower() in MEDIA_SUFFIXES}
    rules = {"transcription": TRANSCRIPTION_PROCESSING_VERSION}
    if imported:
        rules["subtitle_import"] = 1
        settings = {"subtitle_input_sha256": file_digest(Path(options.subtitle_input_path))}
        if stage in {"transcribe", "translate"} or not (options.clone_voice or options.realign_subtitles) or subtitle_only:
            roles.remove("asr")
    else:
        settings = {"asr_max_chars": options.asr_max_chars, "separate_vocals": options.separate_vocals}
        asr = options.services.profile("asr")
        if not raw_asr and asr and asr.dialect == "managed_mlx_audio":
            rules["native_asr_context_comparison"] = 1
    if not imported or (not subtitle_only and stage in {"align", "mux"}):
        # Imported cues bypass ASR. Original-audio passthrough still changes
        # the final mix. Recording an explicit absent tail also invalidates
        # old paired receipts that omitted both boundaries for every setting.
        settings["source_audio_tail"] = (options.source_audio_tail.model_dump(exclude_none=True)
                                         if options.source_audio_tail is not None else None)
        if options.source_audio_head is not None:
            settings["source_audio_head"] = options.source_audio_head.model_dump()
    if stage != "transcribe":
        rules["translation_prompt"] = translation_prompt_rule(options.services)
        settings["translation_max_chars"] = options.translation_max_chars
        from yt2zh.source_review import current_source_identity
        source_revision = current_source_identity(job_dir)
        if source_revision is not None:
            settings["source_revision"] = source_revision
        if inputs.get("03_transcript.json") and _uses_layered_context(
                job_dir, inputs["03_transcript.json"], source_revision):
            from yt2zh.context_coverage import LAYERED_CONTEXT_VERSION
            rules["layered_context"] = LAYERED_CONTEXT_VERSION
        if options.manual_glossary:
            rules["user_glossary"] = USER_GLOSSARY_VERSION
            settings["manual_glossary"] = [term.model_dump() for term in options.manual_glossary]
    if stage in ("synthesize", "align", "mux") and not subtitle_only:
        rules["reference_processing"] = REFERENCE_PROCESSING_VERSION
        rules["tts"] = TTS_PROCESSING_VERSION
        settings["clone_voice"] = options.clone_voice
        reference = None
        if options.clone_voice:
            reference = {"selected_audio": file_digest(Path(options.voice_ref_path)) if options.voice_ref_path else None,
                         "selected_text": _digest(options.voice_ref_text or ""),
                         "snapshot": file_digest(review._safe_relative(job_dir, "05_voice_ref.json")),
                         "audio": file_digest(review._safe_relative(job_dir, "05_ref.wav"))}
            first, last = (getattr(options, "voice_ref_start_frame", None),
                           getattr(options, "voice_ref_end_frame", None))
            if first is not None or last is not None:
                reference["selected_frame_range"] = {"start_frame": first, "end_frame": last}
        settings["reference"] = reference
        if options.voice_ref_processing is not None:
            from yt2zh.reference_processing import identity
            settings["reference_transform"] = identity(job_dir, options)
    if stage in ("align", "mux") and not subtitle_only:
        rules["alignment"] = ALIGNMENT_PROCESSING_VERSION
        rules["alignment_placement"] = ALIGNMENT_PLACEMENT_VERSION
        if all(options.services.roles.get(role) and options.services.profile(role).dialect == "managed_mlx_text"
               for role in ("translate", "rewrite")):
            rules["native_memory_adaptive_rewrite"] = 1
    forced_mode = getattr(options, "forced_alignment", None)
    if forced_mode == "source_and_dubbed" and not imported and not subtitle_only:
        rules["source_forced_alignment"] = 1
        settings["source_alignment"] = options.services.alignment_fingerprint()
        if options.services.alignment.source_language is not None:
            settings["source_alignment_language"] = options.services.alignment.source_language
        if options.services.alignment.resolution_policy is not None:
            settings["source_alignment_resolution"] = options.services.alignment.resolution_policy
    if stage == "mux":
        rules["subtitle_cues"] = SUBTITLE_CUES_VERSION
        rules["mux"] = 1
        settings.update(output=options.output, burn_subtitles=options.burn_subtitles,
                        realign_subtitles=options.realign_subtitles,
                        max_chars_per_line=options.max_chars_per_line)
        if subtitle_only:
            roles = [role for role in roles if role in {"asr", "translate"}]
            rules["subtitle_only_export"] = 1
        if options.embed_subtitles or options.burn_subtitles:
            settings["mp4_subtitle_mode"] = "soft" if options.embed_subtitles else "burned"
            rules["mp4_subtitles"] = 1
        if forced_mode is not None and not subtitle_only:
            rules["known_text_subtitles"] = 2
            settings.update(forced_alignment=forced_mode,
                            subtitle_alignment=options.services.alignment_fingerprint())
            if options.services.alignment.resolution_policy is not None:
                settings["subtitle_alignment_resolution"] = options.services.alignment.resolution_policy
    return _digest({"schema": 1, "stage": stage, "config_version": options.config_version,
                    "mock": options.mock or options.backend_mode == "mock",
                    "roles": {role: options.services.role_fingerprint(role) for role in roles},
                    "rules": rules, "settings": settings, "inputs": inputs, "source": source})
