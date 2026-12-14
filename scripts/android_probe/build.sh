#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-$HOME/Android/Sdk}}"
jdk="${JAVA_HOME:?Set JAVA_HOME to an installed JDK (17 or 21)}"
bt="$sdk/build-tools/35.0.0"
jar="$sdk/platforms/android-35/android.jar"
out="$root/.qa/platform-probe"
mkdir -p "$out/classes" "$out/dex"
"$jdk/bin/javac" --release 8 -classpath "$jar" -d "$out/classes" "$root/scripts/android_probe/ProbeActivity.java"
"$bt/d8" --min-api 26 --lib "$jar" --output "$out/dex" "$out/classes/org/rewind/qa/platform/ProbeActivity.class"
"$bt/aapt" package -f -M "$root/scripts/android_probe/AndroidManifest.xml" -I "$jar" -F "$out/unsigned.apk"
(
    cd "$out/dex"
    zip -q -j "$out/unsigned.apk" classes.dex
)
"$bt/zipalign" -f 4 "$out/unsigned.apk" "$out/aligned.apk"
if [[ ! -f "$out/probe.jks" ]]; then
    "$jdk/bin/keytool" -genkeypair -keystore "$out/probe.jks" -storepass android -keypass android \
        -alias probe -keyalg RSA -keysize 2048 -validity 30 -dname "CN=Local synthetic QA"
fi
"$bt/apksigner" sign --ks "$out/probe.jks" --ks-pass pass:android --key-pass pass:android \
    --out "$out/probe.apk" "$out/aligned.apk"
"$bt/apksigner" verify "$out/probe.apk"
echo "$out/probe.apk"
