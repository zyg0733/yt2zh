#!/usr/bin/env bash
# sign_notarize.sh — 由内向外递归签名 + notarytool 公证 + stapler（按 R3 §4 清单）
#
# 前置环境变量：
#   DEVELOPER_ID_APPLICATION  例："Developer ID Application: Your Name (TEAMID)"
#   NOTARY_PROFILE            notarytool keychain profile 名
#                             （xcrun notarytool store-credentials 预先创建）
# 用法：CONFIG=Release ./scripts/sign_notarize.sh
set -euo pipefail
cd "$(dirname "$0")/.."

[[ "$(uname -s)" == Darwin ]] || { echo "NOT_RUN: signing requires macOS" >&2; exit 2; }
CONFIG="${CONFIG:-Release}"
[[ "$CONFIG" == Release ]] || { echo "Only Release may enter distribution signing" >&2; exit 2; }
APP="build/Build/Products/$CONFIG/yt2zh.app"
IDENTITY="${DEVELOPER_ID_APPLICATION:?请设置 DEVELOPER_ID_APPLICATION}"
NOTARY_PROFILE="${NOTARY_PROFILE:?请设置 NOTARY_PROFILE}"
[[ "$IDENTITY" == "Developer ID Application: "* ]] || { echo "正式签名需要 Developer ID Application identity" >&2; exit 2; }

# Runtime validation resolves its root, so reject linked ancestors before it can
# follow an alias into a published App or shared runtime and signing mutates it.
for path in build build/Build build/Build/Products "build/Build/Products/$CONFIG" \
    "$APP" "$APP/Contents" "$APP/Contents/Resources" \
    "$APP/Contents/Resources/python-runtime" "$APP/Contents/Resources/alignment-runtime"; do
    [[ ! -L "$path" ]] || { echo "签名前拒绝链接路径：$path" >&2; exit 1; }
done
[ -d "$APP" ] || { echo "找不到 $APP，先 CONFIG=$CONFIG ./scripts/build_app.sh"; exit 1; }

sign() {
    # -o runtime: Hardened Runtime；--timestamp: 安全时间戳；禁用 --deep（R3 §4）
    codesign --force --options runtime --timestamp \
        --entitlements yt2zh/yt2zh.entitlements \
        --sign "$IDENTITY" "$1"
}

RUNTIME="$APP/Contents/Resources/python-runtime"
ALIGNMENT_RUNTIME="$APP/Contents/Resources/alignment-runtime"
# A missing/invalid runtime is a release failure, never a warning.
"${BUILD_PYTHON:-python3}" ../tools/runtime_bundle.py check "$RUNTIME" --native --source ../pipeline/yt2zh
"${BUILD_PYTHON:-python3}" ../tools/alignment_runtime_supply.py check "$ALIGNMENT_RUNTIME" --native --source ../pipeline/yt2zh

# ── 1. 由内向外：python-runtime 内所有 .so / .dylib / 可执行文件 ──
# 关于 com.apple.security.cs.disable-library-validation（当前不需要，勿随手加）：
#   Hardened Runtime 默认只允许加载「同一团队/Apple 签名」的动态库。本脚本会把
#   python-runtime 内全部 .so/.dylib 用我们自己的 Developer ID 重签（见下），
#   与主 App 同队，故 library validation 天然通过，无需该 entitlement。
#   只有将来引入「无法用本证书重签」的第三方签名二进制（如第三方闭源插件、
#   用户自行安装的 wheels 热加载）时，才需要在 yt2zh.entitlements 中追加
#   com.apple.security.cs.disable-library-validation —— 它会削弱防护面，
#   且公证时 Apple 会额外审查，非必要不启用。
"${BUILD_PYTHON:-python3}" ../tools/macho_runtime.py sign "$RUNTIME" \
    --identity "$IDENTITY" --deno-entitlements ../runtime/deno.entitlements
"${BUILD_PYTHON:-python3}" ../tools/macho_runtime.py sign "$ALIGNMENT_RUNTIME" \
    --identity "$IDENTITY" --deno-entitlements ../runtime/deno.entitlements

# ── 2. Frameworks / Helpers（Sparkle XPC 等若引入需单独签，置于此层）──
if [ -d "$APP/Contents/Frameworks" ]; then
    echo "==> 签名 Frameworks"
    find "$APP/Contents/Frameworks" -depth \( -name '*.framework' -o -name '*.dylib' \) -print0 \
        | while IFS= read -r -d '' f; do sign "$f"; done
fi

# Code signing changes binary bytes. Refresh the manifest before signing .app resources.
"${BUILD_PYTHON:-python3}" ../tools/runtime_bundle.py seal "$RUNTIME"
"${BUILD_PYTHON:-python3}" ../tools/alignment_runtime_supply.py seal "$ALIGNMENT_RUNTIME" --source ../pipeline/yt2zh
"${BUILD_PYTHON:-python3}" ../tools/runtime_bundle.py check "$RUNTIME" --native --source ../pipeline/yt2zh

# ── 3. .app 本体 ──
echo "==> 签名 .app 本体"
sign "$APP"

echo "==> 校验签名"
codesign --verify --deep --strict --verbose=2 "$APP"
"${BUILD_PYTHON:-python3}" ../tools/runtime_bundle.py check "$RUNTIME" --native --source ../pipeline/yt2zh
"${BUILD_PYTHON:-python3}" ../tools/alignment_runtime_supply.py check "$ALIGNMENT_RUNTIME" --native --source ../pipeline/yt2zh

# ── 4. 公证 ──
echo "==> 打包并提交公证"
WORK=$(mktemp -d "build/notarize.XXXXXXXX")
trap 'echo "公证未完成；现场保留：$WORK" >&2' ERR
ZIP="$WORK/yt2zh-$CONFIG-notarize.zip"
ditto -c -k --keepParent "$APP" "$ZIP"
xcrun notarytool submit "$ZIP" --keychain-profile "$NOTARY_PROFILE" --wait --output-format plist > "$WORK/notary-result.plist"
STATUS=$(/usr/libexec/PlistBuddy -c "Print status" "$WORK/notary-result.plist")
[[ "$STATUS" == Accepted ]] || { echo "公证未接受，保留响应与归档：$WORK" >&2; exit 1; }

echo "==> stapler 装订公证票据"
xcrun stapler staple "$APP"
xcrun stapler validate "$APP"

echo "==> Gatekeeper 评估"
spctl --assess --type execute --verbose "$APP"
trap - ERR

echo "==> 完成：$APP 已签名并公证"
