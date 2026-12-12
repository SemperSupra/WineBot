#!/usr/bin/env bash
set +e
# 20-setup-wine.sh: Wine Prefix, Theme, and VNC services

# VNC/noVNC
if [ "${ENABLE_VNC:-0}" = "1" ] || [ "${MODE:-headless}" = "interactive" ]; then
    if [ "${BUILD_INTENT:-rel}" = "rel-runner" ]; then
        echo "ERROR: BUILD_INTENT=rel-runner does not support interactive VNC/noVNC services." >&2
        echo "Use MODE=headless and ENABLE_VNC=0 for automation-only runner deployments." >&2
        exit 1
    fi
    if ! command -v x11vnc >/dev/null 2>&1 || ! command -v websockify >/dev/null 2>&1; then
        echo "ERROR: interactive VNC/noVNC dependencies are missing from this image." >&2
        exit 1
    fi
    echo "--> Starting VNC/noVNC services..."
    VNC_PORT="${VNC_PORT:-5900}"
    X11VNC_PORT="$VNC_PORT"

    # Ensure we do not leave duplicate bridges around after restarts/re-entry.
    pkill -TERM -x x11vnc >/dev/null 2>&1 || true
    pkill -TERM -f "/usr/local/bin/websockify --web /usr/share/novnc" >/dev/null 2>&1 || true
    sleep 1
    
    # Input Proxy logic would go here, simplified for modularity
    if [ "${WINEBOT_INPUT_TRACE_NETWORK:-0}" = "1" ]; then
        X11VNC_PORT=$((VNC_PORT + 1))
        # Proxy start logic...
        NET_SAMPLE_MS="${WINEBOT_INPUT_TRACE_NETWORK_SAMPLE_MS:-10}"
        python3 -m automation.vnc_input_proxy \
            --listen-port "$VNC_PORT" \
            --target-port "$X11VNC_PORT" \
            --session-dir "$SESSION_DIR" \
            --sample-motion-ms "$NET_SAMPLE_MS" >/dev/null 2>&1 &
        echo "$!" > "${SESSION_DIR}/input_trace_network.pid"
    fi

    VNC_ARGS=("-display" "$DISPLAY" "-forever" "-shared" "-rfbport" "$X11VNC_PORT" "-bg" "-noxrecord" "-ncache" "0" "-cursor" "arrow" "-v" "-threads")
    if [ -n "${VNC_PASSWORD:-}" ]; then
        mkdir -p "$HOME/.vnc"
        x11vnc -storepasswd "$VNC_PASSWORD" "$HOME/.vnc/passwd"
        VNC_ARGS+=("-rfbauth" "$HOME/.vnc/passwd")
    else
        VNC_ARGS+=("-nopw")
    fi
    x11vnc "${VNC_ARGS[@]}" > "$SESSION_DIR/logs/x11vnc.log" 2>&1 &
    # We point --web to /usr/share/novnc so it can serve the standalone client
    websockify --web /usr/share/novnc "${NOVNC_PORT:-6080}" "localhost:${VNC_PORT}" > "$SESSION_DIR/logs/websockify.log" 2>&1 &
fi

# Wine Prefix
# (wineserver -k removed to avoid ownership noise)
sleep 1

# Initialize only an absent prefix; preserve already-running and existing prefixes.
if [ "${INIT_PREFIX:-1}" = "1" ] && [ ! -f "$WINEPREFIX/system.reg" ]; then
    # Wine 11's copied build-time template failed its runtime prefix update.
    # Qualify fresh initialization at the final prefix location instead.
    # Keep the known working Wine 10 template path unchanged.
    if wine --version 2>/dev/null | grep -Eq '^wine-11([.]|$)'; then
        # A missing Wine 11 prefix needs creation, not an update of an
        # already initialized prefix. Keep the mature/legacy paths unchanged.
        WINEBOT_STARTUP_STAGE="wine/prefix-init"
        # Capture only the watchdog's messages. Restore the inherited locale
        # for Wine and close both Wine output streams before exec.
        if [[ -v LC_ALL ]]; then
            prefix_locale=("LC_ALL=$LC_ALL")
        else
            prefix_locale=(-u LC_ALL)
        fi
        if prefix_watchdog_log=$(LC_ALL=C timeout --verbose -k 5s 90s env "${prefix_locale[@]}" \
            WINEDLLOVERRIDES=mscoree,mshtml= /bin/sh -c 'exec wineboot -i >/dev/null 2>&1' 2>&1); then
            WINEBOT_STARTUP_STAGE="wine"
        else
            prefix_init_rc=$?
            case "$prefix_init_rc" in
                124) prefix_init_status=deadline_status ;;
                137) prefix_init_status=kill_status ;;
                125) prefix_init_status=wrapper_status ;;
                126|127) prefix_init_status=spawn_status ;;
                *) prefix_init_status=nonzero_status ;;
            esac
            printf 'WINE_PREFIX_DIAGNOSTIC stage=init_failed\n' >&2
            printf 'WINE_PREFIX_DIAGNOSTIC stage=init_status branch=wine11 class=%s\n' "$prefix_init_status" >&2
            # GNU timeout reports the signal it sends separately from the
            # monitored status (a child can itself return 124).
            prefix_watchdog_signal=none
            while IFS= read -r prefix_watchdog_line; do
                case "$prefix_watchdog_line" in
                    "timeout: sending signal TERM to command 'env'")
                        printf 'WINE_PREFIX_DIAGNOSTIC stage=init_watchdog branch=wine11 signal=term\n' >&2
                        prefix_watchdog_signal=reported ;;
                    "timeout: sending signal KILL to command 'env'")
                        printf 'WINE_PREFIX_DIAGNOSTIC stage=init_watchdog branch=wine11 signal=kill\n' >&2
                        prefix_watchdog_signal=reported ;;
                esac
            done <<< "$prefix_watchdog_log"
            if [[ "$prefix_watchdog_signal" == none ]]; then
                printf 'WINE_PREFIX_DIAGNOSTIC stage=init_watchdog branch=wine11 signal=none\n' >&2
            fi
            exit 1
        fi
    elif [ -d "/opt/winebot/prefix-template" ] && [ -f "/opt/winebot/prefix-template/system.reg" ]; then
        echo "--> Populating WINEPREFIX from template..."
        WINEBOT_STARTUP_STAGE="wine/prefix-clone"
        if ! cp -a /opt/winebot/prefix-template/. "$WINEPREFIX/" >/dev/null 2>&1; then
            printf 'WINE_PREFIX_DIAGNOSTIC stage=clone_failed\n' >&2
            exit 1
        fi
        WINEBOT_STARTUP_STAGE="wine"
    else
        echo "--> Initializing new WINEPREFIX (Template missing or invalid)..."
        export WINEDLLOVERRIDES="mscoree,mshtml="
        WINEBOT_STARTUP_STAGE="wine/prefix-init"
        if ! timeout -k 5s 90s wineboot -u >/dev/null 2>&1; then
            printf 'WINE_PREFIX_DIAGNOSTIC stage=init_failed\n' >&2
            exit 1
        fi
        WINEBOT_STARTUP_STAGE="wine"
        if ! timeout -k 5s 30s wineserver -w >/dev/null 2>&1; then
            printf 'WINE_PREFIX_DIAGNOSTIC stage=server_wait_failed\n' >&2
            exit 1
        fi
    fi
fi

echo "--> Ensuring wineserver is running..."
wineserver -p >/dev/null 2>&1 &
if ! timeout 30s wineserver -w; then
    echo "--> [WARN] wineserver wait timed out during startup; continuing." >&2
fi
echo "--> wineserver is ready."
sleep 2

# Apply Theme & Settings (Always verify to ensure correctness)
echo "--> Applying WineBot optimizations..."
wine reg add "HKEY_CURRENT_USER\\Software\\Wine\\X11 Driver" /v UseXInput2 /t REG_SZ /d "N" /f >/dev/null 2>&1
wine reg add "HKEY_CURRENT_USER\\Software\\Wine\\X11 Driver" /v Managed /t REG_SZ /d "Y" /f >/dev/null 2>&1
if [ -x "/scripts/setup/install-theme.sh" ]; then
    /scripts/setup/install-theme.sh >/dev/null 2>&1
fi
# Apply DPI and keyboard layout if configured
if [ -n "${WINE_DPI:-}" ]; then
    echo "--> Setting Wine DPI to ${WINE_DPI}..."
    wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v LogPixels /t REG_DWORD /d "${WINE_DPI}" /f >/dev/null 2>&1
    wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop\\WindowMetrics" /v AppliedDPI /t REG_DWORD /d "${WINE_DPI}" /f >/dev/null 2>&1
fi
if [ -n "${WINE_KEYBOARD_LAYOUT:-}" ]; then
    echo "--> Setting keyboard layout to ${WINE_KEYBOARD_LAYOUT}..."
    wine reg add "HKEY_CURRENT_USER\\Keyboard Layout\\Preload" /v 1 /t REG_SZ /d "${WINE_KEYBOARD_LAYOUT}" /f >/dev/null 2>&1
    wine reg add "HKEY_CURRENT_USER\\Keyboard Layout\\Substitutes" /v "${WINE_KEYBOARD_LAYOUT}" /t REG_SZ /d "${WINE_KEYBOARD_LAYOUT}" /f >/dev/null 2>&1
fi

# Font smoothing: grayscale (default, good for CV/automation), cleartype (better for human VNC), or off
if [ -n "${WINE_FONT_SMOOTHING:-}" ]; then
    case "${WINE_FONT_SMOOTHING}" in
        off)
            echo "--> Disabling font smoothing..."
            wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v FontSmoothing /t REG_SZ /d "0" /f >/dev/null 2>&1
            ;;
        cleartype)
            echo "--> Enabling ClearType font smoothing..."
            wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v FontSmoothing /t REG_SZ /d "2" /f >/dev/null 2>&1
            wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v FontSmoothingType /t REG_DWORD /d 2 /f >/dev/null 2>&1
            ;;
        grayscale|*)
            echo "--> Enabling grayscale font smoothing..."
            wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v FontSmoothing /t REG_SZ /d "2" /f >/dev/null 2>&1
            wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v FontSmoothingType /t REG_DWORD /d 1 /f >/dev/null 2>&1
            ;;
    esac
fi

# Aggressive focus assistance for agents (reduces "lost focus" issues)
if [ "${WINE_FORCE_FOCUS:-0}" = "1" ]; then
    echo "--> Enabling aggressive focus assistance..."
    wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v ForegroundFlashCount /t REG_DWORD /d 0 /f >/dev/null 2>&1
    wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v ActiveWndTrkTimeout /t REG_DWORD /d 0 /f >/dev/null 2>&1
    wine reg add "HKEY_CURRENT_USER\\Control Panel\\Desktop" /v BlockSendInputResets /t REG_SZ /d "0" /f >/dev/null 2>&1
fi

# Runtime winetricks: install common components (e.g., WINE_WINETRICKS=vcrun2019,dotnet48)
if [ -n "${WINE_WINETRICKS:-}" ]; then
    echo "--> Running winetricks for: ${WINE_WINETRICKS}..."
    IFS=',' read -ra TRICKS <<< "${WINE_WINETRICKS}"
    for trick in "${TRICKS[@]}"; do
        trick="$(echo "$trick" | xargs)"  # trim whitespace
        if [ -n "$trick" ]; then
            echo "    winetricks --unattended ${trick}..."
            winetricks --unattended "$trick" >/dev/null 2>&1 || echo "    [WARN] winetricks ${trick} failed (may be harmless)"
        fi
    done
    wineserver -w
    echo "--> winetricks complete."
fi

# Optional MS Core Fonts (Arial, Times New Roman, Courier New, Verdana, etc.)
# Provides pixel-identical rendering for OCR/CV templates captured on Windows
if [ "${WINE_INSTALL_MS_FONTS:-0}" = "1" ]; then
    echo "--> Installing Microsoft Core Fonts (winetricks corefonts)..."
    winetricks --unattended corefonts >/dev/null 2>&1 || echo "    [WARN] corefonts install failed"
    # Remove Liberation font replacements so MS fonts take priority
    wine reg delete "HKEY_CURRENT_USER\\Software\\Wine\\Fonts\\Replacements" /v "Arial" /f >/dev/null 2>&1 || true
    wine reg delete "HKEY_CURRENT_USER\\Software\\Wine\\Fonts\\Replacements" /v "Times New Roman" /f >/dev/null 2>&1 || true
    wine reg delete "HKEY_CURRENT_USER\\Software\\Wine\\Fonts\\Replacements" /v "Courier New" /f >/dev/null 2>&1 || true
    wine reg delete "HKEY_CURRENT_USER\\Software\\Wine\\Fonts\\Replacements" /v "Verdana" /f >/dev/null 2>&1 || true
    wineserver -w
    echo "--> MS Core Fonts installed."
fi
wineserver -k
if ! timeout 30s wineserver -w; then
    echo "--> [WARN] wineserver wait timed out after optimization; continuing." >&2
fi

echo "--> wineserver is ready."
sleep 2

# Cleanup
pkill -f "explorer.exe" || true
pkill -f "start.exe" || true
# If supervisor disabled, remove virtual desktop so wineserver does not auto-restart explorer
if [ "${WINEBOT_SUPERVISE_EXPLORER:-1}" = "0" ]; then
    echo "--> Disabling virtual desktop (WINEBOT_SUPERVISE_EXPLORER=0)..."
    wine reg delete "HKEY_CURRENT_USER\\Software\\Wine\\Explorer\\Desktops" /v "Default" /f >/dev/null 2>&1 || true
fi
# wineserver -k removed
sleep 1
wineserver -p >/dev/null 2>&1 &

# Install API hook DLLs (winebot_hook.dll — IAT-based, no system DLL conflicts)
if [ -x "/scripts/setup/install-hooks.sh" ]; then
    /scripts/setup/install-hooks.sh
fi

# Install usecase loadout (curated tool stack for specific automation tasks)
if [ -x "/scripts/setup/install-loadout.sh" ] && [ -n "${WINEBOT_LOADOUT:-}" ]; then
    /scripts/setup/install-loadout.sh
fi

echo "--> Pass 3 complete."
set -e
# wineserver -w removed (blocking)
