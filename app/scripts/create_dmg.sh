#!/usr/bin/env bash
# Formal distribution only; developer test Apps are supplied separately.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

[[ "$(uname -s)" == Darwin ]] || { echo "NOT_RUN: DMG distribution requires macOS" >&2; exit 2; }
CONFIG="${CONFIG:-Release}"
[[ "$CONFIG" == Release ]] || { echo "Only Release may enter distribution packaging" >&2; exit 2; }
IDENTITY="${DEVELOPER_ID_APPLICATION:?请设置 DEVELOPER_ID_APPLICATION}"
NOTARY_PROFILE="${NOTARY_PROFILE:?请设置 NOTARY_PROFILE}"
[[ "$IDENTITY" == "Developer ID Application: "* ]] || { echo "Formal packaging requires a Developer ID Application identity" >&2; exit 2; }
APP="build/Build/Products/$CONFIG/yt2zh.app"
[[ -d "$APP" && ! -L "$APP" && ! -L build ]] || { echo "需要真实且已完成签名的 Release App：$APP" >&2; exit 1; }
VERSION=$(/usr/libexec/PlistBuddy -c "Print CFBundleShortVersionString" "$APP/Contents/Info.plist")
[[ "$VERSION" =~ ^[0-9]+(\.[0-9]+){1,3}$ ]] || { echo "App版本缺失或不是有效数字版本" >&2; exit 1; }
DMG="build/yt2zh-$VERSION.dmg"
[[ ! -e "$DMG" && ! -L "$DMG" ]] || { echo "保留已有产物，不覆盖：$DMG" >&2; exit 1; }

# An App must be signed, stapled and accepted before image creation.
codesign --verify --deep --strict --verbose=2 "$APP"
xcrun stapler validate "$APP"
spctl --assess --type execute --verbose "$APP"

WORK=$(mktemp -d "build/dmg.XXXXXXXX")
failed() { echo "DMG未发布；失败现场保留：$WORK" >&2; }
trap failed ERR
mkdir "$WORK/payload"
ditto "$APP" "$WORK/payload/yt2zh.app"
ln -s /Applications "$WORK/payload/Applications"
codesign --verify --deep --strict --verbose=2 "$WORK/payload/yt2zh.app"
CANDIDATE="$WORK/candidate.dmg"
hdiutil create -volname yt2zh -srcfolder "$WORK/payload" -format UDZO "$CANDIDATE"
hdiutil verify "$CANDIDATE"
codesign --force --timestamp --sign "$IDENTITY" "$CANDIDATE"
codesign --verify --strict --verbose=2 "$CANDIDATE"
xcrun notarytool submit "$CANDIDATE" --keychain-profile "$NOTARY_PROFILE" --wait --output-format plist > "$WORK/notary-result.plist"
STATUS=$(/usr/libexec/PlistBuddy -c "Print status" "$WORK/notary-result.plist")
[[ "$STATUS" == Accepted ]] || { echo "公证未接受，保留响应与候选：$WORK" >&2; exit 1; }
xcrun stapler staple "$CANDIDATE"
xcrun stapler validate "$CANDIDATE"
spctl --assess --type open --context context:primary-signature --verbose "$CANDIDATE"

# link(2) is exclusive on this filesystem; never replace a late destination.
link "$CANDIDATE" "$DMG"
trap - ERR
rm -rf "$WORK"
echo "==> 已验证签名、公证、装订与Gatekeeper的DMG：$DMG"
