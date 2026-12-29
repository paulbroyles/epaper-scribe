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

## Upstream state (checked 2026-12-29)

No official fix is in sight, and the patch is still the practical route.

| | |
|---|---|
| [#188282](https://github.com/home-assistant/core/issues/188282) | **Open**, active. The live issue — "reports off and drops all media info while it plays music on its HomePods". Confirms pyatv itself reports `PowerState.Off` and `DeviceState.Playing` *simultaneously*, with title, artist, artwork and an advancing position. The integration throws that away. |
| [#157110](https://github.com/home-assistant/core/issues/157110) | Closed `not_planned` by the stale bot, 2026-09-25. Cited by older notes; use #188282 instead. |
| [#189612](https://github.com/home-assistant/core/pull/189612) | This exact fix, as a PR with tests. **Closed unmerged 2026-12-06, labelled `cla-needed`** — the author never signed the contributor agreement. |
| [#191332](https://github.com/home-assistant/core/pull/191332) | The same fix again, by another author. Open, has tests, but a draft with merge conflicts and untouched since 2026-12-07. |
| [#195191](https://github.com/home-assistant/core/pull/195191) | A *different* bug worth not confusing with this one: pyatv holding a connection open while playback updates stop, leaving the state frozen. Open draft, merge conflicts. |
| [#199964](https://github.com/home-assistant/core/issues/199964) | Also separate: the entity flips to `off` when Home Assistant stops or restarts. Opened 2026-12-26. Relevant here because deploying this integration restarts Core. |

The `apple_tv` code owner has not engaged with any of these; commenters note
that duplicates keep being closed without a code change.

## Does it still work?

Yes, on this exact configuration — but on someone else's testimony, not ours.
In [#188282](https://github.com/home-assistant/core/issues/188282) a reporter
with an Apple TV 4K (gen 3) on tvOS 27.3 and Core 2026.12.2 — the same
hardware and versions as here — applied this reordering as a custom override
and reported that both players then showed the track as `playing` with no wake
command, and switched to `paused` while keeping the metadata. A second
reporter on tvOS 27.4 and Core 2026.12.3 describes the same symptom and notes
that `media_player.turn_on` is the only workaround without the patch.

That is strong evidence, and it is still second-hand. What *is* verified here
is narrower: the text below matches Core 2026.12.2 and 2026.12.4 exactly,
applies cleanly to the real source, leaves valid Python, and is idempotent.
Whether the placard then follows HomePod playback is unproven until it is
tried.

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

- The text above matches Core **2026.12.2 and 2026.12.4** exactly: it applies
  to the real source, leaves valid Python and is idempotent. An earlier version
  of this patch, written for 2026.1.x, stopped matching because upstream
  changed `==` to `is` and added a `# type: ignore[unreachable]` comment — the
  apply step then printed its "Pattern not found" error, which is easy to miss.
- After any Core update, reapply and confirm it printed success. If it reports
  the pattern is missing, fetch
  `homeassistant/components/apple_tv/media_player.py` for the new version and
  re-derive `old` from its `state` property rather than editing blind.
- To check whether it is currently applied, play something on the HomePod and
  look at `media_player.kitchen_apple_tv`. `playing` means the patch is live;
  `off` with a `media_title` attribute means it is not.
