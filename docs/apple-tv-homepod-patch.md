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
| [#189612](https://github.com/home-assistant/core/pull/189612) | A narrower fix (playing only), as a PR with tests. **Closed unmerged 2026-12-06, labelled `cla-needed`** — the author never signed the contributor agreement. |
| [#191332](https://github.com/home-assistant/core/pull/191332) | The same fix again, by another author. Open, has tests, but a draft with merge conflicts and untouched since 2026-12-07. |
| [#195191](https://github.com/home-assistant/core/pull/195191) | A *different* bug worth not confusing with this one: pyatv holding a connection open while playback updates stop, leaving the state frozen. Open draft, merge conflicts. |
| [#199964](https://github.com/home-assistant/core/issues/199964) | Also separate: the entity flips to `off` when Home Assistant stops or restarts. Opened 2026-12-26. Relevant here because deploying this integration restarts Core. |

The `apple_tv` code owner has not engaged with any of these; commenters note
that duplicates keep being closed without a code change.

## Does it still work?

In #188282, a reporter with an Apple TV 4K (gen 3) on tvOS 27.3 and Core
2026.12.2 (the versions here on 2026-12-29) ran the change proposed in that
issue as a custom override. Both players then showed `playing`, and `paused`
with the track info kept.

Confirmed here on 2026-12-29 with Core 2026.12.4: during HomePod playback both
players showed `playing` with the track title, and the placard drew it.

**Do not use the first version of this document's patch** (commits 4cfa891 and
7d538f3). It returned `MediaPlayerState.STANDBY`, which no longer exists, so
both media players failed to load on Core 2026.12.4. It had been checked only
for applying and parsing, never run. The script below also repairs a file that
has that version. It was tested by running the patched `state` property against
the real 2026.12.4 enums for every power, playback and media type combination.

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
power check wins. The patch lets active playback, and paused music, win over
the power state. Otherwise a sleeping Apple TV still reads `off`, including one
left on a paused video. This is the change proposed in #188282.

## Applying it

Needs the **Advanced SSH & Web Terminal** add-on with Protection Mode off; the
ordinary SSH add-on has no `docker`. Paste this whole block — it is idempotent
and safe to run when unsure:

```bash
docker exec -i homeassistant python3 - <<'PY'
path = '/usr/src/homeassistant/homeassistant/components/apple_tv/media_player.py'
with open(path) as f:
    content = f.read()

original = """        if (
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

broken = """        if self._playing:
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

check = "            and self.atv.power.power_state is PowerState.Off\n        ):"
fixed = original.replace(check, """            and self.atv.power.power_state is PowerState.Off
            and not (
                self._playing
                and (
                    self._playing.device_state is DeviceState.Playing
                    or (
                        self._playing.device_state is DeviceState.Paused
                        and self._playing.media_type is AppleMediaType.Music
                    )
                )
            )
        ):""")

if fixed in content:
    print('Patch already applied; nothing to do')
else:
    found = [t for t in (broken, original) if content.count(t) == 1]
    if len(found) != 1 or 'AppleMediaType' not in content:
        print('ERROR: Pattern not found; nothing was changed')
    else:
        result = content.replace(found[0], fixed)
        compile(result, path, 'exec')
        with open(path, 'w') as f:
            f.write(result)
        print('Patch applied successfully')
PY
```

Then restart HA Core (Settings → System → Restart).

## Keeping it working

- The text above matches Core **2026.12.4**. When re-deriving it, run the
  patched property as well: valid Python can still name an enum member that
  upstream has removed.
- After any Core update, reapply and confirm it printed success. If it reports
  the pattern is missing, fetch
  `homeassistant/components/apple_tv/media_player.py` for the new version and
  re-derive `original` from its `state` property rather than editing blind.
- To check whether it is currently applied, play something on the HomePod and
  look at `media_player.kitchen_apple_tv`. `playing` means the patch is live;
  `off` with a `media_title` attribute means it is not.
