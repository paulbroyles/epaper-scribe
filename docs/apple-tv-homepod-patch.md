# The Apple TV / HomePod "playing" patch

Now Playing depends on a patch to Home Assistant's own `apple_tv` integration.
**Home Assistant wipes it on every Core update**, and when it is missing, the
placard silently falls back to the calendar panel while music plays.

## The symptom

Audio played on a HomePod while the Apple TV is asleep makes
`media_player.kitchen_apple_tv` report `off` (or `unknown`) rather than
`playing`. The track metadata still arrives — `media_title` appears — but the
state does not, so:

- the blueprint's Now Playing branch requires `state: "playing"` and never runs;
- its `not_playing` trigger (`states(mp_entity) != 'playing'`, held for the
  timeout) stays true and draws the fallback panel instead.

The result looks like a broken placard, but every component is behaving as
designed: Home Assistant genuinely believes nothing is playing.

Upstream issue: <https://github.com/home-assistant/core/issues/157110>

## The cause

`MediaPlayerEntity.state` checks the power state *before* it looks at playback,
and returns early:

```python
if (
    self._is_feature_available(FeatureName.PowerState)
    and self.atv.power.power_state is PowerState.Off
):
    return MediaPlayerState.OFF
if self._playing:
    ...
```

An asleep Apple TV relaying HomePod audio is powered off *and* playing, so the
first check wins. The patch swaps the order and reports `STANDBY` instead of
`OFF` for the genuinely-off case.

## Applying it

Needs the **Advanced SSH & Web Terminal** add-on with Protection Mode off; the
ordinary SSH add-on has no `docker`. Paste this whole block — it is idempotent
and safe to run when unsure:

```bash
docker exec -i homeassistant python3 - <<'PY'
path = '/usr/src/homeassistant/homeassistant/components/apple_tv/media_player.py'
with open(path) as f:
    content = f.read()

old = """        if (
            self._is_feature_available(FeatureName.PowerState)
            and self.atv.power.power_state is PowerState.Off
        ):
            return MediaPlayerState.OFF
        if self._playing:
            state = self._playing.device_state
            if state in (DeviceState.Idle, DeviceState.Loading):
                return MediaPlayerState.IDLE
            if state is DeviceState.Playing:
                return MediaPlayerState.PLAYING
            if state in (DeviceState.Paused, DeviceState.Seeking, DeviceState.Stopped):
                return MediaPlayerState.PAUSED
            return MediaPlayerState.IDLE  # type: ignore[unreachable]  # Bad or unknown state?
        return None"""

new = """        if self._playing:
            state = self._playing.device_state
            if state is DeviceState.Playing:
                return MediaPlayerState.PLAYING
            if state in (DeviceState.Paused, DeviceState.Seeking, DeviceState.Stopped):
                return MediaPlayerState.PAUSED
            if state in (DeviceState.Idle, DeviceState.Loading):
                return MediaPlayerState.IDLE
        if (
            self._is_feature_available(FeatureName.PowerState)
            and self.atv.power.power_state is PowerState.Off
        ):
            return MediaPlayerState.STANDBY
        return MediaPlayerState.IDLE if self._playing else None"""

if new in content:
    print('Patch already applied; nothing to do')
elif old in content:
    with open(path, 'w') as f:
        f.write(content.replace(old, new))
    print('Patch applied successfully')
else:
    print('ERROR: Pattern not found - this HA version differs; re-derive the patch')
PY
```

Then restart HA Core (Settings → System → Restart).

## Keeping it working

- The text above matches Core **2026.12.2 and 2026.12.4** exactly (both
  verified). An earlier version of this patch, written for 2026.1.x, stopped
  matching because upstream changed `==` to `is` and added a
  `# type: ignore[unreachable]` comment — the apply step then printed its
  "Pattern not found" error, which is easy to miss.
- After any Core update, reapply and confirm it printed success. If it reports
  the pattern is missing, fetch
  `homeassistant/components/apple_tv/media_player.py` for the new version and
  re-derive `old` from its `state` property rather than editing blind.
- To check whether it is currently applied, play something on the HomePod and
  look at `media_player.kitchen_apple_tv`. `playing` means the patch is live;
  `off` with a `media_title` attribute means it is not.
