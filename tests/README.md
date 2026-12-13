# Tests

From the repository root, run all suites with:

```bash
python3 -m tests
```

The runner uses a separate Python process for each suite and defaults Qt to
offscreen mode. This keeps module patches and Qt state from leaking between
suites. The release workflow uses the same runner.
Replay tests keep automatic support logging disabled.

## Trigger firing

Run the local trigger checks with

```bash
python3 -m tests test_local_trigger_data test_session_ui test_sequential test_review_boundaries test_callout_review_fixes
```

The session suite sends casts through the WebSocket signal and checks the
spoken text and visible alert. Disabled triggers and duplicate casts stay
silent. A wipe allows the next cast to fire. The other suites check bundled
abilities, duty restrictions, followup steps, cooldowns and status timers.

Run the engine checks with

```bash
python3 -m tests test_engine_contracts test_triggernometry_host
```

`test_engine_contracts` uses real Qt signals, queues and timeline parsing with a
controlled clock and simulated Triggevent capabilities. It does not launch Java
or test a live IINACT feed. `test_triggernometry_host` runs the committed native
host under Mono and Xvfb. Its speech control check uses the production bridge,
executes C# scripts and waits for real delayed actions. These checks protect
behavior rather than a particular implementation.

`test_callout_hot_paths` checks that unrelated events are rejected quickly,
repeated native phrases reach Qt and slow recap writes leave dispatch free.
`test_prog_phases` checks phase detection against recorded UMAD pulls.

Run one suite with verbose output using

```bash
QT_QPA_PLATFORM=offscreen python3 -m tests.test_local_trigger_data -v
```

Use the program's Python dependencies. Connection and automarker checks need
permission to open local sockets.

The Triggernometry host suite needs Mono and Xvfb on Linux. The TTS recovery
suite requires NumPy. CI installs these dependencies and fails if they are
missing. Some other suites skip unavailable native dependencies locally.
The runner's completion count includes suites with skips, so check their output
for coverage.

Pytest collects only the suites listed in `conftest.py`. Use `python3 -m tests`
for a complete run because some scripts run checks during import.

## Native integration

After building the engine jar, run the replay and delivery checks with

```bash
python3 triggevent-core/test_recovery.py --compare
python3 triggevent-core/test_recovery_protocol.py
python3 triggevent-core/test_custom_triggers.py
python3 triggevent-core/test_delayed_speech.py
python3 triggevent-core/test_pipeline.py
python3 triggevent-core/test_diagnostics.py
python3 -m tests test_connection_audit
```

The engine fork's `CrossFightFaultInjectionTest` replays UMAD, M1S, M2S and FRU
with missing or delayed mechanic inputs. It compares callout text, timing and
counts against recorded expectations, including local deaths and raises.
The release build runs those tests and the sequential lifecycle and UMAD suites
against the pinned fork source before publishing the engine.
It also requires the listener registration race tests, which verify that a reload
retains both manual callbacks and newly loaded component handlers.

Automarker checks use recorded encounter inputs and loopback Telesto endpoints:

```bash
python3 -m tests test_automarker_pipeline test_gaze_replay
python3 triggevent-core/test_automarkers.py
python3 triggevent-core/test_native_automarkers.py
python3 triggevent-core/test_automarker_bridge.py
```

The three native checks require a built engine jar. They verify HTTP ordering,
rejection, timeouts, lifecycle cancellation, native settings replay and exact
party targets through the production bridge. The fork also checks UWU, DSR,
TOP, UMAD and marker state with duplicate, missing and reordered inputs. Required
native classes must run without skips before release. These endpoints never
submit game commands to a live plugin. HTTP acceptance cannot confirm a visible
in-game marker.

`test_triggevent_recovery` checks unexpected engine exits on a healthy feed,
retry backoff, startup and recovery deadlines, ordered buffered input and stale
acknowledgements. `test_connection_audit` repeats the healthy feed exit with a
real JVM and loopback WebSocket. Native checks run separately after building
the jar so the clean Python release test does not depend on local Java artifacts.

`test_tts_recovery` checks cancellation during neural synthesis and model loading,
fresh speech after interruption and a bound on abandoned work. The separate
Linux `triggevent-core/test_pipeline.py` check carries recorded UMAD callouts through
the Java process, Qt, synthesis and a captured audio subprocess. It compares
complete speech lists and fault cases with saved expectations. Its voice and
audio sink are test doubles, so it does not test physical audibility.
