# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- All supported objects of a device are imported, however many there are;
  the import used to stop after the first 128 entries of the object list.
  Devices with more objects get the additional points as enabled entities
  with the update. If a device stops answering during the import, the
  points read so far are created and the rest follows with the import
  retry.
- A point whose COV subscription the device declines (COV table full, COV
  not supported, subscription refused) is read every 5 minutes and stays
  available, instead of showing as unavailable and being subscribed again
  and again. The hub tries one such point per object type again, first
  after 5 minutes and then with a growing pause of up to an hour, and
  subscribes the others once the device accepts. Once a device has run out
  of COV resources, the remaining points are read without asking the
  device for each of them; the same applies to an object type for which
  the device declined COV for 4 points without accepting one. One log line
  per device names the number of such points and the reasons.
- Points are read in the background per device, bundled into as few
  ReadPropertyMultiple requests as the device allows: points with a working
  COV subscription every 15 minutes as a check, the points above every
  5 minutes. Values from a background read never overwrite a newer COV
  value or read-back.
- Diagnostics download for the hub: the request queue per device, how the
  device is read, its background reads with the declined COV subscriptions,
  the update mode and COV state of every imported point and the property
  subscriptions a device declined. Devices appear under their instance
  number; addresses are left out.
- Imported points get their unit and device class from the BACnet
  engineering unit for about 100 common units (temperature, humidity,
  electrical values, energy, pressure, flow, volume, mass, speed, distance,
  time, light, sound, conductivity, data rate). `percent-relative-humidity`
  becomes a humidity sensor; units Home Assistant does not know keep their
  BACnet name.
- Every device with imported points gets a diagnostic **Connection**
  entity. It turns off when the device has left two requests unanswered and
  sent nothing for a minute since the first, and then shows in
  `last_contact` when the hub last heard from it.
  Two more diagnostic sensors, disabled by default, count the device's
  points updated by COV and the polled points.
- A repair issue reports a device that has not answered for more than
  15 minutes; it goes away when the device answers again.
- A repair issue reports when the hub's UDP port is used by another
  program. Home Assistant then retries the setup on its own, after 5 s and
  then with a growing pause of up to 80 s, instead of leaving the
  integration failed; the issue goes away once the hub has started.
- Every imported point has an `update_mode` attribute (`cov`, `poll`, or
  `none` while it is not subscribed yet); it is not recorded in the history.
- The diagnostics download shows the size of each device's object list.
- Multi-state inputs and outputs are imported: inputs as enum sensors with
  the state texts as options, commandable outputs as selects with the
  priority array attributes and the release service and button, other
  outputs as sensors. Devices with such objects get them as enabled
  entities with the update (`…_mi_<n>`, `…_mo_<n>`).
- `bacnet_hub.read_property` reads any property of an imported point, or,
  for administrators, of any object of a discovered device, and returns it
  as the service response.
- `bacnet_hub.write_property` writes any property, with an optional
  priority and array index, for example `relinquishDefault`. It sends one
  WriteProperty request and re-reads the point right after it. The priority
  array itself, read-only in BACnet, is not written.
- Devices in other IP subnets: with the network mode *Foreign device
  (BBMD)* in the options, the hub registers with a BBMD (IPv4 address,
  optional port) for a lifetime of 900 s by default and sends its
  broadcasts through it. A refused registration shows a repair issue with
  the result code and is tried again after 1 minute, then with growing
  pauses of up to 15 minutes; an expired registration is renewed at once.
  After every successful registration the hub announces itself and looks
  for devices again; when it stops, it withdraws the registration. The
  diagnostics download shows the network mode and the registration state.
  Existing installations stay in the local mode.
- Metadata of imported points is read again every hour: object name,
  description, unit, state texts and number of states, active and inactive
  texts, limits and commandability. Entities show changes without a reload
  and keep their entity ID; a property the device does not answer keeps its
  known value. The first run comes 5 minutes after an import that left a
  point without its name. A **Refresh metadata** button per device
  (configuration entity) reads them at once. A change of commandability
  that would move a point to another platform waits for the next import.
- **Configure → Customize points** changes single imported points: show a
  writable point read-only (`sensor` or `binary_sensor`), switch COV off
  (the point is then read every 5 minutes), choose the state class of a
  sensor, or let a commandable point's entity write `relinquishDefault`
  without a priority instead of the present value at the write priority.
  Only settings that differ from the defaults are stored, under
  `point_overrides` in the options; points without settings and existing
  installations behave as before. A new platform changes the domain part
  of the entity ID; name, icon, area, labels and the disabled and hidden
  states move with the entity, history and statistics stay with the old ID.
  The diagnostics download shows the metadata runs per device and the
  settings per point.
- Alarms of imported devices: the hub asks every device with
  GetEventInformation for its objects that are not normal or wait for an
  acknowledgment, every 5 minutes and 2 seconds after the `in_alarm` flag of
  one of its points changed. Every device gets an **Alarm** entity (problem)
  and a diagnostic **Active alarms** entity with the list of alarms as an
  attribute that is not recorded; points whose `in_alarm` flag is set count
  also on devices without the service. Changes fire the event
  `bacnet_hub_alarm`, starting with the first answer after the start. A
  device that rejects the service is not asked again until its firmware
  changes or it comes back; unanswered queries are repeated with a growing
  pause of up to 30 minutes and do not turn the **Connection** entity off.
  The diagnostics download shows the alarm queries per device.
- `bacnet_hub.acknowledge_alarm` acknowledges the alarms of points, of one
  object of a device or of a whole device (also through the device's alarm
  entity), one AcknowledgeAlarm per transition, never repeated. It is for
  administrators and automations only; life-safety alarms are never
  acknowledged from Home Assistant.

### Fixed

- A multi-state point whose state texts contained an empty or repeated
  text showed the wrong state, and choosing an option could write another
  state than the one chosen. Every option now stands for its own state; a
  state without text shows its number and a repeated text gets the state
  number appended. `set_present_value` takes these options as well, and
  ignores case only where that leaves a single state.
- The point services with a device, area or label as target failed for
  every entity there that is not a BACnet point, such as the device's
  diagnostic entities. Only the points are used now.
- Requests to a device were all sent at once; with 256 of them open,
  bacpypes3 stops the whole of Home Assistant. Each device now gets at most
  4 background requests (import, polling, COV subscriptions) and 16
  requests in total at a time, and writes and read-backs of commands go
  first.
- A request the hub stopped waiting for lost its invoke ID while bacpypes3
  kept resending it, so a late answer could be taken for the answer to a
  newer request. A request now keeps its invoke ID until bacpypes3 ends it.
- Removing the points of a device that had gone offline (reload, unload)
  waited about 10 s per point for the COV cancellation. Once a device has
  left a request unanswered, further background requests to it fail at
  once.
- A COV notification or read-back updated every entity of the device; now
  only the entity of the changed point is updated.
- A device reached through its I-Am and through the rescan at the same
  time was imported twice in parallel. Each device is now processed once at
  a time.
- Replaying the devices known from the last start held up the setup of the
  sensor platform; it now runs in the background.
- A point import that failed transiently was retried about every 10 s. The
  retry now backs off per device from 10 s to 15 minutes. A newly found
  device whose object list could not be read is retried the same way
  instead of waiting for the next rescan.
- A BACnet subscriber that rejected or missed a confirmed COV notification
  from the hub caused an exception in a bacpypes3 callback. This is now
  logged on debug level, and only the newest pending notification per
  object is kept.
- A write, release or `set_out_of_service` that the device refused ended
  in an unhandled bacpypes3 exception instead of an error message, and with
  several targets the remaining targets were skipped. The device's reason is
  now reported as an error naming the object; for switch and number
  entities the message is translated in the frontend.
- A write that failed or was not answered in time was sent up to two more
  times, once with the priority in the array index field. Every write is
  now sent exactly once; retransmissions within the BACnet transaction stay
  with bacpypes3.
- A write that the device did not answer was reported as failed after
  2.5 s while bacpypes3 kept resending it; a late resend could reach the
  device after a newer command and restore the old value. The failure is
  now reported once bacpypes3 has stopped resending.
- Device discovery sent a second Who-Is when the first one found nothing,
  which an outer timeout always cut off. It now sends one.
- A COV notification that a device sent before acknowledging the
  subscription was refused as unknown. The subscription is now registered
  before the request goes out.
- A value that the object's datatype cannot take ended in an unhandled
  exception; it is now reported as an error naming the object.
- When a device did not answer the cancellation of a property subscription,
  the object's own COV subscription was not cancelled either.
- A full COV table or a missing object marked the `priorityArray`
  subscription as unsupported for all objects of that type until the next
  restart. Only a refusal by the device is remembered now; everything else
  is retried at the next subscription.
- Energy sensors (kWh) of imported points had the state class
  `measurement`, which Home Assistant does not accept for energy, so they
  could not be used in the energy dashboard. Read-only energy and volume
  sensors are now `total_increasing`.
- Published entities in `m³/h`, `m³`, `L`, `μg/m³`, `MW` and many other
  Home Assistant units got no BACnet unit, and `MV` (megavolt) was
  published as millivolts. Home Assistant units are now matched exactly;
  the lower-case spellings accepted so far still work.

### Changed

- **Configure** opens a menu: **Settings** holds the options offered so
  far, **Customize points** the new point settings.
- **Going back to an earlier version** after changing a point's platform:
  the earlier version shows the point on its default platform again, with
  its old entity ID, name and area; the entity on the chosen platform stays
  as "no longer provided" until `bacnet_hub.remove_missing_points` removes
  it; the **Refresh metadata** button and the **Alarm** and **Active
  alarms** entities stay the same way until deleted. The
  point settings stay in the options and apply again after the next update.
  Resetting the platform before going back avoids this.
- A foreign device registration set by hand in the config entry (`foreign`,
  `ttl`; no option in earlier versions) keeps working until the options are
  saved with a network mode, and the options show it as defaults. Without
  `ttl` it now lasts 900 s instead of 30 s. A host name as `foreign`, which
  stopped the hub from starting, is ignored with a warning in the log. With
  the hand-set BBMD mode (`bbmd`), the hub's network port object now has the
  foreign device table that BACnet requires in this mode.
- The priority array and relinquish default of commandable points whose
  device does not support COV for the priority array are read every
  5 minutes instead of every 30 seconds, together with the other background
  reads of the device. They are still read one second after every value
  change and after writes and releases from Home Assistant.
- Points, device data and read-backs are read with ReadPropertyMultiple for
  many objects at once. The first request size follows what the device
  announces in its I-Am (maximum APDU length, segmentation); answers that
  are too large make the requests smaller. An object that makes a whole
  request fail is read on its own until the next import. A device that
  does not support ReadPropertyMultiple, or leaves it unanswered while it
  answers single reads, is read property by property and asked again after
  an hour.
- A device that refuses to send its object list in one piece (Error,
  Reject, or an abort for a too long answer or missing resources) has it
  read element by element, 4 elements at a time and without a limit.
- A device whose `databaseRevision` has not changed since the last complete
  import does not have its object list read again at a rescan.
- The hub's BACnet device accepts APDUs of 1476 bytes and up to 64 segments
  (was 1024 bytes and 16 segments), so devices can send long object lists
  and large ReadPropertyMultiple answers in fewer requests.
- COV subscriptions get a lease of 600 to 719 seconds, chosen at random per
  subscription, so the renewals of points subscribed together spread out.
- After a firmware update, or when a device comes back after an outage, the
  hub forgets which subscriptions and requests the device declined and asks
  again.
- A write to a device that does not answer now fails after about 12 s
  instead of 2.5 s (APDU timeout 3 s, three retries), so no resend of it
  is left over.
- Reads and COV requests to a device that does not answer now also end
  after about 12 s, when bacpypes3 stops resending them, instead of after
  2.5 s or 10 s. The hub then treats the device as silent for 30 s: further
  background requests fail at once until any packet from the device
  arrives. Writes, releases and out-of-service changes are always sent. An
  unanswered ReadPropertyMultiple or alarm query does not count: some
  devices ignore these services while they answer all others.
- Writes from the BACnet side to Home Assistant are logged on debug level
  instead of info. Failed writes to a device are logged as warnings with
  the object and the device's reason, without values.
- **Permissions:** the point services check the permissions of the user
  who calls them. `release`, `set_out_of_service`, `set_present_value`
  and `write_property` need control permission on the target entities,
  `read_property` read permission; `remove_missing_points`, `reload` and
  addressing an object by device are for administrators only. Automations
  are not affected, and users of the standard *Users* group may control
  all entities as before.
- **Life safety:** the services and the release button no longer accept
  priorities 1 and 2 (*Manual* and *Automatic Life Safety*); they take 3
  to 16. A release button configured with priority 1 or 2 shows a
  configuration error.
- Units and state classes of imported points: besides the new units and
  device classes above, `no-units` no longer shows as a unit, and number
  entities get number device classes. **Long-term statistics:** a sensor
  whose unit or state class changes with this update asks once for a fix
  under *Developer tools → Statistics* ("Fix issue"); choose whether to
  keep or delete its old statistics there. Downgrading does not undo this.

## [2.4.8] - 2026-12-08

### Fixed

- On a device with more than 128 objects, imported points could be flagged
  as missing when they moved beyond the first 128 entries of its object
  list: the check for a cut list counted only the point objects among those
  entries. It now uses the length of the device's whole object list.
- Updated friendly names of published entities were changed inside the
  stored options instead of on a copy, so Home Assistant saw no change and
  did not save them. They are now saved like any other options change,
  still without reloading the hub.
- While Home Assistant starts, a published entity that has no state yet no
  longer gets its entity ID as name and BACnet description; it keeps the
  stored name until its state is there.

## [2.4.6] - 2026-12-08

### Fixed

- A device that refuses to send its whole object list with an Error or a
  Reject (instead of the Abort the standard prescribes when it cannot send
  it in one piece) got no points imported since 2.4.5. The hub now reads
  the list element by element in that case, up to the first 128 entries, as
  2.4.1 did.

## [2.4.5] - 2026-12-08

### Changed

- bacpypes3 is pinned to 0.1.1 (was 0.0.108). It now decodes a device's
  Error answer to SubscribeCOVProperty and a few other confirmed services
  itself (JoelBender/BACpypes3#134), so the hub no longer registers its own
  Error types for them; an answer that still cannot be decoded now reaches the
  waiting request as an error instead of leaving it open. The 10-second limit
  per COV request stays for devices that do not answer at all.
- The hub's BACnet device reports protocol revision 31 (was 22) and lists the
  object types and services it actually supports; 0.0.108 left the object
  types empty, listed some services the hub does not offer and left out
  Who-Is and I-Am. BACnet clients that keep a copy of the device description
  may need to read it again.
- Client points are now really read with ReadPropertyMultiple, one request
  per point instead of one per property; with 0.0.108 the hub's request was
  rejected before it was sent. Devices without ReadPropertyMultiple are still
  read property by property.
- A device's object list is read in one request; bacpypes3 reads it element
  by element only when the device cannot send it in one piece. As before,
  points are imported from the first 128 entries.
- COV notifications for BACnet writes to published objects come from
  bacpypes3 itself now; the hub no longer sets the value back and forth to
  trigger them.
- Some BACnet unit names follow the standard now, for example `kelvin`
  instead of `degrees-kelvin`, `kiloohms` instead of `kilohms` and
  `microsiemens` instead of `micro-siemens`; imported points with such units
  show the new name. Entities published with the unit `K` get the BACnet unit
  kelvin, which 0.0.108 had no name for.

### Fixed

- A single object-list entry that could not be read during a rescan made the
  point import treat the shortened list as complete and flag the point as
  missing. A failed read now leaves the imported points untouched and
  requests another rescan of the device.
- Home Assistant 2026.12 warned that the integration sets
  `DeviceInfo['via_device_id']` like a dictionary, which stops working in
  Home Assistant 2027.12. Client devices are now linked to the hub device
  without it; older Home Assistant versions keep working as before.
- A change in the hub's options (for example switching on the bacpypes3
  debug logging) could be saved without taking effect until the next
  restart: the friendly-name sync at startup left a "skip the next reload"
  marker behind whenever it found nothing to save, and that marker swallowed
  the next real change.
- The bacpypes3 debug logging option did not cover the read and write
  property services, so the log showed that the hub read something but not
  which property or array index. It now does, which shows for example
  whether a device's object list was read in one request.

## [2.4.1] - 2026-09-26

### Changed

- **Breaking:** the status attributes of imported points are combined into
  one `status_flags` attribute with `in_alarm`, `fault`, `overridden` and
  `out_of_service`, taken from the object's status flags. The separate
  attributes `out_of_service`, `in_alarm`, `fault`, `overridden`,
  `reliability` and `event_state` are gone; templates read for example
  `state_attr(entity, 'status_flags').out_of_service`.
- Leaner COV: out of service now comes from the status flags that arrive
  with every value notification, so `outOfService` is no longer subscribed
  per property. `relinquishDefault` is no longer subscribed either; it is
  read at import and after writes. Only commandable points keep a property
  subscription, for `priorityArray`. Reliability and event state are no
  longer re-read when a status flag changes.

### Fixed

- Removing a point whose object the controller no longer has (for example
  with `bacnet_hub.remove_missing_points`) no longer logs "Task exception
  was never retrieved": the controller's *unknown object* answer to the COV
  cancellation is handled instead of escaping the entity teardown, and it
  is logged at debug level only.

## [2.3.1] - 2026-09-24

### Added

- Service `bacnet_hub.remove_missing_points` removes the entities of points
  their controller no longer lists; such points are flagged during rescans or
  when the device answers *unknown object*, shown as unavailable and no
  longer subscribed.

### Fixed

- One point that could not be subscribed marked every point of its device
  unavailable, and one that succeeded marked all of them available again;
  availability is now tracked per point.

- A SubscribeCOVProperty request that timed out was remembered as
  unsupported for the object type until the next start; only an explicit
  error answer is remembered now, a timeout is retried on the next
  registration.

- A COV renewal the device did not answer (for example while it rebooted)
  left the point permanently without a subscription: the re-subscribe saw a
  registration it believed healthy and returned, and no further renewal was
  scheduled. The failed renewal now clears the registration, a failed
  re-subscribe retries on its own with the existing backoff, and a device
  announcing itself with I-Am triggers an in-place renewal (at most every
  30 seconds per point) because it may have lost its subscriptions.

## [2.3.0] - 2026-09-24

### Added

- Service `bacnet_hub.set_present_value` writes the present value of one or
  more points, including inputs that are out of service (sensor
  simulation); commandable points are written at the configured priority.

- Every imported client point exposes its BACnet status as attributes:
  `out_of_service`, `in_alarm`, `fault`, `overridden`, `reliability` and
  `event_state`, kept current through COV; `reliability` and `event_state`
  are re-read whenever a status flag changes.

- Service `bacnet_hub.set_out_of_service` writes the `outOfService` property
  of one or more points (targeted by entity) and re-reads the point
  immediately.

- Analog `number` entities take minimum, maximum and step from the object's
  `minPresValue`, `maxPresValue` and `resolution` instead of Home Assistant's
  defaults of 0 to 100 and 0.1.

### Fixed

- A device's Error answer to SubscribeCOVProperty (and a few other confirmed
  services) was silently dropped, because bacpypes3 registers no Error type
  for those services and the request appeared unanswered until the 10-second
  timeout. The missing types are now registered at startup, so a declined
  property subscription is reported immediately and polling starts without
  delay.

- A write the device answered with an Error, Reject or Abort was treated as
  success; it is now reported as an error with the device's reason.

- Status flags with no active flag were cached as unknown.

- The result of ReadPropertyMultiple was never used, so every property was
  read with its own request; the response is now mapped, which makes the
  point import and read-backs considerably cheaper on devices that support
  it.

## [2.2.0] - 2026-09-24

### Changed

- Imported client points are enabled as soon as they are discovered, on new
  devices as well as for points that appear on a known controller later.
  Points that earlier versions had registered disabled are enabled once at
  the next start; points you disabled yourself stay disabled.

## [2.1.0] - 2026-09-24

### Breaking Changes

- Removed the per-device **Write priority** select entities
  (`select.bacnet_doi_<client>_write_priority`). The write priority is now a
  single option in the hub's device settings (default `8`, Manual Operator)
  that applies to all client devices; stale select entries are removed at the
  next start.

### Added

- Client points additionally subscribe per property with SubscribeCOVProperty:
  `outOfService` on all points, `priorityArray` and `relinquishDefault` on
  commandable points. External changes to the priority array now arrive as
  COV notifications; the 30-second poll only remains for points whose device
  declines the property subscription.

### Changed

- bacpypes3 is pinned to 0.0.108 (was 0.0.106): fixes an Error-PDU crash on
  unconfirmed requests and a Who-Is future race, adds the source address to
  error responses. The COV client API the hub relies on is unchanged.

- A periodic client rescan no longer tears down and re-creates healthy COV
  subscriptions; they are only rebuilt when the target changed or the
  receive loop failed.

- COV subscriptions ask for confirmed (acknowledged) notifications first and
  fall back to unconfirmed ones when a device rejects the request.

- All COV subscriptions of the hub use its own device instance (default
  `8123`) as subscriber process identifier, so entries in a device's
  `active_cov_subscriptions` list are recognisable as this hub.

### Fixed

- A device that never answers a SubscribeCOVProperty request (seen on a
  bacnet-stack based controller for `priorityArray`) blocked the point's
  registration forever: bacpypes3 leaves the timeout to the caller, so the
  COV receive loop was never started, the point's notifications were never
  consumed and the per-device subscribe slots stayed occupied, leaving other
  points of the same device without any subscription. Every COV request is
  now bounded to 10 seconds, the receive loop starts as soon as the object
  subscription is accepted, and a property a device declines or ignores is
  remembered per device and object type instead of being requested again on
  every renewal.

- The `debug_bacpypes` option only raised logger levels, which bacpypes3
  ignores; it now sets bacpypes3's module debug flags, so application,
  COV and Who-Is/I-Am handling are actually logged. Each COV registration
  also logs the accepted property subscriptions at debug level.

- COV subscriptions used a random subscriber process identifier per point
  that changed on every restart, so devices accumulated duplicate entries
  until the old leases expired; the identifier is now stable.

- COV leases were renewed by cancelling and re-subscribing; they are now
  renewed in place with the same process identifier and object, as the
  standard defines. A declined renewal falls back to a full re-subscribe.

- A subscription that collided with a stale context was left behind on the
  device without a cancel request; failed cancel requests are now logged.

- Undecodable COV values are skipped instead of being cached as state.

## [2.0.3] - 2026-09-22

### Changed

- Home Assistant 2026.3.0 (the first release on Python 3.14, which is also
  what the test suite runs on) is now the minimum supported version, declared
  in `hacs.json`; the compatibility fallbacks for older target-resolution
  helpers were removed.

### Fixed

- The `bacnet_hub.release` service resolved its targets with the deprecated
  `TargetSelectorData` helper, which HA 2026.9 reports at startup and removes
  in 2026.12.0. It now uses `TargetSelection`.

## [2.0.2] - 2026-09-22

### Changed

- SubscribeCOV requests are capped at 4 concurrent calls per client device.
  Registration now runs in background tasks and lease renewals fire almost
  simultaneously, so the cap keeps devices with many points from receiving a
  burst of requests.

### Fixed

- The periodic client rediscovery timer ran its handler in an executor thread
  and called `hass.async_create_task` from there, causing
  `RuntimeError: ... calls hass.async_create_task from a thread other than the
  event loop` and `coroutine ... was never awaited` warnings every interval.
  Timer handlers are now event-loop callbacks.

- COV receive loops, client discovery, read-back and event-sync tasks were
  created as setup-tracked tasks, which held up the Home Assistant bootstrap
  (`Setup timed out for bootstrap waiting on ... _async_cov_receive_loop`).
  They are now Home Assistant background tasks and the COV subscription no
  longer blocks platform setup with one network round trip per entity.

## [2.0.1] - 2026-09-06

### Fixed

- Client devices are linked to the hub with `via_device_id` on Home Assistant
  2026.9, where the deprecated `via_device` made the core stop adding entities
  after the first client point per object type.

## [2.0.0] - 2026-09-01

### Breaking Changes

- Removed the per-point release button entities (`button.bacnet_doi_*_release`).
  Use the new `bacnet_hub.release` service or the bundled
  `custom:bacnet-release-feature` tile feature instead. Their registry
  entries are removed automatically at the next start of the integration.

### Added

- Service `bacnet_hub.release`: releases a priority array slot (default 8,
  Manual Operator) of one or more commandable client points and re-reads the
  point immediately so the state updates without waiting for COV. Errors are
  collected per entity and reported bundled.

- Writable client point entities expose `priority_array` (16 slots, `null`
  for free slots; excluded from the recorder) and `relinquish_default` as
  state attributes.

- Bundled Lovelace tile feature `custom:bacnet-release-feature` served by the
  integration itself — no manual resource setup required.

- The priority array is re-read after COV `presentValue` changes, and
  commandable points poll `priorityArray`/`relinquishDefault` every 30
  seconds, so external changes are reflected even when the value itself
  does not change.

### Changed

- Default write priority is now `8` (Manual Operator) instead of `16`.

Releases before 2.0.0 are documented in the GitHub releases.

[Unreleased]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.4.8...HEAD
[2.4.8]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.4.6...v2.4.8
[2.4.6]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.4.5...v2.4.6
[2.4.5]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.4.1...v2.4.5
[2.4.1]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.3.1...v2.4.1
[2.3.1]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.3.0...v2.3.1
[2.3.0]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.2.0...v2.3.0
[2.2.0]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.0.3...v2.1.0
[2.0.3]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.0.2...v2.0.3
[2.0.2]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.0.1...v2.0.2
[2.0.1]: https://github.com/magliaral/ha-bacnet-hub/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/magliaral/ha-bacnet-hub/compare/v1.4.0...v2.0.0
