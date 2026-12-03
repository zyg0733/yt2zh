"""Standalone CLI adapters; task business rules live in task_core."""
from __future__ import annotations
import json
import os
import re
from pathlib import Path
import sys
from pydantic import ValidationError
from yt2zh import media_inspection, quality, review, reference_audio
from yt2zh.errors import StageError, JobCanceledError
from yt2zh.schemas import JobOptions
from yt2zh.providers import local_service_config
from yt2zh.task_repository import TaskRepository, normalize_task_root
from yt2zh.task_core import TaskManager
from yt2zh.storage import StorageError
from yt2zh.backends.omlx_client import OmlxError


def emit(value):
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


def read_json_file(path, limit=1024 * 1024, *, decode=None):
    from yt2zh.backends.omlx_client import bounded_file_bytes
    try:
        data = bounded_file_bytes(Path(path), limit)
        return decode(data) if decode else json.loads(data.decode("utf-8"))
    except (OmlxError, OSError, UnicodeError):
        raise ValueError("JSON输入须为完整、有界、稳定的普通文件") from None


def options_from_args(args):
    source = getattr(args, "source", None)
    subtitle = getattr(args, "subtitle_input_path", None)
    standalone = isinstance(source, str) and not source.startswith(("http://", "https://")) and Path(source).suffix.lower() == ".srt"
    if standalone:
        if subtitle is not None and subtitle != source:
            raise ValueError("仅字幕任务请直接选择一份 SRT")
        subtitle = source
    output = "srt" if standalone else getattr(args, "output", None)
    embed = getattr(args, "embed_subtitles", False)
    burn = getattr(args, "burn_subtitles", False)
    if getattr(args, "config", None):
        value = read_json_file(args.config)
        if not isinstance(value, dict) or value.get("config_version") != 2 or "services" not in value:
            raise ValueError("需要包含config_version=2与services的任务配置")
        options = JobOptions.model_validate(value)
        if output is not None:
            options.output = output
        if subtitle is not None:
            options.subtitle_input_path = subtitle
        if embed or burn:
            options.embed_subtitles, options.burn_subtitles = embed, burn
        if standalone:
            TaskManager._configure_subtitle_input(source, options)
        reference_updates = {name: getattr(args, name) for name in (
            "voice_ref_path", "voice_ref_text", "voice_ref_start_frame", "voice_ref_end_frame", "voice_ref_token")
            if getattr(args, name, None) is not None}
        if reference_updates:
            options = JobOptions.model_validate({**options.model_dump(), **reference_updates})
        # An explicit simulation request must remain effective with a supplied
        # service profile, especially when that profile points at a paid API.
        if getattr(args, "mock", False) or getattr(args, "backend", None) == "mock":
            options.mock = True
            options.backend_mode = "mock"
        if getattr(args, "review_before_tts", False):
            options.review_before_tts = True
        if getattr(args, "review_before_translate", False):
            options.review_before_translate = True
        if options.output != "srt" and getattr(args, "forced_alignment", None):
            options.services = native_alignment_config(options.services, getattr(args, "alignment_model_path", None))
            options.services.alignment.source_language = getattr(args, "alignment_source_language", None)
            options.services.alignment.resolution_policy = getattr(args, "alignment_resolution", None) or "word_or_phrase"
            options.forced_alignment = args.forced_alignment
        if not options.mock and options.backend_mode != "mock":
            options.services = _audio_from_args(options.services, args, new=False,
                                               output=options.output, subtitle=options.subtitle_input_path)
        return options
    from yt2zh.cli import _resolve_backend
    mode = _resolve_backend(getattr(args, "backend", None))
    services = local_service_config(audio_url=getattr(args, "omlx_base_url", None) or os.environ.get("OMLX_BASE_URL") or "http://localhost:8000/v1",
                                    text_url=getattr(args, "lmstudio_base_url", None) or os.environ.get("LMSTUDIO_BASE_URL") or "http://localhost:1234/v1")
    for arg, role in (("asr_model","asr"),("translate_model","translate"),("rewrite_model","rewrite"),("tts_model","tts")):
        value = getattr(args,arg,None)
        if value is not None:
            if not value.strip() and role == "rewrite": services.roles[role] = None
            else: services.roles[role].model_id = value
    for name, role in (("translate_quantization","translate"),("rewrite_quantization","rewrite")):
        if (value := getattr(args,name,None)) is not None and services.roles[role]: services.roles[role].quantization=value
    if getattr(args, "source_language", None): services.roles["asr"].language = args.source_language
    if getattr(args, "asr_prompt", None): services.roles["asr"].prompt = args.asr_prompt
    # Mutated pydantic bindings are revalidated before any task is created.
    services = type(services).model_validate(services.model_dump())
    if mode != "mock" and not getattr(args, "mock", False):
        services = _audio_from_args(services, args, new=True, output=output, subtitle=subtitle or standalone)
    forced_alignment = getattr(args, "forced_alignment", None) if output != "srt" else None
    if forced_alignment:
        services = native_alignment_config(services, getattr(args, "alignment_model_path", None))
        services.alignment.source_language = getattr(args, "alignment_source_language", None)
        services.alignment.resolution_policy = getattr(args, "alignment_resolution", None) or "word_or_phrase"
    return JobOptions(services=services, backend_mode=mode, mock=getattr(args,"mock",False),
                      quality=getattr(args,"quality","default"), separate_vocals=getattr(args,"separate",False),
                      output=output or "mp4", subtitle_input_path=subtitle,
                      embed_subtitles=embed, burn_subtitles=burn, max_chars_per_line=getattr(args,"max_chars",20),
                      asr_max_chars=getattr(args,"asr_max_chars",160), translation_max_chars=getattr(args,"translation_max_chars",20),
                      voice_ref_path=getattr(args,"voice_ref_path",None), voice_ref_text=getattr(args,"voice_ref_text",None),
                      voice_ref_start_frame=getattr(args,"voice_ref_start_frame",None), voice_ref_end_frame=getattr(args,"voice_ref_end_frame",None),
                      voice_ref_token=getattr(args,"voice_ref_token",None), clone_voice=not getattr(args,"no_clone",False), refresh_source=getattr(args,"refresh_source",False), review_before_tts=getattr(args,"review_before_tts",False), review_before_translate=getattr(args,"review_before_translate",False), forced_alignment=forced_alignment)


def native_alignment_config(services, model_path=None):
    from yt2zh.managed_alignment import inspect_alignment
    report = inspect_alignment(model_path)
    if not report["available"]: raise ValueError(report["error"])
    value = services.model_dump()
    value["providers"] = [p for p in value["providers"] if p["id"] != "local-alignment"]
    value["providers"].append({"id": "local-alignment", "name": "本机字幕对齐", "dialect": "openai_compatible",
        "base_url": "http://127.0.0.1/v1", "deployment": "local", "discovery": "disabled", "max_upload_bytes": 16 * 1024 * 1024})
    value["alignment"] = {"provider_id": "local-alignment", "model_id": report["model_id"], "protocol": "managed_mlx",
        "local_model_path": report["model_path"], "local_model_sha256": report["model_sha256"], "resolution_policy": "word_or_phrase"}
    return type(services).model_validate(value)


def native_audio_config(services, role, model_path=None):
    """Only the selected role changes; inspection is read-only, never inference."""
    from yt2zh.managed_audio import inspect_audio
    if role not in {"asr", "tts"}: raise ValueError("原生音频角色须为asr或tts")
    report = inspect_audio(role, model_path)
    if not report.get("available") or report.get("role") != role:
        raise ValueError(report.get("error", "本机音频模型或运行时不可用"))
    value = services.model_dump()
    profile = {"id": "local-audio", "name": "App本机音频", "dialect": "managed_mlx_audio",
        "base_url": "http://127.0.0.1/v1", "deployment": "local", "discovery": "disabled",
        "max_upload_bytes": 100 * 1024 * 1024, "concurrency": 1,
        "capabilities": {"asr": "declared", "tts": "declared", "voice_clone": "declared", "chat": "unsupported"}}
    value["providers"] = [p for p in value["providers"] if p["id"] != "local-audio"] + [profile]
    previous = value["roles"][role]
    if previous.get("voice") is not None:
        raise ValueError("内置Base音色克隆不使用预置音色，请先在配置中显式清除voice")
    if role == "asr" and previous.get("timestamp_mode") == "word":
        raise ValueError("本机Qwen3 ASR不提供独立词时，请显式清除word要求或选择外部ASR")
    previous.update(provider_id="local-audio", model_id=report["model_id"],
        local_model_path=report["model_path"], local_model_sha256=report["model_sha256"],
        voice=None, quantization=None)
    if role == "asr": previous["max_tokens"] = 16384
    else:
        previous["language"] = previous.get("language") or "zh"
        if previous.get("temperature") is None: previous["temperature"] = .3
    return type(services).model_validate(value)


def _audio_from_args(services, args, *, new, output=None, subtitle=None):
    roles = ("asr", "tts") if output != "srt" else () if subtitle else ("asr",)
    for role in roles:
        choice = getattr(args, role + "_execution", None)
        path = getattr(args, "native_" + role + "_model_path", None)
        if path and choice == "external": raise ValueError("外部服务不能同时指定本机模型目录")
        if path: choice = "native"
        if choice is None and new:
            # Explicit external model/endpoint input is a deliberate selection,
            # not a failed native check silently falling back to a service.
            external = getattr(args, role + "_model", None) is not None or getattr(args, "omlx_base_url", None) is not None
            choice = "external" if external else "native"
        if choice == "native":
            services = native_audio_config(services, role, path)
        elif choice == "external" and services.profile(role).dialect == "managed_mlx_audio":
            raise ValueError("请在配置中显式提供该角色的外部provider和model_id")
    return services


def root_for(args): return normalize_task_root(args.out)


def result(runner):
    state=runner.status.model_dump()
    report=quality.get_quality(runner.job_dir,runner.status.state)
    try:
        current=review.result_state(runner.job_dir,runner.status.state)
    except (review.ReviewError, OSError, ValueError, TypeError):
        current={"state":"missing"}
    return {"job":state,"job_state":runner.status.state,"result_current":current["state"]=="current",
            "quality_status":report["status"],"export_permission":report["export_allowed"],
            "requires_acknowledgement":report["requires_acknowledgement"],
            "request_state":"unknown" if runner.status.error and runner.status.error.code=="REQUEST_RESULT_UNKNOWN" else "see_request_attempts"}


def exit_for(value):
    if value["job_state"]=="canceled": return 130
    if value["job_state"]=="awaiting_review": return 4
    if value["job_state"]!="done": return 5
    return 0 if value["result_current"] and value["quality_status"]=="pass" else 4


def run(args):
    if getattr(args, "rerun_from", None) and not getattr(args, "job_id", None):
        raise ValueError("--rerun-from需要指定已有--job-id")
    opts = None
    if not getattr(args, "job_id", None) or getattr(args, "config", None):
        opts = options_from_args(args)
        from yt2zh.runtime import freeze_service_endpoints, option_issue
        freeze_service_endpoints(opts)
        if issue := option_issue(opts): raise StageError(issue[0], issue[1])
    with TaskManager(root_for(args)) as core:
        if getattr(args,"job_id",None):
            runner=core.get(args.job_id)
            source=args.source or runner.status.url
            if opts is not None: core.update_options(runner.job_id, opts)
        else:
            core.prepare(args.source,opts)
            runner=core.create(args.source,opts); source=args.source
        def progress(event): print(json.dumps(event,ensure_ascii=False),file=sys.stderr,flush=True)
        runner.add_listener(progress)
        try:
            core.run_sync(runner, source, getattr(args,"rerun_from",None),
                          retry_unknown_requests=getattr(args,"retry_unknown",False))
        except KeyboardInterrupt:
            runner.cancel(); emit({"job_id":runner.job_id,"job_state":"canceled"}); return 130
        value=result(runner); emit(value); return exit_for(value)


def add_commands(sub):
    def command(name,help):
        p=sub.add_parser(name,help=help)
        p.add_argument("--out",default=str(Path.home()/".yt2zh/jobs"),help="与App共用的任务根")
        return p
    doctor=command("doctor","检查服务配置，不提交推理"); doctor.add_argument("--config"); doctor.add_argument("--probe-local",action="store_true")
    inspect=command("inspect","本地媒体或字幕只读预检"); inspect.add_argument("source"); inspect.add_argument("--output",choices=["mp4","m4a","wav","srt"],default="mp4")
    jobs=command("jobs","任务查询与删除"); jobs.add_argument("action",choices=["list","show","delete"]); jobs.add_argument("job_id",nargs="?")
    jobs.add_argument("--keep-files",action="store_true",help="仅移除记录并保留原目录；默认将任务目录移至应用回收目录，不永久删除或释放空间")
    resume=command("resume","取得单写者身份后恢复任务"); resume.add_argument("job_id"); resume.add_argument("--config",help="显式更新v2生成配置；按角色使下游结果失效"); resume.add_argument("--retry-unknown",action="store_true"); resume.add_argument("--rerun-from",choices=["download","separate","transcribe","translate","synthesize","align","mux"])
    q=command("quality","查看当前质量与导出资格"); q.add_argument("job_id")
    edits=command("review","读取、CAS保存、确认译文或请求短译候选"); edits.add_argument("action",choices=["get","set","checkpoint","continue","suggest-duration"]); edits.add_argument("job_id"); edits.add_argument("--edits"); edits.add_argument("--revision"); edits.add_argument("--confirm",action="store_true",help="明确确认所给修订并继续配音")
    edits.add_argument("--segments", nargs="+", help="suggest-duration 的句段编号（1–20 个，以逗号或空格分隔）")
    source_edits=command("source-review","读取、CAS保存原文修订或显式重新翻译")
    source_edits.add_argument("action",choices=["get","set","retranslate","checkpoint","continue","structure-preview","structure"])
    source_edits.add_argument("job_id")
    source_edits.add_argument("--edits",help="完整同序的[{id,text}] JSON文件，仅set使用")
    source_edits.add_argument("--revision",help="GET返回的原文修订令牌")
    source_edits.add_argument("--token",help="checkpoint返回的确认令牌，仅continue使用")
    source_edits.add_argument("--confirm",action="store_true",help="明确确认已保存原文与任务术语并开始翻译")
    source_edits.add_argument("--translation-revision",help="GET返回的译文令牌；尚无译文时必须显式传null")
    source_edits.add_argument("--operations",help="structure-preview/structure使用的结构操作JSON数组")
    source_edits.add_argument("--max-segment-id",type=int,help="GET返回的稳定句段ID分配上限，结构操作的第三个CAS基准")
    reference=command("reference","只读检查参考选区，或CAS保存已有任务参考配置；保存不启动配音")
    reference.add_argument("action",choices=["get","inspect","set","process-preview","process","undo"])
    reference.add_argument("value",help="inspect为本地PCM WAV绝对路径；其他动作为任务ID")
    reference.add_argument("--source",help="set/process-preview/process使用的原始参考PCM WAV绝对路径")
    reference.add_argument("--start-frame",type=int,help="选区开始帧（含）")
    reference.add_argument("--end-frame",type=int,help="选区结束帧（不含）")
    reference.add_argument("--token",help="reference get返回的配置CAS token，保存、处理或撤销使用")
    reference.add_argument("--selection-token",help="reference inspect返回的selection.token，保存或处理使用")
    reference.add_argument("--text",help="选区对应原文；空或省略则配音阶段独立识别")
    reference.add_argument("--recipe",help="process-preview/process使用的严格v1处理参数JSON文件")
    reference.add_argument("--preview-token",help="process-preview返回的候选token，仅process使用")
    reference.add_argument("--confirm",action="store_true",help="明确保存处理或撤销；不会启动配音")
    reference.add_argument("--export-original",help="仅process-preview：原始选区WAV另存到尚不存在的路径")
    reference.add_argument("--export-processed",help="仅process-preview：处理选区WAV另存到尚不存在的路径")
    glossary = command("glossary", "管理工作区术语库或将固定词应用到单个任务")
    glossary.add_argument("action", choices=["show", "export", "import", "get", "apply"])
    glossary.add_argument("job_id", nargs="?", help="get/apply 需要任务 ID")
    glossary.add_argument("--file", help="import 使用导出的 JSON；apply 使用已选术语的 JSON 数组")
    glossary.add_argument("--revision", help="glossary show 返回的术语库修订，仅 import/apply 使用")
    glossary.add_argument("--token", help="glossary get 返回的任务令牌，仅 apply 使用")
    export=command("export","在质量与lease保护下安全导出"); export.add_argument("job_id"); export.add_argument("destination"); export.add_argument("--artifact",choices=["media","srt_zh","srt_bilingual"],default="media"); export.add_argument("--replace",action="store_true"); export.add_argument("--quality-token"); export.add_argument("--acknowledge-warnings",action="store_true")
    cache=command("cache","持久素材管理"); cache.add_argument("action",choices=["list","status","pin","unpin","cleanup-preview","cleanup"]); cache.add_argument("value",nargs="?"); cache.add_argument("--sources-root")
    library = sub.add_parser("library", help="只读素材总览、回收记录与显式恢复")
    library.add_argument("action", choices=["sources", "recovery", "restore"])
    library.add_argument("recovery_id", nargs="?", help="recovery可选条目ID；restore必填")
    library.add_argument("--jobs-root", "--out", dest="out", default=str(Path.home()/".yt2zh/jobs"), help="与App共用的任务根")
    library.add_argument("--sources-root", help="仅sources：素材根，不创建或初始化目录")
    library.add_argument("--token", help="仅restore：recovery读取的当前条目令牌")
    library.add_argument("--confirm", action="store_true", help="明确恢复任务登记，不自动恢复运行")


def library_command(args):
    """Queries stay owner-free; only an explicitly confirmed restore owns jobs."""
    if args.action == "sources":
        if args.recovery_id is not None or args.token is not None or args.confirm:
            raise ValueError("素材总览不接受恢复条目或写入参数")
        from yt2zh.source_store import source_overview
        emit(source_overview(args.sources_root))
        return 0
    if args.sources_root is not None:
        raise ValueError("--sources-root仅用于library sources")
    if args.recovery_id is not None and not re.fullmatch(r"[a-f0-9]{64}", args.recovery_id):
        raise ValueError("恢复条目ID须为读取返回的SHA256")
    if args.action == "recovery":
        if args.token is not None or args.confirm:
            raise ValueError("回收记录查询不接受恢复参数")
        repository = TaskRepository(root_for(args))
        emit(repository.recovery_detail(args.recovery_id) if args.recovery_id is not None
             else repository.recovery_catalog())
        return 0
    if (args.recovery_id is None or not args.confirm
            or not re.fullmatch(r"[a-f0-9]{64}", args.token or "")):
        raise ValueError("恢复需要条目ID、当前--token和显式--confirm")
    with TaskManager(root_for(args)) as core:
        emit(core.restore_record(args.recovery_id, args.token))
    return 0


def glossary_command(args):
    from yt2zh import glossary_library as library

    root = root_for(args)
    store = library.GlossaryLibrary(root)
    action = args.action
    if action in ("show", "export", "get"):
        if args.file or args.revision or args.token or (action == "get") != bool(args.job_id):
            raise ValueError("术语读取不接受写入参数；仅 get 需要任务 ID")
        if action == "show":
            emit(store.get())
        elif action == "export":
            emit(store.export_document())
        else:
            record = TaskRepository(root).read(args.job_id)
            emit(library.get_task_glossary(root / args.job_id, record))
        return 0
    if (not args.file or not re.fullmatch(r"[a-f0-9]{64}", args.revision or "")
            or (action == "import" and (args.token or args.job_id))
            or (action == "apply" and (not args.job_id or not re.fullmatch(r"[a-f0-9]{64}", args.token or "")))):
        raise ValueError("导入需要文件与库修订；应用另需任务 ID 与任务令牌")
    value = read_json_file(args.file, library.MAX_BYTES, decode=library.decode_document)
    if action == "import":
        document = library.portable_document(value)
        emit(store.save(args.revision, document["entries"], document["dismissed"]))
    else:
        # Fail invalid selections before obtaining the task-root write lease.
        entries = store.check_snapshot(args.revision, value)
        with TaskManager(root) as core:
            emit(core.apply_task_glossary(args.job_id, expected_token=args.token,
                                          library_revision=args.revision, entries=entries))
    return 0


def export_reference_candidates(jobs_root, candidate, original, processed):
    """Explicit candidate copies never overwrite files or write into a task root."""
    import base64
    import hashlib
    import tempfile
    from yt2zh.file_publish import publish_file

    selected = {key: Path(os.path.abspath(Path(value).expanduser()))
                for key, value in (("original", original), ("processed", processed)) if value is not None}
    if len(set(selected.values())) != len(selected):
        raise ValueError("原始与处理候选必须导出到不同新路径")
    root = Path(jobs_root).resolve()
    payloads = {}
    for key, destination in selected.items():
        if (destination.is_relative_to(root) or destination.exists() or destination.is_symlink()
                or not destination.parent.is_dir()
                or any(part.is_symlink() for part in (destination.parent, *destination.parent.parents))):
            raise ValueError("候选导出须为任务根之外、无符号链接目录中的新路径")
        audio = candidate[key]
        data = base64.b64decode(audio["wav_base64"], validate=True)
        if not 0 < len(data) <= 2 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != audio["wav_sha256"]:
            raise ValueError("候选WAV校验失败")
        payloads[key] = data
    result = {}
    if selected:
        with tempfile.TemporaryDirectory(prefix="yt2zh-reference-preview-") as temporary:
            for key, destination in selected.items():
                source = Path(temporary) / (key + ".wav")
                source.write_bytes(payloads[key])
                result[key] = {**publish_file(source,destination), "wav_sha256":candidate[key]["wav_sha256"]}
    return result


def dispatch(args):
    try:
        if args.command=="serve": return args.func(args)
        if args.command=="run": return run(args)
        if args.command=="resume":
            args.source=None; args.job_id=args.job_id
            return run(args)
        if args.command=="doctor":
            from yt2zh.runtime import preflight
            report=preflight(options_from_args(args),probe=args.probe_local); emit(report); return 0 if report["ok"] else 2
        if args.command=="inspect": emit(media_inspection.inspect_local_media(args.source,args.output,root_for(args))); return 0
        if args.command=="glossary": return glossary_command(args)
        if args.command=="library": return library_command(args)
        if args.command=="reference":
            if (args.start_frame is None) != (args.end_frame is None):
                raise ValueError("参考起止帧必须同时提供")
            if args.start_frame is not None and not 0 <= args.start_frame < args.end_frame:
                raise ValueError("参考帧范围无效")
            if args.action in ("get", "inspect") and (args.confirm or any(value is not None for value in (
                    args.source,args.token,args.selection_token,args.text,args.recipe,args.preview_token,
                    args.export_original,args.export_processed))):
                raise ValueError("参考查询或检查不接受保存参数")
            if args.action=="get" and args.start_frame is not None:
                raise ValueError("参考配置查询不接受候选选区")
            if args.action=="inspect":
                selection = {} if args.start_frame is None else {"start_frame": args.start_frame,"end_frame": args.end_frame}
                emit(reference_audio.inspect_reference(args.value,**selection)); return 0
            if args.action in ("set", "process-preview", "process"):
                if (not args.source or args.start_frame is None
                        or not isinstance(args.token,str) or not re.fullmatch(r"[a-f0-9]{64}",args.token)
                        or not isinstance(args.selection_token,str) or not re.fullmatch(r"[a-f0-9]{64}",args.selection_token)
                        or (args.text is not None and len(args.text)>4096)):
                    raise ValueError("保存参考需要source、成对帧范围、token和selection-token")
            if args.action=="set" and (args.confirm or any(value is not None for value in (
                    args.recipe,args.preview_token,args.export_original,args.export_processed))):
                raise ValueError("set不接受处理、确认或候选导出参数")
            if args.action in ("process-preview", "process"):
                if not args.recipe:
                    raise ValueError("参考处理需要--recipe参数文件")
                if args.action=="process-preview" and (args.confirm or args.preview_token is not None):
                    raise ValueError("预览不接受保存确认参数")
                if args.action=="process" and (not args.confirm or not re.fullmatch(r"[a-f0-9]{64}",args.preview_token or "")
                        or args.export_original is not None or args.export_processed is not None):
                    raise ValueError("保存处理需要--preview-token和--confirm；候选导出仅用于预览")
                from yt2zh.reference_processing import validate_recipe
                processing_recipe = validate_recipe(read_json_file(args.recipe,4096))
            if args.action=="undo" and (not args.confirm or not re.fullmatch(r"[a-f0-9]{64}",args.token or "")
                    or args.start_frame is not None or any(value is not None for value in (
                        args.source,args.selection_token,args.text,args.recipe,args.preview_token,
                        args.export_original,args.export_processed))):
                raise ValueError("撤销仅接受--token和--confirm")
            args.job_id=args.value
        if args.command=="cache":
            from yt2zh.source_store import SourceStore
            store=SourceStore(args.sources_root)
            if args.action in ("pin","unpin"): getattr(store,args.action)(args.value); emit(store.status())
            elif args.action=="cleanup": emit(store.cleanup_execute(args.value))
            elif args.action=="cleanup-preview": emit(store.cleanup_preview())
            else: emit(getattr(store,args.action)())
            return 0
        repository=TaskRepository(root_for(args))
        if args.command=="jobs":
            if args.action in ("show","delete") and not args.job_id: raise ValueError("show/delete需要job_id")
            if args.action=="delete":
                with TaskManager(root_for(args)) as core:
                    emit(core.delete_record(args.job_id,keep_files=args.keep_files))
                return 0
            if args.keep_files: raise ValueError("--keep-files仅可用于jobs delete")
            emit(repository.list() if args.action=="list" else repository.read(args.job_id)); return 0
        record=repository.read(args.job_id); folder=root_for(args)/args.job_id
        if args.command=="reference" and args.action=="get":
            from yt2zh import reference_settings
            emit(reference_settings.get_settings(folder,record)); return 0
        if args.command=="reference" and args.action=="process-preview":
            from yt2zh.task_core import preview_reference_processing
            candidate = preview_reference_processing(repository,args.job_id,expected_token=args.token,
                source=args.source,start_frame=args.start_frame,end_frame=args.end_frame,text=args.text,
                selection_token=args.selection_token,recipe=processing_recipe)
            exports = export_reference_candidates(repository.root,candidate,args.export_original,args.export_processed)
            if exports: candidate = {**candidate,"exports":exports}
            emit(candidate); return 0
        if args.command=="quality": emit(quality.get_quality(folder,record["state"])); return 0
        if args.command == "review" and args.segments and args.action != "suggest-duration":
            raise ValueError("--segments 仅用于 suggest-duration")
        if args.command == "review" and args.action == "suggest-duration":
            if not re.fullmatch(r"[a-f0-9]{64}", args.revision or "") or args.edits or args.confirm:
                raise ValueError("建议短译需要已保存的 --revision；不能同时提交或确认译文")
            tokens = [value for item in (args.segments or []) for value in item.split(",")]
            if not 1 <= len(tokens) <= 20 or not all(re.fullmatch(r"[1-9][0-9]*", value) for value in tokens):
                raise ValueError("--segments 需要 1–20 个正整数编号")
            segment_ids = [int(value) for value in tokens]
            if len(set(segment_ids)) != len(segment_ids):
                raise ValueError("--segments 编号不能重复")
        if args.command=="review" and args.action=="get": emit(review.get_review(folder,record["state"])); return 0
        if args.command=="review" and args.action=="checkpoint": emit(repository.review_checkpoint(args.job_id)); return 0
        if args.command=="source-review":
            if args.action in {"structure-preview", "structure"}:
                if (args.edits or args.token or not args.operations
                        or not re.fullmatch(r"[a-f0-9]{64}", args.revision or "")
                        or args.translation_revision is None
                        or (args.translation_revision != "null" and not re.fullmatch(r"[a-f0-9]{64}", args.translation_revision))
                        or args.max_segment_id is None or not 1 <= args.max_segment_id <= 2147483647
                        or args.confirm != (args.action == "structure")):
                    raise ValueError("结构操作需要operations、原文/译文revision和max-segment-id；仅structure必须显式confirm")
                operations = read_json_file(args.operations, 2 * 1024 * 1024)
                translation_revision = None if args.translation_revision == "null" else args.translation_revision
                from yt2zh.source_structure import preview
                # Validate the complete candidate before taking write ownership;
                # save rechecks all three CAS bases under the mutation gate.
                proposed = preview(folder, args.revision, translation_revision,
                                   args.max_segment_id, operations, record["state"])
                if args.action == "structure-preview":
                    emit(proposed); return 0
                with TaskManager(root_for(args)) as core:
                    emit(core.save_source_structure(args.job_id, args.revision, translation_revision,
                                                    args.max_segment_id, operations)); return 0
            if args.operations is not None or args.max_segment_id is not None:
                raise ValueError("operations和max-segment-id仅用于结构操作")
            from yt2zh import source_review
            if args.action in {"checkpoint", "continue"}:
                if args.edits or args.revision or args.translation_revision is not None:
                    raise ValueError("检查点操作不能同时提交原文修订")
                if args.action == "checkpoint":
                    if args.token or args.confirm: raise ValueError("检查点查询不接受确认参数")
                    emit(repository.source_review_checkpoint(args.job_id)); return 0
                if not re.fullmatch(r"[a-f0-9]{64}", args.token or "") or not args.confirm:
                    raise ValueError("继续翻译需要--token和--confirm")
                with TaskManager(root_for(args)) as core:
                    core.confirm_source_review_checkpoint(args.job_id, args.token, True, synchronous=True)
                    value=result(core.get(args.job_id)); emit(value); return exit_for(value)
            if args.token or args.confirm:
                raise ValueError("--token和--confirm仅用于source-review continue")
            if args.action=="get":
                if args.edits or args.revision or args.translation_revision is not None:
                    raise ValueError("原文查询不接受写入参数")
                emit(source_review.get_source_review(folder,record["state"])); return 0
            if (not isinstance(args.revision,str) or not re.fullmatch(r"[a-f0-9]{64}",args.revision)
                    or args.translation_revision is None
                    or (args.translation_revision != "null" and not re.fullmatch(r"[a-f0-9]{64}",args.translation_revision))):
                raise ValueError("原文操作需要--revision与--translation-revision；尚无译文须显式传null")
            translation_revision=None if args.translation_revision=="null" else args.translation_revision
            if args.action=="set":
                if not args.edits: raise ValueError("保存原文需要--edits")
                source_items=read_json_file(args.edits,2 * 1024 * 1024)
            elif args.edits:
                raise ValueError("重新翻译不接受未保存的--edits")
        if args.command=="review" and args.action=="continue" and (not args.revision or not args.confirm):
            raise ValueError("继续需要--revision和--confirm")
        with TaskManager(root_for(args)) as core:
            if args.command=="reference":
                if args.action=="undo":
                    emit(core.undo_reference_processing(args.job_id,expected_token=args.token)); return 0
                if args.action=="process":
                    emit(core.save_reference_processing(args.job_id,expected_token=args.token,source=args.source,
                        start_frame=args.start_frame,end_frame=args.end_frame,text=args.text,selection_token=args.selection_token,
                        recipe=processing_recipe,preview_token=args.preview_token)); return 0
                emit(core.replace_reference(args.job_id,expected_token=args.token,source=args.source,
                    start_frame=args.start_frame,end_frame=args.end_frame,text=args.text,selection_token=args.selection_token)); return 0
            if args.command=="source-review":
                if args.action=="set":
                    emit(core.save_source_review(args.job_id,args.revision,translation_revision,source_items)); return 0
                core.retranslate_source(args.job_id,args.revision,translation_revision,synchronous=True)
                value=result(core.get(args.job_id));emit(value);return exit_for(value)
            if args.command=="review":
                if args.action == "suggest-duration":
                    emit(core.suggest_duration(args.job_id, args.revision, segment_ids))
                    return 0
                if args.action=="continue":
                    core.confirm_review_checkpoint(args.job_id,args.revision,True,synchronous=True)
                    value=result(core.get(args.job_id));emit(value);return exit_for(value)
                if not args.edits or not args.revision: raise ValueError("保存需要--edits和--revision")
                edits=read_json_file(args.edits, 2 * 1024 * 1024); emit(core.save_review(args.job_id,args.revision,edits)); return 0
            if args.command=="export":
                from yt2zh.file_publish import publish_file
                from yt2zh.stages.mux import outputs_from_artifact
                current=core.get_review(args.job_id)
                lease=core.export_review(args.job_id,current["revision"],current["result"]["token"],args.quality_token,args.acknowledge_warnings,args.destination)
                try:
                    outputs=outputs_from_artifact(folder)
                    relative=(outputs.video or outputs.audio) if args.artifact=="media" else getattr(outputs,args.artifact)
                    if not relative: raise ValueError("没有所选当前产物")
                    destination = Path(args.destination).expanduser().absolute()
                    core.guard_export_destination(destination)
                    emit(publish_file(folder/relative,destination,replace=args.replace)); return 0
                finally: core.release_read_lease(args.job_id,lease["lease_id"])
        raise ValueError("不支持的命令")
    except KeyboardInterrupt: emit({"error":{"code":"CANCELED"}}); return 130
    except (ValidationError,ValueError,TypeError): emit({"error":{"code":"CONFIG_INVALID","message":"参数或版本化配置无效，请检查配置与必填字段"}}); return 2
    except KeyError: emit({"error":{"code":"NOT_FOUND","message":"任务不存在"}}); return 2
    except (StageError,StorageError,review.ReviewError) as exc:
        emit({"error":{"code":exc.code,"message":str(exc)}})
        if exc.code in {"STORAGE_PLAN_CHANGED", "STORAGE_SOURCE_IN_USE"}:
            # Recovery contention has its own CLI contract; preserve the
            # existing failure exit for export/delete/input protection.
            return 3 if args.command == "library" and getattr(args, "action", None) == "restore" else 5
        return 3 if exc.code in ("JOB_BUSY","REVIEW_CONFLICT","SOURCE_REVIEW_CONFLICT","SOURCE_CHECKPOINT_CONFLICT","SOURCE_STRUCTURE_CONFLICT","REFERENCE_CONFLICT","REFERENCE_SELECTION_CHANGED","REFERENCE_SNAPSHOT_CHANGED","VOICE_REFERENCE_CHANGED","REFERENCE_PROCESSING_CONFLICT","REFERENCE_PROCESSING_BUSY","GLOSSARY_CONFLICT","GLOSSARY_TASK_CONFLICT","STORAGE_RESTORE_CONFLICT") else 4 if any(word in exc.code for word in ("QUALITY","NOT_CURRENT","ACKNOWLEDGE")) or exc.code in ("SOURCE_CHECKPOINT_UNAVAILABLE", "SOURCE_CHECKPOINT_NOT_READY", "SOURCE_CONFIRMATION_REQUIRED", "SOURCE_STRUCTURE_NOT_READY", "REFERENCE_PROCESSING_NOT_READY", "STORAGE_RECOVERY_UNAVAILABLE") else 2 if exc.code in ("GLOSSARY_INVALID", "SOURCE_STRUCTURE_INVALID", "REFERENCE_PROCESSING_INVALID", "STORAGE_RECOVERY_INVALID") else 5
    except (OSError,OmlxError) as exc: emit({"error":{"code":"EXECUTION_FAILED","message":"操作失败，未确认完成；请检查服务或文件状态"}}); return 5
