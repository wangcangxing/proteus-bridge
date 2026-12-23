"""Locate an installed Proteus instance and its data directories.

Proteus is normally found through the Windows registry
``HKLM\\SOFTWARE\\WOW6432Node\\Labcenter Electronics\\Proteus 8 Professional``
(values ``Path``, ``ProgramData`` and ``Version``). Environment variables and
explicit arguments override the registry, and the historically hard-coded
locations remain as a last resort so callers keep working on machines where
neither the registry nor the environment is readable.

Python standard library only; nothing here writes to the installation.
"""
import os
import re
from pathlib import Path

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows import of the library
    winreg = None

REGISTRY_KEY = r"SOFTWARE\WOW6432Node\Labcenter Electronics\Proteus 8 Professional"
REGISTRY_KEY_64 = r"SOFTWARE\Labcenter Electronics\Proteus 8 Professional"
ENVIRONMENT_PATH = "PROTEUS_PATH"
ENVIRONMENT_DATA = "PROTEUS_PROGRAMDATA"

# Historical constants; only reachable when nothing else resolves.
LEGACY_INSTALL = Path(r"C:\ProgramData\program")
LEGACY_PROGRAM_DATA = Path(r"C:\ProgramData\program")


def _registry_read():
    """Return (Path, ProgramData, Version) from the Proteus registry key, or Nones."""
    if winreg is None:
        return None, None, None
    for key_path in (REGISTRY_KEY, REGISTRY_KEY_64):
        for view in (getattr(winreg, "KEY_WOW64_32KEY", 0), 0):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0,
                                    winreg.KEY_READ | view) as key:
                    values = {}
                    for index in range(winreg.QueryInfoKey(key)[1]):
                        name, value, _ = winreg.EnumValue(key, index)
                        values[name.casefold()] = value
            except OSError:
                continue
            install = values.get("path")
            data = values.get("programdata")
            version = values.get("version")
            if install:
                return Path(install), Path(data) if data else None, version
    return None, None, None


def _first_directory(*candidates):
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_dir():
            return path.resolve()
    return None


class Installation:
    """Resolved Proteus paths, with lazy fall-backs and an explicit override API."""

    def __init__(self, install=None, program_data=None, version=None):
        registry_install, registry_data, registry_version = _registry_read()
        self.install = _first_directory(
            install, os.environ.get(ENVIRONMENT_PATH), registry_install, LEGACY_INSTALL)
        self.program_data = _first_directory(
            program_data, os.environ.get(ENVIRONMENT_DATA), registry_data,
            self.install / "DATA" if self.install else None, LEGACY_PROGRAM_DATA)
        self.version = version or registry_version

    def _sub(self, *relative):
        bases = [base for base in (self.program_data, self.install) if base]
        return [base.joinpath(*relative) for base in bases]

    @property
    def executable(self):
        """The Proteus Designer executable (PDS.EXE) or None when not installed."""
        for base in (self.install, self.program_data.parent if self.program_data else None):
            if base and (base / "BIN" / "PDS.EXE").is_file():
                return (base / "BIN" / "PDS.EXE").resolve()
        return None

    @property
    def library(self):
        """The DEVICE LIBRARY directory holding the *.LIB catalogues."""
        return _first_directory(*self._sub("LIBRARY"), *self._sub("DATA", "LIBRARY"))

    @property
    def samples(self):
        """The installed SAMPLES directory used as project templates."""
        return _first_directory(*self._sub("SAMPLES"), *self._sub("DATA", "SAMPLES"))

    def sample(self, relative):
        """Return one installed sample project path, or None."""
        if self.samples is None:
            return None
        candidate = self.samples.joinpath(*Path(relative).parts)
        return candidate if candidate.is_file() else None

    def template(self):
        """The default empty circuit template used to generate new projects.

        Prefers the small one-sheet demonstration project that ships with every
        Proteus 8 installation; any installed ``.pdsprj`` that parses works.
        """
        candidates = [
            r"Graph Based Simulation\Rescap.pdsprj",
            r"Tutorials\555.pdsprj",
        ]
        for relative in candidates:
            found = self.sample(relative)
            if found is not None:
                return found
        if self.samples is not None:
            for path in sorted(self.samples.rglob("*.pdsprj")):
                return path
        return None

    def version_tuple(self):
        """Return the numeric version as a comparable tuple, or None."""
        if not self.version:
            return None
        return tuple(int(part) for part in re.findall(r"\d+", self.version))

    def __repr__(self):
        return (f"Installation(install={self.install!r}, program_data={self.program_data!r}, "
                f"version={self.version!r})")


_CURRENT = None


def current():
    """Return the process-wide resolved Installation, creating it lazily."""
    global _CURRENT
    if _CURRENT is None:
        _CURRENT = Installation()
    return _CURRENT


def configure(**kwargs):
    """Replace the process-wide Installation; returns the new object."""
    global _CURRENT
    _CURRENT = Installation(**kwargs)
    return _CURRENT


def library_root():
    """The configured DEVICE LIBRARY directory, for device_library defaults."""
    return current().library


def template_project():
    """The configured template project path, for component_codec defaults."""
    return current().template()


def executable():
    """The configured PDS.EXE path, or None."""
    return current().executable


if __name__ == "__main__":
    import json
    installation = current()
    print(json.dumps({
        "install": str(installation.install) if installation.install else None,
        "program_data": str(installation.program_data) if installation.program_data else None,
        "version": installation.version,
        "library": str(installation.library) if installation.library else None,
        "samples": str(installation.samples) if installation.samples else None,
        "template": str(template_project()) if template_project() else None,
        "executable": str(executable()) if executable() else None,
    }, indent=2))
