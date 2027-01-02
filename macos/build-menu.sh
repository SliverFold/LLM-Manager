#!/bin/sh
# Run from the repo root. Keep builds separate and never replace an installed app.
set -eu
build=$(mktemp -d "${TMPDIR:-/tmp}/llm-menu.XXXXXXXX")
app="$build/LLM Manager Menu.app"
swiftc -swift-version 6 -warnings-as-errors -D MENU_TESTS \
    macos/Hardware.swift macos/MenuBar.swift macos/MenuTests.swift -o "$build/tests"
"$build/tests"
mkdir -p "$app/Contents/MacOS"
plutil -lint macos/Info.plist
cp macos/Info.plist "$app/Contents/"
swiftc -swift-version 6 -warnings-as-errors -O \
    macos/Hardware.swift macos/MenuBar.swift -o "$app/Contents/MacOS/ManagerMenu"
codesign --sign - "$app"
codesign --verify --strict "$app"
"$app/Contents/MacOS/ManagerMenu" --check
printf 'Local build: %s\n' "$app"
