# BACnet Hub for Home Assistant

Connects Home Assistant to a BACnet/IP network in both directions: it publishes
selected Home Assistant entities as objects of a local BACnet device, and it
imports the points of BACnet controllers on the network as Home Assistant
entities.

## What it does

**Home Assistant → BACnet.** Entities you tag with a label are published as
BACnet objects (analog, binary or multi-state values) of the hub's own BACnet
device. A building management system or controller can read them and, for
supported entities, write them back.

**BACnet → Home Assistant.** Controllers found on the network appear as
devices in Home Assistant with their inputs, outputs and values as entities.
Changes arrive event-driven through BACnet COV subscriptions; commandable
points can be written from Home Assistant and released again.

## Requirements

- Home Assistant 2026.3.0 or newer.
- A network connection to the BACnet/IP segment (IPv4). BACnet uses UDP
  port 47808 by default; the hub needs that port on its own IP address.
- One BACnet Hub per Home Assistant instance.

## Installation

### HACS

1. HACS → Integrations → three-dot menu → **Custom repositories**.
2. Add `https://github.com/magliaral/ha-bacnet-hub` with type **Integration**.
3. Download **BACnet Hub** and restart Home Assistant.
4. Settings → Devices & services → **Add integration** → **BACnet Hub**.

### Manual

Copy the folder `custom_components/bacnet_hub` into your configuration
directory as `config/custom_components/bacnet_hub`, restart Home Assistant and
add the integration as above.

## Setup

The setup dialog has two steps.

**Device settings** describe the hub's own BACnet device:

| Field | Meaning | Default |
| --- | --- | --- |
| Instance number | BACnet device instance of the hub (`0`–`4194302`). Must be unique on the network. | `8123` |
| Local BACnet/IP address | IP address the hub binds to, as `IPv4[/prefix][:port]`, for example `192.168.31.36/24:47808`. | detected |
| BACnet Object Name | The device's `objectName`. | `HA-BACnet-Hub` |
| BACnet Device Description | The device's `description`. | `BACnet Hub - Home Assistant Custom Integration` |

**Labels** select what gets published. Pick at least one label; every entity
that carries the label directly, through its device, or through the area the
entity or device is assigned to, is published. A label `BACnet` is created for
you if it does not exist yet.

After setup the hub starts discovering BACnet devices on the network. Every
device appears under Settings → Devices & services → BACnet Hub with its
points as entities, ready to use. Points you do not need can be disabled on
the device page; they stay disabled across restarts.

## Options

Settings → Devices & services → BACnet Hub → **Configure** opens a menu with
**Settings** and **Customize points** (see [Point settings](#point-settings)).
**Settings** offers the device settings above plus:

- **Write priority** (`8`–`16`, default `8`): the BACnet priority used for
  every write to a commandable point of any client device. `8` is *Manual
  Operator* and overrides the controller's own program until the slot is
  released; `16` is the lowest priority. Changing it reloads the integration.
- **Network mode**, **BBMD address** and **Registration lifetime (TTL)**:
  see [Devices in other IP subnets](#devices-in-other-ip-subnets).
- **Labels**: the labels whose entities are published.
- **Enable verbose bacpypes3 debug logging**: writes every BACnet request,
  response and notification to the Home Assistant log. Only for
  troubleshooting; the log grows quickly.

### Devices in other IP subnets

BACnet discovery (Who-Is, I-Am) uses broadcasts, which stay in the hub's own
IP subnet. To reach devices in other subnets, set **Network mode** to
*Foreign device (BBMD)* and enter:

| Field | Meaning | Default |
| --- | --- | --- |
| BBMD address | IPv4 address of a BBMD of the BACnet network, optionally with port, for example `192.168.10.1` or `192.168.10.1:47808`. Host names are not supported. | – |
| Registration lifetime (TTL) | How long the BBMD keeps the hub registered, `30`–`65535` s. The hub renews the registration in time. | `900` |

The hub then registers with the BBMD as a foreign device and sends its
broadcasts through it. After every successful registration it announces
itself (I-Am) and looks for devices again. If the BBMD refuses the
registration, a repair issue shows the result code and the hub tries again
after 1 minute, then with growing pauses of up to 15 minutes. A registration
that expired because the BBMD did not answer a renewal is renewed at once.
When the hub stops, it withdraws its registration.

The default *Local* keeps the previous behaviour. An installation that set a
BBMD by hand in the config entry (`foreign`, `ttl`) keeps working; the options
show these values as defaults until they are saved.

## Publishing Home Assistant entities to BACnet

Published entities are kept in sync automatically: adding or removing a label,
moving a device to another area or renaming an entity is picked up within a
few seconds, and objects whose entity no longer matches are removed.

### Object type per entity

- `binary_sensor`, `switch`, `light`, `lock`, `cover`, `input_boolean`,
  `alarm_control_panel`, `device_tracker`, `button` → `binaryValue`
- Entities with a numeric state or a unit → `analogValue`
- Everything else → `binaryValue`

### Climate entities

A `climate` entity is published as several objects:

- `hvac_mode` → `binaryValue` for plain off/heat thermostats, otherwise
  `multiStateValue` with the mode names as state text
- `hvac_action` → `binaryValue` (read-only)
- `current_temperature` → `analogValue`
- `set_temperature` (the `temperature` attribute) → `analogValue`

### Mirror entities

Every published object also appears in Home Assistant as a read-only mirror
(`sensor` or `binary_sensor`) so you can see what the BACnet side sees.
Setpoints and modes are marked as configuration entities.

### Writes from the BACnet side

A controller may write a published object when the entity supports it; other
writes are rejected with `writeAccessDenied`.

- `light`, `switch`, `fan`, `group` → turned on or off
- `cover` → opened or closed
- `number`, `input_number` → value set
- `climate` → HVAC mode or target temperature set

## Importing BACnet devices and points

The hub answers and sends `Who-Is` on the local segment and imports the points
of every device that responds. New devices are picked up on the fly; the
network is rescanned every 15 minutes.

Every supported object in a device's object list becomes a point, whatever
the number of objects. A device that reports a `databaseRevision` has its
object list read again only when the revision changes. If a device stops
answering during the import, the points read so far are created and the
rest follows with the next attempt.

### Supported point types

| BACnet object | Home Assistant entity |
| --- | --- |
| `analog-input` | `sensor` |
| `analog-output` | `number` if commandable, otherwise `sensor` |
| `analog-value` | `number` |
| `binary-input` | `binary_sensor` |
| `binary-output` | `switch` if commandable, otherwise `binary_sensor` |
| `binary-value` | `switch` |
| `multi-state-input` | `sensor` |
| `multi-state-output` | `select` if commandable, otherwise `sensor` |
| `multi-state-value` | `select` |
| `characterstring-value` | `text` |

Outputs are commandable when the object has a `priorityArray`. Multi-state
points show the state text of the object (`stateText`), or the state number
when the object has no texts; multi-state sensors are enum sensors with the
states as options. A state without a text shows its number, and a text that
repeats gets the state number appended, for example `Off (4)`.

### Units

Points take their unit and device class from the object's BACnet
engineering unit, for about 100 common units: temperatures, relative
humidity (`percent-relative-humidity` becomes a humidity sensor), electrical
values, energy, pressure, flow, volume, mass, speed, distance, time, light,
sound, conductivity and data rates. Units Home Assistant does not know keep
their BACnet name; `no-units` shows no unit.

Read-only energy and volume sensors are meter readings with the state class
`total_increasing` (Home Assistant takes a drop as a meter reset), so energy
points can be used in the energy dashboard. Other numeric sensors, mass
included (scales and silo levels go down), are `measurement`; `number`
entities have no state class.

When an update changes the unit or state class of a sensor, Home Assistant
asks once for a fix under *Developer tools → Statistics*.

### Live updates

The hub subscribes to change-of-value (COV) notifications for every imported
point, so value and status changes arrive immediately. On commandable points
the priority array is subscribed as well where the device supports it.

Besides that, the hub reads points in the background, per device and
bundled into as few ReadPropertyMultiple requests as the device allows:

- A point whose COV subscription the device declines (COV table full, COV
  not supported, subscription refused) is read every 5 minutes instead and
  stays available as long as it answers. The hub tries one such point per
  object type again, first 5 minutes after the refusal and then, while the
  device keeps declining, longer each time, up to an hour; once the device
  accepts, the other points follow. A device whose COV table is full, or
  that declined COV for 4 points of an object type without accepting one,
  is not asked for each of the remaining points. The size of a device's COV
  table therefore never limits how many points are imported. One log line
  per device reports how many points are read instead of subscribed.
- On commandable points whose priority array is not subscribed, the
  priority array and the relinquish default are read every 5 minutes and
  one second after every value change. A change to the priority array that
  does not change the value itself can take up to 5 minutes to show.
- Points with a working COV subscription are read every 15 minutes as a
  check.
- Points whose COV is switched off in their [point settings](#point-settings)
  are read every 5 minutes and never subscribed.

Writes from Home Assistant and the read-back after them are sent right away
and never wait for a background read. After a firmware update, or when a
device comes back after an outage, the hub asks it again for everything it
declined before.

### Names, units and limits

A device can change the names and other descriptions of its points without
changing its object list. Once an hour the hub reads them again, bundled
like the background reads: object name, description, unit, state texts and
number of states, active and inactive texts, limits (`minPresValue`,
`maxPresValue`, `resolution`) and whether the object is commandable. The
entities show the changes without a reload, under the same entity ID. When a
point was imported without its name, the first run comes after 5 minutes.

- A property the device does not answer keeps its known value.
- A limit of NaN counts as not reported, a limit of infinity as no limit on
  that side. A `number` entity whose device reports no limits has Home
  Assistant's default range of 0 to 100.
- A point that becomes commandable, or stops being commandable, in a way
  that would move it to another platform keeps its entity until the next
  import of the device's points, at the latest after a reload.

Every imported device has a **Refresh metadata** button
(`button.bacnet_doi_<device instance>_refresh_metadata`, under
*Configuration* on the device page) that reads them at once. If the device
does not answer, pressing it shows an error.

### Alarms

The hub asks every imported device for its alarms with BACnet's
GetEventInformation service: 10 seconds after its points were imported,
then every 5 minutes, and 2 seconds after the `in_alarm` status flag of one
of its points changed. The device lists every object whose event state is
not `normal` or that waits for an acknowledgment, including objects that
are not imported as points.

Every imported device gets two entities:

- **Alarm** (`binary_sensor.bacnet_doi_<device instance>_alarm`, device
  class *problem*): on while an object of the device is not `normal`.
- **Active alarms** (`sensor.bacnet_doi_<device instance>_active_alarms`,
  diagnostic): the number of objects that are not `normal`. Its `alarms`
  attribute lists up to 50 of them, active ones first and then by priority,
  together with objects that returned to `normal` but wait for an
  acknowledgment: object, entity ID and name of the imported point, event
  state, unacknowledged transitions (`to-offnormal`, `to-fault`,
  `to-normal`), time of the transition (in the device's local time) and its
  priority. `unacknowledged` counts the objects that wait for an
  acknowledgment. The list is not recorded in the history.

Points whose `in_alarm` flag is set count as well, also on devices that do
not offer GetEventInformation; they appear in the list with an empty event
state. A device that rejects the service as unknown or denies it is not
asked again until its firmware changes or it comes back after an outage. A
query without answer is repeated after 5 minutes, then with a growing pause
of up to 30 minutes; meanwhile changed `in_alarm` flags do not cause extra
queries, and unanswered alarm queries do not turn the device's
**Connection** entity off.

When an object's event state or its unacknowledged transitions change, the
hub fires the event `bacnet_hub_alarm`:

```yaml
event_type: bacnet_hub_alarm
data:
  device_id: 0f3c…               # Home Assistant device
  device_instance: 1031010
  object: binary-input,0
  entity_id: binary_sensor.bacnet_doi_1031010_bi_0   # null if not imported
  name: Pump fault
  event_state: offnormal
  previous_event_state: normal
  unacknowledged: [to-offnormal]
  time: "2026-12-11T10:01:00"
  priority: 100
```

An object that is back to `normal` and needs no more acknowledgment fires
a last event with `event_state: normal` and an empty `unacknowledged`.
Alarms that are already active when Home Assistant starts fire no event;
the first answer of every device after the start is the baseline.

The hub does not register as a recipient of the devices' notification
classes, so it sees alarms through these queries, not through event
notifications.

### Requests and unreachable devices

The hub sends at most 4 background requests (import, polling, COV
subscriptions) and 16 requests in total to one device at a time; writes and
the read-backs of your commands go first. This limits only how many
requests are open at once, not how many points are imported.

A request the device does not answer ends after about 12 s, when BACnet's
own transaction handling has tried four times (every 3 s). The hub then
treats the device as silent for 30 seconds: background requests to it fail
at once instead of waiting 12 s each, until any packet from the device
arrives, for example its `I-Am`. Writes, releases and out-of-service changes
are always sent. An unanswered ReadPropertyMultiple or alarm query does not
make the device silent: some devices ignore these services while they
answer all others.

Every device with imported points has a diagnostic **Connection** entity
(`binary_sensor.bacnet_doi_<instance>_connection`). It turns off once the
device has left two requests unanswered and sent nothing for a minute since
the first of them; while it is off, its `last_contact` attribute shows when
the hub last heard from the device. The hub checks this once a minute; the
entity turns on again once the device has sent anything. A device that stays
unreachable for more than 15 minutes also gets a repair issue under
*Settings → Repairs*, which goes away when the device answers again.

Two more diagnostic sensors per device, disabled by default, count its
points updated by COV and its polled points.

### Point status attributes

Every imported point carries the status flags of its object in the
`status_flags` attribute. They arrive with every COV notification, so they are
always current:

```yaml
status_flags:
  in_alarm: false
  fault: false
  overridden: false
  out_of_service: false
```

- `in_alarm`: the object's event state is not `normal`.
- `fault`: the object's reliability is not `no-fault-detected`.
- `overridden`: the value is overridden locally at the device.
- `out_of_service`: the object is out of service (see the
  `bacnet_hub.set_out_of_service` service below).

In templates, read a flag with
`{{ state_attr('sensor.bacnet_doi_1031010_ai_0', 'status_flags').out_of_service }}`.
The attribute is omitted while the device has not reported the flags.

The `update_mode` attribute tells how the point is updated: `cov` (COV
subscription), `poll` (read every 5 minutes, see above) or `none` (not
subscribed yet, or the subscription is being retried). It is not recorded
in the history. Analog `number` entities
take their minimum, maximum and step from the object's `minPresValue`,
`maxPresValue` and `resolution` when the device provides them.

### Writing and releasing commandable points

Writes from Home Assistant go to the configured **Write priority**. A value
written this way stays in the controller's priority array until it is
released; releasing writes BACnet `Null` to that slot so the controller's own
program takes over again.

Every write is sent once. If the device refuses it or does not answer in
time, the action fails with an error that names the object and the device's
reason; the hub does not repeat the write. An unanswered write is resent by
BACnet's own transaction handling (every 3 s, four tries in total), so an
unreachable device is reported after about 12 s, when no copy of the write
is left in flight.

Release a point with the `bacnet_hub.release` service or with the bundled tile
feature (see below). Commandable points (outputs with a priority array,
including multi-state outputs) expose two extra state attributes:

- `priority_array`: all 16 slots, `null` for free ones (not recorded in the
  database).
- `relinquish_default`: the value that applies when no slot is occupied.

### Point settings

**Configure → Customize points** changes single imported points. Choose the
device (skipped when there is only one) and the point; customized points are
marked with ✎. Only settings that differ from the defaults are stored, so
points you leave alone keep the hub's defaults, and existing installations
need no change. **Save and close** stores the settings and reloads the
integration.

| Setting | Choices | Offered for |
| --- | --- | --- |
| Platform | The default platform, or its read-only counterpart: `sensor` for `number` and `select`, `binary_sensor` for `switch` | Points shown as `number`, `switch` or `select` by default |
| Use COV | On (default), or off: the point is not subscribed and is read every 5 minutes | All points |
| State class | Automatic (default, see [Units](#units)), none, or a state class Home Assistant allows with the point's unit | Analog points that can be shown as sensors; applies while they are |
| Write target | Present value at the write priority (default), or relinquish default | Commandable points |

- **Platform:** a read-only point cannot be written through its entity; the
  services such as `release` and `write_property` still work. A new platform
  changes the domain part of the entity ID, for example
  `number.bacnet_doi_1031010_av_1` becomes `sensor.bacnet_doi_1031010_av_1`.
  Name, icon, area and labels move with it, as do the disabled and hidden
  states; history and long-term statistics stay with the old entity ID.
  Adjust automations, scripts and dashboards that use the old ID. Choosing
  the default platform again moves the entity back. An earlier version of
  the hub shows the point on its default platform again and leaves the
  moved entity behind; reset the platform before going back.
- **Write target relinquish default:** the entity writes the object's
  `relinquishDefault` without a priority, the value the object takes while no
  priority slot is commanded. The value shown changes only while no slot is
  active; the hub reads the point back right after the write.
  `bacnet_hub.set_present_value` keeps writing the present value.

### Safety on running plants

- **Priority:** writes from Home Assistant use the configured write
  priority, `8` (*Manual Operator*) by default. Such a value overrides the
  controller's own program until it is released.
- **Life safety:** priorities `1` and `2` (*Manual Life Safety* and
  *Automatic Life Safety*) are reserved for life-safety functions. The
  services and the release button accept priorities `3` to `16` only; the
  write priority option accepts `8` to `16`. `write_property` does not
  write the priority array itself, which BACnet defines as read-only.
- **One write per command:** the hub never repeats a write (see above) and
  re-reads the point right after it.
- **Acknowledging alarms:** `acknowledge_alarm` is for administrators and
  automations only. It sends one AcknowledgeAlarm per transition and never
  repeats it. Life-safety alarms (objects of type `life-safety-point` and
  `life-safety-zone`, event state `life-safety-alarm`) are acknowledged at
  the alarm system, never from Home Assistant.
- **Relinquish default:** with this write target in the
  [point settings](#point-settings), the entity writes without a priority
  and changes the value the object falls back to. Many devices store
  `relinquishDefault` in non-volatile memory, so do not write it from
  automations that run often.
- **Targets:** a device, area or label as target stands for the BACnet
  points in it; its other entities, such as the device's diagnostic
  entities, are left out.
- **Permissions:** when a user calls a service, from a dashboard or the
  developer tools, the hub checks the user's Home Assistant permissions,
  just like Home Assistant does for its own entity services:
  - `release`, `set_out_of_service`, `set_present_value` and
    `write_property` need permission to control the target entities,
    `read_property` permission to read them. Naming an entity without that
    permission fails the call; such entities of a targeted device, area or
    label are left out.
  - Addressing an object by `device` and `object`, `acknowledge_alarm`,
    `remove_missing_points` and `reload` are for administrators only.
  - Automations are not restricted. A script runs with the permissions of
    the user who started it.
  - Users of Home Assistant's standard *Users* group may control all
    entities; the entity checks matter for users with restricted
    permissions.
- **Logging:** failed writes and acknowledgments are logged as warnings with
  the object and the device's reason; values and addresses appear on debug
  level only.
  Home Assistant keeps the calling user with every service call, so the
  logbook and the traces show who triggered a change.

## Services

### `bacnet_hub.release`

Releases a priority slot on one or more commandable client points. Target the
points by entity, device, area or label; `priority` is optional, `3` to
`16`, and defaults to `8`.
Only points with a priority array are accepted. The point is re-read right
after the release, and with several targets all errors are reported together
at the end.

```yaml
service: bacnet_hub.release
target:
  entity_id: switch.bacnet_doi_1031010_bo_1
data:
  priority: 8
```

### `bacnet_hub.set_out_of_service`

Sets the `outOfService` property of one or more points. While a point is out
of service its present value is decoupled from the physical input or output,
so an input can be given a test value and an output no longer drives the
hardware. Target the points by entity; `out_of_service` is required.

```yaml
service: bacnet_hub.set_out_of_service
target:
  entity_id: sensor.bacnet_doi_1031010_ai_0
data:
  out_of_service: true
```

### `bacnet_hub.set_present_value`

Writes the present value of one or more points, including inputs: a BACnet
input accepts a written value only while it is out of service, which is how
a sensor is simulated for testing. Commandable points are written at the
configured write priority, all others without one. `value` is a number for
analog objects, `on`/`off` or `true`/`false` for binary objects, the state
number or state text for multi-state objects, and text for string objects.

```yaml
# Simulate 21.5 V on an analog input
service: bacnet_hub.set_out_of_service
target: {entity_id: sensor.bacnet_doi_1031010_ai_0}
data: {out_of_service: true}
---
service: bacnet_hub.set_present_value
target: {entity_id: sensor.bacnet_doi_1031010_ai_0}
data: {value: 21.5}
```

Note that Developer tools → *Set state* only changes the state inside Home
Assistant and never reaches the device; use this service instead.

### `bacnet_hub.read_property`

Reads one property right away and returns it as the service response. Target
one imported point by entity, or, as an administrator, any object of a
discovered device with `device` (the device) and `object` (for example
`analog-value,3` or `analog-value:3`). `property` defaults to `presentValue`;
an array element is given as `priorityArray[8]` or with `array_index`.
Proprietary objects and properties are given by number.

```yaml
service: bacnet_hub.read_property
target:
  entity_id: switch.bacnet_doi_1031010_bo_1
data:
  property: priorityArray
response_variable: result
```

The response is `{"value": …}`: numbers, texts and booleans as they are,
enumerations by name (`active`, `degrees-celsius`), arrays such as the
priority array as lists (`null` for free slots), structures as mappings. The
request does not wait for background reads; an error names the object and
the device's reason.

### `bacnet_hub.write_property`

Writes one property with a single WriteProperty request, for example a
setpoint at another priority or the `relinquishDefault` of an output.
Targets as for `read_property`; with entities, every target is written.
`value` is converted to the property's datatype; an empty value (`null`)
writes BACnet `Null`, which releases the slot given in `priority`.
`priority` is optional, `3` to `16`. Without it, a commandable object
takes a written present value at priority `16`, the lowest one; other
properties ignore it. The priority array cannot be written; command a point
through `presentValue` with a `priority` instead. The imported point of the
object is re-read right after the write.

```yaml
# Fallback value of an output when all slots are free
service: bacnet_hub.write_property
target:
  entity_id: number.bacnet_doi_1031010_ao_2
data:
  property: relinquishDefault
  value: 20
```

Unlike `set_present_value`, this service does not use the configured write
priority, and it writes exactly what it is given; use it with care on a
running plant.

### `bacnet_hub.acknowledge_alarm`

Acknowledges alarms (administrators and automations only). Target imported
points by entity, or give `device`, optionally with `object` (for example
`binary-input,0`); a device without an object, or the device's **Alarm** or
**Active alarms** entity as target, acknowledges all its alarms. The hub
first reads the device's current alarms, because BACnet names the
acknowledged transition by its timestamp, then sends one AcknowledgeAlarm
per unacknowledged transition and reads the alarms again. Calls for the same
device run one after the other, so no transition is sent twice. For an
object that went back to normal before its acknowledgment, the hub names
the off-normal state it saw last (for example `high-limit`), or `offnormal`
if it never saw one.

```yaml
service: bacnet_hub.acknowledge_alarm
data:
  device: 0f3c…        # the device on its page in Home Assistant
response_variable: result
```

The response lists per device the acknowledged transitions
(`binary-input,0 to-offnormal`), the life-safety objects waiting for an
acknowledgment that were skipped, and `complete: false` if the device
listed more alarms than the hub reads (50 answers). Naming a life-safety
object fails the call. An acknowledgment the
device refuses or does not answer is reported as an error naming the object
and transition; the others are still sent.

### `bacnet_hub.remove_missing_points`

Removes the entities of points their controller no longer lists. A point is
marked as missing when a rescan reads the device's object list without it, or
when the device answers a subscription with *unknown object*; such points
show as unavailable and are not subscribed again. Entities whose object is not in the device's imported point list at all,
for example left over from before a restart, are removed as well. The service
takes no parameters and returns the number and ids of the removed entities. A point
that reappears on the device before the service runs is imported again
automatically.

### `bacnet_hub.reload`

Reloads the integration. `entry_id` is optional when only one BACnet Hub is
configured.

## Release button on the dashboard

The integration ships a tile feature that adds a **Release** button to a
point's Tile card. No dashboard resource has to be added.

1. Edit or add a **Tile** card for the point, for example
   `switch.bacnet_doi_1031010_bo_1`.
2. Under **Features** choose **BACnet: Release manual override** (German
   frontend: **BACnet: Handbedienung aufheben**). The feature is only offered
   for entities that have a `priority_array` attribute.
3. The priority defaults to `8`; change it in the card's YAML only if you use
   a different write priority.

```yaml
type: tile
entity: switch.bacnet_doi_1031010_bo_1
features:
  - type: toggle
  - type: custom:bacnet-release-feature
    priority: 8
```

The button is enabled while the configured slot is occupied and shown in the
warning color, so an active manual override is easy to spot. Clicking releases
immediately, without a confirmation dialog.

## Entity IDs

Entity IDs are stable and follow the BACnet addressing, which makes them easy
to use in automations:

- Imported client points:
  `<platform>.bacnet_doi_<device instance>_<type>_<object instance>`, for
  example `switch.bacnet_doi_1031010_bo_1` for Binary Output 1 of device
  1031010. `<type>` is `ai`, `ao`, `av`, `bi`, `bo`, `bv`, `mi`, `mo`, `mv`
  or `csv`.
- Mirrors of published objects: `sensor.bacnet_doi_<hub instance>_av_<n>` and
  `binary_sensor.bacnet_doi_<hub instance>_bv_<n>`.
- Diagnostic entities of an imported device:
  `binary_sensor.bacnet_doi_<device instance>_connection`,
  `sensor.bacnet_doi_<device instance>_cov_subscriptions`,
  `sensor.bacnet_doi_<device instance>_polled_points` and
  `sensor.bacnet_doi_<device instance>_active_alarms`; its alarm entity:
  `binary_sensor.bacnet_doi_<device instance>_alarm`; its
  **Refresh metadata** button:
  `button.bacnet_doi_<device instance>_refresh_metadata`.

A platform chosen in the [point settings](#point-settings) changes only the
`<platform>` part of a point's entity ID.

## Diagnostics

The hub device and every discovered controller provide diagnostic sensors
with the BACnet device properties (object name, description, model, firmware,
vendor, system status) and the network settings (IP address, subnet mask, MAC
address). Imported devices also have the **Connection** entity and the point
counters described under [Requests and unreachable devices](#requests-and-unreachable-devices),
and the [alarm entities](#alarms).

**Download diagnostics** on the integration's page shows the network mode
and, for a foreign device, the state of the registration (registered,
refused with result code, expired; counters, next attempt). It adds, per
device, the size of its object list, the request queue (open and queued requests, silent state, counters), how the
device is read (ReadPropertyMultiple in use, objects per request), the
background reads (points, intervals, counters, declined COV subscriptions),
the property subscriptions it declined, the metadata runs (runs, failed
runs, points changed by the last run, time since the last and until the next
run) and the alarm queries (service supported, queries, failed queries,
whether the last answer was complete, active and unacknowledged alarms, time
since the last and until the next query); per point, the update mode (`cov` or `poll`), the poll interval, the
COV state and its point settings, if it has any. Devices are listed
by instance number; the file contains no addresses.

## Limitations

- BACnet/IP over IPv4 only. The hub reaches other IP subnets as a foreign
  device of a BBMD; it does not act as a BBMD itself.
- One hub per Home Assistant instance.
- Mappings are managed through labels only; there is no manual mapping editor.
- Published `multiStateValue` objects have no mirror entity.
- Points whose COV subscription the device declines show changes with up
  to 5 minutes delay. On devices that do not support COV for the priority
  array, changes to it that leave the value unchanged also appear with up
  to 5 minutes delay.

## Troubleshooting

- **No entities are published:** check that the label is selected in the
  options and attached to the entity, its device or its area.
- **Imported points are missing:** check the device page for disabled
  entities, and make sure the object type is in the list of supported point
  types above.
- **Repair issue "BACnet port … is in use":** another BACnet application on
  the same host uses the port. Stop the other application, or change the
  port in the address field of the hub's options. Home Assistant retries
  the setup on its own; the issue goes away once the hub has started.
- **Repair issue "The BBMD refused the foreign device registration":**
  check that the BBMD accepts foreign device registrations and that the
  BBMD address in the options is right. The hub keeps trying; the issue
  goes away once the registration succeeds.
- **Repair issue "BACnet device … is unreachable":** the device has not
  answered for more than 15 minutes. Check its power supply and network
  connection; the issue goes away when the device answers again.
- **A write from the BACnet side is rejected:** the entity type is not in the
  list of supported write targets above.
- **Client points update only every few minutes:** the device declined
  their COV subscription, or COV is switched off in their point settings;
  the diagnostics download shows the update mode of every point. Points
  the device declined are subscribed again as soon as it accepts.
- **Client points do not update:** confirm the device supports COV for the
  object, then reload with `bacnet_hub.reload`. For a closer look, enable the
  bacpypes3 debug option, reproduce the problem, and disable it again.

## Upgrading from 1.x

- The per-point **Release** button entities were removed. Automations that
  pressed them call `bacnet_hub.release` with the point as target instead;
  dashboards use the tile feature described above.
- The per-device **Write priority** select entities were removed. The priority
  is now a single option in the hub's device settings.
- Stale registry entries of both are cleaned up automatically at the next
  start of the integration.

## License

MIT. See `LICENSE`.

Copyright (c) 2025-2026 Alessio Magliarella
