# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The release process is described in [docs/release.md](docs/release.md).

<!-- Compare links are added after the first v0.1.0 tag is published. -->

## [Unreleased]

### Changed

- Provider metadata and release documentation now cover all supported providers
  and define the version, CHANGELOG and portable-snapshot process.

### Fixed

- `freeproxy-check --timeout` refuses `nan`, `inf` and an overflow such as
  `1e400` with exit 2, like the other CLIs, instead of probing with an unbounded
  or undefined httpx timeout (#187).

## [0.1.0] - 2026-12-11

### Added

- OpenAI-compatible gateway with `/v1/chat/completions`, `/v1/responses`,
  streaming, tools, model aliases and fallback routing.
- Native GLM, Qwen and DeepSeek web-chat providers; GigaChat and YandexGPT HTTP
  providers; experimental opt-in Arena provider and demo Pollinations.
- Local `/ui` console, provider auth store, verification flow, egress proxy,
  rate-limit profiles and health/readiness endpoints.
- Portable Windows/Linux archives, CycloneDX SBOMs, checksums and release
  automation.
