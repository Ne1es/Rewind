# Rewind

Rewind is a local, encrypted notification history plugin for exteraGram.

**Status: public beta.** The current build is based on development revision `d71e283`. Live capture worked on an earlier revision; the latest build has not yet been accepted on a physical Android device.

## Features

- Automatically records observable exteraGram notifications while the plugin is enabled.
- Chronological history, search, statistics and account filtering where attribution is available.
- Local SQLite storage protected by AES-GCM and Android Keystore.
- Encrypted avatar storage, deduplication and recovery after storage errors.
- No automatic history deletion; clearing history requires explicit confirmation.

## Installation

1. Download `Rewind-1.0.0.plugin` from [Releases](https://github.com/Ne1es/Rewind/releases).
2. Open it in exteraGram and enable the plugin in the plugin manager.
3. Open Rewind in the side menu. Disable the plugin to stop recording.

Target environment: exteraGram 13.2.2, Plugin SDK 1.4.6.5, Python 3.11. Other configurations are not yet verified.

If updating an existing installation, do not delete the plugin or its data. Do not downgrade to an older version that cannot read the new encrypted avatar references.

## Privacy and limitations

Rewind records only observable published notifications from exteraGram. It cannot recover hidden text or notifications that disappear before observation. It does not infer unknown account identities. The enabled plugin automatically records available notification content; stored history persists until explicitly deleted. Use it only on a device and account you are authorized to access.

The product stores its journal locally; no external upload of journal contents is part of the product. This is not a complete Telegram message archive. Compatibility, battery use and UI performance on other devices are unverified.

## Build and verification

From the repository root, using Python 3.11:

```sh
python3.11 scripts/build_plugin.py dist/Rewind-1.0.0.plugin
python3.11 -m pip install cryptography
python3.11 -m unittest discover -s tests -q
```

The development report records 373/373 passing host tests, independent targeted review, and successful exact SDK parser/lifecycle checks with Android boundaries modeled on the host. This does not substitute for native Android acceptance. SDK verification additionally requires the official exteraGram APK, which is not distributed here.

- [Installation and update instructions (Russian)](docs/install-product-1.0.0.txt)
- [Reliability verification (Russian)](docs/reliability-2026-12-08.md)
- [Changelog (Russian)](CHANGELOG.md)

## License

A public source snapshot is available for inspection. No open-source license has been selected yet.

Rewind is an independent plugin and is not affiliated with exteraGram or Telegram.
