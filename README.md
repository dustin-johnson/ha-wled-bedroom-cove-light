# WLED Bedroom Cove Light

A Home Assistant integration that turns a WLED **RGBW** strip into one warm white light that fades smoothly,
whatever controls it, and plays a slow, flicker-free sunrise on it. It runs on stock WLED firmware: while the light
changes, Home Assistant draws each frame and streams it to the controller over WLED's UDP realtime input. Once it's
still, WLED holds it by itself. Nothing is flashed or compiled.

It doesn't decide *when* the sun rises. Start a sunrise from an automation, such as
[this one timed to an Android alarm](#timing-it-to-an-android-alarm).

## The light

WLED fades brightness in equal steps of light. To the eye almost all of that happens at once, so a dim light
seems to jump to bright. It can't turn a running fade around either, or change where it leads without a jump. So
this integration draws every fade itself:

- **It takes a brightness, on or off, and nothing else.** A dashboard, a remote, a knob and a voice assistant all
  get the same fade.
- **It moves like a curtain.** More light, from off or from any brightness, comes in from the ends of each segment to
  its middle. Less light, down to off, opens from the middle to the ends.
- **Every pixel glides evenly to the eye** from its old brightness to the new one.
- **There's more room at the dim end.** Equal steps of light look large when it's dim and tiny when it's bright, so
  brightness follows a curve, from the dimmest light the strip can show at 1% to the maximum at 100%. 50% is about a
  third of the light.
- **1% is really dim.** Below the lowest level of all LEDs, the segments go out one after the other. With two of
  them, only the last one is on at 2%, and only its two ends at 1%, as if it were halfway to off. A little above
  that, the last segment can be a level ahead of the other, which makes the steps finer.
- **A new command takes over from whatever shows at that moment**, however quickly they come.
- **During or after a sunrise**, a brightness fades to warm white at that brightness. Just turning the light on
  keeps the brightness the sunrise has reached.
- **Nothing goes above the Maximum brightness**: not the light at 100%, not a sunrise, and not what comes back
  after one. Set it once to keep the LEDs from getting too hot. A new maximum shows at once, whatever is on.

Home Assistant only streams while something moves. After each change, WLED gets the result as its own colors, and a
second or two later the stream ends. From then on nothing is sent, so a light that's on doesn't notice when Home
Assistant restarts, and WLED's app, presets and playlists work as usual. A change made there during a fade is lost, as
the fade goes on to its end.

Nothing flickers when a stream starts or ends, because WLED shows the same picture by itself at that moment. That takes
WLED's own realtime protocol: WLED reads its packets between two pictures, while DDP or Art-Net packets come at any time
and can mix two pictures into one.

What WLED holds is an ordinary solid color, except at 1%: two lit ends are WLED's *Solid Pattern* effect, for which the
segment's palette, grouping, spacing and offset go back to their defaults. WLED's own effects keep their colors when the
brightness changes. WLED fades those, all pixels at once, since only it knows what they look like.

The maximum is a limit for each color channel. A sunrise ends with all four of them on, so it heats the strip more
than warm white does at the same maximum. If that's too much, lower the *Sunrise peak brightness*. What you set in
WLED itself isn't limited.

## The sunrise

### Why not WLED's own Sunrise effect

- Color and brightness are coupled. Its brightness comes from WLED's global brightness, so it can't be
  shaped alongside the color.
- It ignores the white channel.
- At the dim start, one 8-bit step of the whole strip is a visible jump: going from code 3 to 4 is +33%.

### How this one stays smooth

- **Every pixel and every channel has its own target**, stored as a float and quantized separately. Within each
  8-bit step, pixels cross one at a time, from the center outward. Parallel strips and the two halves of each
  strip take turns, so a single code step spreads into hundreds of tiny ones.
- **Nothing ever dims.** Every channel of every pixel only goes up, so there is no twinkle or shimmer.
- **The sun is in the middle.** The edges of each segment trail the center, then catch up by the end.
- **Brightness rises exponentially**, which looks steady to the eye. It's normalized by the measured lux of each
  channel, so a color shift never shows as a brightness change.
- **The palette is ember red → red-orange → golden → warm white → neutral → every channel at full**, with the
  white LEDs taking over from the warm-white stage. It stays pure red until red is about 30 codes, so the first
  green steps are small hue changes rather than pops.
- WLED's global brightness stays at 255 and gamma is bypassed for realtime data. Below 255, WLED would round
  the white channel to 7 bits.

## Requirements

- Home Assistant 2026.12 or newer.
- The light set up in Home Assistant's **WLED** integration. This integration takes the controller's address
  from it, matching by MAC address.
- A WLED controller driving an RGBW strip. This was built on WLED 16 with a QuinLED Dig-Quad driving two
  parallel strips. WLED 0.13 or newer should work with up to 364 pixels. More pixels need WLED 16, and the ones after
  the first 364 may go dark for a moment when a change starts.
- In WLED **Config → Sync Interfaces → Realtime**: *Receive UDP realtime* on and *Skip gamma correction* on
  (both are the defaults). *Use main segment only* off.
- In WLED **Config → LED Preferences**: *Auto-calculate white channel from RGB* set to **None**.
- UDP port 21324 from Home Assistant to the controller, or whatever *UDP Port* is set to in **Sync Interfaces**.
  Check your firewall if they're on different VLANs.
- Each WLED segment is treated as one strip, and the sun rises in the middle of each. For two parallel strips,
  use two segments.

## Install

**HACS (Marketplace).** Open the three-dot menu → *Custom repositories*, add
`https://github.com/dustin-johnson/ha-wled-bedroom-cove-light` with type *Integration*, then download
**WLED Bedroom Cove Light**. Restart Home Assistant if it asks you to.

**Manual.** Copy `custom_components/wled_bedroom_cove_light` into your `config/custom_components/` and restart.

Then go to **Settings → Devices & services → Add integration → WLED Bedroom Cove Light** and pick the light. The
integration reads the controller's settings and refuses a light without a white channel or with realtime input
off. Any other setting that would distort what it draws becomes a repair. Settings are checked again whenever a sunrise starts, so
a repair clears once it's fixed in WLED.

## Entities

Each light gets a device named after it, such as *Bedroom Light*, with these entities:

| Entity | |
| --- | --- |
| *Bedroom Light* (light) | [Warm white](#the-light): on, off or a brightness. During a sunrise it shows the brightness of warm white that would be as bright. |
| **Maximum brightness** (number) | The most any color channel gets, whatever the light shows, in percent of full drive, 10–100. It's what the light at 100% gets. Default 100. |
| **Turn-on brightness** (number) | Brightness of the light when it's turned on without one, 1–100%. Default 100. |
| **Sunrise** (switch) | On while a sunrise is running. Turn on to start one now; turn off to stop it and fade back to what the light showed before. |
| **Sunrise preview** (button) | The whole sunrise in 30 seconds, a five-second hold, then the light fades back. Use it to check that the setup works. |
| **Sunrise duration** (number) | Seconds, 1–3600. Default 900, which is 15 minutes. Used by the switch, and by the action when it's given no duration. |
| **Sunrise peak brightness** (number) | Percent of the maximum brightness at the end of a sunrise, 1–100. Default 80. |
| **Sunrise progress** (sensor) | Percent while running. |
| **Last sunrise** (diagnostic sensor) | How the last sunrise ended: completed, stopped, interrupted or error. Errors are logged. |

The settings are restored after a restart. A sunrise is streamed for all of its duration, so one that's running when
Home Assistant stops is stopped, and the light is put back as it was.

A sunrise starts in the dark. If the light is on, it fades out first.

### How a sunrise ends

- **Completed:** the light stays at the final color.
- **Stopped** with the switch: the light fades back to what it showed before the sunrise.
- **Interrupted:** the light was turned on, off or to another brightness and fades there, or the WLED app or
  anything else changed it, and that change stays.

## Actions

```yaml
action: wled_bedroom_cove_light.start_sunrise
target:
  entity_id: switch.bedroom_light_sunrise
data:
  duration: 20   # minutes; optional, defaults to the Sunrise duration entity
  peak: 80       # percent of the maximum brightness; optional
```

To stop a sunrise and fade back, turn the switch off.

## Timing it to an Android alarm

Android keeps a single "next alarm" slot for the whole phone. Calendar reminders and other apps use it too, so
the companion app's *Next alarm* sensor often shows a reminder instead of your wake-up alarm, and its allow list
only freezes the sensor while a reminder holds the slot. This template sensor remembers the last alarm reported
by a clock app instead:

- A report from a clock app sets the alarm.
- A report from another app that's **earlier** than the remembered alarm only hides it, so the alarm is kept.
- A report from another app that's **later** means the clock alarm is gone, since it would otherwise be next.
- No alarm (the sensor is `unavailable`) clears it.

Leave the companion app's allow list for the Next alarm sensor empty, and add this to `configuration.yaml`,
replacing `sensor.phone_next_alarm`:

```yaml
template:
  - triggers:
      - trigger: state
        entity_id: sensor.phone_next_alarm
        not_to: unknown
    sensor:
      - name: Clock alarm
        unique_id: clock_alarm
        device_class: timestamp
        state: >
          {% set clocks = ['com.google.android.deskclock', 'com.sec.android.app.clockpackage',
                           'com.android.deskclock', 'com.oneplus.deskclock', 'com.coloros.alarmclock',
                           'com.urbandroid.sleep', 'droom.sleepIfUCan'] %}
          {% set report = trigger.to_state %}
          {% set when = as_datetime(report.state, none) if report is not none else none %}
          {% set package = report.attributes.get('Package') if report is not none else none %}
          {% set kept = as_datetime(this.state, none) %}
          {% set kept = kept if kept is not none and kept > now() else none %}
          {% if when is none %}{{ none }}
          {% elif package in clocks %}{{ when.isoformat() }}
          {% elif kept is not none and when <= kept %}{{ kept.isoformat() }}
          {% else %}{{ none }}
          {% endif %}
```

Then an automation that starts the sunrise so it peaks as the alarm rings. Keep the offset and the duration
equal. The light-off condition stops a second alarm from restarting a finished sunrise:

```yaml
alias: Sunrise before the alarm
triggers:
  - trigger: time
    at:
      entity_id: sensor.clock_alarm
      offset: "-00:15:00"
conditions:
  - condition: state
    entity_id: person.you
    state: home
  - condition: state
    entity_id: light.bedroom_light
    state: "off"
actions:
  - action: wled_bedroom_cove_light.start_sunrise
    target:
      entity_id: switch.bedroom_light_sunrise
    data:
      duration: 15
```

## Calibration

The defaults are pillow-level lux readings from the author's cove light, measured with one channel of the whole
strip at full. Your strip, diffuser and room will differ. To measure your own, darken the room, open a light
meter app on your phone at your pillow, and run:

```sh
python tools/sunrise.py lux --host <wled-address>
```

It shows black, then red, green, blue and white each at full, then all four, and prints a timeline to match
against the meter's graph. It then puts the light back. Enter each channel's reading minus the black reading in
the integration's options under **Brightness calibration**. Only the ratios matter.

`tools/sunrise.py` also has `sim`, which prints smoothness metrics for a set of parameters, and `stream`, which
plays a sunrise from your computer, for example `--speed 10` to watch a 15-minute sunrise in 90 seconds. Ctrl+C
stops it and restores the light. It needs Python 3.14 and `pip install aiohttp`, and doesn't know the *Maximum
brightness*: `lux` lights up each channel fully, and `stream` goes up to `--peak`, 1.0 by default.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| A sunrise doesn't show, the light changes a second or two late and without a fade, and a repair appears | UDP 21324 from Home Assistant to the controller is blocked. Allow it in your firewall. HTTP getting through doesn't mean UDP does. |
| The end of the sunrise looks too white or too cold | Auto-white is on in LED Preferences. A repair says so. |
| The start steps visibly | *Skip gamma correction* is off in Sync Interfaces. A repair says so. |
| The sunrise stops after a few seconds | Something else changed the light, such as an automation, or another realtime source took over. *Last sunrise* shows *interrupted*. |
| WLED Bedroom Cove Light fails to load | The light isn't in the WLED integration. Add it there, then reload WLED Bedroom Cove Light. It finds the light by MAC address, so re-adding the WLED entry is fine. |
| WLED Bedroom Cove Light keeps retrying setup | The controller is unreachable. It loads once the controller answers. |

The integration's diagnostics download includes the settings, the last error and what the controller reports
about itself.

## Development

Under `custom_components/wled_bedroom_cove_light/`, each part has one job:

| File | |
| --- | --- |
| `fade.py`, `sunrise.py` | Only make pictures, from numbers. They don't know of each other, WLED or Home Assistant. |
| `dimmer.py` | What a brightness means: a level of warm white, and which pixels show it when it's less than one level of them all. |
| `picture.py` | What a picture is, and how bright it looks. |
| `player.py` | The one owner of the strip while something moves: takes it over as it is, streams pictures within the maximum brightness, leaves WLED with the result, and gives way when someone else changes the light. |
| `wled.py` | WLED's JSON API and realtime input. |
| `coordinator.py` | What the light was asked for and what it shows, for the entities. |

```sh
pip install -r requirements_test.txt
pytest --cov
mypy
ruff check && ruff format --check
```

This tests against the latest Home Assistant. The oldest supported version is `homeassistant` in `hacs.json`;
to test it, also install `pytest-homeassistant==` that version. CI runs the tests weekly against the oldest
supported version, the latest release and the current beta. A test fails if Home Assistant reports the
integration for using a deprecated API.

## License

MIT
