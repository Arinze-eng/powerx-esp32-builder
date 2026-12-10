# powerx-esp32-builder

Private GitHub Actions toolchain used by PowerX for reproducible browser compile checks. PowerX dispatches workflows with the GitHub Actions REST API; the browser never receives the repository token.

## Workflows

- `esp32-browser-compile.yml` compiles supported ESP32 Arduino and ESP-IDF requests.
- `raspberry-pi-browser-compile.yml` is the Raspberry Pi compile-and-test workflow. It validates Linux Python projects and runs included `test_*.py` / `*_test.py` tests, validates Pico MicroPython syntax, and compiles Pico Arduino firmware with Arduino CLI.

The Raspberry Pi workflow accepts these board kinds:

- Linux: `raspberry-pi-zero`, `raspberry-pi-1`, `raspberry-pi-2`, `raspberry-pi-3`, `raspberry-pi-4`, and `raspberry-pi-5`. Their target is `raspberry-pi:linux:<board-kind>` and their language is `python`.
- Microcontrollers: `raspberry-pi-pico` and `pi-pico-w`. Their targets are `rp2040:rp2040:rpipico`, `arduino:mbed_rp2040:pico`, or `rp2040:rp2040:rpipicow`; languages are `arduino` or `micropython`.

## Dispatch contract

PowerX sends a `workflow_dispatch` request to the `main` branch with two string inputs:

- `job_id`: PowerX's unique action correlation id. It is included in the workflow run name and artifact name.
- `request_b64`: gzip-compressed, base64-encoded UTF-8 JSON containing `files`, `board_kind`, `board_fqbn`, and `language`.

The workflow always uploads a one-file artifact named `raspberry-pi-compile-<job_id>`. The artifact contains `result.json` with `success`, `stdout`, `stderr`, `error`, and, for successful Pico Arduino builds, base64 `binary_content`, `binary_type: "bin"`, and optional `uf2_content`.

## PowerX configuration

The PowerX backend needs a GitHub token that can dispatch workflows and read artifacts in this private repository:

```text
POWERX_GITHUB_ACTIONS_TOKEN=...
POWERX_GITHUB_ACTIONS_REPOSITORY=Arinze-eng/powerx-esp32-builder
POWERX_GITHUB_ACTIONS_WORKFLOW=raspberry-pi-browser-compile.yml
POWERX_GITHUB_ACTIONS_REF=main
```

Optional polling controls are `POWERX_GITHUB_ACTIONS_POLL_SECONDS` and `POWERX_GITHUB_ACTIONS_TIMEOUT_SECONDS`. Keep the token server-side and do not place it in frontend environment variables.
