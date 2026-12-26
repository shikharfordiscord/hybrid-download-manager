#!/usr/bin/env bash
# bundle_app.sh — Builds a standalone macOS .app bundle for HyDownload
set -e

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$DIR"

echo "=============================================="
echo " Packaging HyDownload for macOS      "
echo "=============================================="

if [ -z "$VIRTUAL_ENV" ] && [ -f venv/bin/activate ]; then
  source venv/bin/activate
fi
mkdir -p build/v4 dist-v4
stage="$(mktemp -d "$DIR/build/v4/staging.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
python packaging/make_icon.py "$stage"
# 3. Stage bundled binaries (aria2c and 7zz)
cp -f "$(which aria2c)" "$stage"/aria2c
cp -f "$(which 7zz)" "$stage"/7zz
chmod -R u+w "$stage"
chmod +x "$stage"/*

echo "✓ Staged aria2c and 7zz binaries"

# 4. Build standalone .app with PyInstaller
# Note: We exclude QtQuick and QtQml to avoid macOS QtQuickControls2 framework symlink conflicts
# since our UI is purely native QWidget-based (PyQt6.QtWidgets).
python -m PyInstaller --distpath "$DIR/dist-v4" --workpath "$DIR/build/v4" \
  --icon "$stage/HyDownload.icns" \
  --add-data "THIRD_PARTY.md:." --add-data "LICENSE:." \
  --noconfirm \
  --onedir \
  --windowed \
  --name "HyDownload" \
  --osx-bundle-identifier "com.hydownload.managers" \
  --add-data "$stage/aria2c:bin" \
  --add-data "$stage/7zz:bin" \
  --add-data "extension:extension" \
  --add-data "styles.qss:." \
  --exclude-module PyQt6.QtQuick \
  --exclude-module PyQt6.QtQuickWidgets \
  --exclude-module PyQt6.QtQml \
  --exclude-module PyQt6.QtQmlModels \
  --collect-all aria2p \
  main.py

APP_PATH="dist-v4/HyDownload.app"
FW_DIR="$APP_PATH/Contents/Frameworks"
RES_DIR="$APP_PATH/Contents/Resources"
RES_BIN="$RES_DIR/bin"
FW_BIN="$FW_DIR/bin"

# 5. Ensure binaries are accessible via Contents/Frameworks/bin (and Contents/Resources/bin)
mkdir -p "$FW_BIN"
cp -f "$stage"/aria2c "$FW_BIN/aria2c"
cp -f "$stage"/7zz "$FW_BIN/7zz"
chmod +x "$FW_BIN"/*

if [ -L "$RES_BIN" ]; then
  # PyInstaller symlinks Contents/Resources/bin -> ../Frameworks/bin; keep it intact
  true
else
  mkdir -p "$RES_BIN"
  cp -f "$stage"/aria2c "$RES_BIN/aria2c"
  cp -f "$stage"/7zz "$RES_BIN/7zz"
  chmod +x "$RES_BIN"/*
fi

# 5b. Bundle and relocate all Homebrew /usr/local dynamic libraries recursively
#     so the .app runs on a clean Mac with no Homebrew installed.
relocate_deps() {
  local target="$1"
  local rel_prefix="$2"

  chmod u+w "$target"

  # Collect non-system deps (/opt/homebrew, /usr/local, or @rpath matching FW_DIR)
  local deps
  deps="$(otool -L "$target" | tail -n +2 | awk '{print $1}' | grep -E '^(/opt/homebrew/|/usr/local/|@rpath/)' || true)"

  local dep
  for dep in $deps; do
    local dep_name
    dep_name="$(basename "$dep")"
    local dest_dylib="$FW_DIR/$dep_name"

    if [[ "$dep" == @rpath/* ]]; then
      if [ -f "$dest_dylib" ]; then
        install_name_tool -change "$dep" "${rel_prefix}/${dep_name}" "$target"
      fi
      continue
    fi

    # Skip self-reference id if unchanged
    if [ "$(basename "$target")" = "$dep_name" ] && [[ "$target" == *.dylib ]]; then
      continue
    fi

    if [ ! -f "$dest_dylib" ]; then
      if [ ! -e "$dep" ]; then
        echo "ERROR: Missing dependency $dep referenced by $target" >&2
        exit 1
      fi
      cp -fL "$dep" "$dest_dylib"
      chmod u+w "$dest_dylib"
      install_name_tool -id "@loader_path/${dep_name}" "$dest_dylib"
      touch "$FW_DIR/.relocated_${dep_name}"
      relocate_deps "$dest_dylib" "@loader_path"
    else
      local marker="$FW_DIR/.relocated_${dep_name}"
      if [ ! -f "$marker" ]; then
        touch "$marker"
        chmod u+w "$dest_dylib"
        install_name_tool -id "@loader_path/${dep_name}" "$dest_dylib"
        relocate_deps "$dest_dylib" "@loader_path"
      fi
    fi

    install_name_tool -change "$dep" "${rel_prefix}/${dep_name}" "$target"
  done
}

echo "Relocating Homebrew dylib dependencies into Contents/Frameworks..."
relocate_deps "$FW_BIN/aria2c" "@executable_path/.."
relocate_deps "$FW_BIN/7zz" "@executable_path/.."
if [ ! -L "$RES_BIN" ]; then
  relocate_deps "$RES_BIN/aria2c" "@executable_path/../../Frameworks"
  relocate_deps "$RES_BIN/7zz" "@executable_path/../../Frameworks"
fi
rm -f "$FW_DIR"/.relocated_*

# 6. Ensure extension files & styles.qss are cleanly placed inside Contents/Resources
mkdir -p "$RES_DIR/extension"
cp -R extension/* "$RES_DIR/extension/"
cp -f styles.qss "$RES_DIR/styles.qss"

# 7. Set CFBundleName, CFBundleDisplayName, and register magnet: + .torrent handlers in Info.plist
PLIST="$APP_PATH/Contents/Info.plist"
if [ -f "$PLIST" ]; then
  version="$(python -c 'from app_state import APP_VERSION; print(APP_VERSION.split("-")[0])')"
  plutil -replace CFBundleShortVersionString -string "$version" "$PLIST"
  plutil -replace CFBundleVersion -string "$version" "$PLIST"
  plutil -replace CFBundleName -string "HyDownload" "$PLIST"
  plutil -replace CFBundleDisplayName -string "HyDownload" "$PLIST"
  plutil -replace CFBundleURLTypes -xml '<array><dict><key>CFBundleURLName</key><string>Magnet URI</string><key>CFBundleURLSchemes</key><array><string>magnet</string></array></dict></array>' "$PLIST"
  plutil -replace CFBundleDocumentTypes -xml '<array><dict><key>CFBundleTypeName</key><string>BitTorrent File</string><key>CFBundleTypeExtensions</key><array><string>torrent</string></array><key>CFBundleTypeRole</key><string>Viewer</string></dict></array>' "$PLIST"
  echo "✓ Updated Info.plist with app name, magnet: URL scheme, and .torrent document type"
fi

# 8. Ad-hoc code signing (must run AFTER install_name_tool)
echo "Applying ad-hoc code signature..."
codesign --force --deep --sign - "$APP_PATH"
codesign --verify --deep --strict "$APP_PATH"

# 9. Verify zero /opt/homebrew or /usr/local references remain & binaries execute cleanly
echo "Verifying standalone Mach-O library paths..."
for check_bin in "$FW_BIN/aria2c" "$FW_BIN/7zz" "$FW_DIR"/lib*.dylib; do
  [ -e "$check_bin" ] || continue
  if otool -L "$check_bin" | grep -E '/opt/homebrew/|/usr/local/' >/dev/null; then
    echo "ERROR: Unrelocated Homebrew/local dependency found in $check_bin:" >&2
    otool -L "$check_bin" | grep -E '/opt/homebrew/|/usr/local/' >&2
    exit 1
  fi
done

"$FW_BIN/aria2c" --version >/dev/null
"$FW_BIN/7zz" >/dev/null
echo "✓ Verified aria2c, 7zz, and bundled dylibs have zero /opt/homebrew or /usr/local paths"

echo "=============================================="
echo " 🎉 Successfully built native macOS App Bundle: "
echo " $APP_PATH"
echo "=============================================="
