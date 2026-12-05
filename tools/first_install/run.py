"""Verify the user's source build in a disposable, hosted macOS GUI session."""
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HOME = Path.home()
APP = HOME / "Applications/yt2zh.app"
RECEIPTS = ROOT / "build/first-install-receipts"
UI_BUILD = ROOT / "build/native/first-install"
DERIVED = UI_BUILD / "DerivedData"


def receipt(name, **fields):
    RECEIPTS.mkdir(parents=True, exist_ok=True)
    with (RECEIPTS / (name + ".json")).open("x") as file:
        json.dump(dict(commit=os.environ["GITHUB_SHA"], **fields), file, indent=2)
        file.write("\n")


def run(args, **options):
    return subprocess.run([str(arg) for arg in args], check=True, **options)


def pristine(phase):
    roots = [
        HOME / ".yt2zh/jobs", HOME / "Library/Application Support/yt2zh/models",
        HOME / ".omlx/models", HOME / ".lmstudio/models", HOME / ".cache/lm-studio/models",
        HOME / ".mlx-serve/models", HOME / ".cache/huggingface/hub",
        HOME / ".unsloth/studio/cache/huggingface/hub",
    ]
    files = [
        APP, Path("/Applications/yt2zh.app"),
        HOME / "Library/Preferences/com.yt2zh.app.plist",
        HOME / "Library/Application Support/oMLX/base-path",
    ]
    populated = [str(p) for p in roots if p.exists() and (not p.is_dir() or any(p.iterdir()))]
    present = [str(p) for p in files if p.exists() or p.is_symlink()]
    overrides = sorted(k for k in os.environ if k.startswith(("YT2ZH_", "OMLX_", "HF_HOME",
                                                               "HF_HUB_CACHE", "UNSLOTH_")))
    if populated or present or overrides:
        raise RuntimeError(f"Fresh account required: {populated + present + overrides}")
    receipt(phase, macOS=platform.mac_ver()[0], arch=platform.machine(),
            existing_app=False, existing_preferences=False, populated_model_or_job_roots=0)


def install():
    source = ROOT / "app/build/Build/Products/Release/yt2zh.app"
    identifier = run(["/usr/libexec/PlistBuddy", "-c", "Print CFBundleIdentifier",
                      source / "Contents/Info.plist"], text=True, capture_output=True).stdout.strip()
    if identifier != "com.yt2zh.app":
        raise ValueError("Expected the Release bundle identifier")
    APP.parent.mkdir(exist_ok=True)
    run(["ditto", source, APP])
    run(["codesign", "--verify", "--deep", "--strict", APP])
    signature = run(["codesign", "-dv", "--verbose=4", APP], text=True, capture_output=True).stderr
    signature_hash = re.search(r"^CDHash=([0-9a-f]+)$", signature, re.M)
    if not signature_hash or "Signature=adhoc" not in signature:
        raise ValueError("Expected the locally signed source build")
    receipt("installed", identifier=identifier, location="~/Applications/yt2zh.app",
            cdhash=signature_hash.group(1), signing="ad-hoc local source build")


def seed_movie(folder):
    video, captions = folder / "Color bars.mp4", folder / "captions.srt"
    tools = APP / "Contents/Resources/python-runtime/bin"
    run([tools / "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
         "-f", "lavfi", "-i", "smptebars=size=640x360:rate=24", "-f", "lavfi",
         "-i", "sine=frequency=440:sample_rate=48000", "-t", "12", "-c:v", "mpeg4",
         "-q:v", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", video])
    probe = run([tools / "ffprobe", "-v", "error", "-show_streams", "-of", "json", video],
                text=True, capture_output=True)
    streams = json.loads(probe.stdout)["streams"]
    if sorted(s["codec_type"] for s in streams) != ["audio", "video"]:
        raise ValueError("The fixture must retain both real audio and video streams")
    captions.write_text("1\n00:00:00,000 --> 00:00:11,500\nColor bars.\n")
    jobs = HOME / ".yt2zh/jobs"
    args = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)",
            tools / "python3", "-I", "-B", "-m", "yt2zh.cli", "run", video, "--config",
            ROOT / "docs/examples/local-dual-service.json", "--output", "mp4",
            "--subtitle-input", captions, "--review-before-translate", "--out", jobs]
    result = subprocess.run([str(arg) for arg in args], capture_output=True, timeout=120, text=True)
    files = list(jobs.glob("*/job.json"))
    if result.returncode != 4 or len(files) != 1:
        raise RuntimeError(f"Fixture import failed ({result.returncode}): {result.stderr[-2000:]}")
    job = json.loads(files[0].read_text())
    if not (job["state"] == "awaiting_review" and job["stages"]["download"] == "done"
            and job["stages"]["translate"] == "pending" and not job["options"]["mock"]
            and (files[0].parent / "01_source.mp4").is_file()
            and not (files[0].parent / "request_attempts.json").exists()):
        raise ValueError("The actual imported job must hold before inference with its media present")
    receipt("movie", seconds=12, codecs=[s["codec_name"] for s in streams],
            source="generated SMPTE bars and audio", requests=0, job_state=job["state"])


def seed_model_choices():
    # The disposable account was checked before installing. These tiny packages
    # exercise role inspection and selection only. No tensor is used for inference.
    root = HOME / "Library/Application Support/yt2zh/models"
    root.mkdir(parents=True, exist_ok=True)
    for index, name in enumerate(("Index-Translate-9B-oQ4", "Index-Translate-9B", "Index-Translate-9B-MLX-mxfp8")):
        directory = root / name
        directory.mkdir()
        config = {"model_type": "qwen3_5", "architectures": ["Qwen3_5ForConditionalGeneration"]}
        (directory / "config.json").write_text(json.dumps(config))
        (directory / "tokenizer_config.json").write_text('{"chat_template":"{{ messages[0].content }}"}')
        if index < 2:
            (directory / "tokenizer.json").write_text('{"model":{"type":"BPE","vocab":{}}}')
        tensors = {key: {"dtype": "I8", "shape": [1], "data_offsets": [i, i + 1]}
                   for i, key in enumerate(("model.embed_tokens.weight", "model.layers.0.test.weight"))}
        header = json.dumps(tensors).encode()
        (directory / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + bytes((index, index)))


def verify():
    if not (RECEIPTS / "before-build.json").is_file():
        raise ValueError("Missing pre-build account check")
    pristine("before-install")
    install()
    run([sys.executable, "-B", ROOT / "tools/compiler_cache_retention.py", "run-native",
         "--owner", UI_BUILD, "--derived-data", DERIVED, "--", sys.executable, "-B", __file__, "ui"])


def verify_ui():
    run([sys.executable, "-B", ROOT / "tools/compiler_cache_retention.py", "verify-native-lease",
         "--derived-data", DERIVED], pass_fds=(json.loads(os.environ["YT2ZH_COMPILER_CACHE_LEASE"])["fd"],))
    directory = Path(tempfile.mkdtemp(prefix="first-install-", dir=os.environ["RUNNER_TEMP"]))
    project = directory / "harness"
    shutil.copytree(ROOT / "tools/first_install", project)
    (project / "installed-app-path.txt").write_text(str(APP.resolve(strict=True)))
    run(["xcodegen", "generate", "--spec", project / "project.yml", "--project", project])
    common = ["xcodebuild", "-scheme", "FirstInstall", "-project", project / "FirstInstall.xcodeproj",
              "-destination", "platform=macOS,arch=arm64", "-parallel-testing-enabled", "NO",
              "-derivedDataPath", DERIVED, "-test-timeouts-enabled", "YES",
              "-maximum-test-execution-time-allowance", "420"]
    run(common + ["build-for-testing"])
    for name, method in (("guide", "testFirstLaunchWithNoModels"),
                         ("playback", "testInstalledAppPlaysLocalMovieMuted"),
                         ("models", "testSystemAndChangingModelWeights")):
        if name == "playback":
            seed_movie(directory)
        if name == "models":
            seed_model_choices()
        run(["/usr/bin/open", "-a", APP])
        cmd = common + ["test-without-building", "-only-testing:FirstInstallTests/FirstInstallTests/" + method,
                        "-resultBundlePath", directory / (name + ".xcresult")]
        markers = []
        with subprocess.Popen([str(arg) for arg in cmd], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as proc:
            for line in proc.stdout:
                print(line, end="", flush=True)
                match = re.search(r"FIRST_INSTALL ((?:role|manual_links|colored_samples|paused_seconds|system_resources|model_choices)=.*)$", line)
                if match:
                    markers.append(match[1].strip())
            code = proc.wait()
        # xcresult is authoritative, including failures during launch or installation.
        # Also require one test to prevent an empty filter reporting green.
        summary = run(["xcrun", "xcresulttool", "get", "test-results", "summary", "--path",
                       directory / (name + ".xcresult")], capture_output=True, text=True)
        counts = json.loads(summary.stdout)
        passed = code == 0 and counts.get("passedTests") == 1 and counts.get("failedTests") == 0
        receipt(name, test=method, passed=passed, xcode_exit=code,
                passed_tests=counts.get("passedTests"), failed_tests=counts.get("failedTests"),
                observations=markers)
        if not passed:
            raise RuntimeError(f"{method} did not pass")


def main():
    # This verifier owns this fresh account for one workflow run. Never write a
    # fixture into an existing developer's task store or traverse private jobs.
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or platform.system() != "Darwin" or platform.machine() != "arm64"):
        raise ValueError("Requires a disposable GitHub-hosted Apple silicon Mac")
    if sys.argv[1:] == ["before-build"]:
        pristine("before-build")
    elif sys.argv[1:] == ["verify"]:
        verify()
    elif sys.argv[1:] == ["ui"]:
        verify_ui()
    else:
        raise ValueError("Expected before-build or verify")


if __name__ == "__main__":
    main()
