#!/bin/zsh

setopt err_exit no_unset pipe_fail
cd "${0:A:h}"

DEVELOPER="$(xcode-select -p)"
JOBS=()
MACOS_CACHE="/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld/dyld_shared_cache_$(uname -m | sed 's/arm64/arm64e/')"
WORK="$(mktemp -d -t runtime-headers)"
trap 'kill $JOBS 2>/dev/null || true; rm -rf "$WORK"' EXIT

fail() {
	echo -e "\033[1;31m$1\033[0m" >&2
	exit 1
}

# Prints the root of the simulator runtime that matches the selected Xcode, or of the newest one if there is no such runtime.
# The builds of betas end with a lowercase letter, and have higher numbers than the release
runtimeRoot() {
	PLATFORM="$1"
	SDK_VER="$(xcrun --sdk "$2" --show-sdk-version)"

	xcrun simctl list runtimes -j | jq -r --arg platform "$PLATFORM" --arg sdk "$SDK_VER" '
		[.runtimes[] | select(.platform == $platform and .isAvailable)]
		| sort_by([(.version == $sdk or (.version | startswith($sdk + "."))), (.version | split(".") | map(tonumber)), (.buildversion | test("[a-z]$") | not), .buildversion])
		| last | .runtimeRoot // empty'
}

simulator() {
	NAME="$1"
	ROOT="$2"
	PLATFORM_LIBRARY="$DEVELOPER/Platforms/$3.platform/Developer/Library"

	echo -e "\033[1;34mProcessing $NAME: $ROOT\033[0m"
	"$WORK/header-dump" --cache "$ROOT/System/Library/Caches/com.apple.dyld/dyld_sim_shared_cache_arm64" --root "$ROOT" --arch arm64 --arch x86_64 \
		--dir /System/Library/Frameworks "$WORK/$NAME/Frameworks" \
		--dir /System/Library/PrivateFrameworks "$WORK/$NAME/PrivateFrameworks" \
		--dir /System/Library/SubFrameworks "$WORK/$NAME/SubFrameworks" \
		--dir /System/Library/AccessibilityBundles "$WORK/$NAME/AccessibilityBundles" \
		--dir /usr/lib "$WORK/$NAME/usr/lib" \
		--dir /usr/lib/system "$WORK/$NAME/usr/lib" \
		--tree /usr/libexec "$WORK/$NAME/usr/libexec" \
		--dylibs /System/Library/Frameworks "$WORK/$NAME/Frameworks" \
		--dylibs /System/Library/PrivateFrameworks "$WORK/$NAME/PrivateFrameworks" \
		--dylibs /System/Library/AccessibilityBundles "$WORK/$NAME/AccessibilityBundles" \
		--dylibs /Developer/Library/Frameworks/StoreKitTest.framework "$WORK/$NAME/Developer/Frameworks/StoreKitTest.framework" \
		--dylibs /usr/lib "$WORK/$NAME/usr/lib"

	# The libraries for GPU capture come with the platform of the device
	GPU_TOOLS=()
	for DIRECTORY in "$DEVELOPER/Platforms/${3/Simulator/OS}.platform/Developer/Library"/GPUTools*(N/) ; do
		GPU_TOOLS+=(--tree "$DIRECTORY" "$WORK/$NAME/Developer/${DIRECTORY:t}")
	done

	"$WORK/header-dump" --arch arm64 --arch x86_64 \
		--tree "$PLATFORM_LIBRARY" "$WORK/$NAME/Developer" \
		--tree "$PLATFORM_LIBRARY/../usr" "$WORK/$NAME/Developer/usr" \
		$GPU_TOOLS
}

macOS() {
	PLATFORM_LIBRARY="$DEVELOPER/Platforms/MacOSX.platform/Developer/Library"

	echo -e "\033[1;34mProcessing macOS: $MACOS_CACHE\033[0m"
	"$WORK/header-dump" --cache "$MACOS_CACHE" \
		--dir /System/Library/Frameworks "$WORK/macOS/Frameworks" \
		--dir /System/Library/PrivateFrameworks "$WORK/macOS/PrivateFrameworks" \
		--dir /System/Library/SubFrameworks "$WORK/macOS/SubFrameworks" \
		--dir /usr/lib "$WORK/macOS/usr/lib" \
		--dir /usr/lib/system "$WORK/macOS/usr/lib" \
		--dir /System/iOSSupport/System/Library/Frameworks "$WORK/macOS/iOSSupport/Frameworks" \
		--dir /System/iOSSupport/System/Library/PrivateFrameworks "$WORK/macOS/iOSSupport/PrivateFrameworks" \
		--dir /System/iOSSupport/System/Library/AccessibilityBundles "$WORK/macOS/iOSSupport/AccessibilityBundles" \
		--dylibs /System/Library/Frameworks "$WORK/macOS/Frameworks" \
		--dylibs /System/Library/PrivateFrameworks "$WORK/macOS/PrivateFrameworks" \
		--dylibs /System/Library/Accessibility "$WORK/macOS/Accessibility" \
		--dylibs /usr/lib "$WORK/macOS/usr/lib" \
		--dylibs /System/iOSSupport/System/Library/Frameworks "$WORK/macOS/iOSSupport/Frameworks" \
		--dylibs /System/iOSSupport/System/Library/PrivateFrameworks "$WORK/macOS/iOSSupport/PrivateFrameworks" \
		--dylibs /System/iOSSupport/System/Library/AccessibilityBundles "$WORK/macOS/iOSSupport/AccessibilityBundles" \
		--dylibs /System/Developer/Library "$WORK/macOS/System/Developer/Library" \
		--dylibs /Library/Apple/System/Library/PrivateFrameworks "$WORK/macOS/Library/Apple/System/Library/PrivateFrameworks"

	# The panes of System Settings are extensions among many others, and the older ones are preference panes
	SETTINGS=()
	for EXTENSION in /System/Library/ExtensionKit/Extensions/*.appex ; do
		POINT="$(plutil -extract EXAppExtensionAttributes.EXExtensionPointIdentifier raw "$EXTENSION/Contents/Info.plist" 2>/dev/null || true)"
		[[ "$POINT" == com.apple.Settings.extension.ui || "$POINT" == com.apple.extensionkit.app-extension-settings ]] || continue
		SETTINGS+=(--tree "$EXTENSION" "$WORK/macOS/ExtensionKit/Extensions/${EXTENSION:t}")
	done

	"$WORK/header-dump" \
		--tree /usr/libexec "$WORK/macOS/usr/libexec" \
		--tree /System/Library/PreferencePanes "$WORK/macOS/PreferencePanes" \
		$SETTINGS

	"$WORK/header-dump" \
		--tree "$PLATFORM_LIBRARY" "$WORK/macOS/Developer" \
		--tree "$PLATFORM_LIBRARY/../usr" "$WORK/macOS/Developer/usr" \
		--tree "$PLATFORM_LIBRARY/../iOSSupport/Library" "$WORK/macOS/Developer/iOSSupport" \
		--tree "$PLATFORM_LIBRARY/../iOSSupport/usr" "$WORK/macOS/Developer/iOSSupport/usr"
}

xcode() {
	CONTENTS="${DEVELOPER:h}"
	LOCATIONS=()
	for DIRECTORY in Applications Frameworks PlugIns SharedFrameworks SystemFrameworks ; do
		LOCATIONS+=(--tree "$CONTENTS/$DIRECTORY" "$WORK/Xcode/$DIRECTORY")
	done
	for DIRECTORY in Library System Toolchains usr ; do
		LOCATIONS+=(--tree "$DEVELOPER/$DIRECTORY" "$WORK/Xcode/Developer/$DIRECTORY")
	done
	LOCATIONS+=(--tree /Library/Developer/PrivateFrameworks "$WORK/Xcode/Library/Developer/PrivateFrameworks") # Installed by Xcode

	echo -e "\033[1;34mProcessing Xcode: $CONTENTS\033[0m"
	"$WORK/header-dump" $LOCATIONS
}

# Declares what SwiftUI exports without having it in its public interface, as a module that can be imported next to SwiftUI
swiftUI() {
	CACHE="$1"
	VERSIONED="$2"
	LIBRARY_VERSION="$3"
	SDKS=()
	for SDK in ${@:4} ; do
		SDKS+=("$(xcrun --sdk "$SDK" --show-sdk-path)")
	done
	TRIPLE="arm64-apple-$VERSIONED$(xcrun --sdk "$4" --show-sdk-version)"
	MODULE="$WORK/Swift/SwiftUIPrivate.swiftmodule"

	"$WORK/header-dump" --cache "$CACHE" \
		--swift "/System/Library/Frameworks/SwiftUI.framework/${LIBRARY_VERSION}SwiftUI" \
		--swift "/System/Library/Frameworks/SwiftUICore.framework/${LIBRARY_VERSION}SwiftUICore" > "$WORK/$VERSIONED.tsv"

	if [[ "$4" == *simulator ]]; then
		xcrun python3 header-dump/swift-interface.py "$WORK/$VERSIONED.tsv" "${(j.:.)SDKS}" "$TRIPLE-simulator" "$MODULE/arm64-apple-$VERSIONED-simulator.swiftinterface"
		sed '1,2s/-simulator / /' "$MODULE/arm64-apple-$VERSIONED-simulator.swiftinterface" > "$MODULE/arm64-apple-$VERSIONED.swiftinterface"
	else
		xcrun python3 header-dump/swift-interface.py "$WORK/$VERSIONED.tsv" "${(j.:.)SDKS}" "$TRIPLE" "$MODULE/arm64-apple-$VERSIONED.swiftinterface"
	fi
}

createTag() {
	git tag "$1_$(echo $2 | tr ' ' '_')"
}

IOS_ROOT="$(runtimeRoot iOS iphonesimulator)"
WATCHOS_ROOT="$(runtimeRoot watchOS watchsimulator)"
TVOS_ROOT="$(runtimeRoot tvOS appletvsimulator)"
[[ -n "$IOS_ROOT" && -n "$WATCHOS_ROOT" && -n "$TVOS_ROOT" ]] || fail "The iOS, watchOS and tvOS simulator runtimes must all be installed (Xcode > Settings > Components)."

XCODE_VER="$(xcodebuild -version | sed -n 's/^Xcode //p')"
MACOS_VER="$(sw_vers -productVersion)"
IOS_VER="$(xcrun --sdk iphonesimulator --show-sdk-version)"
vared -p "Xcode: " XCODE_VER
vared -p "macOS: " MACOS_VER
vared -p "iOS: " IOS_VER

SWIFT_LIBRARIES="$DEVELOPER/Toolchains/XcodeDefault.xctoolchain/usr/lib"
xcrun --sdk macosx clang++ -std=c++20 -O2 -Wall -fobjc-arc header-dump/main.mm -framework Foundation -L "$SWIFT_LIBRARIES" -lswiftDemangle -rpath "$SWIFT_LIBRARIES" -o "$WORK/header-dump"

simulator iOS "$IOS_ROOT" iPhoneSimulator
simulator watchOS "$WATCHOS_ROOT" WatchSimulator
simulator tvOS "$TVOS_ROOT" AppleTVSimulator
macOS
xcode

echo -e "\033[1;34mProcessing SwiftUI\033[0m"
SIMULATOR_CACHE="System/Library/Caches/com.apple.dyld/dyld_sim_shared_cache_arm64"
swiftUI "$IOS_ROOT/$SIMULATOR_CACHE" ios "" iphonesimulator iphoneos & JOBS+=($!)
swiftUI "$WATCHOS_ROOT/$SIMULATOR_CACHE" watchos "" watchsimulator watchos & JOBS+=($!)
swiftUI "$TVOS_ROOT/$SIMULATOR_CACHE" tvos "" appletvsimulator appletvos & JOBS+=($!)
swiftUI "$MACOS_CACHE" macos Versions/A/ macosx & JOBS+=($!)
for JOB in $JOBS ; do
	wait $JOB || fail "SwiftUI's hidden declarations could not be generated."
done

# Only replace the previous headers once everything was generated
for NAME in iOS watchOS tvOS macOS Xcode Swift ; do
	rm -fr "$NAME"
	mv "$WORK/$NAME" "$NAME"
done

git add -A
git commit -q -m "macOS $MACOS_VER, Xcode $XCODE_VER (iOS, tvOS, iOSSupport, watchOS $IOS_VER)"

createTag "Xcode" "$XCODE_VER"
createTag "macOS" "$MACOS_VER"
