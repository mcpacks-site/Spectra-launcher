# spectra-glass

The liquid-glass renderer for the Windows/Linux Spectra Launcher.

The launcher (Python/tkinter) loads this library with ctypes. It draws the sunset backdrop and renders each
glass panel over it: the backdrop is blurred, bent near the panel's edges (with a little colour fringing),
tinted, and given edge light. If the library is missing, or **Settings > Liquid glass** is off, the launcher
falls back to its flat look, so nothing depends on it.

    cargo test --release
    cargo build --release        # target/release/libspectra_glass.so, spectra_glass.dll or libspectra_glass.dylib

To try it from source, point the launcher at the library:

    SPECTRA_GLASS=spectra-glass/target/release python3 fabric_launcher.py

Release builds bundle it into the executable (see `.github/workflows/build.yml`).

The C interface is three functions (`sg_scene`, `sg_blur`, `sg_panel`) plus `sg_abi`. Every call checks its
buffer sizes and returns a negative code on bad input instead of panicking.
