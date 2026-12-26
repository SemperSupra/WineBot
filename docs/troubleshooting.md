# Troubleshooting

> **Legacy development troubleshooting.** The Wine 11 disposable-runtime candidate has a separate [pinned operator guide](https://github.com/SemperSupra/WineBot/blob/8da8ae2f8d2fa9527914daa9dc16564658686066/docs/disposable-runtime.md). Follow its documented deployment and retained-state boundaries. Historical diagnostics below do not authorize changes to control roles, policy, or running state.

## Missing DLLs or runtimes

Use winetricks to install Visual C++ or .NET dependencies:

`winetricks vcrun2019`

## 32-bit vs 64-bit prefix

A 32-bit Windows application does not necessarily require a 32-bit Wine prefix. Wine 11.0 fully supports the new WoW64 mode; pure 32-bit prefixes are deprecated and unsupported in that mode. See the [upstream Wine 11.0 release notes](https://list.winehq.org/hyperkitty/list/wine-releases%40list.winehq.org/message/UL6L2GJ55VYUJ5KUMBZ3TZSXRFJ52QG6/).

For the Wine 11 candidate, record the application bitness and actual prefix/runtime configuration before diagnosing compatibility. Keep the existing persistent prefix intact; test different configurations only in a separate disposable instance. Do not silently convert or recreate a user's prefix.

## Fonts look wrong

Install core fonts:

`winetricks corefonts`

## No window focus

Ensure `openbox` is running and the app is visible on the virtual desktop.

## VNC/xdotool keyboard events don't reach the application

**Symptom:** VNC key presses or `xdotool key` commands execute but don't affect the
Windows application. The app appears frozen or unresponsive to injected keyboard input
even though mouse clicks work.

**Root cause:** Wine's `explorer.exe /desktop` creates a virtual Windows desktop
as an X11 window. All VNC/xdotool keyboard events go to this desktop window, not
to individual app windows within it. This is identical to how a real Windows
desktop works — typing on the desktop background doesn't reach the foreground
application.

**Input pipeline:**
```
VNC Client → x11vnc(:5900) → Xvfb(:99) → explorer.exe /desktop → app.exe
                                                    ^
                                           KEYBOARD EVENTS STOP HERE
```

**Troubleshooting:**

- Confirm that the intended application is open and focused, the viewer is connected, and the current session permits keyboard input.
- If authorized input still does not reach the application, record the application, runtime version, observed status and input method. Reproduce the issue in a separate disposable instance and report it to the runtime maintainer.
- Do not change control policy or disable the desktop supervisor merely to make a keyboard event succeed.

## Keyboard injection backend selection

The `WINEBOT_INPUT_KEY_BACKEND` environment variable controls how the
`POST /input/key` API endpoint injects keystrokes:

| Value | Behavior |
|:---|:---|
| `ahk` (default) | Generates and runs an inline AutoHotkey script. Works regardless of desktop shell. |
| `xdotool` | Uses `xdotool key`. Fast but blocked by `explorer.exe /desktop`. |
| `auto` | Auto-detects: uses xdotool if desktop shell is absent, otherwise falls back to AHK. |

The per-request `backend` field in the JSON payload overrides the global setting.

## Agent control denied by policy (HTTP 423)

**Symptom:** API endpoints `/apps/run`, `/run/ahk`, `/run/python`, `/input/*`
return `HTTP 423: Agent control denied by policy`.

**Interpretation:** A policy refusal is not evidence that the application is broken. Verify the current session role, input ownership and supported capability against the owning runtime documentation. If access is required, ask the instance owner to authorize the intended operation through the normal control workflow. Do not retry by weakening policy or changing deployment settings.

## CV matching fails

Enforce a fixed resolution and avoid UI scaling. Always use the same `SCREEN` value.

## VNC security

Set `VNC_PASSWORD` and avoid exposing ports publicly. Bind to localhost when running without a password.

## Crash dumps and winedbg

Use winedbg to capture minidumps or automatic crash summaries:

`winedbg --minidump /tmp/crash.mdmp <wpid>`

`winedbg --auto <wpid>`

## Verbose Wine logs

Set `WINEDEBUG` to enable trace channels. Example:

`WINEDEBUG=+seh,+tid,+timestamp`

## Docker Compose v1 ContainerConfig error

This is a legacy Compose v1 symptom. Docker has retired Compose v1 in favor
of the `docker compose` CLI plugin. Check the installed version with
`docker compose version` and inspect the intended project's service status
with `docker compose -f compose/docker-compose.yml --profile headless ps`
from the repository root. These checks do not establish that the Wine 11
candidate is ready for an update.

Before any recreation, identify the project and its retained volumes, verify
a restorable backup, and follow the [pinned candidate operator guide](https://github.com/SemperSupra/WineBot/blob/8da8ae2f8d2fa9527914daa9dc16564658686066/docs/disposable-runtime.md)
for candidate deployment. Do not remove containers or volumes as a generic
diagnostic step. Escalate unresolved legacy errors to the instance owner.
See [Docker's retirement notice](https://docs.docker.com/retired/).
