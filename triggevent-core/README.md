# Triggevent engine host

Run Triggevent's built-in Java triggers and user Groovy scripts in a separate JVM process. NyaaTriggers supplies the IINACT feed and handles speech and display.

The program's visual callout builder uses the same engine's `SequentialTrigger` controller, event types, status repository and recovery clock. Definitions arrive through the `custom_triggers` command before pull recovery starts. Configuration changes run on the engine event queue. Unchanged definitions keep their pending waits, while changed or removed definitions stop them. Callouts carry their saved `nyaa:` IDs for the normal row and profile controls.

The host advertises `custom=1` in its ready message and acknowledges each definition update. The replay check is `python3 triggevent-core/test_custom_triggers.py` from the program root after building the jar. It covers conditional speech, status state, sequence cancellation, invalid edits, zone restrictions, timeouts and recovery using a builder definition.

Python integration lives in `../nyaatriggers/triggevent_bridge.py`.

Nyaa's **Enable automarkers** switch, **Telesto URL**, and **Triggevent encounter automarkers**
controls in the Automarkers tab configure native engine output on start and restart.
Native encounter choices are saved in NyaaTriggers settings and applied once the engine
is ready. Callout mode does not disable markers. The host supports Telesto and selects
no marker service when disabled. Standalone Triggevent's PostNamazu and keyboard providers
are not transports in Nyaa. Local UMAD gaze, Bomb, or Lightning controls suppress native
UMAD P4 marks, preserving the local signs and cleanup owner. P3 black-hole chains and
Accretion leave native P4 marking available.

Support records distinguish marker requests, rejected requests, transport failures
and endpoint acceptance. Telesto accepts a submitted game command with an HTTP
response. It supplies no confirmation that the game displayed the marker.
Timeouts are reported without retrying an ambiguous marker command.

---

## Design

Groovy triggers depend on Triggevent's Java API. The host runs that engine using the
program's existing WebSocket feed and returns resolved callouts as JSON.

## License

`triggevent-core` links to the GPL-3.0 `event-trigger` engine and is GPL-3.0. NyaaTriggers remains MIT and communicates with it through stdin/stdout. Keep the JVM in a separate process.

---

## Wire protocol

stdin accepts raw IINACT WebSocket JSON and local control messages, one per line.
Keep `../nyaatriggers/ws_client.py`'s `_SUBSCRIBE` list aligned with the events the engine needs.
stdout emits JSON callouts and status. Message fields and commands are defined in
`src/main/java/gg/xp/nyaa/TriggeventCore.java` and the Python bridge.

The `diagnostics=1` capability adds structured failure, live mechanic and pipeline
records. They contain built-in code locations, game IDs, temporary actor numbers
and callout sequence numbers. Error messages, names and callout text are omitted.
Historical replay keeps aggregate counts and failures without copying its full
event stream into the diagnostic log. NyaaTriggers validates these records again
when saving the support file.

Severity is inferred from color because Triggevent has no severity enum: red means
alarm, another override means alert, and no override means info. Non-JSON stdout
is treated as diagnostics.

---

## Build (from source, developers only)

Releases bundle the engine jar and Liberica JRE 17. Source users can install Java 17 and download the jar through **Settings - Program - Update Triggevent Engine**.

Release packaging pins Liberica `17.0.21.1+5`, which includes the
[November runtime security fixes](https://docs.bell-sw.com/security/advisories/BELL-SA-2026-12/).
It also applies the [official certificate mitigation](https://ops.java/emudhra)
for [CVE-2026-91403](https://www.oracle.com/security-alerts/alert-cve-2026-91403.html)
using the pinned list of all 16 compromised eMudhra certificate variants.
Existing distrust entries are preserved. The packaged Java process must load
all 16 entries before release.

Existing users need a full program package update to replace their bundled Java.
**Update Triggevent Engine** replaces only the jar. Source users must update the
Java runtime they use and apply the certificate mitigation when needed.

To rebuild, install JDK 17, Maven and Python 3:

```bash
cd triggevent-core
./build.sh
```

The script clones the engine, installs its modules into the local Maven repository, and builds `target/triggevent-core.jar`. Windows uses `build.bat`. Both scripts embed the engine revision in the jar so support logs retain it in packaged builds and after engine updates.

Host builds use a temporary output directory and replace the installed jar only after Maven succeeds. A failed build leaves the previous engine available for restarts and recovery.

The fixes in `patches/same-zone-history.patch` and `patches/telesto-response-deadline.patch` build in a private source worktree. The primary clone stays clean for engine updates, and the worktree is removed after success or failure. A source revision that already contains both fixes builds directly. The native regression gate uses the same source preparation. The program tracks both patches and the build helper alongside wrapper sources when deciding whether to rebuild.

Telesto HTTP exchanges have a three-second deadline covering headers and the complete response body. Timeout, interruption, endpoint changes and retired delivery permits cancel the exchange. Responses are limited to 1 MiB, including HTTP errors. Commands are not retried after ambiguous failures. `TelestoHttpRegressionTest` checks stalled and trickling bodies, socket cancellation, worker recovery and response limits against loopback endpoints.

For a standalone debug run on Linux:

```bash
xvfb-run -a java -jar target/triggevent-core.jar
```

Paste raw IINACT JSON lines into stdin; callout JSON appears on stdout. A session X display can replace Xvfb. Do not force `java.awt.headless=true`: engine components construct Swing windows.

The bridge finds `triggevent-core/target/triggevent-core.jar` or `$NYAA_TRIGGEVENT_JAR`. `is_available()` requires both Java and the jar.

Each engine process runs from a private temporary copy of the jar. Rebuilding or updating the source jar leaves the running engine's classes available. The copy is removed after the process stops, and the next engine start loads the updated jar. Standalone debug runs use the supplied path directly, so stop them before rebuilding that jar.

---

## Engine source: the CateDesu fork and the main branch

The engine builds from `CateDesu/event-trigger` on `main`. Former `patches/*.patch` guards are commits in that fork. `build.sh` pins `ET_REF`; `update_engine` builds the latest fork commit.

Merge upstream changes manually:

```bash
cd triggevent-core/event-trigger
git remote add upstream https://github.com/xpdota/event-trigger.git   # once
git fetch upstream master
git merge upstream/master        # into main, resolve conflicts, test
git push fork main
# then bump ET_REF in build.sh to the new main tip and rebuild
```

Use merge, not rebase, and never force-push main. Update the engine commit
in both build scripts after testing the merge.

---

## Build notes

- Use Xvfb to hide Swing windows. Without it, enabled engine overlays may appear on
  the session display. Forced AWT headless mode aborts with `HeadlessException`.
- Boot reflects `XivMain.requiredComponents()` to omit `ActWsLogSource`. If upstream renames it, update the reflection target or expose an engine initializer.
- `AutoHandlerConfig.setNotLive(true)` is public. The persistence provider loads EasyTriggers, settings, and startup Groovy from `~/.triggevent` before `InitEvent`.
- `triggers` is a Maven aggregator, so depend on its code submodules. The build uses Java 17 and Groovy `5.0.6`.
- Do not add an explicit `jackson-databind` pin to `pom.xml`. Inherit it through `xivsupport`. The old Jackson 2 pin conflicted with the engine's Jackson 3 annotations and caused `NoSuchFieldError` during startup.
- Use `NYAA_TV_DIAG=1` to compare pipeline event counts. Parsed events without callouts
  can indicate missing `~/.triggevent` configuration, as in an early UwU replay.

## Automatic pull recovery

On startup or reconnection, the program matches its first live log line against the
local IINACT network log. It restores actors at the last wipe or zone entry and
silently replays the current pull before continuing with buffered live events.
This restores trigger counters, buffs and pending waits without fight-specific
recovery rules. Historical callouts and engine automarks are suppressed. Delayed
events use the replay clock and continue on the live clock after the handoff.

History reconstruction and replay ordering belong to the engine. Python sends the
log folder, first buffered line, and current state through `recover_log`.

`catchup=1` advertises acknowledged batches. Each ends with `recover_checkpoint`.
Python buffers new input until every batch is acknowledged, then sends `recover_end`.
Due timers run before later events to preserve chained waits. Recovery, pull changes,
and automark setting changes cancel pending marks before HTTP dispatch.

Feed queue overflow restarts recovery in a fresh engine. It cannot evict a queued
recovery command and leave the engine silently waiting. A missing acknowledgement
also triggers a fresh recovery after 60 seconds without progress.

An unexpected engine exit restarts the engine even while IINACT remains connected.
Retries begin after one second and back off to 30 seconds until recovery succeeds.
Starting an engine also has a 60-second readiness deadline. Both paths preserve
the state seed and undelivered buffered events in order. Disconnecting or stopping
the engine cancels the pending retry.

Malformed history timestamps and rejected parser fields are skipped and counted,
including failures in buffered input during recovery. The final acknowledgement
reports complete, degraded, unavailable or failed history restoration. Current
state without a history request is reported separately. These results are written
to `triggevent.log`.

The existing IINACT log folder is found automatically. Recovery needs a matching
local log containing the pull boundary and player. It cannot reconstruct events
that IINACT never recorded, or read logs from a remote ACT machine. If history is
unavailable, the engine receives current world state and the buffered live feed,
and the reason is written to `triggevent.log`. This does not repair unrelated bugs
inside individual triggers or custom scripts that use their own timers.

Repeated announcements of the same zone preserve buffs and ongoing sequences.

Recovery commands are local stdin controls. WebSocket frames cannot send them.
An older engine jar without local history support receives only current state and
the buffered live feed. The engine advertises local history support as `history=1`.

Verify the shared engine behavior after building:

```bash
python3 test_recovery.py --compare
python3 test_recovery_protocol.py
python3 test_pipeline.py
```

These compare call IDs, text, order, and timing against uninterrupted replay, and
check buffered input, malformed history, queue overflow, and delayed automark cleanup.
The default comparisons include UMAD Arrows, Graven Image and Kefka Says alongside
M1S and M2S. The Linux pipeline check feeds recorded logs through the real Java process,
the Python WebSocket parser, queued Qt delivery and the speech worker. A test voice
encodes speech into PCM and a test audio process captures it, so this verifies
delivery and order without playing sound. Missing arrow and cones marker inputs
must withhold only calls requiring that input and preserve later recorded speech.
It does not verify a physical audio device or voice quality.
To test automatic history reconstruction, also supply `--recording`, `--cut`,
`--history-folder`, `--zone` and `--player`. The recording must retain the original
log lines so the selected cut can be matched exactly in the network log. It must
also contain the complete original state and pull for the independent reference.
The reference does not use the history reader.
