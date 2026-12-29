# Contributing

## Without writing code

- A good bug report helps the most. Use the
  [issue forms](https://github.com/maxbanton/hass-deye-local/issues/new/choose) and
  attach the diagnostics file: serial numbers and Bluetooth addresses are removed
  from it.
- If your inverter is experimental or not mapped yet, see
  [Adding a new inverter family](../README.md#adding-a-new-inverter-family).

## Pull requests

- Open an issue first for anything bigger than a small fix, so the approach is
  settled before you spend time on it.
- Keep one change per pull request, against `main`.
- Say which inverter and data logger you tried it on. If you could not try it, say
  that too.
- Add tests for new or changed behaviour. Register values from a real inverter
  make the best tests; leave out the serial number registers.
- A write changes only what the user asked for: read the registers first, keep
  everything else as it is, and read the value back afterwards.
- Texts users see go into `strings.json` and `translations/en.json`, the same in both.
- `frontend/tou-card-core.js` is shared with
  [Deye Cloud](https://github.com/maxbanton/hass-deye-cloud) and has to stay
  identical in both, so mention it when you change it.
- The integration has to keep working on Home Assistant 2025.3.

## Running the checks

With Python 3.14 and Node 22:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements_test.txt "pytest-homeassistant[bluetooth]"
# The packages Home Assistant's own Bluetooth integration needs
python - <<'PY' | xargs pip install
import json, pathlib, homeassistant.components as c
base = pathlib.Path(c.__file__).parent
for name in ("bluetooth", "usb"):
    print(*json.loads((base / name / "manifest.json").read_text())["requirements"], sep="\n")
PY
ruff check .
ruff format --check .
pytest
node --test "tests/js/*.test.mjs"
```

CI runs the same checks on the latest Home Assistant and the tests on 2025.3 too.
