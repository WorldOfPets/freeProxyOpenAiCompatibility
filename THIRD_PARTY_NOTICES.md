# Third-party notices

## GLM-Free-API

The GLM HTTP signature/SSE path in `src/freeproxy/native/glm.py` is derived from
the MIT-licensed [GLM-Free-API](https://github.com/izaart95-jpg/GLM-Free-API)
project. Its legacy captcha/device-token code has been removed.

MIT License

Copyright (c) 2026 Lelouch

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## Tauri desktop shell

`src-tauri/` uses Tauri 2, `tauri-plugin-dialog`, `tauri-plugin-opener`, `tauri-plugin-single-instance` (MIT/Apache-2.0)
and the Rust crates pinned in `src-tauri/Cargo.lock`, including `zip` and `libc` for runtime extraction and process
cleanup. Their license texts ship with the crates. The bundled runtime uses CPython 3.12 from python-build-standalone
(PSF License); its licenses are copied into the archive by `packaging/desktop/build_runtime.py`.
