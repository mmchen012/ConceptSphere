Place the frozen 32-bit helper here:

    dual_voice_host32.exe

Build it on Windows with a 32-bit Python from ../host32.py (see BUILD.md).
Until this .exe exists, the "Dual Voice (64-bit + 32-bit SAPI 5)" synthesizer
will NOT appear in NVDA's synthesizer list (its check() returns False), and the
64-bit-only "Dual Voice (SAPI 5)" synthesizer works as normal.
