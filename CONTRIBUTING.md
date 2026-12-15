# Contributing

Keep examples small and use synthetic inputs. Run tests with no real credentials.

```sh
python -m pip install '.[dev]'
python -m pytest -q
```

Include the version, command and expected behavior in your report. For security issues, see [SECURITY.md](SECURITY.md).

The commands are built from `pulse_cli/api/v2.yaml`, a copy of Pulse's public API document. A change to a command's flags or help belongs in that document, so open an issue for it.
